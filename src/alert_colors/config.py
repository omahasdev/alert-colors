"""Load config.toml and build the object graph. This is the only place that
knows how the parts connect."""

from __future__ import annotations

import logging
import os
import logging.handlers
import sys
import tomllib
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .daemon import Daemon, DaemonSettings
from . import user_env
from .domain import FULL_BRIGHTNESS
from .lighting import AVAILABLE_MODULES, BACKENDS, LightingBackend
from .lighting.base import DEFAULT_RECLAIM_AFTER_WAKE_S
from .outputs import NO_CORRECTION, BackendWorker
from .policy import Policy
from .scenes import Scene, build_scenes
from .tuning import TuningWatcher, resolve_path
from .sources import SOURCES, AlertSource
from .sources.cross_check import CrossCheck
from .sources.failover import FailoverSource, Member
from .sources.preset import OBLAST_LEVEL, TOKENS, NotConfiguredError

DEFAULT_CONFIG = Path("config.toml")
# Take the LEDs again (see power_events.py): for a config without these keys.
DEFAULT_RECLAIM_INTERVAL_S = 300.0  # a fallback for takeovers without a wake event
DEFAULT_RECLAIM_STEP_S = 5.0
# A new process with one of these names takes the LEDs back (see process_events.py).
DEFAULT_VENDOR_PROCESSES = ("ArmouryCrate.exe", "LightingService.exe", "AacAmbientLighting.exe")
DEFAULT_VENDOR_POLL_S = 2.0
# [failover] (see sources/failover.py): for a config without these keys.
DEFAULT_FAILOVER_AFTER_S = 30.0  # well below stale_after_s: the LEDs never show "unknown" first
DEFAULT_FAILOVER_RETRY_S = 10.0  # below after_s: one timeout of the primary does not switch
DEFAULT_FAILOVER_RETRY_MAX_S = 120.0
DEFAULT_OFFLINE_RETRY_S = 3.0  # no network: a retry sends nothing to a server
DEFAULT_FALLBACK_POLL_S = 10.0
# Without [[failover.token_sources]]: the city-level services that need a token,
# best first. Each one is used only after `setup.cmd token` saves its token.
DEFAULT_TOKEN_SOURCES = (
    {"type": "ukrainealarm", "poll_interval_s": 1.0},  # official; polls only a change marker
    {"type": "alerts_in_ua", "poll_interval_s": 10.0},  # its limit: 8 to 10 requests per minute
)
log = logging.getLogger(__name__)


@dataclass
class App:
    raw: dict[str, Any]
    base_dir: Path

    @classmethod
    def load(cls, path: Path) -> App:
        with path.open("rb") as f:
            return cls(tomllib.load(f), path.resolve().parent)

    def source(self) -> AlertSource:
        """The primary source: [source]."""
        section = self.raw["source"]
        return SOURCES.create(section["type"], section)

    def _shared_entries(self, key: str, what: str) -> list[dict[str, Any]]:
        """The enabled [[failover.<key>]] entries whose module is in this build.

        Each entry gets the [source.vars] of the primary source, and its own
        `vars` replace single values. Thus an entry for the same place needs
        no `vars`: `setup.cmd region` writes the place one time for all sources.
        """
        shared_vars = self.raw["source"].get("vars", {})
        entries = []
        defaults = DEFAULT_TOKEN_SOURCES if key == "token_sources" else ()
        given = key in self.raw.get("failover", {})
        for entry in self.raw.get("failover", {}).get(key, [dict(e) for e in defaults]):
            if not entry.get("enabled", True):
                continue
            if entry["type"] not in SOURCES.names():
                if not given:
                    continue  # a default entry: a build without that module is normal
                log.warning("%s %r is not in this build (sources: %s); skipped",
                            what, entry["type"], ", ".join(SOURCES.names()))
                continue
            entries.append({**entry, "vars": {**shared_vars, **entry.get("vars", {})}})
        return entries

    def fallback_entries(self) -> list[dict[str, Any]]:
        """[[failover.sources]]: used after [source], in this order."""
        return self._shared_entries("sources", "fallback source")

    def fallback_sources(self) -> list[AlertSource]:
        return [SOURCES.create(entry["type"], entry) for entry in self.fallback_entries()]

    def token_entries(self) -> tuple[list[dict[str, Any]], list[str]]:
        """[[failover.token_sources]] whose token is saved, and the names of those without one.

        These sources are used before [source]: with a token, they give the
        same or better data. Without a token, an entry is not used, and that is
        no error: `setup.cmd token` saves a token.
        """
        primary_type = self.raw["source"]["type"]
        with_token, without = [], []
        for entry in self._shared_entries("token_sources", "token source"):
            if entry["type"] == primary_type:
                continue  # it is [source] already
            token = TOKENS.get(entry["type"])
            if token is not None and user_env.get(token.variable) is None:
                without.append(entry["type"])
                continue
            with_token.append(entry)
        return with_token, without

    def source_chain(self) -> list[tuple[dict[str, Any], float]]:
        """Every source in the order of use, with its poll interval.

        Token sources with a token, then [source], then [[failover.sources]].
        [source] is fetched at each poll of the daemon (its interval: 0).
        """
        def interval(entry: dict[str, Any]) -> float:
            return float(entry.get("poll_interval_s", DEFAULT_FALLBACK_POLL_S))

        with_token, _without = self.token_entries()
        chain = [(entry, interval(entry)) for entry in with_token]
        chain.append((self.raw["source"], 0.0))
        chain += [(entry, interval(entry)) for entry in self.fallback_entries()]
        return chain

    def check_sources(self) -> list[tuple[str, AlertSource | None, str]]:
        """For `check` and `status`: (name, source or None, why it is not used).

        The same order as the daemon. An entry without a token or without its
        place variable is listed with the reason. Any other error is raised:
        the check must stop a config with that error.
        """
        _with_token, without = self.token_entries()
        result: list[tuple[str, AlertSource | None, str]] = [
            (name, None, "no token saved (setup.cmd token)") for name in without]
        for entry, _poll in self.source_chain():
            if entry is self.raw["source"]:
                result.append((entry["type"], self.source(), ""))
                continue
            try:
                result.append((entry["type"], SOURCES.create(entry["type"], entry), ""))
            except NotConfiguredError as error:
                result.append((entry["type"], None, str(error)))
        return result

    def alert_source(self) -> AlertSource:
        """The source of the daemon: [source] alone, or the chain of [failover].

        A source of the chain that cannot start (a place variable or a token is
        missing) is skipped, so that one bad entry never stops the others.
        `check` reports it. Only an error in [source] itself stops the app.
        """
        members = []
        for entry, poll_interval_s in self.source_chain():
            if entry is self.raw["source"]:
                members.append(Member(self.source()))
                continue
            try:
                source = SOURCES.create(entry["type"], entry)
            except NotConfiguredError as error:
                log.info("source %r not used: %s", entry["type"], error)
                continue
            except Exception as error:  # noqa: BLE001  a bad entry must not stop the others
                log.error("source %r skipped: %s", entry["type"], error)
                continue
            members.append(Member(source, poll_interval_s=poll_interval_s))
        if len(members) == 1:
            return members[0].source  # no [failover] section: use the single source directly
        failover = self.raw.get("failover", {})
        return FailoverSource(
            primary=members[0],
            fallbacks=members[1:],
            after_s=float(failover.get("after_s", DEFAULT_FAILOVER_AFTER_S)),
            retry_s=float(failover.get("retry_s", DEFAULT_FAILOVER_RETRY_S)),
            retry_max_s=float(failover.get("retry_max_s", DEFAULT_FAILOVER_RETRY_MAX_S)),
            offline_retry_s=self.offline_retry_s(),
        )

    def cross_check(self, source: AlertSource) -> CrossCheck | None:
        """[failover] cross_check: the type of a second source that is compared with the
        first one (see sources/cross_check.py). `source` is the source of the daemon."""
        wanted = self.raw.get("failover", {}).get("cross_check")
        if not wanted:
            return None
        if wanted in OBLAST_LEVEL:
            raise ValueError(f"[failover] cross_check: {wanted!r} knows only the oblast, so an alert far away "
                             "would show as an alert here. Use a source with the city level")
        # The real first source of the daemon: alert_source() skips entries that cannot start.
        first = source.primary.name if isinstance(source, FailoverSource) else source.name
        if wanted == first:
            log.info("cross-check: %r is the first source already, so there is nothing to compare", wanted)
            return None
        if wanted in self.token_entries()[1]:
            log.warning("cross-check not used: no token saved for %r (setup.cmd token)", wanted)
            return None
        chain = self.source_chain()
        intervals = {e["type"]: interval for e, interval in reversed(chain)}
        entry = next((e for e, _interval in chain if e["type"] == wanted), None)
        if entry is None:
            raise ValueError(f"[failover] cross_check: {wanted!r} is not one of the sources in use: "
                             f"{', '.join(e['type'] for e, _ in chain)}")
        try:
            second = SOURCES.create(entry["type"], entry)
        except NotConfiguredError as error:
            log.warning("cross-check not used: %s", error)
            return None
        settings = self.settings()
        return CrossCheck(
            source=second,
            # Not more often than the first source: more data would not be compared with anything.
            interval_s=max(intervals.get(first, 0.0), intervals[wanted], settings.poll_interval_s),
            backoff_max_s=settings.backoff_max_s,
            stale_after_s=settings.stale_after_s,
            in_use=_active_name(source),
        )

    def _cross_check_or_none(self, source: AlertSource) -> CrossCheck | None:
        """A wrong cross_check must not stop the alerts; `check` refuses it before an install."""
        try:
            return self.cross_check(source)
        except Exception as error:  # noqa: BLE001
            log.error("cross-check not used: %s", error)
            return None

    def offline_retry_s(self) -> float:
        """[source] offline_retry_s: the retry when this PC has no network; 0 (or less): off."""
        return max(0.0, float(self.raw["source"].get("offline_retry_s", DEFAULT_OFFLINE_RETRY_S)))

    def scenes(self) -> dict[str, Scene]:
        return build_scenes(self.raw["scenes"])

    def policy(self) -> Policy:
        return Policy.from_config(self.raw["rules"], self.raw["scenes"].keys())

    def lighting_entries(self, dry_run: bool = False) -> list[dict[str, Any]]:
        """The enabled [[lighting]] entries whose module is in this build."""
        if dry_run:
            return [{"type": "console"}]
        entries = []
        for entry in self.raw.get("lighting", []):
            if not entry.get("enabled", True):
                continue
            if entry["type"] not in BACKENDS.names():
                log.warning("lighting %r is not in this build (modules: %s); skipped",
                            entry["type"], ", ".join(AVAILABLE_MODULES) or "none")
                continue
            entries.append(entry)
        return entries

    def backends(self, dry_run: bool = False) -> list[LightingBackend]:
        return [BACKENDS.create(entry["type"], entry) for entry in self.lighting_entries(dry_run)]

    def settings(self) -> DaemonSettings:
        source, display = self.raw["source"], self.raw["display"]
        after_s = float(self.raw.get("failover", {}).get("after_s", DEFAULT_FAILOVER_AFTER_S))
        if len(self.source_chain()) > 1 and after_s >= float(source["stale_after_s"]):
            raise ValueError(f"[failover] after_s ({after_s}) must be less than "
                             f"[source] stale_after_s ({source['stale_after_s']}), "
                             "or the LEDs show 'unknown' before a fallback is used")
        return DaemonSettings(
            poll_interval_s=float(source["poll_interval_s"]),
            stale_after_s=float(source["stale_after_s"]),
            frame_interval_s=float(display["frame_interval_s"]),
            backoff_max_s=float(source.get("backoff_max_s", source["poll_interval_s"])),
            offline_retry_s=self.offline_retry_s(),
            brightness=float(display.get("brightness", FULL_BRIGHTNESS)),
            reclaim_interval_s=float(display.get("reclaim_interval_s", DEFAULT_RECLAIM_INTERVAL_S)),
            reclaim_after_wake_s=float(display.get("reclaim_after_wake_s", DEFAULT_RECLAIM_AFTER_WAKE_S)),
            reclaim_step_s=float(display.get("reclaim_step_s", DEFAULT_RECLAIM_STEP_S)),
        )

    def outputs(self, dry_run: bool = False) -> list[BackendWorker]:
        display = self.raw["display"]
        return [
            BackendWorker(
                BACKENDS.create(entry["type"], entry),
                retry_s=float(display["backend_retry_s"]),
                close_timeout_s=float(display["backend_close_timeout_s"]),
                brightness=float(entry.get("brightness", FULL_BRIGHTNESS)),
                correction=_correction(entry),
                rebuild=lambda entry=entry: BACKENDS.create(entry["type"], entry),
            )
            for entry in self.lighting_entries(dry_run)
        ]

    def tuning_path(self) -> Path | None:
        section = self.raw.get("tuning")
        return resolve_path(section["file"]) if section else None

    def tuning_watcher(self, outputs: list[BackendWorker], monotonic=None) -> TuningWatcher | None:  # noqa: ANN001
        path = self.tuning_path()
        if path is None:
            return None
        import time

        return TuningWatcher(
            path=path,
            base_scenes=self.raw["scenes"],
            backend_types={output.name for output in outputs},
            check_interval_s=float(self.raw["tuning"]["check_interval_s"]),
            monotonic=monotonic or time.monotonic,
        )

    def daemon(self, dry_run: bool = False) -> Daemon:
        outputs = self.outputs(dry_run)
        source = self.alert_source()
        from . import http  # imported here: hardening has already run before ssl loads
        daemon = Daemon(
            source=source,
            rebuild_source=self.alert_source,
            cross_check=self._cross_check_or_none(source),
            policy=self.policy(),
            scenes=self.scenes(),
            outputs=outputs,
            settings=self.settings(),
            tuning=self.tuning_watcher(outputs),
            abort_requests=http.abort_active_requests,
            fast_fail=http.fast_fail,
        )
        if daemon.cross_check is not None:  # also right after a new poller got a new source
            daemon.cross_check.in_use = lambda: _active_name(daemon.source)()
        return daemon

    def vendor_watch(self) -> tuple[list[str], float]:
        """The vendor process names to watch, and how often to read the process list."""
        display = self.raw["display"]
        names = [str(name) for name in display.get("vendor_processes", DEFAULT_VENDOR_PROCESSES)]
        return names, float(display.get("vendor_poll_s", DEFAULT_VENDOR_POLL_S))

    def stop_event_name(self) -> str:
        return self.raw["service"]["stop_event"]

    def log_path(self, file_name: str) -> Path:
        """The log file, always inside the config folder.

        The app runs as admin: an absolute path or `..` in the config could
        otherwise append log lines to any file on the PC.
        """
        path = (self.base_dir / file_name).resolve()
        if not path.is_relative_to(self.base_dir.resolve()):
            raise ValueError(f"[logging] file must stay inside {self.base_dir}: {file_name!r}")
        return path

    def configure_logging(self, to_file: bool = True) -> None:
        section = self.raw["logging"]
        handlers: list[logging.Handler] = []
        if sys.stderr is not None:  # None under pythonw.exe
            handlers.append(logging.StreamHandler())
        file_error, fallback = None, None

        def file_handler(path: Path) -> logging.Handler:
            return logging.handlers.RotatingFileHandler(
                path, maxBytes=int(section["max_bytes"]), backupCount=int(section["backups"]), encoding="utf-8")

        if to_file and (file_name := section.get("file")):
            try:
                handlers.append(file_handler(self.log_path(file_name)))
            except OSError as error:  # for example a standard user: the folder is in Program Files
                file_error = error
                fallback = user_log_path(file_name)
                if fallback is not None:
                    try:
                        fallback.parent.mkdir(parents=True, exist_ok=True)
                        handlers.append(file_handler(fallback))
                    except OSError:
                        fallback = None
        logging.basicConfig(
            level=section["level"],
            format="%(asctime)s %(levelname)s %(name)s: %(message)s",
            handlers=handlers,
            force=True,
        )
        if file_error is not None:  # the app runs on: a log file is not worth an alert
            where = f"the log goes to {fallback}" if fallback else "the log goes only to the console"
            logging.getLogger(__name__).warning("no log file (%s): %s", file_error, where)


USER_LOG_FOLDER = "AlertColors"  # under %LOCALAPPDATA%


def user_log_path(file_name: str) -> Path | None:
    """The log file in %LOCALAPPDATA%, for a process without admin rights only.

    An admin process never writes to a folder that the user controls: a link there
    could point the writes to another file.
    """
    import ctypes

    local = os.environ.get("LOCALAPPDATA")
    if sys.platform != "win32" or not local or ctypes.windll.shell32.IsUserAnAdmin():
        return None
    return Path(local) / USER_LOG_FOLDER / Path(file_name).name


def _active_name(source: AlertSource) -> Callable[[], str]:
    return getattr(source, "active_name", lambda: source.name)


RGB_CHANNELS = 3


def _correction(entry: dict[str, Any]) -> tuple[float, float, float]:
    """`color_correction = [r, g, b]` of a [[lighting]] entry (factors 0..1)."""
    raw = entry.get("color_correction")
    if raw is None:
        return NO_CORRECTION
    if len(raw) != RGB_CHANNELS:
        raise ValueError(f"lighting {entry['type']!r}: color_correction needs 3 factors [r, g, b]")
    r, g, b = (float(f) for f in raw)
    return (r, g, b)
