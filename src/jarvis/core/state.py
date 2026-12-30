from __future__ import annotations

import threading
import time
from collections import deque
from typing import Any, Callable
from uuid import uuid4

from jarvis.core.contracts import OperatingMode, TaskState, TaskStatus, WorldFact
from jarvis.core.desktop_turn import current_turn


class CancellationToken:
    """Thread-safe cooperative cancellation token + child process registry for STOP."""

    def __init__(self, on_cancel: Callable[[], None] | None = None) -> None:
        self._on_cancel = on_cancel
        self._event = threading.Event()
        self._lock = threading.Lock()
        self._pids: set[int] = set()
        self.turn = current_turn()

    def cancel(self) -> None:
        self._event.set()
        if self._on_cancel is not None:
            self._on_cancel()

    def is_cancelled(self) -> bool:
        return self._event.is_set() or (self.turn is not None and self.turn.cancelled())

    def register_pid(self, pid: int) -> None:
        with self._lock:
            self._pids.add(pid)

    def unregister_pid(self, pid: int) -> None:
        with self._lock:
            self._pids.discard(pid)

    def snapshot_pids(self) -> list[int]:
        with self._lock:
            return list(self._pids)


class BoundedEventBus:
    """Bounded queue + filtered deduplicating event bus preventing memory bloat & infinite loops."""

    def __init__(self, max_queue: int = 256, dedupe_window_s: float = 0.25) -> None:
        self._max_queue = max_queue
        self._dedupe_window_s = dedupe_window_s
        self._queue: deque[tuple[str, dict[str, Any]]] = deque(maxlen=max_queue)
        self._subs: dict[str, tuple[str, Callable[[str, dict[str, Any]], None]]] = {}
        self._recent_keys: dict[str, float] = {}
        self._lock = threading.Lock()
        self.dropped_count = 0

    def subscribe(self, topic_prefix: str, callback: Callable[[str, dict[str, Any]], None]) -> str:
        sub_id = f"sub_{uuid4().hex[:8]}"
        with self._lock:
            self._subs[sub_id] = (topic_prefix, callback)
        return sub_id

    def unsubscribe(self, sub_id: str) -> None:
        with self._lock:
            self._subs.pop(sub_id, None)

    def publish(self, topic: str, payload: dict[str, Any], dedupe_key: str | None = None) -> bool:
        now = time.monotonic()
        with self._lock:
            if dedupe_key:
                last_ts = self._recent_keys.get(dedupe_key)
                if last_ts is not None and (now - last_ts) < self._dedupe_window_s:
                    return False
                self._recent_keys[dedupe_key] = now
                if len(self._recent_keys) > 512:
                    cutoff = now - max(self._dedupe_window_s * 4, 2.0)
                    self._recent_keys = {k: v for k, v in self._recent_keys.items() if v >= cutoff}

            if len(self._queue) >= self._max_queue:
                self.dropped_count += 1
            self._queue.append((topic, dict(payload)))
            targets = [cb for prefix, cb in self._subs.values() if topic.startswith(prefix) or prefix == "*"]

        for cb in targets:
            try:
                cb(topic, payload)
            except Exception:
                # Isolate subscriber failures
                pass
        return True

    def recent_events(self, limit: int = 50) -> list[tuple[str, dict[str, Any]]]:
        with self._lock:
            items = list(self._queue)
        return items[-limit:]


class ResourceLockManager:
    """Per-resource mutual exclusion preventing concurrent write races across missions/agents."""

    def __init__(self) -> None:
        self._guard = threading.Lock()
        self._locks: dict[str, threading.RLock] = {}

    def acquire_lock(self, resource_key: str) -> threading.RLock:
        norm = resource_key.lower()
        with self._guard:
            lk = self._locks.get(norm)
            if lk is None:
                lk = threading.RLock()
                self._locks[norm] = lk
            return lk


class SessionState:
    """Unified session context: active mode, objective stack, world facts, and privacy flags."""

    def __init__(self, mode: OperatingMode = OperatingMode.OPERATOR) -> None:
        self._lock = threading.RLock()
        self.mode: OperatingMode = mode
        self.language: str = "es"
        self.active_project: str | None = None
        self.mic_muted: bool = False
        self.screen_enabled: bool = True
        self.camera_enabled: bool = False
        self.do_not_disturb: bool = False
        self.world_facts: dict[str, WorldFact] = {}
        self.tasks: dict[str, TaskState] = {}
        self.objective_stack: list[str] = []

    def set_fact(self, fact: WorldFact) -> None:
        with self._lock:
            self.world_facts[fact.key] = fact

    def get_fresh_facts(self) -> dict[str, Any]:
        now = time.time()
        out: dict[str, Any] = {}
        with self._lock:
            for k, f in self.world_facts.items():
                age = now - f.observed_at.timestamp()
                if age <= f.ttl_seconds:
                    out[k] = f.value
        return out

    def push_objective(self, task: TaskState) -> None:
        with self._lock:
            self.tasks[task.task_id] = task
            if task.task_id in self.objective_stack:
                self.objective_stack.remove(task.task_id)
            self.objective_stack.append(task.task_id)

    def pause_active_for_interrupt(self, *, exclude_task_id: str | None = None) -> TaskState | None:
        with self._lock:
            if not self.objective_stack:
                return None
            top_id = self.objective_stack[-1]
            if top_id == exclude_task_id:
                return None
            t = self.tasks.get(top_id)
            if t and t.status in (TaskStatus.RUNNING, TaskStatus.PLANNING, TaskStatus.QUEUED):
                t.status = TaskStatus.INTERRUPTED
                return t
            return None
