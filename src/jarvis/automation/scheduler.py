from __future__ import annotations

import json
import threading
import time
from datetime import datetime
from typing import Any, Callable

from jarvis.core.contracts import new_id
from jarvis.core.state import BoundedEventBus
from jarvis.memory.store import SQLiteMemoryStore


def is_in_quiet_hours(now_dt: datetime, quiet_cfg: dict[str, Any]) -> bool:
    if not quiet_cfg.get("enabled"):
        return False
    try:
        sh, sm = [int(x) for x in str(quiet_cfg.get("start", "23:00")).split(":")]
        eh, em = [int(x) for x in str(quiet_cfg.get("end", "07:00")).split(":")]
        cur = now_dt.hour * 60 + now_dt.minute
        start_m = sh * 60 + sm
        end_m = eh * 60 + em
        if start_m <= end_m:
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
    ) -> str:
        job_id = new_id("job")
        next_run = time.time() + max(0.0, delay_seconds)
        with self.store._lock:
            self.store.conn.execute(
                """
                INSERT INTO scheduled_jobs(job_id, name, kind, payload_json, next_run_ts, interval_seconds, enabled, respect_quiet_hours, last_run_ts)
                VALUES (?, ?, ?, ?, ?, ?, 1, ?, NULL)
                """,
                (
                    job_id,
                    name,
                    kind,
                    json.dumps(payload or {}, ensure_ascii=False),
                    next_run,
                    interval_seconds,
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

                # Deterministic idempotency key per scheduled slot -> prevents duplicate execution across restarts!
                slot = int(float(job["next_run_ts"]))
                idem_key = f"{job['job_id']}:{slot}"
                already = self.store.conn.execute(
                    "SELECT 1 FROM job_runs WHERE idempotency_key = ?", (idem_key,)
                ).fetchone()
                if already:
                    if not job["interval_seconds"]:
                        self.store.conn.execute("UPDATE scheduled_jobs SET enabled = 0 WHERE job_id = ?", (job["job_id"],))
                    continue

                payload = json.loads(job["payload_json"] or "{}")
                details: dict[str, Any] = {"name": job["name"], "kind": job["kind"], "payload": payload}
                severity = "info"

                if job["kind"] == "health_rule" and self.rule_evaluator:
                    alert = self.rule_evaluator(payload)
                    if alert:
                        severity = str(alert.get("severity") or "warning")
                        details["alert"] = alert
                        self.event_bus.publish(
                            "notification.alert",
                            {"job_id": job["job_id"], "severity": severity, "details": alert},
                            dedupe_key=f"alert:{job['job_id']}:{slot}",
                        )
                else:
                    self.event_bus.publish(
                        "notification.reminder",
                        {"job_id": job["job_id"], "severity": severity, "title": job["name"], "payload": payload},
                        dedupe_key=idem_key,
                    )

                self.store.conn.execute(
                    "INSERT INTO job_runs(run_id, job_id, idempotency_key, status, executed_at, details_json) VALUES (?, ?, ?, ?, ?, ?)",
                    (
                        new_id("run"),
                        job["job_id"],
                        idem_key,
                        "executed",
                        dt.isoformat(),
                        json.dumps(details, ensure_ascii=False),
                    ),
                )

                if job["interval_seconds"] and float(job["interval_seconds"]) > 0:
                    next_t = ts + float(job["interval_seconds"])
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
        if self._running:
            return
        self._running = True

        def _loop() -> None:
            while self._running:
                try:
                    self.run_pending()
                except Exception:
                    pass
                time.sleep(poll_seconds)

        self._thread = threading.Thread(target=_loop, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._running = False
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=1.5)
