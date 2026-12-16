from __future__ import annotations

import json
import math
import threading
import time
from datetime import datetime
from typing import Any, Callable

from jarvis.core.contracts import new_id
from jarvis.core.state import BoundedEventBus
from jarvis.memory.store import SQLiteMemoryStore


def is_in_quiet_hours(now_dt: datetime, quiet_cfg: dict[str, Any]) -> bool:
    if not isinstance(quiet_cfg, dict) or not quiet_cfg.get("enabled"):
        return False
    try:
        start_parts = str(quiet_cfg.get("start", "23:00")).strip().split(":")
        end_parts = str(quiet_cfg.get("end", "07:00")).strip().split(":")
        if len(start_parts) != 2 or len(end_parts) != 2:
            return False
        sh, sm = int(start_parts[0]), int(start_parts[1])
        eh, em = int(end_parts[0]), int(end_parts[1])
        if not (0 <= sh <= 23 and 0 <= sm <= 59 and 0 <= eh <= 23 and 0 <= em <= 59):
            return False
        cur = now_dt.hour * 60 + now_dt.minute
        start_m = sh * 60 + sm
        end_m = eh * 60 + em
        if start_m == end_m:
            return False
        if start_m < end_m:
            return start_m <= cur < end_m
        return cur >= start_m or cur < end_m
    except Exception:
        return False


class PersistentScheduler:
    """
    SQLite-backed scheduler supporting one-shot reminders, intervals, quiet hours,
    pause/delete, deduplicated notifications, and idempotent restart reconciliation.
    """

    def __init__(
        self,
        *,
        store: SQLiteMemoryStore,
        event_bus: BoundedEventBus,
        quiet_hours: dict[str, Any] | None = None,
        rule_evaluator: Callable[[dict[str, Any]], dict[str, Any] | None] | None = None,
    ) -> None:
        self.store = store
        self.event_bus = event_bus
        self.quiet_hours = quiet_hours or {"enabled": False, "start": "23:00", "end": "07:00"}
        self.rule_evaluator = rule_evaluator
        self._running = False
        self._lifecycle_lock = threading.Lock()
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None

    def schedule_job(
        self,
        *,
        name: str,
        kind: str = "reminder",
        payload: dict[str, Any] | None = None,
        delay_seconds: float = 0.0,
        interval_seconds: float | None = None,
        respect_quiet_hours: bool = True,
        dedupe_by_name: bool = False,
    ) -> str:
        clean_name = (name or "").strip()
        if not clean_name:
            raise ValueError("El nombre de la tarea programada (`name`) no puede estar vacío.")
        clean_kind = (kind or "reminder").strip() or "reminder"
        if payload is not None and not isinstance(payload, dict):
            raise ValueError("El `payload` de la tarea programada debe ser un diccionario.")
        if isinstance(delay_seconds, bool) or not math.isfinite(float(delay_seconds)):
            raise ValueError("`delay_seconds` debe ser un número finito.")
        safe_delay = max(0.0, float(delay_seconds))
        safe_interval: float | None = None
        if interval_seconds is not None:
            if isinstance(interval_seconds, bool) or not math.isfinite(float(interval_seconds)) or float(interval_seconds) <= 0.0:
                raise ValueError("`interval_seconds` debe ser un número finito mayor que 0 o None.")
            safe_interval = float(interval_seconds)

        with self.store._lock:
            if dedupe_by_name:
                existing = self.store.conn.execute(
                    "SELECT job_id FROM scheduled_jobs WHERE name = ? AND kind = ? AND enabled = 1 ORDER BY next_run_ts ASC LIMIT 1",
                    (clean_name, clean_kind),
                ).fetchone()
                if existing is not None:
                    return str(existing["job_id"])

            job_id = new_id("job")
            next_run = time.time() + safe_delay
            self.store.conn.execute(
                """
                INSERT INTO scheduled_jobs(job_id, name, kind, payload_json, next_run_ts, interval_seconds, enabled, respect_quiet_hours, last_run_ts)
                VALUES (?, ?, ?, ?, ?, ?, 1, ?, NULL)
                """,
                (
                    job_id,
                    clean_name,
                    clean_kind,
                    json.dumps(payload or {}, ensure_ascii=False),
                    next_run,
                    safe_interval,
                    1 if respect_quiet_hours else 0,
                ),
            )
            self.store.conn.commit()
        return job_id

    def list_jobs(self) -> list[dict[str, Any]]:
        with self.store._lock:
            rows = self.store.conn.execute("SELECT * FROM scheduled_jobs ORDER BY next_run_ts ASC").fetchall()
        return [dict(r) for r in rows]

    def set_enabled(self, job_id: str, enabled: bool) -> bool:
        with self.store._lock:
            cur = self.store.conn.execute(
                "UPDATE scheduled_jobs SET enabled = ? WHERE job_id = ?",
                (1 if enabled else 0, job_id),
            )
            self.store.conn.commit()
            return cur.rowcount > 0

    def delete_job(self, job_id: str) -> bool:
        with self.store._lock:
            cur = self.store.conn.execute("DELETE FROM scheduled_jobs WHERE job_id = ?", (job_id,))
            self.store.conn.commit()
            return cur.rowcount > 0

    def run_pending(self, *, now_ts: float | None = None, now_dt: datetime | None = None) -> list[dict[str, Any]]:
        ts = now_ts if now_ts is not None else time.time()
        dt = now_dt or datetime.now()
        executed: list[dict[str, Any]] = []

        with self.store._lock:
            due = self.store.conn.execute(
                "SELECT * FROM scheduled_jobs WHERE enabled = 1 AND next_run_ts <= ?",
                (ts,),
            ).fetchall()

            for job in due:
                if job["respect_quiet_hours"] and is_in_quiet_hours(dt, self.quiet_hours):
                    continue

                interval_val = float(job["interval_seconds"]) if job["interval_seconds"] else 0.0
                # Deterministic millisecond slot key prevents duplicate execution across restarts and sub-second intervals.
                slot_ms = int(round(float(job["next_run_ts"]) * 1000.0))
                idem_key = f"{job['job_id']}:{slot_ms}"
                already = self.store.conn.execute(
                    "SELECT 1 FROM job_runs WHERE idempotency_key = ?", (idem_key,)
                ).fetchone()
                if already:
                    if interval_val > 0.0:
                        next_t = max(ts, float(job["next_run_ts"])) + interval_val
                        self.store.conn.execute(
                            "UPDATE scheduled_jobs SET next_run_ts = ? WHERE job_id = ?",
                            (next_t, job["job_id"]),
                        )
                    else:
                        self.store.conn.execute("UPDATE scheduled_jobs SET enabled = 0 WHERE job_id = ?", (job["job_id"],))
                    continue

                try:
                    raw_payload = json.loads(job["payload_json"] or "{}")
                    payload = raw_payload if isinstance(raw_payload, dict) else {}
                except (json.JSONDecodeError, TypeError):
                    payload = {}
                details: dict[str, Any] = {"name": job["name"], "kind": job["kind"], "payload": payload}
                severity = "info"
                run_status = "executed"

                # Claim the idempotency slot atomically before emitting side effects.
                claim_cur = self.store.conn.execute(
                    "INSERT OR IGNORE INTO job_runs(run_id, job_id, idempotency_key, status, executed_at, details_json) VALUES (?, ?, ?, ?, ?, ?)",
                    (
                        new_id("run"),
                        job["job_id"],
                        idem_key,
                        "running",
                        dt.isoformat(),
                        "{}",
                    ),
                )
                if claim_cur.rowcount == 0:
                    continue

                if job["kind"] == "health_rule" and self.rule_evaluator:
                    try:
                        alert = self.rule_evaluator(payload)
                    except Exception as exc:
                        alert = None
                        run_status = "failed"
                        details["error"] = f"{type(exc).__name__}: {exc}"
                    if alert:
                        severity = str(alert.get("severity") or "warning")
                        details["alert"] = alert
                        self.event_bus.publish(
                            "notification.alert",
                            {"job_id": job["job_id"], "severity": severity, "details": alert},
                            dedupe_key=f"alert:{job['job_id']}:{slot_ms}",
                        )
                else:
                    self.event_bus.publish(
                        "notification.reminder",
                        {"job_id": job["job_id"], "severity": severity, "title": job["name"], "payload": payload},
                        dedupe_key=idem_key,
                    )

                self.store.conn.execute(
                    "UPDATE job_runs SET status = ?, details_json = ? WHERE idempotency_key = ?",
                    (run_status, json.dumps(details, ensure_ascii=False), idem_key),
                )

                if interval_val > 0.0:
                    next_t = ts + interval_val
                    self.store.conn.execute(
                        "UPDATE scheduled_jobs SET last_run_ts = ?, next_run_ts = ? WHERE job_id = ?",
                        (ts, next_t, job["job_id"]),
                    )
                else:
                    self.store.conn.execute(
                        "UPDATE scheduled_jobs SET last_run_ts = ?, enabled = 0 WHERE job_id = ?",
                        (ts, job["job_id"]),
                    )
                executed.append(details)
            self.store.conn.commit()
        return executed

    def start(self, poll_seconds: float = 2.0) -> None:
        poll = max(0.1, min(3600.0, float(poll_seconds))) if math.isfinite(float(poll_seconds)) else 2.0
        with self._lifecycle_lock:
            if self._running and self._thread is not None and self._thread.is_alive():
                return
            self._running = True
            self._stop_event.clear()

            def _loop() -> None:
                while self._running and not self._stop_event.is_set():
                    try:
                        self.run_pending()
                    except Exception:
                        pass
                    self._stop_event.wait(poll)

            self._thread = threading.Thread(target=_loop, daemon=True)
            self._thread.start()

    def stop(self) -> None:
        with self._lifecycle_lock:
            self._running = False
            self._stop_event.set()
            thr = self._thread
            self._thread = None
        if thr and thr.is_alive():
            thr.join(timeout=1.5)
