from __future__ import annotations

import re
from typing import Any

from jarvis.core.contracts import RiskLevel, ToolSpec, VerificationResult
from jarvis.memory.indexing import cosine_from_blobs, local_hash_embedding
from jarvis.memory.store import SQLiteMemoryStore
from jarvis.tools.registry import InMemoryToolRegistry


class HybridRagRetriever:
    """
    Hybrid Lexical (SQLite FTS5 BM25) + Vectorial (NumPy Cosine) retriever with RRF fusion,
    ACL & project filtering, source citations, and explicit insufficient-evidence reporting.
    """

    def __init__(self, store: SQLiteMemoryStore) -> None:
        self.store = store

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

        q_emb = local_hash_embedding(q_clean)
        terms = re.findall(r"[a-zA-Záéíóúñ0-9_]{2,}", q_clean.lower())
        fts_query = " OR ".join(f'"{t}"' for t in terms[:10]) if terms else ""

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
            # 1. FTS5 lexical ranks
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
                        [fts_query, *params, max(20, top_k * 4)],
                    ).fetchall()
                    for idx, r in enumerate(fts_rows):
                        fts_ranks[r["chunk_id"]] = idx + 1
                except Exception:
                    pass

            # 2. Vector scan across permitted chunks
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

        scored: list[dict[str, Any]] = []
        vec_list: list[tuple[str, float]] = []
        row_map: dict[str, Any] = {}
        for r in rows:
            cid = r["chunk_id"]
            row_map[cid] = r
            cos = cosine_from_blobs(q_emb, r["embedding_blob"])
            vec_list.append((cid, cos))

        vec_list.sort(key=lambda x: x[1], reverse=True)
        vec_ranks = {cid: idx + 1 for idx, (cid, _c) in enumerate(vec_list)}
        vec_scores = dict(vec_list)

        k_rrf = 30.0
        for cid, r in row_map.items():
            cos_score = vec_scores.get(cid, 0.0)
            has_lex = cid in fts_ranks
            if not has_lex and cos_score < min_score:
                continue
            rrf = (1.0 / (k_rrf + vec_ranks[cid])) + (1.2 / (k_rrf + fts_ranks[cid]) if has_lex else 0.0)
            scored.append({
                "chunk_id": cid,
                "doc_id": r["doc_id"],
                "path": r["path"],
                "version": r["version"],
                "sha256": r["sha256"],
                "char_start": r["char_start"],
                "char_end": r["char_end"],
                "text": r["text"],
                "cosine": round(cos_score, 4),
                "lexical_hit": has_lex,
                "score": round(rrf + max(0.0, cos_score) * 0.5, 4),
            })

        scored.sort(key=lambda x: x["score"], reverse=True)
        hits = scored[:top_k]
        return {
            "query": q_clean,
            "hits": hits,
            "insufficient_evidence": len(hits) == 0,
        }


def register_memory_tools(
    registry: InMemoryToolRegistry,
    *,
    store: SQLiteMemoryStore,
    retriever: HybridRagRetriever,
) -> None:
    def search_rag(args: dict[str, Any]) -> dict[str, Any]:
        q = str(args.get("query") or "")
        rag_res = retriever.search(q, top_k=int(args.get("top_k") or 5))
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
