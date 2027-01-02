"""Compare the first source with a second one: `[failover] cross_check`.

Why: a server can answer normally with old data. Most APIs give no time of their
data, so the app cannot see it, and a missed alert shows "clear". So a second source for the
same place is read too, and an alert of either one counts.

- The second source has its own thread: when it is slow or down, the first source
  and the LEDs do not wait.
- Only its fresh data counts (stale_after_s).
- While the failover itself reads the second source, the check pauses: two readers
  would use the request limit of that server twice.

The other direction stays open: a source that is stuck on an alert keeps the alert on
the LEDs. The daemon logs a disagreement that lasts.
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime

from ..domain import AlertStatus, Coverage
from .base import AlertSource

log = logging.getLogger(__name__)

_WIDTH = {Coverage.NONE: 0, Coverage.PARTIAL: 1, Coverage.FULL: 2}
BACKOFF_FACTOR = 2
MAX_BACKOFF_DOUBLINGS = 32  # no float overflow after a long outage


def merge(first: AlertStatus | None, second: AlertStatus | None) -> AlertStatus | None:
    """The status with the wider coverage. With the same coverage, the kinds of both count,
    and the rule order of the config chooses the scene."""
    if first is None or second is None:
        return first or second
    if _WIDTH[first.coverage] != _WIDTH[second.coverage]:
        return max(first, second, key=lambda status: _WIDTH[status.coverage])
    return replace(first, kinds=first.kinds | second.kinds)


@dataclass
class CrossCheck:
    source: AlertSource
    interval_s: float
    backoff_max_s: float
    stale_after_s: float
    in_use: Callable[[], str] = lambda: ""  # the name of the source that the failover reads now
    monotonic: Callable[[], float] = time.monotonic
    wall_clock: Callable[[], datetime] = lambda: datetime.now(UTC)
    # Read by the supervisor.
    busy_since: float | None = field(default=None, init=False)
    thread_id: int | None = field(default=None, init=False)
    completed: int = field(default=0, init=False)
    _sample: tuple[AlertStatus, float] | None = field(default=None, init=False)
    _failures: int = field(default=0, init=False)

    def status(self) -> AlertStatus | None:
        """The last status of the second source, or None when there is no fresh one."""
        sample = self._sample
        if sample is None or self.monotonic() - sample[1] > self.stale_after_s:
            return None
        observed = sample[0].observed_at  # the same two checks as Daemon.current_status()
        if observed and (self.wall_clock() - observed).total_seconds() > self.stale_after_s:
            return None
        return sample[0]

    def poll_once(self) -> float:
        """Fetch once. Returns the wait before the next fetch."""
        if self.in_use() == self.source.name:
            self._sample = None
            return self.interval_s
        started = self.monotonic()
        try:
            status = self.source.fetch()
        except Exception as error:  # noqa: BLE001  the first source works alone then
            self._failures += 1
            # One line for each outage: the first source has its own log lines.
            log.log(logging.WARNING if self._failures == 1 else logging.DEBUG,
                    "cross-check source %s failed: %s", self.source.name, error)
            backoff = self.interval_s * BACKOFF_FACTOR ** min(self._failures, MAX_BACKOFF_DOUBLINGS)
            hint = float(getattr(error, "retry_after_s", None) or 0)
            return max(self.interval_s, min(backoff, self.backoff_max_s), hint)
        if self._failures:
            log.info("cross-check source %s works again", self.source.name)
        self._failures = 0
        self._sample = (status, started)  # the age counts from the request: a hung answer is old
        return self.interval_s

    def run(self, stop: threading.Event) -> None:
        self.thread_id = threading.get_ident()
        while not stop.is_set():
            self.busy_since = self.monotonic()
            try:
                wait_s = self.poll_once()
            except Exception:  # noqa: BLE001  one error never ends the check
                log.exception("cross-check: the poll failed")
                wait_s = self.interval_s
            self.completed += 1
            self.busy_since = None
            stop.wait(wait_s)
