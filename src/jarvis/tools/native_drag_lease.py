"""Pure protocol for a future process-isolated native drag.
No OS input or process creation in this module.
"""
from __future__ import annotations

import math
from dataclasses import dataclass


@dataclass(slots=True)
class DragLease:
    """A one-use, short absolute lease. Timeout or cancellation is irreversible."""

    created: float
    parent_ttl: float = 0.4
    hard_ttl: float = 1.65
    started: float | None = None
    heartbeat_at: float | None = None
    finished: bool = False
    aborted: bool = False

    def __post_init__(self):
        if not math.isfinite(self.created) or not 0 < self.parent_ttl <= 0.4 or not 0 < self.hard_ttl <= 1.65:
            raise ValueError("invalid bounded lease")
        self.heartbeat_at = self.created

    def check(self, now: float) -> bool:
        if self.finished or self.aborted:
            return False
        if (not math.isfinite(now) or self.heartbeat_at is None or now < self.heartbeat_at
                or now - self.heartbeat_at >= self.parent_ttl
                or (self.started is not None and now - self.started >= self.hard_ttl)):
            self.aborted = True
            return False
        return True

    def heartbeat(self, now: float) -> bool:
        if not self.check(now):
            return False
        self.heartbeat_at = now
        return True

    def arm(self, now: float) -> bool:
        if self.started is not None or not self.check(now):
            self.aborted = True
            return False
        self.started = now
        return True

    def cancel(self):
        self.aborted = True

    def complete(self, now: float, *, independently_released: bool) -> bool:
        if self.started is None or not independently_released or not self.check(now):
            self.aborted = True
            return False
        self.finished = True
        return True

    @property
    def needs_release(self):
        return self.started is not None and not self.finished and self.aborted
