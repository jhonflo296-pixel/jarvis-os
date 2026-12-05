from __future__ import annotations

import threading

from jarvis.core.contracts import AuditEvent
from jarvis.observability.logging import redact_dict


class AuditLog:
    """In-memory + SQLite-backed redacted security audit trail."""

    def __init__(self, persist_fn: object | None = None) -> None:
        self._lock = threading.Lock()
        self._events: list[AuditEvent] = []
        self._persist_fn = persist_fn

    def set_persister(self, persist_fn: object) -> None:
        self._persist_fn = persist_fn

    def record(self, event: AuditEvent) -> AuditEvent:
        clean_details = redact_dict(event.details)
        sanitized = event.model_copy(update={"details": clean_details})
        with self._lock:
            self._events.append(sanitized)
            if len(self._events) > 1000:
                self._events = self._events[-1000:]
        if callable(self._persist_fn):
            try:
                self._persist_fn(sanitized)
            except Exception:
                pass
        return sanitized

    def list_recent(self, limit: int = 100) -> list[AuditEvent]:
        with self._lock:
            return list(self._events[-limit:])
