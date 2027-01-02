"""Thread-safe mid-speech task queue for voice commands received while a desktop op is active."""

from __future__ import annotations

import re
import threading
import time
import unicodedata
import uuid
from dataclasses import dataclass, replace

_TRAIL_PUNCT_RE = re.compile(r"[\s.,;:!?¡¿…\"'«»()\[\]{}\-]+$")
_LEAD_PUNCT_RE = re.compile(r"^[\s.,;:!?¡¿…\"'«»()\[\]{}\-]+")
_MULTI_WS_RE = re.compile(r"\s+")


def _normalize_task_text(text: str) -> str:
    """Fold accents, lowercase, collapse whitespace, and strip outer punctuation for dedup."""
    raw = str(text or "").strip()
    if not raw:
        return ""
    nfkd = unicodedata.normalize("NFKD", raw)
    ascii_ish = "".join(ch for ch in nfkd if not unicodedata.combining(ch)).lower()
    ascii_ish = _LEAD_PUNCT_RE.sub("", ascii_ish)
    ascii_ish = _TRAIL_PUNCT_RE.sub("", ascii_ish)
    return _MULTI_WS_RE.sub(" ", ascii_ish).strip()


@dataclass(slots=True)
class QueuedVoiceTask:
    """Single deferred voice task awaiting execution after the active op finishes."""

    task_id: str
    text: str
    intent: str = "command"
    priority: int = 0
    created_at: float = 0.0
    status: str = "pending"


class MidSpeechTaskQueue:
    """Bounded, thread-safe priority+FIFO queue with normalized duplicate suppression."""

    def __init__(self, *, max_size: int = 20) -> None:
        self._max_size = max(1, int(max_size))
        self._lock = threading.Lock()
        self._items: list[tuple[QueuedVoiceTask, int, str]] = []
        self._seq: int = 0
        self._recent_norm: dict[str, float] = {}

    def _prune_recent_locked(self, now: float, window_s: float) -> None:
        cutoff = now - max(0.0, float(window_s))
        stale = [key for key, ts in self._recent_norm.items() if ts < cutoff]
        for key in stale:
            del self._recent_norm[key]

    def enqueue(
        self,
        text: str,
        *,
        intent: str = "command",
        priority: int = 0,
        dedup_window_s: float = 8.0,
    ) -> QueuedVoiceTask | None:
        """Enqueue a new task if non-empty, not a duplicate in the window, and under capacity."""
        clean_text = str(text or "").strip()
        norm = _normalize_task_text(clean_text)
        if not norm:
            return None
        now = time.monotonic()
        win = max(0.0, float(dedup_window_s))
        with self._lock:
            self._prune_recent_locked(now, win)
            if win > 0.0:
                last_ts = self._recent_norm.get(norm)
                if last_ts is not None and (now - last_ts) <= win:
                    return None
                for existing, _seq, ex_norm in self._items:
                    if ex_norm == norm and (now - existing.created_at) <= win:
                        return None
            if len(self._items) >= self._max_size:
                return None
            self._seq += 1
            task = QueuedVoiceTask(
                task_id=f"qtask_{uuid.uuid4().hex[:8]}",
                text=clean_text,
                intent=str(intent or "command").strip() or "command",
                priority=int(priority),
                created_at=now,
                status="pending",
            )
            self._items.append((task, self._seq, norm))
            if win > 0.0:
                self._recent_norm[norm] = now
            return replace(task)

    def pop_next(self) -> QueuedVoiceTask | None:
        """Remove and return the highest-priority pending task (FIFO tie-break), or None."""
        with self._lock:
            if not self._items:
                return None
            best_idx = 0
            best_key = (-self._items[0][0].priority, self._items[0][1])
            for idx in range(1, len(self._items)):
                item, seq, _norm = self._items[idx]
                key = (-item.priority, seq)
                if key < best_key:
                    best_key = key
                    best_idx = idx
            task, _seq, _norm = self._items.pop(best_idx)
            task.status = "dispatched"
            return replace(task)

    def list_pending(self) -> list[QueuedVoiceTask]:
        """Return snapshots of pending tasks in dispatch order (priority desc, FIFO)."""
        with self._lock:
            ordered = sorted(self._items, key=lambda entry: (-entry[0].priority, entry[1]))
            return [replace(entry[0]) for entry in ordered]

    def cancel(self, task_id: str) -> bool:
        """Cancel and remove a pending task by task_id; return True if removed."""
        target = str(task_id or "").strip()
        if not target:
            return False
        with self._lock:
            for idx, (task, _seq, norm) in enumerate(self._items):
                if task.task_id == target:
                    self._items.pop(idx)
                    task.status = "cancelled"
                    if not any(other_norm == norm for _t, _s, other_norm in self._items):
                        self._recent_norm.pop(norm, None)
                    return True
            return False

    def clear(self) -> int:
        """Remove all pending tasks and dedup history; return the count removed."""
        with self._lock:
            count = len(self._items)
            for task, _seq, _norm in self._items:
                task.status = "cancelled"
            self._items.clear()
            self._recent_norm.clear()
            return count

    def __len__(self) -> int:
        with self._lock:
            return len(self._items)
