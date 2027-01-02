"""Notice a thread that hangs, and replace it when that is safe.

Why: a vendor SDK call, a name lookup or the start of a thread can block with no
limit. Nothing raises then, so the log stays empty and the LEDs keep an old color.

A watched thread keeps three values: the time when its current work started (None
while it waits), its thread ID, and a count of the finished work. The render loop calls
`Watch.check()`: it does no I/O and never waits. Work that runs longer than the limit
is logged with the stack of the thread. With `replace`, a new thread continues. The
old thread cannot be ended, so it must see that it is retired when it wakes up.
"""

from __future__ import annotations

import logging
import sys
import time
import traceback
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Protocol

log = logging.getLogger(__name__)

LIMIT_FACTOR = 2  # after each replacement: a call that hangs each time does not collect threads fast


class Supervised(Protocol):
    busy_since: float | None  # monotonic; None: it waits for work
    thread_id: int | None
    completed: int  # finished pieces of work, also failed ones


@dataclass
class Watch:
    name: str
    target: Supervised
    limit_s: float
    replace: Callable[[], object] | None = None
    monotonic: Callable[[], float] = time.monotonic
    _checked_at: float | None = field(default=None, init=False)
    _count_from: float = field(default=float("-inf"), init=False)
    _limit: float = field(default=0.0, init=False)
    _reported: float | None = field(default=None, init=False)  # busy_since of the logged hang
    _completed: int | None = field(default=None, init=False)  # the count at the last hang

    def __post_init__(self) -> None:
        self._limit = self.limit_s

    def check(self) -> None:
        now = self.monotonic()
        if self._checked_at is not None and now - self._checked_at > self.limit_s:
            # No check ran for so long: the PC slept, and the watched thread did too.
            self._count_from = now
        self._checked_at = now
        if self._completed is not None and self.target.completed != self._completed:
            log.info("%s works again", self.name)
            self._completed, self._reported, self._limit = None, None, self.limit_s
        since = self.target.busy_since
        if since is None or since == self._reported:
            return
        busy_s = now - max(since, self._count_from)
        if busy_s <= self._limit:
            return
        self._completed, self._reported = self.target.completed, since
        log.error("%s hangs for %.0f s, %s. It waits here:\n%s", self.name, busy_s,
                  "starting a new thread" if self.replace else "restart the app (setup.cmd restart)",
                  stack_of(self.target.thread_id))
        if self.replace is None:
            return
        self._limit *= LIMIT_FACTOR
        try:
            self.replace()
        except Exception as error:  # noqa: BLE001  for example no memory for a thread: try later
            self._reported = None
            log.error("%s: no new thread: %s", self.name, error)


def stack_of(thread_id: int | None) -> str:
    frame = sys._current_frames().get(thread_id)
    return "".join(traceback.format_stack(frame)).rstrip() if frame is not None else "(the thread does not run)"
