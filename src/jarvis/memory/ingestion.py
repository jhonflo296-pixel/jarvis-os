from __future__ import annotations

import hashlib
import time
from pathlib import Path
from typing import Any

from jarvis.core.contracts import new_id
from jarvis.memory.indexing import local_hash_embedding
from jarvis.memory.store import SQLiteMemoryStore
from jarvis.observability.logging import redact_secrets
from jarvis.security.sandbox import PathSandbox

SUPPORTED_TEXT_EXTENSIONS = {".md", ".txt", ".py", ".json", ".csv", ".log", ".toml", ".yml", ".yaml"}


def segment_text_with_offsets(text: str, *, chunk_size: int = 420, overlap: int = 80) -> list[tuple[int, int, str]]:
    if not text:
        return []
    safe_chunk = max(1, int(chunk_size))
    safe_overlap = max(0, min(safe_chunk - 1, int(overlap)))
    chunks: list[tuple[int, int, str]] = []
    start = 0
    n = len(text)
    while start < n:
        end = min(n, start + safe_chunk)
        snippet = text[start:end].strip()
        if snippet:
            chunks.append((start, end, snippet))
        if end >= n:
            break
        start = max(start + 1, end - safe_overlap)
    return chunks


class RagIngestionPipeline:
    """Discovers authorized files, normalizes/redacts secrets, chunks with offsets, deduplicates, and indexes."""

    def __init__(self, store: SQLiteMemoryStore, sandbox: PathSandbox) -> None:
        self.store = store
        self.sandbox = sandbox

    def ingest_file(
        self,
        raw_path: str | Path,
        *,
        acl: str = "owner",
        project_id: str | None = None,
    ) -> dict[str, Any]:
        resolved = self.sandbox.validate(raw_path, require_exists=True)
        if resolved.name.startswith(".env") or "secret" in resolved.name.lower():
            return {"ok": False, "skipped": True, "reason": "Archivo excluido por seguridad (posibles secretos)."}
        if resolved.suffix.lower() not in SUPPORTED_TEXT_EXTENSIONS:
            return {"ok": False, "skipped": True, "reason": f"Extensión no soportada: {resolved.suffix}"}

        raw_text = resolved.read_text(encoding="utf-8", errors="replace")
        clean_text = redact_secrets(raw_text)
        sha = hashlib.sha256(clean_text.encode("utf-8")).hexdigest()
        norm_path = str(resolved)

        with self.store._lock:
            existing = self.store.conn.execute(
                "SELECT doc_id, sha256, version FROM rag_documents WHERE path = ?", (norm_path,)
            ).fetchone()
            if existing and existing["sha256"] == sha:
                return {"ok": True, "status": "unchanged", "doc_id": existing["doc_id"], "version": existing["version"]}

            try:
                if existing:
                    doc_id = existing["doc_id"]
                    new_ver = int(existing["version"]) + 1
                    self.store.conn.execute("DELETE FROM rag_chunks_fts WHERE doc_id = ?", (doc_id,))
                    self.store.conn.execute("DELETE FROM rag_chunks WHERE doc_id = ?", (doc_id,))
                    self.store.conn.execute(
                        "UPDATE rag_documents SET sha256 = ?, version = ?, acl = ?, project_id = ?, ingested_at = ? WHERE doc_id = ?",
                        (sha, new_ver, acl, project_id, time.strftime("%Y-%m-%dT%H:%M:%S"), doc_id),
                    )
                else:
                    doc_id = new_id("doc")
                    new_ver = 1
                    self.store.conn.execute(
                        "INSERT INTO rag_documents(doc_id, path, sha256, version, acl, project_id, ingested_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                        (doc_id, norm_path, sha, new_ver, acl, project_id, time.strftime("%Y-%m-%dT%H:%M:%S")),
                    )

                segments = segment_text_with_offsets(clean_text)
                for idx, (c_start, c_end, snippet) in enumerate(segments):
                    cid = new_id("chk")
                    emb = local_hash_embedding(snippet)
                    self.store.conn.execute(
                        "INSERT INTO rag_chunks(chunk_id, doc_id, chunk_index, char_start, char_end, text, embedding_blob) VALUES (?, ?, ?, ?, ?, ?, ?)",
                        (cid, doc_id, idx, c_start, c_end, snippet, emb),
                    )
                    self.store.conn.execute(
                        "INSERT INTO rag_chunks_fts(chunk_id, doc_id, text) VALUES (?, ?, ?)",
                        (cid, doc_id, snippet),
                    )
                self.store.conn.commit()
            except Exception:
                self.store.conn.rollback()
                raise
        return {"ok": True, "status": "indexed", "doc_id": doc_id, "version": new_ver, "chunks": len(segments), "path": norm_path}

    def ingest_incremental_append(
        self,
        raw_path: str | Path,
        appended_text: str,
        *,
        full_text_sha256: str | None = None,
        acl: str = "owner",
        project_id: str | None = None,
    ) -> dict[str, Any]:
        """Incrementally indexes newly appended text onto an already-ingested document in O(new_chunks)."""
        resolved = self.sandbox.validate(raw_path, require_exists=True)
        if resolved.name.startswith(".env") or "secret" in resolved.name.lower():
            return {"ok": False, "skipped": True, "reason": "Archivo excluido por seguridad (posibles secretos)."}
        if resolved.suffix.lower() not in SUPPORTED_TEXT_EXTENSIONS:
            return {"ok": False, "skipped": True, "reason": f"Extensión no soportada: {resolved.suffix}"}

        norm_path = str(resolved)
        clean_appended = redact_secrets(appended_text or "")
        with self.store._lock:
            existing = self.store.conn.execute(
                "SELECT doc_id, sha256, version FROM rag_documents WHERE path = ?",
                (norm_path,),
            ).fetchone()
            if not existing:
                return self.ingest_file(resolved, acl=acl, project_id=project_id)

            if full_text_sha256:
                sha = full_text_sha256
            else:
                raw_text = resolved.read_text(encoding="utf-8", errors="replace")
                sha = hashlib.sha256(redact_secrets(raw_text).encode("utf-8")).hexdigest()

            if existing["sha256"] == sha:
                return {"ok": True, "status": "unchanged", "doc_id": existing["doc_id"], "version": existing["version"]}

            if not clean_appended.strip():
                return self.ingest_file(resolved, acl=acl, project_id=project_id)

            doc_id = str(existing["doc_id"])
            new_ver = int(existing["version"]) + 1
            pos_row = self.store.conn.execute(
                "SELECT COALESCE(MAX(chunk_index), -1) AS max_idx, COALESCE(MAX(char_end), 0) AS max_end FROM rag_chunks WHERE doc_id = ?",
                (doc_id,),
            ).fetchone()
            base_idx = int(pos_row["max_idx"]) + 1 if pos_row else 0
            base_end = int(pos_row["max_end"]) if pos_row else 0

            segments = segment_text_with_offsets(clean_appended)
            try:
                for offset_idx, (c_start, c_end, snippet) in enumerate(segments):
                    cid = new_id("chk")
                    emb = local_hash_embedding(snippet)
                    self.store.conn.execute(
                        "INSERT INTO rag_chunks(chunk_id, doc_id, chunk_index, char_start, char_end, text, embedding_blob) VALUES (?, ?, ?, ?, ?, ?, ?)",
                        (cid, doc_id, base_idx + offset_idx, base_end + c_start, base_end + c_end, snippet, emb),
                    )
                    self.store.conn.execute(
                        "INSERT INTO rag_chunks_fts(chunk_id, doc_id, text) VALUES (?, ?, ?)",
                        (cid, doc_id, snippet),
                    )

                self.store.conn.execute(
                    "UPDATE rag_documents SET sha256 = ?, version = ?, acl = ?, project_id = ?, ingested_at = ? WHERE doc_id = ?",
                    (sha, new_ver, acl, project_id, time.strftime("%Y-%m-%dT%H:%M:%S"), doc_id),
                )
                self.store.conn.commit()
            except Exception:
                self.store.conn.rollback()
                raise

        return {
            "ok": True,
            "status": "indexed",
            "doc_id": doc_id,
            "version": new_ver,
            "chunks": len(segments),
            "incremental": True,
            "path": norm_path,
        }

    def delete_document_by_path(self, raw_path: str | Path) -> bool:
        resolved = self.sandbox.validate(raw_path)
        norm_path = str(resolved)
        with self.store._lock:
            row = self.store.conn.execute("SELECT doc_id FROM rag_documents WHERE path = ?", (norm_path,)).fetchone()
            if not row:
                return False
            doc_id = row["doc_id"]
            self.store.conn.execute("DELETE FROM rag_chunks_fts WHERE doc_id = ?", (doc_id,))
            self.store.conn.execute("DELETE FROM rag_chunks WHERE doc_id = ?", (doc_id,))
            self.store.conn.execute("DELETE FROM rag_documents WHERE doc_id = ?", (doc_id,))
            self.store.conn.commit()
            return True
