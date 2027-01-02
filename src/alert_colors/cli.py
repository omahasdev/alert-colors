"""Command line: run | stop | check | status | devices | preview | tune | region."""

from __future__ import annotations

import argparse
import logging
import os
import signal
import sys
import threading
import time
from pathlib import Path

from . import network_events, power_events, process_events, stop_signal
from .http import RateLimitedError, token_refused
from .config import DEFAULT_CONFIG, App
from .frame import Frame

log = logging.getLogger("alert_colors")
FILE_LOG_COMMANDS = ("run", "preview")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="alert-colors", description=__doc__)
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG)
    commands = parser.add_subparsers(dest="command", required=True)

    run = commands.add_parser("run", help="watch alerts and drive the LEDs")
    run.add_argument("--dry-run", action="store_true", help="log colors instead of using hardware")
    commands.add_parser("stop", help="ask the running daemon to release the LEDs and exit")
    commands.add_parser("check", help="validate the config and fetch once; exit 1 on any error")
    commands.add_parser("status", help="fetch the alert status once and print the scene")
    commands.add_parser("devices", help="list the devices of each enabled backend")
    tune = commands.add_parser("tune", help="open the configurator (live tuning in the browser)")
    tune.add_argument("--no-browser", action="store_true", help="print the URL only")
    region = commands.add_parser("region", help="choose the watched city or community (writes config.toml)")
    region.add_argument("--id", help="set this region id without questions")
    commands.add_parser("token", help="save or remove the token of an alert service (no config change)")
    preview = commands.add_parser("preview", help="show one scene on the hardware")
    preview.add_argument("scene")
    preview.add_argument("--seconds", type=float, required=True)

    args = parser.parse_args(argv)
    app = App.load(args.config)
    # Only the long-running commands write the log file. The configurator and the
    # checks run with normal rights and cannot write the log of the installed app.
    app.configure_logging(to_file=args.command in FILE_LOG_COMMANDS)
    handlers = {"run": _run, "stop": _stop, "check": _check, "status": _status,
                "devices": _devices, "preview": _preview, "tune": _tune,
                "region": _region, "token": _token}
    if args.command != "run":
        return handlers[args.command](app, args)
    try:
        return _run(app, args)
    except Exception:  # noqa: BLE001
        # The exe has no console: an error that leaves main() opens a dialog, and the process
        # stays until someone closes it. The log and an exit code are better for a service.
        log.critical("the app stops after an error", exc_info=True)
        return 1


# Logoff and shutdown: Windows ends the process soon after it tells it (approximately 5 s).
# The app waits this long for the LED release, then lets Windows go on.
END_SESSION_WAIT_S = 5.0


def _stop_event(finished: threading.Event | None = None) -> threading.Event:
    """The stop event. `finished` (the daemon): set when the LEDs are released; a console
    close, logoff or shutdown waits for it, because Windows ends the process when the
    handler returns."""
    stop = threading.Event()
    signal.signal(signal.SIGINT, lambda *_: stop.set())
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    if sys.platform == "win32":  # console close, logoff, shutdown
        try:
            import win32api

            win32api.SetConsoleCtrlHandler(lambda _event: _stop_and_wait(stop, finished) or True, True)
        except Exception:  # noqa: BLE001  no console under pythonw
            pass
    return stop


def _stop_and_wait(stop: threading.Event, finished: threading.Event | None) -> None:
    stop.set()
    if finished is not None:
        finished.wait(END_SESSION_WAIT_S)


def _run(app: App, args: argparse.Namespace) -> int:
    finished = threading.Event()  # set when daemon.run() returned: the LEDs are released
    stop = _stop_event(finished)
    handle = stop_signal.watch(app.stop_event_name(), stop, reset=True)  # noqa: F841  keep alive
    running = None if args.dry_run else stop_signal.mark_running(app.stop_event_name())  # noqa: F841
    daemon = app.daemon(dry_run=args.dry_run)
    stop_power_events = power_events.watch(daemon.request_reclaim,
                                           on_end_session=lambda: _stop_and_wait(stop, finished))
    names, poll_s = app.vendor_watch()
    stop_process_events = process_events.watch(
        names, poll_s, lambda name: daemon.request_reclaim(f"{name} started"))
    stop_network_events = (network_events.watch(daemon.network_changed)
                           if daemon.settings.offline_retry_s > 0 else lambda: None)
    try:
        daemon.run(stop)
    finally:
        finished.set()
        stop_network_events()
        stop_process_events()
        stop_power_events()
    return 0


def _stop(app: App, args: argparse.Namespace) -> int:
    if stop_signal.request(app.stop_event_name()):
        print("stop requested")
        return 0
    print("no running daemon")
    return 1


CHECK_ATTEMPTS = 5
CHECK_FIRST_WAIT_S = 2.0
# A longer wait of the server: the check fails at once (the setup must not hang for it).
CHECK_MAX_WAIT_S = 60.0


def _fetch_with_retry(source):  # noqa: ANN001, ANN202
    """HTTP 429 means the server works and limits the rate (the running app also
    polls it): wait and try again, so the check does not fail for that reason."""
    wait_s = CHECK_FIRST_WAIT_S
    for attempt in range(1, CHECK_ATTEMPTS + 1):
        try:
            return source.fetch()
        except RateLimitedError as error:
            if attempt == CHECK_ATTEMPTS:
                raise
            delay = error.retry_after_s or wait_s
            if delay > CHECK_MAX_WAIT_S:
                raise RateLimitedError(delay) from error  # the server asks too long a wait: try later
            print(f"rate limited (HTTP 429), try {attempt + 1}/{CHECK_ATTEMPTS} in {delay:.0f} s")
            time.sleep(delay)
            wait_s *= 2
    raise AssertionError("unreachable")


def _check(app: App, args: argparse.Namespace) -> int:
    """The gate before an install: a config that cannot fetch is never deployed.

    Each source is fetched once, in the order of use (see App.source_chain).
    A config error or a refused token in any source fails the check. A network
    error (the server is down) fails the check only when no source gives a
    status: the install of a fallback must be possible while a server is down.
    """
    try:
        scenes = app.scenes()
        policy = app.policy()
        app.settings()
        entries = app.lighting_entries()
        sources = app.check_sources()
        app.cross_check(app.alert_source())
    except Exception as error:  # noqa: BLE001  report every kind of config fault
        print(f"CHECK FAILED: {type(error).__name__}: {error}")
        return 1
    usable = [source for _name, source, _why in sources if source is not None]
    first_status = None
    for name, source, why in sources:
        if source is None:
            print(f"source {name}: not used: {why}")
            continue
        try:
            status = _fetch_with_retry(source)
        except OSError as error:  # the network or the server: maybe another source works
            if token_refused(error):  # a wrong token: a config error
                print(f"CHECK FAILED: source {name}: the server refused the token: {error}")
                return 1
            if len(usable) == 1:
                print(f"CHECK FAILED: {type(error).__name__}: {error}")
                return 1
            print(f"source {name}: NOT REACHABLE: {type(error).__name__}: {error}")
            continue
        except Exception as error:  # noqa: BLE001  a config fault: never deploy it
            print(f"CHECK FAILED: source {name}: {type(error).__name__}: {error}")
            return 1
        print(f"source {name}: {status}")
        first_status = first_status or status
    if first_status is None:
        print("CHECK FAILED: no source gives a status")
        return 1
    print(f"scene: {policy.select(first_status)} (scenes: {len(scenes)}, lighting: "
          f"{', '.join(e['type'] for e in entries) or 'none'})")
    print("CHECK OK")
    return 0


def _tune(app: App, args: argparse.Namespace) -> int:
    from .tuner import Tuner

    stop = threading.Event()
    handle = stop_signal.watch(app.stop_event_name(), stop)  # noqa: F841  keep alive
    Tuner(app).serve(open_browser=not args.no_browser, stop=stop)
    return 0


MAX_LISTED_PLACES = 20
EXIT_UNCHANGED = 3  # setup.cmd: the place did not change, no restart is necessary


def _region(app: App, args: argparse.Namespace) -> int:
    from . import regions

    try:
        all_places = regions.places(regions.fetch_tree(app.source()))
    except regions.RegionError as error:
        print(error)
        return EXIT_UNCHANGED
    except RateLimitedError as error:
        wait = f"{error.retry_after_s:.0f} s" if error.retry_after_s else "a while"
        print(f"The server limits the requests: try again in {wait}. The place did not change.")
        return EXIT_UNCHANGED
    except OSError as error:  # no network, a timeout, a server error
        print(f"Cannot get the list of places: {error}. The place did not change.")
        return EXIT_UNCHANGED
    except (ValueError, KeyError, TypeError, AttributeError, IndexError) as error:  # not a region tree
        print(f"The list of places from the server is not usable: {error}. The place did not change.")
        return EXIT_UNCHANGED
    old = regions.current(app.raw["source"].get("vars", {}), all_places)
    print(f"Watched place now: {old.path if old else 'not set'}")
    if args.id:
        chosen = regions.find(all_places, args.id)
        if chosen is None:
            print(f"No place has the id {args.id}.")
            return 1
    else:
        chosen = _ask_place(all_places) or old  # Enter keeps the place
    current_vars = app.raw["source"].get("vars", {})
    # The same place, but a config of an older version can miss a variable
    # (for example oblast_name): then write the place again.
    if chosen is None or all(str(current_vars.get(name, "")) == value
                             for name, value in chosen.variables().items()):
        print("The watched place did not change.")
        return EXIT_UNCHANGED
    text = args.config.read_text(encoding="utf-8")
    args.config.write_text(regions.set_place(text, chosen), encoding="utf-8", newline="")
    print(f"Watched place: {chosen.path} (region_id {chosen.region_id}). Saved in {args.config}.")
    return 0


def _ask_place(all_places):  # noqa: ANN001, ANN202
    from . import regions

    while True:
        text = input("Type a part of the city or community name (Ukrainian or Latin), "
                     "or press Enter to keep it: ").strip()
        if not text:
            return None
        found = regions.search(all_places, text)
        if not found:
            print("No match. Try a shorter part of the name.")
            continue
        for number, place in enumerate(found[:MAX_LISTED_PLACES], start=1):
            print(f"  {number:2}. {place.path}")
        if len(found) > MAX_LISTED_PLACES:
            print(f"  ... {len(found) - MAX_LISTED_PLACES} more. Type more of the name to see them.")
        answer = input("Number of the place, or press Enter to search again: ").strip()
        if answer.isdigit() and 1 <= int(answer) <= min(len(found), MAX_LISTED_PLACES):
            return found[int(answer) - 1]


def _token(app: App, args: argparse.Namespace) -> int:
    """Save, test or remove the token of one alert service.

    The token goes into the user environment (see user_env.py), never into a
    config file. The app uses a service with a saved token before the
    keyless source, in the order of App.source_chain.
    """
    import getpass

    from . import user_env
    from .sources import SOURCES
    from .sources.preset import TOKENS, NotConfiguredError

    services = [name for name in TOKENS if name in SOURCES.names()]
    if not services:
        print("This build has no alert service with a token.")
        return EXIT_UNCHANGED
    print("Alert services with a token (the app uses them first when the token is saved):")
    for number, name in enumerate(services, start=1):
        token = TOKENS[name]
        saved = "saved" if user_env.get(token.variable) else "not saved"
        print(f"  {number}. {name:<14} {saved:<10} get a token: {token.request_url}")
    answer = input("Choose a number (Enter: no change): ").strip()
    if not (answer.isdigit() and 1 <= int(answer) <= len(services)):
        print("No change.")
        return EXIT_UNCHANGED
    name = services[int(answer) - 1]
    token = TOKENS[name]
    value = getpass.getpass(f"Paste the token of {name} (the input is hidden; Enter: remove it): ").strip()
    if not value:
        removed = user_env.delete(token.variable)
        print(f"The token of {name} is removed." if removed else f"{name} had no saved token.")
        return 0 if removed else EXIT_UNCHANGED
    previous = os.environ.get(token.variable)
    os.environ[token.variable] = value  # for the test only; user_env.put() saves it
    try:
        # The preset of the service, with the place of [source.vars].
        source = SOURCES.create(name, {"type": name, "vars": app.raw["source"].get("vars", {})})
        status = _fetch_with_retry(source)
        print(f"Test OK: {status}")
    except NotConfiguredError as error:
        print(f"Not tested: {error}")
    except OSError as error:
        if token_refused(error):
            print(f"The server refused the token ({error}). It is not saved.")
            return 1
        print(f"Not tested: the server does not answer ({error}). The token is saved anyway.")
    except (ValueError, KeyError, TypeError, AttributeError) as error:  # an answer of another shape
        print(f"Not tested: the answer of the server is not usable ({error}). The token is saved anyway.")
    finally:
        _restore_env(token.variable, previous)
    user_env.put(token.variable, value)
    print(f"Saved in your user environment as {token.variable}.")
    return 0


def _restore_env(name: str, previous: str | None) -> None:
    if previous is None:
        os.environ.pop(name, None)
    else:
        os.environ[name] = previous


def _status(app: App, args: argparse.Namespace) -> int:
    sources = app.check_sources()
    if sum(source is not None for _name, source, _why in sources) == 1:  # one configured source: show it directly
        status = app.source().fetch()
        print(status)
        print("scene:", app.policy().select(status))
        return 0
    policy, any_ok = app.policy(), False
    for name, source, why in sources:
        if source is None:
            print(f"source {name}: not used: {why}")
            continue
        try:
            status = source.fetch()
        except Exception as error:  # noqa: BLE001  show each source
            print(f"source {name}: FAILED: {type(error).__name__}: {error}")
            continue
        print(f"source {name}: {status}")
        print(f"  scene: {policy.select(status)}")
        any_ok = True
    return 0 if any_ok else 1


EXIT_APP_RUNS = 2  # devices / preview: the installed app runs and uses the SDKs


def _refuse_while_the_app_runs(app: App, command: str) -> bool:
    """A second SDK client beside the running app can hang the Aura SDK of the app
    (its device scan then never ends). So these commands do not run beside it."""
    if not stop_signal.running(app.stop_event_name()):
        return False
    print(f"{command}: the app runs and uses the lighting SDKs. A second SDK client can hang the "
          "Aura SDK of the app. Stop the app first (AlertColors.exe stop), then start it again "
          "with setup.cmd restart. For a preview while the app runs, use the configurator.")
    return True


def _devices(app: App, args: argparse.Namespace) -> int:
    if _refuse_while_the_app_runs(app, "devices"):
        return EXIT_APP_RUNS
    for backend in app.backends():
        print(f"{backend.name}:")
        try:
            for line in backend.describe():
                print("   ", line)
        except Exception as error:  # noqa: BLE001
            print("    unavailable:", error)
    return 0


def _preview(app: App, args: argparse.Namespace) -> int:
    # Same worker threads as `run`: the Aura SDK on the main thread can block the
    # interpreter exit after the release.
    if _refuse_while_the_app_runs(app, "preview"):
        return EXIT_APP_RUNS
    scene = app.scenes()[args.scene]
    if scene.release:
        print(f"scene {args.scene!r} only releases the LEDs: nothing to preview")
        return 1
    outputs = app.outputs()
    frame_s = app.settings().frame_interval_s
    finished = threading.Event()  # set when the outputs released the LEDs
    stop = _stop_event(finished)
    started = time.monotonic()
    try:
        while not stop.is_set() and (elapsed := time.monotonic() - started) < args.seconds:
            frame = Frame(scene.effect, elapsed)
            for output in outputs:
                output.show(frame)
            stop.wait(frame_s)
    finally:
        for output in outputs:
            output.close()  # close() releases the LEDs first
        finished.set()
    return 0
