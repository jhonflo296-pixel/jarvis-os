from __future__ import annotations

import sqlite3
import threading
from collections import OrderedDict
from typing import Any

import numpy as np

from jarvis.core.contracts import RiskLevel, ToolSpec, VerificationResult
from jarvis.memory.indexing import (
    EMBEDDING_DIM,
    batch_cosine_scores,
    build_safe_fts5_query,
    fold_accents,
    local_hash_embedding,
    tokenize_normalized,
)
from jarvis.memory.store import SQLiteMemoryStore
from jarvis.tools.registry import InMemoryToolRegistry


class HybridRagRetriever:
    """
    Hybrid Lexical (SQLite FTS5 BM25) + Vectorial (cached NumPy BLAS Cosine) retriever
    with RRF fusion, accent-folded token coverage boost, ACL & project filtering,
    source citations, and automatic cache invalidation on corpus mutations.
    """

    def __init__(self, store: SQLiteMemoryStore, *, max_query_cache: int = 128) -> None:
        self.store = store
        self._cache_lock = threading.RLock()
        self._max_query_cache = max(16, int(max_query_cache))
        # (acl, project_id) -> (version_sig, chunk_meta_list, chunk_id_to_idx, matrix_f32)
        self._matrix_cache: dict[
            tuple[str, str],
            tuple[tuple[int, int, int, int], list[dict[str, Any]], dict[str, int], np.ndarray],
        ] = {}
        self._query_cache: OrderedDict[tuple[Any, ...], dict[str, Any]] = OrderedDict()
        self._last_sig: tuple[int, int, int, int] | None = None

    def invalidate_cache(self) -> None:
        with self._cache_lock:
            self._matrix_cache.clear()
            self._query_cache.clear()
            self._last_sig = None

    def _corpus_signature_unlocked(self) -> tuple[int, int, int, int]:
        chunk_row = self.store.conn.execute(
            "SELECT COUNT(*) AS cnt, COALESCE(MAX(rowid), 0) AS max_id, COALESCE(SUM(LENGTH(text)), 0) AS sum_len "
            "FROM rag_chunks"
        ).fetchone()
        doc_row = self.store.conn.execute(
            "SELECT COALESCE(SUM(version), 0) AS sum_ver FROM rag_documents"
        ).fetchone()
        cnt = int(chunk_row["cnt"]) if chunk_row is not None else 0
        max_id = int(chunk_row["max_id"]) if chunk_row is not None else 0
        sum_len = int(chunk_row["sum_len"]) if chunk_row is not None else 0
        sum_ver = int(doc_row["sum_ver"]) if doc_row is not None else 0
        return (cnt, max_id, sum_len, sum_ver)

    def _load_matrix_unlocked(
        self,
        *,
        acl: str | None,
        project_id: str | None,
        where_sql: str,
        params: list[Any],
        sig: tuple[int, int, int, int],
    ) -> tuple[list[dict[str, Any]], dict[str, int], np.ndarray]:
        scope_key = (acl or "", project_id or "")
        with self._cache_lock:
            cached = self._matrix_cache.get(scope_key)
            if cached is not None and cached[0] == sig:
                return cached[1], cached[2], cached[3]

        rows = self.store.conn.execute(
            f"""
            SELECT c.chunk_id, c.doc_id, c.char_start, c.char_end, c.text, c.embedding_blob,
                   d.path, d.version, d.sha256
            FROM rag_chunks c
            JOIN rag_documents d ON d.doc_id = c.doc_id
            WHERE {where_sql}
            """,
            params,
        ).fetchall()

        meta: list[dict[str, Any]] = []
        id_to_idx: dict[str, int] = {}
        n_rows = len(rows)
        matrix = np.zeros((n_rows, EMBEDDING_DIM), dtype=np.float32)

        for idx, r in enumerate(rows):
            cid = str(r["chunk_id"])
            txt = str(r["text"])
            id_to_idx[cid] = idx
            meta.append(
                {
                    "chunk_id": cid,
                    "doc_id": r["doc_id"],
                    "path": r["path"],
                    "version": r["version"],
                    "sha256": r["sha256"],
                    "char_start": r["char_start"],
                    "char_end": r["char_end"],
                    "text": txt,
                    "text_folded": None,
                    "tokens_folded": None,
                }
            )
            blob = r["embedding_blob"]
            if blob:
                vec = np.frombuffer(blob, dtype=np.float32)
                if vec.size == EMBEDDING_DIM:
                    matrix[idx] = vec

        with self._cache_lock:
            self._matrix_cache[scope_key] = (sig, meta, id_to_idx, matrix)
            if len(self._matrix_cache) > 16:
                self._matrix_cache.pop(next(iter(self._matrix_cache)))
        return meta, id_to_idx, matrix

    def search(
        self,
        query: str,
        *,
        top_k: int = 5,
        acl: str | None = None,
        project_id: str | None = None,
        min_score: float = 0.08,
    ) -> dict[str, Any]:
        q_clean = (query or "").strip()
        if not q_clean:
            return {"hits": [], "insufficient_evidence": True, "query": query}

        safe_top_k = max(1, min(100, int(top_k)))
        where_parts = ["1=1"]
        params: list[Any] = []
        if acl:
            where_parts.append("d.acl = ?")
            params.append(acl)
        if project_id:
            where_parts.append("d.project_id = ?")
            params.append(project_id)
        where_sql = " AND ".join(where_parts)

        with self.store._lock:
            sig = self._corpus_signature_unlocked()
            cache_key = (sig, q_clean, safe_top_k, acl or "", project_id or "", float(min_score))
            with self._cache_lock:
                if self._last_sig is not None and self._last_sig != sig:
                    self._query_cache.clear()
                self._last_sig = sig
                hit_cached = self._query_cache.get(cache_key)
                if hit_cached is not None:
                    self._query_cache.move_to_end(cache_key)
                    return {
                        "query": hit_cached["query"],
                        "hits": [dict(h) for h in hit_cached["hits"]],
                        "insufficient_evidence": hit_cached["insufficient_evidence"],
                    }

            # 1. Sanitized FTS5 lexical ranks (safe against ", *, (), :, -, AND/OR/NOT/NEAR)
            folded_terms = tokenize_normalized(q_clean, drop_stopwords=True)
            fts_query = build_safe_fts5_query(q_clean, max_terms=12)

            fts_ranks: dict[str, int] = {}
            if fts_query:
                try:
                    fts_rows = self.store.conn.execute(
                        f"""
                        SELECT f.chunk_id, bm25(rag_chunks_fts) AS rank_score
                        FROM rag_chunks_fts f
                        JOIN rag_documents d ON d.doc_id = f.doc_id
                        WHERE rag_chunks_fts MATCH ? AND {where_sql}
                        ORDER BY rank_score ASC
                        LIMIT ?
                        """,
                        [fts_query, *params, max(24, safe_top_k * 5)],
                    ).fetchall()
                    for idx, r in enumerate(fts_rows):
                        fts_ranks[str(r["chunk_id"])] = idx + 1
                except sqlite3.OperationalError:
                    pass

            # 2. Cached vectorized matrix scan (single BLAS matvec)
            meta, id_to_idx, matrix = self._load_matrix_unlocked(
                acl=acl,
                project_id=project_id,
                where_sql=where_sql,
                params=params,
                sig=sig,
            )

        n_docs = len(meta)
        if n_docs == 0:
            return {"query": q_clean, "hits": [], "insufficient_evidence": True}

        q_emb = local_hash_embedding(q_clean)
        cos_scores = batch_cosine_scores(q_emb, matrix)

        # Select top vector candidates in O(N) via argpartition + union with lexical hits
        pool_k = min(n_docs, max(32, safe_top_k * 6))
        if pool_k < n_docs:
            part_idx = np.argpartition(cos_scores, -pool_k)[-pool_k:]
            top_vec_idx = part_idx[np.argsort(cos_scores[part_idx])[::-1]]
        else:
            top_vec_idx = np.argsort(cos_scores)[::-1]

        vec_ranks: dict[int, int] = {int(doc_i): rank + 1 for rank, doc_i in enumerate(top_vec_idx)}
        candidate_indices: set[int] = set(vec_ranks.keys())
        for cid in fts_ranks:
            c_idx = id_to_idx.get(cid)
            if c_idx is not None:
                candidate_indices.add(c_idx)

        q_tokens = frozenset(folded_terms)
        q_folded_phrase = fold_accents(q_clean)
        k_rrf = 30.0
        scored: list[dict[str, Any]] = []

        for doc_i in candidate_indices:
            m = meta[doc_i]
            cid = m["chunk_id"]
            cos_score = float(cos_scores[doc_i])
            has_lex = cid in fts_ranks
            toks_f = m["tokens_folded"]
            if toks_f is None:
                toks_f = frozenset(tokenize_normalized(m["text"], drop_stopwords=True))
                m["tokens_folded"] = toks_f
            txt_f = m["text_folded"]
            if txt_f is None:
                txt_f = fold_accents(m["text"])
                m["text_folded"] = txt_f
            tok_cov = (
                len(q_tokens & toks_f) / float(len(q_tokens))
                if q_tokens
                else 0.0
            )
            if not has_lex and cos_score < min_score and tok_cov < 0.5:
                continue
            v_rank = vec_ranks.get(doc_i, pool_k + 1)
            rrf = (1.0 / (k_rrf + v_rank)) + (1.2 / (k_rrf + fts_ranks[cid]) if has_lex else 0.0)
            phrase_bonus = 0.08 if (len(q_folded_phrase) >= 4 and q_folded_phrase in txt_f) else 0.0
            final_score = rrf + max(0.0, cos_score) * 0.5 + tok_cov * 0.14 + phrase_bonus
            scored.append(
                {
                    "chunk_id": cid,
                    "doc_id": m["doc_id"],
                    "path": m["path"],
                    "version": m["version"],
                    "sha256": m["sha256"],
                    "char_start": m["char_start"],
                    "char_end": m["char_end"],
                    "text": m["text"],
                    "cosine": round(cos_score, 4),
                    "lexical_hit": has_lex or tok_cov >= 0.5,
                    "token_coverage": round(tok_cov, 3),
                    "score": round(final_score, 4),
                }
            )

        scored.sort(key=lambda x: x["score"], reverse=True)
        hits = scored[:safe_top_k]
        result = {
            "query": q_clean,
            "hits": hits,
            "insufficient_evidence": len(hits) == 0,
        }
        with self._cache_lock:
            self._query_cache[cache_key] = {
                "query": q_clean,
                "hits": [dict(h) for h in hits],
                "insufficient_evidence": result["insufficient_evidence"],
            }
            if len(self._query_cache) > self._max_query_cache:
                self._query_cache.popitem(last=False)
        return result


def register_memory_tools(
    registry: InMemoryToolRegistry,
    *,
    store: SQLiteMemoryStore,
    retriever: HybridRagRetriever,
) -> None:
    def search_rag(args: dict[str, Any]) -> dict[str, Any]:
        q = str(args.get("query") or "")
        safe_k = max(1, min(50, int(args.get("top_k") or 5)))
        rag_res = retriever.search(q, top_k=safe_k)
        mems = [m.model_dump(mode="json") for m in store.query_memory(q, limit=8)]
        return {"rag": rag_res, "memories": mems}

    def verify_rag(_args: dict[str, Any], out: Any) -> VerificationResult:
        ok = isinstance(out, dict) and "rag" in out
        hits = len(((out or {}).get("rag") or {}).get("hits", []))
        return VerificationResult(verified=ok, strategy="sqlite_fts5_vector_provenance", evidence={"hits": hits})

    registry.register(
        ToolSpec(
            name="search_rag_memory",
            description="Busca conocimiento con citas exactas en RAG híbrido (FTS5 + vectores) y memoria SQLite.",
            risk_level=RiskLevel.R0,
            verification_strategy="sqlite_fts5_vector_provenance",
            parameters_schema={"query": "string", "top_k": "integer"},
        ),
        search_rag,
        verify_rag,
    )
