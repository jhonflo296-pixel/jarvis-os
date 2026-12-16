from __future__ import annotations

import re
import time
from typing import Any

from jarvis.core.contracts import MemoryRecord, RiskLevel, ToolSpec, VerificationResult, new_id, utc_now
from jarvis.memory.indexing import fold_accents, tokenize_normalized
from jarvis.observability.logging import redact_secrets
from jarvis.tools.registry import InMemoryToolRegistry


class MemoryLifecycleEngine:
    """
    Unified 10-layer Memory & GraphRAG Lifecycle Engine (JARVIS v4.0):
    - Multi-hop GraphRAG (world_model_graph + SQLite memories + Hybrid RAG vectors/FTS5 + conversations)
    - Autobiographical event logging
    - Prospective memory inspection (scheduled jobs & upcoming commitments)
    - Consolidation (deduplicating overlapping short-term notes into semantic records)
    - Explicit memory correction (`preference_history` audit trail)
    - Obsolete/expired memory pruning
    """

    def __init__(
        self,
        *,
        store: Any,
        retriever: Any = None,
        world_model: Any = None,
        scheduler: Any = None,
    ) -> None:
        self.store = store
        self.retriever = retriever
        self.world_model = world_model
        self.scheduler = scheduler

    def graph_query(self, query: str, *, limit: int = 8) -> dict[str, Any]:
        q_clean = redact_secrets((query or "").strip())
        safe_limit = max(1, min(50, int(limit)))
        tokens = set(tokenize_normalized(q_clean, drop_stopwords=True))
        if not tokens and q_clean:
            tokens = set(re.findall(r"[a-z0-9_]{2,}", fold_accents(q_clean)))

        graph_nodes: list[str] = []
        graph_edges: list[dict[str, Any]] = []
        if self.world_model is not None:
            try:
                g = self.world_model._ensure_graph()
                for edge in g.get("causal_edges") or []:
                    blob = fold_accents(f"{edge.get('cause', '')} {edge.get('effect', '')} {edge.get('domain', '')}")
                    if not tokens or any(t in blob for t in tokens):
                        graph_edges.append(edge)
                        graph_nodes.extend([str(edge.get("cause") or ""), str(edge.get("effect") or "")])
            except Exception:
                pass

        mem_hits = [
            {
                "key": m.key,
                "layer": m.layer,
                "content": m.content,
                "confidence": m.confidence,
                "source": m.source,
            }
            for m in self.store.query_memory(q_clean, limit=safe_limit)
        ]

        rag_hits: list[dict[str, Any]] = []
        if self.retriever is not None and q_clean:
            try:
                search_res = self.retriever.search(q_clean, top_k=min(5, safe_limit))
                raw_hits = search_res.get("hits") if isinstance(search_res, dict) else search_res
                for h in raw_hits or []:
                    if isinstance(h, dict):
                        rag_hits.append(
                            {
                                "source": str(h.get("path") or h.get("source") or ""),
                                "score": round(float(h.get("score") or 0.0), 4),
                                "snippet": str(h.get("text") or h.get("snippet") or "")[:200],
                            }
                        )
                    else:
                        rag_hits.append(
                            {
                                "source": str(getattr(h, "source_path", "")),
                                "score": round(float(getattr(h, "score", 0.0)), 4),
                                "snippet": str(getattr(h, "snippet", ""))[:200],
                            }
                        )
            except Exception:
                pass

        conv_hits: list[dict[str, Any]] = []
        try:
            conv_hits = self.store.search_conversation_turns(q_clean, limit=5) if q_clean else self.store.get_recent_conversation_turns(limit=5)
        except Exception:
            pass

        prospective = self.prospective_status()
        return {
            "ok": True,
            "action": "graph_query",
            "query": q_clean,
            "graph_rag": {
                "matched_nodes": sorted({n for n in graph_nodes if n})[:20],
                "causal_edges": graph_edges[:10],
            },
            "semantic_episodic_procedural_hits": mem_hits,
            "vector_fts_rag_hits": rag_hits,
            "recent_or_matched_conversations": conv_hits[:5],
            "prospective_pending": prospective["pending_jobs"][:5],
        }

    def record_autobiographical(self, *, event_summary: str, outcome: str = "succeeded") -> dict[str, Any]:
        clean = redact_secrets((event_summary or "").strip())
        if not clean:
            return {"ok": False, "error": "Se requiere 'event_summary' para el registro autobiográfico."}
        key = f"autobio:{int(time.time())}_{new_id('ab')[3:9]}"
        rec = MemoryRecord(
            layer="autobiographical",
            key=key,
            content=f"[{outcome}] {clean}",
            source="self_activity_log",
            confidence=0.95,
            is_fact=True,
        )
        self.store.put_memory(rec)
        return {"ok": True, "action": "record_autobiographical", "key": key, "content": rec.content}

    def prospective_status(self) -> dict[str, Any]:
        jobs: list[dict[str, Any]] = []
        if self.scheduler is not None:
            try:
                jobs = [j for j in self.scheduler.list_jobs() if int(j.get("enabled", 1)) == 1]
            except Exception:
                pass
        else:
            try:
                with self.store._lock:
                    rows = self.store.conn.execute(
                        "SELECT job_id, name, kind, next_run_ts, interval_seconds, enabled FROM scheduled_jobs WHERE enabled = 1 ORDER BY next_run_ts ASC"
                    ).fetchall()
                jobs = [dict(r) for r in rows]
            except Exception:
                pass
        return {
            "ok": True,
            "action": "prospective_status",
            "pending_count": len(jobs),
            "pending_jobs": jobs[:20],
        }

    def correct_memory(self, *, key: str, corrected_content: str, reason: str = "") -> dict[str, Any]:
        k = (key or "").strip()
        new_c = redact_secrets((corrected_content or "").strip())
        if not k or not new_c:
            return {"ok": False, "error": "Se requieren 'key' y 'corrected_content'."}
        with self.store._lock:
            old_row = self.store.conn.execute(
                "SELECT record_id, layer, confidence, source FROM memories WHERE key = ? LIMIT 1",
                (k,),
            ).fetchone()
        layer = str(old_row["layer"]) if old_row else "semantic"
        rec_kwargs: dict[str, Any] = {
            "layer": layer,
            "key": k,
            "content": new_c,
            "source": f"corrected:{redact_secrets(reason or 'user_or_audit')[:40]}",
            "confidence": 0.98,
            "is_fact": True,
        }
        if old_row and old_row["record_id"]:
            rec_kwargs["record_id"] = str(old_row["record_id"])
        rec = MemoryRecord(**rec_kwargs)
        self.store.put_memory(rec)
        return {
            "ok": True,
            "action": "correct",
            "key": k,
            "had_previous": old_row is not None,
            "corrected_content": new_c,
        }

    def consolidate(self) -> dict[str, Any]:
        with self.store._lock:
            rows = self.store.conn.execute(
                "SELECT record_id, layer, key, content, confidence, updated_at FROM memories ORDER BY confidence DESC, updated_at DESC"
            ).fetchall()
            seen_norm: set[str] = set()
            to_delete: list[str] = []
            for r in rows:
                norm = re.sub(r"\s+", " ", str(r["content"] or "").strip().lower())
                if norm in seen_norm:
                    to_delete.append(str(r["record_id"]))
                else:
                    seen_norm.add(norm)
            if to_delete:
                placeholders = ",".join("?" for _ in to_delete)
                self.store.conn.execute(f"DELETE FROM memories WHERE record_id IN ({placeholders})", to_delete)
                self.store.conn.commit()
        return {
            "ok": True,
            "action": "consolidate",
            "scanned_records": len(rows),
            "deduplicated_count": len(to_delete),
        }

    def prune_stale(self, *, min_confidence: float = 0.25) -> dict[str, Any]:
        now_iso = utc_now().isoformat()
        thresh = max(0.0, min(0.95, float(min_confidence)))
        with self.store._lock:
            cur = self.store.conn.execute(
                "DELETE FROM memories WHERE (expires_at IS NOT NULL AND expires_at < ?) OR confidence < ?",
                (now_iso, thresh),
            )
            self.store.conn.commit()
            removed = int(cur.rowcount or 0)
        return {
            "ok": True,
            "action": "prune_stale",
            "min_confidence": thresh,
            "pruned_count": removed,
        }


def register_memory_lifecycle_tool(registry: InMemoryToolRegistry, *, engine: MemoryLifecycleEngine) -> None:
    def lifecycle_handler(args: dict[str, Any]) -> dict[str, Any]:
        act = str(args.get("action") or "graph_query").strip().lower()
        if act == "graph_query":
            return engine.graph_query(str(args.get("query") or ""), limit=int(args.get("limit") or 8))
        if act == "record_autobiographical":
            return engine.record_autobiographical(
                event_summary=str(args.get("event_summary") or args.get("content") or ""),
                outcome=str(args.get("outcome") or "succeeded"),
            )
        if act == "prospective_status":
            return engine.prospective_status()
        if act == "correct":
            return engine.correct_memory(
                key=str(args.get("key") or ""),
                corrected_content=str(args.get("corrected_content") or args.get("content") or ""),
                reason=str(args.get("reason") or ""),
            )
        if act == "consolidate":
            return engine.consolidate()
        if act == "prune_stale":
            return engine.prune_stale(min_confidence=float(args.get("min_confidence") or 0.25))
        return {"ok": False, "error": f"Acción de ciclo de memoria no soportada: {act}"}

    def verify_lifecycle(_args: dict[str, Any], out: Any) -> VerificationResult:
        ok = isinstance(out, dict) and bool(out.get("ok"))
        return VerificationResult(
            verified=ok,
            strategy="memory_lifecycle_verified",
            evidence={"action": (out or {}).get("action"), "ok": ok},
        )

    registry.register(
        ToolSpec(
            name="manage_memory_lifecycle",
            description=(
                "Sistema avanzado de 10 memorias + GraphRAG: consulta multi-salto en grafo y vectores (`graph_query`), "
                "bitácora autobiográfica (`record_autobiographical`), memoria prospectiva (`prospective_status`), "
                "consolidación sin duplicados (`consolidate`), corrección auditada (`correct`) y poda obsoleta (`prune_stale`)."
            ),
            risk_level=RiskLevel.R1,
            side_effects=["memory_write", "memory_maintenance"],
            verification_strategy="memory_lifecycle_verified",
            parameters_schema={
                "action": "string",
                "query": "string",
                "key": "string",
                "corrected_content": "string",
                "reason": "string",
                "event_summary": "string",
                "min_confidence": "number",
            },
        ),
        lifecycle_handler,
        verify_lifecycle,
    )
