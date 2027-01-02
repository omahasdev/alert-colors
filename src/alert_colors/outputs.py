"""Run each lighting backend on its own thread.

Why: vendor SDKs block. The first device scan of the Aura SDK is slow, and a
REST call can hang until its timeout. The render loop only posts the newest
color to a mailbox, so a slow or broken backend never delays the others.
A COM backend also gets a fresh thread, where it can choose its own apartment.
"""

from __future__ import annotations

import _thread
import logging
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Protocol

from .domain import FULL_BRIGHTNESS
from .frame import Frame
from .lighting import LightingBackend
from .supervisor import Watch

NO_CORRECTION = (FULL_BRIGHTNESS, FULL_BRIGHTNESS, FULL_BRIGHTNESS)

log = logging.getLogger(__name__)


class Output(Protocol):
    """What the daemon talks to. Calls return at once."""

    name: str

    def show(self, frame: Frame) -> None: ...

    def release(self) -> None: ...

    def reclaim(self) -> None: ...

    def close(self) -> None: ...


@dataclass(frozen=True)
class _Release:
    pass


@dataclass(frozen=True)
class _Reclaim:
    pass


_RELEASE = _Release()
_RECLAIM = _Reclaim()


class BackendWorker:
    """Output that forwards the newest command to a backend on a worker thread.

    Older commands are dropped: only the newest color matters for a display.
    After a backend error the worker releases the backend, waits `retry_s`,
    then continues with the newest command.
    """

    def __init__(
        self,
        backend: LightingBackend,
        retry_s: float,
        close_timeout_s: float,
        brightness: float = FULL_BRIGHTNESS,
        correction: tuple[float, float, float] = NO_CORRECTION,
        rebuild: Callable[[], LightingBackend] | None = None,
    ) -> None:
        """`rebuild` makes a new backend object when a call of this one hangs; only used
        when the backend allows it (`replace_when_hung`)."""
        self.name = backend.name
        self._backend = backend
        self._retry_s = retry_s
        self._close_timeout_s = close_timeout_s
        self._brightness = self._base_brightness = brightness  # per-backend factor
        self._correction = self._base_correction = correction  # per-channel factors (r, g, b)
        self._cond = threading.Condition()
        self._pending: Frame | _Release | None = None
        # Not in the newest-wins mailbox: the next frame must not replace it.
        self._reclaim_requested = False
        self._closing = False
        self._rebuild = rebuild
        self._generation = 0  # a loop of an older generation is retired: it changes nothing more
        self._done = threading.Event()  # the loop of this generation ended
        # Read by the supervisor.
        self.busy_since: float | None = None
        self.thread_id: int | None = None
        self.completed = 0
        # close_timeout_s covers the slowest normal vendor call (a release), so it is the limit here too.
        replaceable = rebuild is not None and getattr(backend, "replace_when_hung", False)
        self._watch = Watch(f"backend {self.name}", self, close_timeout_s, self.replace if replaceable else None)
        self._thread = threading.Thread(target=self._loop, args=(0, backend, self._done),
                                        name=f"backend-{self.name}", daemon=True)
        self._thread.start()

    def supervise(self) -> None:
        """Called by the render loop: notice a hung backend call. Returns at once."""
        self._watch.check()

    def replace(self) -> None:
        """Leave the hung thread, and continue with a new backend object on a new thread."""
        backend, done = self._rebuild(), threading.Event()
        with self._cond:
            if self._closing:
                return
            generation = self._generation + 1
            # Not threading.Thread: its start() waits with no limit when Windows is out of
            # memory, and the render loop runs this. An error here leaves the old state.
            _thread.start_new_thread(self._loop, (generation, backend, done))
            hung, self._backend = self._backend, backend
            self._generation, self._done = generation, done
            hung.abandon()  # it sends nothing more, also in the middle of a call
            self.busy_since, self.thread_id = time.monotonic(), None  # until the new loop runs
            self._cond.notify_all()

    def set_tuning(self, brightness: float | None, correction: tuple[float, float, float] | None) -> None:
        """Live tuning; None restores the value from config.toml."""
        self._brightness = self._base_brightness if brightness is None else brightness
        self._correction = self._base_correction if correction is None else correction

    def show(self, frame: Frame) -> None:
        correction, brightness = self._correction, self._brightness
        self._post(frame.map(lambda c: c.corrected(correction).scaled(brightness)))

    def release(self) -> None:
        self._post(_RELEASE)

    def reclaim(self) -> None:
        with self._cond:
            if not self._closing:
                self._reclaim_requested = True
                self._cond.notify()

    def close(self) -> None:
        with self._cond:
            self._pending = _RELEASE
            self._closing = True
            self._cond.notify()
            done = self._done
        if not done.wait(self._close_timeout_s):
            log.warning("backend %s did not stop within %ss", self.name, self._close_timeout_s)

    def _post(self, command: Frame | _Release) -> None:
        with self._cond:
            if not self._closing:
                self._pending = command
                if self.busy_since is None:  # a thread that ended never takes this command
                    self.busy_since = time.monotonic()
                self._cond.notify()

    def _loop(self, generation: int, backend: LightingBackend, done: threading.Event) -> None:
        try:
            self._serve(generation, backend)
        finally:
            done.set()

    def _serve(self, generation: int, backend: LightingBackend) -> None:
        def retired() -> bool:
            return generation != self._generation

        def has_work() -> bool:
            return self._pending is not None or self._reclaim_requested or self._closing

        with self._cond:
            if retired():
                return
            self.thread_id = threading.get_ident()
        while True:
            with self._cond:
                if retired():
                    return
                if not has_work():
                    self.busy_since = None
                self._cond.wait_for(lambda: has_work() or retired())
                if retired():
                    return
                self.busy_since = time.monotonic()
                command, self._pending = self._pending, None
                reclaim, self._reclaim_requested = self._reclaim_requested, False
                closing = self._closing
            ok = self._run(backend, _RECLAIM, retired) if reclaim and not closing else True
            if ok and command is not None:
                ok = self._run(backend, command, retired)
            if retired():
                return  # a new thread has the devices: no release, and no count
            self.completed += 1
            if not ok:
                self._safe_release(backend)
                with self._cond:  # back off; close() wakes us at once
                    if retired():
                        return
                    self.busy_since = time.monotonic() + self._retry_s  # the wait is not a hang
                    self._cond.wait_for(lambda: self._closing or retired(), timeout=self._retry_s)
            if closing:
                return

    def _run(self, backend: LightingBackend, command: Frame | _Release | _Reclaim,
             retired: Callable[[], bool]) -> bool:
        start = time.monotonic()
        try:
            if isinstance(command, _Release):
                backend.release()
            elif isinstance(command, _Reclaim):
                backend.reclaim()
            else:
                backend.show(command)
            return True
        except Exception as error:  # noqa: BLE001  report and retry later
            if retired():
                return False  # the hang is logged already
            log.error("backend %s failed after %.1fs, retry in %ss: %s",
                      self.name, time.monotonic() - start, self._retry_s, error)
            return False

    def _safe_release(self, backend: LightingBackend) -> None:
        start = time.monotonic()
        try:
            backend.release()
        except Exception as error:  # noqa: BLE001
            log.warning("backend %s release failed after %.1fs: %s",
                        self.name, time.monotonic() - start, error)
