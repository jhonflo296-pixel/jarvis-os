"""Ephemeral, bounded human-input latch for an active decision.

Samples only injected boolean probes. Never records presses, coordinates, or text.
The caller owns the decision and must discard its result when a takeover is latched.
"""

from __future__ import annotations

import threading
from collections.abc import Callable


class HumanTakeoverLatch:
    def __init__(
        self,
        mouse_check: Callable[[], bool],
        keyboard_check: Callable[[], bool],
        *,
        enabled: bool = True,
        cancelled: Callable[[], bool] | None = None,
        on_latched: Callable[[str], None] | None = None,
        interval_s: float = 0.02,
    ) -> None:
        self._mouse_check = mouse_check
        self._keyboard_check = keyboard_check
        self._enabled = enabled
        self._cancelled = cancelled or (lambda: False)
        self._on_latched = on_latched
        self._interval = max(0.01, min(0.05, interval_s))
        self._done = threading.Event()
        self.detected = threading.Event()
        self.reason = ""
        self._thread: threading.Thread | None = None

    def _run(self) -> None:
        while not self._done.is_set():
            try:
                if self._cancelled():
                    return
                reason = "mouse" if self._mouse_check() else "keyboard" if self._keyboard_check() else ""
            except Exception:
                reason = ""
            if reason:
                if self._done.is_set() or self._cancelled():
                    return
                self.reason = reason
                self.detected.set()
                if self._on_latched is not None:
                    try:
                        self._on_latched(reason)
                    except Exception:
                        pass
                return
            if self._done.wait(self._interval):
                return

    def __enter__(self) -> HumanTakeoverLatch:
        if self._enabled:
            self._thread = threading.Thread(target=self._run, name="nova-human-takeover", daemon=True)
            self._thread.start()
        return self

    def __exit__(self, *_args) -> None:
        self._done.set()
        if self._thread is not None:
            self._thread.join(timeout=0.1)
