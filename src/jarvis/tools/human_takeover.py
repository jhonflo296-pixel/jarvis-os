"""Ephemeral, bounded human-input latch for an active decision.

Samples only injected boolean probes. Never records presses, coordinates, or text.
The caller owns the decision and must discard its result when a takeover is latched.
"""

from __future__ import annotations

import threading
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor, wait
from contextvars import copy_context
from typing import Any, TypeVar


class VisualInterrupts:
    """STOP and pause are resettable, but work started before either signal stays retired."""

    def __init__(self) -> None:
        self.stop = threading.Event()
        self.pause = threading.Event()
        self.epoch = object()
        self.speech_epoch = object()

    def yield_to_speech(self) -> None:
        """Retire pending input only. Recognition decides whether to STOP the session."""
        self.speech_epoch = object()

    def signal(self, *, pause: bool = False) -> None:
        (self.pause if pause else self.stop).set()
        self.epoch = object()


visual_interrupts = VisualInterrupts()


class InputInterrupted(Exception):
    """Only the owner of an observation may decide whether to act on its result."""


_T = TypeVar("_T")
_observers = ThreadPoolExecutor(max_workers=4, thread_name_prefix="nova-observe")


def interruptible_observation(
    cancelled: Callable[[], bool], read: Callable[..., _T], /, *args: Any, **kwargs: Any
) -> _T:
    """Wait for a read-only call, never for the network after losing input ownership.

    Only pass observations here. A running HTTP request can finish after cancellation,
    but its worker cannot commit an action or update the operator session.
    """
    if cancelled():
        raise InputInterrupted
    future = _observers.submit(copy_context().run, read, *args, **kwargs)
    try:
        while not future.done():
            wait((future,), timeout=0.015)
            if cancelled():
                raise InputInterrupted
        if cancelled():
            raise InputInterrupted
        return future.result()
    finally:
        future.cancel()  # Remove a queued observation if every worker was busy.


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
