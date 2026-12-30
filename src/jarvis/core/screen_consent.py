from __future__ import annotations

import threading
from collections.abc import Callable


class ScreenShareConsent:
    """In-memory, session-scoped permission for screen images only; never persisted."""

    def __init__(self, on_revoke: Callable[[], None] | None = None) -> None:
        self._on_revoke = on_revoke
        self._lock = threading.Lock()
        self._active = False
        self._generation = 0

    def grant(self) -> int:
        with self._lock:
            self._generation += 1
            self._active = True
            return self._generation

    def revoke(self) -> None:
        with self._lock:
            self._generation += 1
            self._active = False
        if self._on_revoke is not None:
            self._on_revoke()

    def snapshot(self) -> int | None:
        with self._lock:
            return self._generation if self._active else None

    def is_active(self, generation: int | None = None) -> bool:
        with self._lock:
            return self._active and (generation is None or generation == self._generation)
