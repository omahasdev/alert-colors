"""Razer Chroma backend through the local Chroma SDK REST server.

Protocol: POST app info to the base URL -> session `uri`. PUT static effects
to `{uri}/{device}`. The session closes if no request arrives within the SDK
timeout, so the backend sends each effect again at the heartbeat interval. This
also colors a device that connected again: the SDK keeps the session when a
device leaves USB, and reports nothing when it comes back. DELETE `{uri}` ends
the session and gives the devices back to Synapse.
"""

from __future__ import annotations

import logging
import time
import urllib.error
from dataclasses import dataclass, field
from typing import Any, ClassVar

from ..frame import Frame
from ..http import local_request_json
from .base import BACKENDS

log = logging.getLogger(__name__)

STATIC_EFFECT = "CHROMA_STATIC"
CUSTOM_EFFECT = "CHROMA_CUSTOM"
RESULT_OK = 0  # the `result` of a PUT; other values are Windows error codes
KEYBOARD = "keyboard"
KEYBOARD_ROWS, KEYBOARD_COLUMNS = 6, 22  # the Chroma keyboard grid
# The Chroma SDK host of a new session listens on a random port. When Windows reserved that
# port (Hyper-V, WSL or Docker take port blocks), the host crashes and the session refuses.
# A new session gets a new port, so the backend opens a new one this many times.
DEFAULT_REOPEN_ATTEMPTS = 3


def _connection_lost(error: BaseException) -> bool:
    """True when the session port refused or reset the connection: the session is gone, so
    a reopen helps. A timeout is left to the backend retry gap, because a reopen can hang too."""
    reason = getattr(error, "reason", error)  # urllib wraps the socket error in `reason`
    return isinstance(reason, ConnectionError)


class AbandonedError(RuntimeError):
    """A new backend object replaced this one while its call was hung."""


@dataclass
class RazerChromaBackend:
    replace_when_hung: ClassVar[bool] = True  # the SDK closes the session of a hung thread itself
    url: str
    devices: list[str]
    app_title: str
    heartbeat_interval_s: float
    init_delay_s: float
    timeout_s: float
    reopen_attempts: int = DEFAULT_REOPEN_ATTEMPTS
    name: str = "razer_chroma"
    _uri: str | None = field(default=None, repr=False)
    _last: dict[str, Any] = field(default_factory=dict, repr=False)
    _sent_at: dict[str, float] = field(default_factory=dict, repr=False)  # monotonic, for each device
    _last_request: float = 0.0
    _abandoned: bool = field(default=False, repr=False)
    _problems: dict[str, str] = field(default_factory=dict, repr=False)  # device -> the logged problem

    def _acquire(self) -> None:
        if self._uri is not None:
            return
        app = {
            "title": self.app_title,
            "description": "Shows the air-raid alert status with device lighting",
            "author": {"name": self.app_title, "contact": "localhost"},
            "device_supported": self.devices,
            "category": "application",
        }
        self._check_in_charge()
        session = local_request_json(self.url, method="POST", body=app, timeout_s=self.timeout_s)
        self._uri = session["uri"]
        if self._abandoned:
            self.release()  # a session that came late must not cover the one of the new object
            self._check_in_charge()
        self._last = {}
        time.sleep(self.init_delay_s)  # the SDK ignores effects sent right after init
        log.info("Razer Chroma session opened: %s", self._uri)

    def abandon(self) -> None:
        """Another thread: a new object has the devices now. A request that is on its way can
        still arrive; the new object sends its colors again at the heartbeat interval."""
        self._abandoned = True

    def _check_in_charge(self) -> None:
        if self._abandoned:
            raise AbandonedError("replaced after a hang")

    def _put(self, path: str, body: Any = None) -> Any:
        self._check_in_charge()
        answer = local_request_json(f"{self._uri}/{path}", method="PUT", body=body, timeout_s=self.timeout_s)
        self._last_request = time.monotonic()
        return answer

    def _put_effect(self, device: str, effect: dict[str, Any]) -> urllib.error.HTTPError | None:
        """Send an effect. A problem of one device (an HTTP error, or a result code in a normal
        answer) is logged when it changes, and never stops the other devices: a device that
        is not connected is normal. The next try comes at the heartbeat interval."""
        refused = None
        try:
            answer = self._put(device, effect)
            result = answer.get("result", RESULT_OK) if isinstance(answer, dict) else RESULT_OK
            problem = None if result == RESULT_OK else f"result {result}"
        except urllib.error.HTTPError as error:
            self._last_request = time.monotonic()  # the server answered
            refused, problem = error, str(error)
        if problem != self._problems.get(device):
            if problem is None:
                del self._problems[device]
                log.info("Razer %s works again", device)
            else:
                self._problems[device] = problem
                log.warning("Razer %s does not take the color: %s (next try in %ss)",
                            device, problem, self.heartbeat_interval_s)
        return refused

    @staticmethod
    def _effect(frame: Frame, device: str) -> dict[str, Any]:
        if device == KEYBOARD and not frame.uniform:
            # One color for each column; the same row repeats down the keyboard.
            row = [c.to_bgr_int() for c in frame.colors(KEYBOARD_COLUMNS)]
            return {"effect": CUSTOM_EFFECT, "param": [row] * KEYBOARD_ROWS}
        return {"effect": STATIC_EFFECT, "param": {"color": frame.color().to_bgr_int()}}

    def show(self, frame: Frame) -> None:
        reopens = 0
        while True:
            try:
                self._send(frame)
                return
            except OSError as error:
                if self._uri is None or not _connection_lost(error):
                    raise
                # A refused or reset connection means the session is gone. Drop it without a
                # DELETE (that would block on the dead port) and open a new one, so a lost
                # session does not blank the LEDs for the whole retry gap. After the last
                # attempt the error goes to the backend retry gap, and release() sends nothing.
                self._uri, self._last = None, {}
                if reopens >= self.reopen_attempts:
                    raise
                reopens += 1
                log.info("Razer Chroma session lost (%s): reopening (%d of %d)",
                         error, reopens, self.reopen_attempts)

    def _send(self, frame: Frame) -> None:
        self._acquire()
        sent, refused = False, []
        for device in self.devices:
            effect = self._effect(frame, device)
            # The time counts for each device: an effect that changes on one device must not
            # keep a device with a steady color from getting it again.
            if effect != self._last.get(device) or self._heartbeat_due(self._sent_at[device]):
                if (error := self._put_effect(device, effect)) is not None:
                    refused.append(error)
                self._last[device], self._sent_at[device] = effect, self._last_request
                sent = True
        if refused and len(refused) == len(self.devices):
            raise refused[0]  # the server refuses everything: the session is not usable
        if not sent and self._heartbeat_due(self._last_request):  # no devices: keep the session
            self._put("heartbeat")

    def _heartbeat_due(self, last: float) -> bool:
        return time.monotonic() - last >= self.heartbeat_interval_s

    def reclaim(self) -> None:
        self._last = {}  # send the effects again with the next frame

    def release(self) -> None:
        if self._uri is None:
            return
        try:
            local_request_json(self._uri, method="DELETE", timeout_s=self.timeout_s)
            log.info("Razer Chroma session closed")
        finally:
            self._uri = None
            self._last = {}

    def describe(self) -> list[str]:
        info = local_request_json(self.url, timeout_s=self.timeout_s)
        return [f"Chroma SDK {info.get('version')} at {self.url}", *self.devices]


@BACKENDS.register("razer_chroma")
def _create(options: dict[str, Any]) -> RazerChromaBackend:
    return RazerChromaBackend(
        url=options["url"],
        devices=list(options["devices"]),
        app_title=options["app_title"],
        heartbeat_interval_s=float(options["heartbeat_interval_s"]),
        init_delay_s=float(options["init_delay_s"]),
        timeout_s=float(options["timeout_s"]),
        reopen_attempts=int(options.get("reopen_attempts", DEFAULT_REOPEN_ATTEMPTS)),
    )
