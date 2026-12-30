"""Short-lived, in-process ownership of desktop work. Never sent to the planner."""
from __future__ import annotations

import threading
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any


@dataclass(eq=False, slots=True)
class DesktopTurn:
    guide: bool
    _cancel: threading.Event = field(default_factory=threading.Event)

    def cancelled(self) -> bool:
        return self._cancel.is_set()

    def invalidate(self) -> None:
        self._cancel.set()


class DesktopTurns:
    """A later instruction retires its predecessor even across pause/resume or mute cycles."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._stopped = False
        self._ever_stopped = False
        self._current: DesktopTurn | None = None

    def begin(self, guide: bool = False) -> DesktopTurn:
        with self._lock:
            if self._current is not None:
                self._current.invalidate()
            self._current = DesktopTurn(guide)
            if self._stopped:
                self._current.invalidate()
            return self._current

    def invalidate(self) -> None:
        with self._lock:
            if self._current is not None:
                self._current.invalidate()

    def stop(self) -> None:
        with self._lock:
            self._stopped = self._ever_stopped = True
            if self._current:
                self._current.invalidate()

    def resume(self) -> None:
        with self._lock:
            self._stopped = False

    def is_cancelled(self) -> bool:
        # A STOP permanently retires the old workers. Only a new, explicitly
        # bound desktop request may use the visual operator after resuming.
        turn = current_turn()
        with self._lock:
            if self._stopped:
                return True
            if turn is None:
                return self._ever_stopped
            return turn is not self._current or turn.cancelled()

    def cancel_guide(self) -> None:
        with self._lock:
            if self._current and self._current.guide:
                self._current.invalidate()

    def current(self) -> DesktopTurn | None:
        with self._lock:
            return self._current


_current: ContextVar[DesktopTurn | None] = ContextVar("nova_desktop_turn", default=None)


@contextmanager
def bind_turn(turn: DesktopTurn | None):
    token = _current.set(turn)
    try:
        yield
    finally:
        _current.reset(token)


def current_turn() -> DesktopTurn | None:
    return _current.get()


def stale_turn() -> bool:
    turn = _current.get()
    return turn is not None and turn.cancelled()


def guide_only(voice: Any) -> bool:
    turn = _current.get()
    return bool((turn and turn.guide) or getattr(voice, "skydive_action_mode", "") == "guide")


# No generic dispatchers, navigation or tools that can optionally click/scroll.
GUIDE_TOOLS = frozenset({
    "guide_on_screen", "analyze_screen_and_uia", "inspect_live_screen_hd",
    "get_hardware_telemetry", "search_rag_memory", "list_interactive_windows",
    "get_current_time", "list_installed_apps", "get_perception_context",
})
GUIDE_NOTICE = "Estás en Guía. Cambia a Actuar y repite la orden para modificar la aplicación."
