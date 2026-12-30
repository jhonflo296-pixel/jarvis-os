from __future__ import annotations

import json
import re
import shutil
import sqlite3
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any

from jarvis.core.contracts import AuditEvent, MemoryRecord, TaskState, new_id, utc_now
from jarvis.memory.indexing import build_safe_fts5_query, fold_accents, tokenize_normalized
from jarvis.memory.migrations import run_migrations
from jarvis.observability.logging import redact_dict, redact_secrets


def _escape_like(value: str) -> str:
    return (value or "").replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _parse_iso_dt(raw: Any) -> datetime | None:
    if not raw:
        return None
    try:
        return datetime.fromisoformat(str(raw))
    except Exception:
        return None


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
        self._conn.execute("PRAGMA busy_timeout=5000;")
        self.schema_version = run_migrations(self._conn)
        self._conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_missions_status_updated ON missions(status, updated_at DESC);"
        )
        self._conn.commit()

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
                "SELECT record_id, content FROM memories WHERE layer = ? AND key = ? ORDER BY updated_at DESC LIMIT 1",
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

            # Prevent stale duplicate rows for the same (layer, key) while honoring the caller's record_id
            if existing and str(existing["record_id"]) != record.record_id:
                self._conn.execute(
                    "DELETE FROM memories WHERE layer = ? AND key = ? AND record_id != ?",
                    (record.layer, record.key, record.record_id),
                )

            self._conn.execute(
                """
                INSERT INTO memories(record_id, layer, key, content, source, confidence, is_fact, project_id, acl, created_at, updated_at, expires_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(record_id) DO UPDATE SET
                    content=excluded.content,
                    source=excluded.source,
                    confidence=excluded.confidence,
                    is_fact=excluded.is_fact,
                    project_id=excluded.project_id,
                    acl=excluded.acl,
                    updated_at=excluded.updated_at,
                    expires_at=excluded.expires_at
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
        safe_limit = max(1, min(1000, int(limit)))
        base_sql = "SELECT * FROM memories WHERE (expires_at IS NULL OR expires_at > ?)"
        base_params: list[Any] = [utc_now().isoformat()]
        if layer:
            base_sql += " AND layer = ?"
            base_params.append(layer)
        if project_id:
            base_sql += " AND project_id = ?"
            base_params.append(project_id)
        if acl:
            base_sql += " AND acl = ?"
            base_params.append(acl)

        q_clean = (query or "").strip()
        if not q_clean:
            with self._lock:
                rows = self._conn.execute(
                    base_sql + " ORDER BY updated_at DESC LIMIT ?",
                    [*base_params, safe_limit],
                ).fetchall()
            return [self._row_to_memory(r) for r in rows]

        exact_q = f"%{_escape_like(q_clean.lower())}%"
        with self._lock:
            exact_rows = self._conn.execute(
                base_sql
                + " AND (LOWER(key) LIKE ? ESCAPE '\\' OR LOWER(content) LIKE ? ESCAPE '\\') "
                "ORDER BY updated_at DESC LIMIT ?",
                [*base_params, exact_q, exact_q, safe_limit],
            ).fetchall()
            cand_rows = (
                self._conn.execute(
                    base_sql + " ORDER BY updated_at DESC LIMIT ?",
                    [*base_params, max(200, safe_limit * 10)],
                ).fetchall()
                if len(exact_rows) < safe_limit
                else exact_rows
            )

        q_folded = fold_accents(q_clean)
        q_tokens = tokenize_normalized(q_clean, drop_stopwords=True)
        q_tok_set = frozenset(q_tokens)
        min_match_ratio = 0.5 if len(q_tok_set) >= 2 else 1.0

        scored: list[tuple[float, int, Any]] = []
        seen_ids: set[str] = set()
        for rank_idx, r in enumerate(cand_rows):
            rid = str(r["record_id"])
            if rid in seen_ids:
                continue
            seen_ids.add(rid)
            key_f = fold_accents(str(r["key"]))
            content_f = fold_accents(str(r["content"]))
            exact_key = key_f == q_folded
            substr_key = bool(q_folded) and q_folded in key_f
            substr_content = bool(q_folded) and q_folded in content_f

            tok_ratio = 0.0
            if q_tok_set:
                doc_tokens = frozenset(tokenize_normalized(f"{r['key']} {r['content']}", drop_stopwords=True))
                matched = len(q_tok_set & doc_tokens)
                if matched == 0:
                    matched = sum(1 for qt in q_tok_set if qt in key_f or qt in content_f)
                tok_ratio = matched / float(len(q_tok_set))

            if not (exact_key or substr_key or substr_content or (q_tok_set and tok_ratio >= min_match_ratio)):
                continue

            score = (
                (3.0 if exact_key else 0.0)
                + (1.5 if substr_key else 0.0)
                + (1.0 if substr_content else 0.0)
                + tok_ratio * 1.4
                + float(r["confidence"]) * 0.2
                + (1.0 / (20.0 + rank_idx)) * 0.15
            )
            scored.append((score, -rank_idx, r))

        scored.sort(key=lambda item: (item[0], item[1]), reverse=True)
        return [self._row_to_memory(r) for _s, _o, r in scored[:safe_limit]]

    def query_memories_by_prefix(
        self,
        key_prefix: str,
        *,
        layer: str | None = None,
        limit: int = 500,
    ) -> list[MemoryRecord]:
        """Efficiently loads non-expired memories matching a key prefix directly in SQLite."""
        safe_limit = max(1, min(2000, int(limit)))
        sql = "SELECT * FROM memories WHERE (expires_at IS NULL OR expires_at > ?) AND key LIKE ? ESCAPE '\\'"
        params: list[Any] = [utc_now().isoformat(), f"{_escape_like(key_prefix)}%"]
        if layer:
            sql += " AND layer = ?"
            params.append(layer)
        sql += " ORDER BY updated_at DESC LIMIT ?"
        params.append(safe_limit)
        with self._lock:
            rows = self._conn.execute(sql, params).fetchall()
        return [self._row_to_memory(r) for r in rows]

    def count_memories(self, *, key_prefix: str = "", layer: str | None = None) -> int:
        sql = "SELECT COUNT(*) FROM memories WHERE (expires_at IS NULL OR expires_at > ?)"
        params: list[Any] = [utc_now().isoformat()]
        if key_prefix:
            sql += " AND key LIKE ? ESCAPE '\\'"
            params.append(f"{_escape_like(key_prefix)}%")
        if layer:
            sql += " AND layer = ?"
            params.append(layer)
        with self._lock:
            row = self._conn.execute(sql, params).fetchone()
        return int(row[0]) if row else 0

    @staticmethod
    def _row_to_memory(r: Any) -> MemoryRecord:
        kwargs: dict[str, Any] = {
            "record_id": r["record_id"],
            "layer": r["layer"],
            "key": r["key"],
            "content": r["content"],
            "source": r["source"],
            "confidence": float(r["confidence"]),
            "is_fact": bool(r["is_fact"]),
            "project_id": r["project_id"],
            "acl": r["acl"],
        }
        created_dt = _parse_iso_dt(r["created_at"])
        updated_dt = _parse_iso_dt(r["updated_at"])
        expires_dt = _parse_iso_dt(r["expires_at"])
        if created_dt is not None:
            kwargs["created_at"] = created_dt
        if updated_dt is not None:
            kwargs["updated_at"] = updated_dt
        if expires_dt is not None:
            kwargs["expires_at"] = expires_dt
        return MemoryRecord(**kwargs)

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
            dst_conn: sqlite3.Connection | None = None
            try:
                dst_conn = sqlite3.connect(str(dest))
                self._conn.backup(dst_conn)
            except Exception:
                shutil.copy2(self.db_path, dest)
            finally:
                if dst_conn is not None:
                    try:
                        dst_conn.close()
                    except Exception:
                        pass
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

    def load_unfinished_tasks(self, limit: int = 10) -> list[TaskState]:
        """Indexed/filtered read for unfinished missions without deserializing completed rows."""
        safe_limit = max(1, min(200, int(limit)))
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT state_json FROM missions
                WHERE status IN ('interrupted', 'awaiting_approval')
                ORDER BY updated_at DESC
                LIMIT ?
                """,
                (safe_limit,),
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

    def append_conversation_turn(
        self,
        *,
        role: str,
        speaker: str,
        content: str,
        channel: str = "voice",
        session_id: str = "default",
    ) -> str | None:
        clean = redact_secrets((content or "").strip())
        if not clean:
            return None
        turn_id = new_id("trn")
        ts = time.strftime("%Y-%m-%dT%H:%M:%S")
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO conversation_turns(turn_id, session_id, channel, role, speaker, content, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (turn_id, session_id, channel, role, speaker, clean, ts),
            )
            self._conn.execute(
                "INSERT INTO conversation_turns_fts(turn_id, speaker, content) VALUES (?, ?, ?)",
                (turn_id, speaker, clean),
            )
            self._conn.commit()
        return turn_id

    def get_recent_conversation_turns(self, limit: int = 24) -> list[dict[str, Any]]:
        safe_limit = max(1, min(200, int(limit)))
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT turn_id, session_id, channel, role, speaker, content, created_at
                FROM conversation_turns
                ORDER BY rowid DESC
                LIMIT ?
                """,
                (safe_limit,),
            ).fetchall()
        return [dict(r) for r in reversed(rows)]

    def search_conversation_turns(self, query: str = "", limit: int = 12) -> list[dict[str, Any]]:
        q_clean = (query or "").strip()
        if not q_clean:
            return self.get_recent_conversation_turns(limit=limit)
        safe_limit = max(1, min(100, int(limit)))
        fts_q = build_safe_fts5_query(q_clean, max_terms=10, min_token_len=2)
        terms = tokenize_normalized(q_clean, drop_stopwords=True)
        raw_terms = re.findall(r"[a-zA-Záéíóúñü0-9_]{2,}", q_clean.lower())
        like_terms = list(dict.fromkeys([*raw_terms, *terms]))[:6]
        seen_ids: set[str] = set()
        hits: list[dict[str, Any]] = []

        with self._lock:
            if fts_q:
                try:
                    fts_rows = self._conn.execute(
                        """
                        SELECT t.turn_id, t.session_id, t.channel, t.role, t.speaker, t.content, t.created_at
                        FROM conversation_turns_fts f
                        JOIN conversation_turns t ON t.turn_id = f.turn_id
                        WHERE conversation_turns_fts MATCH ?
                        ORDER BY t.rowid DESC
                        LIMIT ?
                        """,
                        (fts_q, safe_limit),
                    ).fetchall()
                    for r in fts_rows:
                        tid = str(r["turn_id"])
                        if tid not in seen_ids:
                            seen_ids.add(tid)
                            hits.append(dict(r))
                except sqlite3.OperationalError:
                    pass

            if len(hits) < safe_limit:
                like_patterns = [f"%{_escape_like(t)}%" for t in like_terms] or [f"%{_escape_like(q_clean.lower())}%"]
                where_like = " OR ".join("LOWER(content) LIKE ? ESCAPE '\\'" for _ in like_patterns)
                like_rows = self._conn.execute(
                    f"""
                    SELECT turn_id, session_id, channel, role, speaker, content, created_at
                    FROM conversation_turns
                    WHERE {where_like}
                    ORDER BY rowid DESC
                    LIMIT ?
                    """,
                    [*like_patterns, safe_limit],
                ).fetchall()
                for r in like_rows:
                    tid = str(r["turn_id"])
                    if tid not in seen_ids:
                        seen_ids.add(tid)
                        hits.append(dict(r))

            if len(hits) < safe_limit and terms:
                recent_rows = self._conn.execute(
                    """
                    SELECT turn_id, session_id, channel, role, speaker, content, created_at
                    FROM conversation_turns
                    ORDER BY rowid DESC
                    LIMIT ?
                    """,
                    (max(100, safe_limit * 8),),
                ).fetchall()
                term_set = frozenset(terms)
                for r in recent_rows:
                    tid = str(r["turn_id"])
                    if tid in seen_ids:
                        continue
                    folded_c = fold_accents(str(r["content"]))
                    if any(t in folded_c for t in term_set):
                        seen_ids.add(tid)
                        hits.append(dict(r))
                        if len(hits) >= safe_limit:
                            break

        return hits[:safe_limit]

    def format_recent_dialogue_context(self, limit: int = 18, max_chars_per_turn: int = 220) -> str:
        turns = self.get_recent_conversation_turns(limit=limit)
        lines: list[str] = []
        for t in turns:
            ts_short = str(t.get("created_at") or "")[:16].replace("T", " ")
            spk = str(t.get("speaker") or t.get("role") or "JARVIS")
            ch = str(t.get("channel") or "voice")
            txt = str(t.get("content") or "").replace("\n", " ").strip()[:max_chars_per_turn]
            if txt:
                lines.append(f"[{ts_short}] {spk} ({ch}): {txt}")
        return "\n".join(lines)
