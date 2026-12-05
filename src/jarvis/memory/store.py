from __future__ import annotations

import json
import shutil
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

from jarvis.core.contracts import AuditEvent, MemoryRecord, TaskState, new_id
from jarvis.memory.migrations import run_migrations
from jarvis.observability.logging import redact_dict


class SQLiteMemoryStore:
    """
    SQLite WAL-backed unified store for layered memories, preference history, missions,
    audit trail, and scheduled jobs. Supports clean closing for Windows file handles.
    """

    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self.schema_version = run_migrations(self._conn)

    @property
    def conn(self) -> sqlite3.Connection:
        return self._conn

    def close(self) -> None:
        with self._lock:
            try:
                self._conn.close()
            except Exception:
                pass

    def import_legacy_v1_memory(self, legacy_json_path: Path) -> int:
        if not legacy_json_path.exists():
            return 0
        with self._lock:
            count = self._conn.execute("SELECT COUNT(*) FROM memories").fetchone()[0]
            if count > 0:
                return 0
            try:
                data = json.loads(legacy_json_path.read_text(encoding="utf-8"))
            except Exception:
                return 0
            imported = 0
            uname = str(data.get("user_name") or "").strip()
            if uname:
                self.put_memory(MemoryRecord(layer="semantic", key="user_name", content=uname, source="v1_migration"))
                imported += 1
            for k, v in (data.get("preferences") or {}).items():
                self.put_memory(MemoryRecord(layer="semantic", key=str(k), content=str(v), source="v1_migration"))
                imported += 1
            for f in data.get("learned_facts") or []:
                if isinstance(f, dict) and f.get("value"):
                    self.put_memory(
                        MemoryRecord(
                            layer="semantic",
                            key=str(f.get("key") or "fact"),
                            content=str(f.get("value")),
                            source="v1_migration",
                        )
                    )
                    imported += 1
            return imported

    def put_memory(self, record: MemoryRecord) -> list[str]:
        """Stores or updates a memory, tracking preference history and detecting contradictions."""
        contradictions: list[str] = []
        with self._lock:
            existing = self._conn.execute(
                "SELECT record_id, content FROM memories WHERE layer = ? AND key = ? LIMIT 1",
                (record.layer, record.key),
            ).fetchone()
            if existing and existing["content"] != record.content:
                contradictions.append(
                    f"Valor previo para '{record.key}' era '{existing['content']}' (actualizado a '{record.content}')."
                )
                self._conn.execute(
                    "INSERT INTO preference_history(key, old_value, new_value, changed_at) VALUES (?, ?, ?, ?)",
                    (record.key, existing["content"], record.content, record.updated_at.isoformat()),
                )

            self._conn.execute(
                """
                INSERT INTO memories(record_id, layer, key, content, source, confidence, is_fact, project_id, acl, created_at, updated_at, expires_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(record_id) DO UPDATE SET
                    content=excluded.content,
                    confidence=excluded.confidence,
                    updated_at=excluded.updated_at
                """,
                (
                    record.record_id,
                    record.layer,
                    record.key,
                    record.content,
                    record.source,
                    record.confidence,
                    1 if record.is_fact else 0,
                    record.project_id,
                    record.acl,
                    record.created_at.isoformat(),
                    record.updated_at.isoformat(),
                    record.expires_at.isoformat() if record.expires_at else None,
                ),
            )
            self._conn.commit()
        return contradictions

    def query_memory(
        self,
        query: str = "",
        *,
        layer: str | None = None,
        project_id: str | None = None,
        acl: str | None = None,
        limit: int = 20,
    ) -> list[MemoryRecord]:
        sql = "SELECT * FROM memories WHERE (expires_at IS NULL OR expires_at > ?)"
        params: list[Any] = [time.strftime("%Y-%m-%dT%H:%M:%S")]
        if layer:
            sql += " AND layer = ?"
            params.append(layer)
        if project_id:
            sql += " AND project_id = ?"
            params.append(project_id)
        if acl:
            sql += " AND acl = ?"
            params.append(acl)
        if query.strip():
            sql += " AND (LOWER(key) LIKE ? OR LOWER(content) LIKE ?)"
            q = f"%{query.strip().lower()}%"
            params.extend([q, q])
        sql += " ORDER BY updated_at DESC LIMIT ?"
        params.append(limit)

        with self._lock:
            rows = self._conn.execute(sql, params).fetchall()
        return [
            MemoryRecord(
                record_id=r["record_id"],
                layer=r["layer"],
                key=r["key"],
                content=r["content"],
                source=r["source"],
                confidence=float(r["confidence"]),
                is_fact=bool(r["is_fact"]),
                project_id=r["project_id"],
                acl=r["acl"],
            )
            for r in rows
        ]

    def delete_memory(self, record_id: str) -> bool:
        with self._lock:
            cur = self._conn.execute("DELETE FROM memories WHERE record_id = ?", (record_id,))
            self._conn.commit()
            return cur.rowcount > 0

    def export_all_memories(self) -> dict[str, Any]:
        with self._lock:
            mems = [dict(r) for r in self._conn.execute("SELECT * FROM memories ORDER BY updated_at DESC").fetchall()]
            hist = [dict(r) for r in self._conn.execute("SELECT * FROM preference_history ORDER BY id DESC").fetchall()]
            docs = [dict(r) for r in self._conn.execute("SELECT * FROM rag_documents").fetchall()]
        return {"memories": mems, "preference_history": hist, "rag_documents": docs}

    def create_backup(self, backup_dir: Path) -> Path:
        backup_dir.mkdir(parents=True, exist_ok=True)
        dest = backup_dir / f"jarvis_{time.strftime('%Y%m%d_%H%M%S')}.db"
        with self._lock:
            self._conn.commit()
            shutil.copy2(self.db_path, dest)
        return dest

    def save_task(self, state: TaskState) -> None:
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO missions(task_id, correlation_id, goal, mode, status, state_json, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(task_id) DO UPDATE SET
                    status=excluded.status,
                    state_json=excluded.state_json,
                    updated_at=excluded.updated_at
                """,
                (
                    state.task_id,
                    state.correlation_id,
                    state.goal,
                    state.mode.value,
                    state.status.value,
                    state.model_dump_json(),
                    state.updated_at.isoformat(),
                ),
            )
            self._conn.commit()

    def load_tasks(self, limit: int = 50) -> list[TaskState]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT state_json FROM missions ORDER BY updated_at DESC LIMIT ?", (limit,)
            ).fetchall()
        out: list[TaskState] = []
        for r in rows:
            try:
                out.append(TaskState.model_validate_json(r["state_json"]))
            except Exception:
                pass
        return out

    def append_audit(self, event: AuditEvent) -> None:
        clean = redact_dict(event.details)
        with self._lock:
            self._conn.execute(
                """
                INSERT OR REPLACE INTO audit_events(event_id, ts, task_id, category, action, risk_level, decision, details_json)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    event.event_id or new_id("aud"),
                    event.timestamp.isoformat(),
                    event.task_id,
                    event.category,
                    event.action,
                    event.risk_level.value,
                    event.decision,
                    json.dumps(clean, ensure_ascii=False),
                ),
            )
            self._conn.commit()
