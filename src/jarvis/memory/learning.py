from __future__ import annotations

import hashlib
import re
import threading
import time
import unicodedata
from pathlib import Path
from typing import Any

from jarvis.core.contracts import (
    MemoryRecord,
    RiskLevel,
    TaskState,
    TaskStatus,
    ToolSpec,
    VerificationResult,
)
from jarvis.memory.indexing import fold_accents, tokenize_normalized
from jarvis.memory.ingestion import RagIngestionPipeline
from jarvis.memory.retrieval import HybridRagRetriever
from jarvis.memory.store import SQLiteMemoryStore
from jarvis.observability.logging import redact_secrets
from jarvis.security.sandbox import PathSandbox
from jarvis.tools.registry import InMemoryToolRegistry

_CATEGORY_KEYWORDS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("trading", ("trading", "inversion", "btc", "eth", "nvda", "oro", "rsi", "macd", "stop loss", "take profit", "van", "tir", "mercado", "accion")),
    ("codigo", ("python", "codigo", "script", "pytest", "ruff", "git", "api", "fastapi", "pyside6", "bug", "error", "funcion", "clase")),
    ("preferencia", ("prefiero", "me gusta", "siempre", "nunca", "idioma", "tono", "horario", "nombre", "alias", "perfil", "correo")),
    ("procedimiento", ("paso", "flujo", "como ", "procedimiento", "cuando ", "si ocurre", "rutina", "automatiza", "whatsapp", "chrome")),
    ("academico", ("monografia", "articulo", "ensayo", "informe", "bibliografia", "apa", "ieee", "vancouver", "chicago", "citas", "citacion", "tesis", "documento", "portada", "indice", "resumen")),
    ("concepto", ("significa", "definicion", "concepto", "teoria", "formula", "regla", "principio", "estrategia")),
)

_HIGH_VALUE_ACTION_TOOLS = {
    "patch_file_diff",
    "organize_directory",
    "open_browser_url",
    "playwright_multi_step",
    "switch_trading_chart",
    "evaluate_investment_decision",
    "simulate_future_scenarios",
    "type_instant_message",
    "interact_with_screen",
}


def _strip_accents(text: str) -> str:
    nfkd = unicodedata.normalize("NFKD", text or "")
    return "".join(ch for ch in nfkd if not unicodedata.combining(ch))


def _slugify(text: str, max_len: int = 44) -> str:
    ascii_low = _strip_accents(text).lower()
    slug = re.sub(r"[^a-z0-9]+", "_", ascii_low).strip("_")
    if not slug:
        return f"nota_{int(time.time())}"
    if len(slug) <= max_len:
        return slug
    digest = hashlib.blake2b(slug.encode("utf-8"), digest_size=4).hexdigest()
    prefix_budget = max(1, max_len - len(digest) - 1)
    prefix = slug[:prefix_budget].strip("_")
    return f"{prefix}_{digest}" if prefix else digest[:max_len]


def _matches_category_token(low: str, tok: str) -> bool:
    clean_tok = tok.strip()
    if len(clean_tok) <= 4 and " " not in clean_tok:
        return bool(re.search(rf"\b{re.escape(clean_tok)}\b", low))
    return tok in low


def infer_learning_category(text: str) -> str:
    low = _strip_accents(text).lower()
    for category, tokens in _CATEGORY_KEYWORDS:
        if any(_matches_category_token(low, tok) for tok in tokens):
            return category
    return "general"


def parse_learning_instruction(raw_text: str) -> tuple[str, str]:
    """Extracts a clean `(topic, knowledge)` pair from natural Spanish teaching sentences."""
    clean = (raw_text or "").strip()
    stripped = re.sub(
        r"^(?:por favor\s+)?(?:(?:nova|jarvis)[,\s]+)?(?:aprende(?:\s+esto|\s+sobre|\s+que)?|memoriza(?:\s+esto|\s+que)?|capta(?:\s+esto|\s+que)?|captura(?:\s+esto)?|recuerda(?:\s+siempre)?(?:\s+que)?|ten\s+en\s+cuenta(?:\s+que)?|guarda\s+(?:esta\s+)?regla|anota(?:\s+que)?|apunta(?:\s+que)?)\s*(?::|-)?\s*",
        "",
        clean,
        flags=re.IGNORECASE,
    ).strip()
    knowledge = stripped or clean
    if ":" in knowledge:
        head, tail = knowledge.split(":", 1)
        if 2 <= len(head.strip()) <= 72 and len(tail.strip()) >= 4:
            return head.strip(), tail.strip()
    m_rule = re.match(
        r"^((?:las?\s+)?(?:reglas?|normas?|estructura|formato|requisitos?)\s+(?:de|del|para)\s+[^,.;!?]{3,52}?)\s+(?:son|es|consisten?\s+en|deben?\s+(?:tener|incluir|llevar)|se\s+hacen?)\s+(.+)$",
        knowledge,
        flags=re.IGNORECASE,
    )
    if m_rule:
        return m_rule.group(1).strip().capitalize(), m_rule.group(2).strip()
    words = re.findall(r"[^\s,;:.!?]+", knowledge)
    topic = " ".join(words[:6]) if words else "Conocimiento general"
    return topic, knowledge


def _resolve_knowledge_dir(sandbox: PathSandbox) -> Path:
    for root in sandbox.allowed_roots:
        if root.name.lower() == "workspace":
            return (root / "knowledge").resolve()
    return (sandbox.allowed_roots[0] / "knowledge").resolve()


class ContinuousLearningEngine:
    """
    Captures, deduplicates, persists, and indexes new knowledge, procedures, preferences,
    and mission lessons into SQLite semantic/procedural memory + Markdown Hybrid RAG notebooks.
    """

    def __init__(
        self,
        *,
        store: SQLiteMemoryStore,
        ingestion: RagIngestionPipeline,
        retriever: HybridRagRetriever,
        knowledge_dir: Path | None = None,
    ) -> None:
        self.store = store
        self.ingestion = ingestion
        self.retriever = retriever
        self.knowledge_dir = knowledge_dir or _resolve_knowledge_dir(ingestion.sandbox)
        self._write_lock = threading.RLock()

    def learn(
        self,
        topic: str,
        knowledge: str,
        *,
        category: str = "auto",
        source: str = "user_taught",
        confidence: float = 0.92,
        tags: list[str] | None = None,
    ) -> dict[str, Any]:
        clean_knowledge = redact_secrets((knowledge or "").strip())
        if not clean_knowledge:
            return {"ok": False, "error": "El contenido a aprender está vacío."}

        clean_topic = redact_secrets((topic or "").strip())
        if not clean_topic:
            clean_topic, clean_knowledge = parse_learning_instruction(clean_knowledge)

        cat = category.strip().lower() if category and category.strip().lower() != "auto" else infer_learning_category(f"{clean_topic} {clean_knowledge}")
        layer = "procedural" if cat in ("procedimiento", "codigo") else "semantic"
        mem_key = f"learn:{cat}:{_slugify(clean_topic)}"
        clean_tags = [str(t).strip() for t in (tags or []) if str(t).strip()][:8]
        tag_line = f" (tags: {', '.join(clean_tags)})" if clean_tags else ""
        stored_value = f"{clean_topic} — {clean_knowledge}{tag_line}" if clean_topic.lower() not in clean_knowledge.lower() else f"{clean_knowledge}{tag_line}"

        self.knowledge_dir.mkdir(parents=True, exist_ok=True)
        nb_path = self.knowledge_dir / f"{_slugify(cat, 24)}.md"

        with self._write_lock:
            with self.store._lock:
                existing_mem = self.store.conn.execute(
                    "SELECT content FROM memories WHERE layer = ? AND key = ? ORDER BY updated_at DESC LIMIT 1",
                    (layer, mem_key),
                ).fetchone()
            if existing_mem is not None and str(existing_mem["content"]) == stored_value and nb_path.exists():
                return {
                    "ok": True,
                    "topic": clean_topic,
                    "category": cat,
                    "layer": layer,
                    "memory_key": mem_key,
                    "contradictions": [],
                    "notebook_path": str(nb_path),
                    "rag_status": "unchanged",
                    "learned_preview": stored_value[:200],
                }

            rec = MemoryRecord(
                layer=layer,
                key=mem_key,
                content=stored_value,
                source=source,
                confidence=max(0.1, min(1.0, float(confidence))),
                is_fact=True,
                project_id=f"knowledge_{cat}",
                acl="owner",
            )
            contradictions = self.store.put_memory(rec)

            entry_body = f"## {clean_topic}\n- **Fecha**: {time.strftime('%Y-%m-%d %H:%M')}\n- **Fuente**: {source}\n- **Conocimiento**: {clean_knowledge}{tag_line}\n\n"
            if not nb_path.exists():
                header = f"# Base de Conocimiento Aprendido: {cat}\n\n"
                nb_path.write_bytes((header + entry_body).encode("utf-8"))
                rag_res = self.ingestion.ingest_file(nb_path, acl="owner", project_id=f"knowledge_{cat}")
            else:
                existing_bytes = nb_path.read_bytes()
                existing_text = existing_bytes.decode("utf-8", errors="replace")
                if clean_knowledge not in existing_text:
                    appended_bytes = entry_body.encode("utf-8")
                    with nb_path.open("ab") as fh:
                        fh.write(appended_bytes)
                    full_sha = hashlib.sha256(redact_secrets((existing_text + entry_body)).encode("utf-8")).hexdigest()
                    rag_res = self.ingestion.ingest_incremental_append(
                        nb_path,
                        entry_body,
                        full_text_sha256=full_sha,
                        acl="owner",
                        project_id=f"knowledge_{cat}",
                    )
                else:
                    rag_res = {"ok": True, "status": "unchanged"}

        return {
            "ok": True,
            "topic": clean_topic,
            "category": cat,
            "layer": layer,
            "memory_key": mem_key,
            "contradictions": contradictions,
            "notebook_path": str(nb_path),
            "rag_status": rag_res.get("status"),
            "learned_preview": stored_value[:200],
        }

    def recall(self, query: str = "", *, category: str | None = None, top_k: int = 6) -> dict[str, Any]:
        q_clean = (query or "").strip()
        safe_top_k = max(1, min(100, int(top_k)))
        cat_prefix = f"learn:{category.strip().lower()}:" if category and category.strip() else "learn:"
        all_learned = self.store.query_memories_by_prefix(cat_prefix, limit=500)
        norm_tokens = tokenize_normalized(q_clean, drop_stopwords=True) if q_clean else []
        if not norm_tokens and q_clean:
            norm_tokens = [fold_accents(t).lower() for t in re.findall(r"[a-zA-Záéíóúñ0-9_]{3,}", q_clean)]

        term_variants: list[tuple[str, list[str]]] = []
        for tok in norm_tokens:
            stems = [tok]
            if tok.endswith("es") and len(tok) >= 6:
                stems.append(tok[:-2])
            elif tok.endswith("s") and len(tok) >= 5:
                stems.append(tok[:-1])
            elif len(tok) >= 6:
                stems.append(tok[:-1])
            term_variants.append((tok, stems))

        scored_lessons: list[tuple[float, dict[str, Any]]] = []
        seen_keys: set[str] = set()
        for rec in all_learned:
            if not rec.key.startswith(cat_prefix) or rec.key in seen_keys:
                continue
            key_folded = fold_accents(rec.key).lower()
            hay = fold_accents(f"{rec.key} {rec.content}").lower()
            if term_variants:
                score = 0.0
                for tok, stems in term_variants:
                    if tok in hay:
                        score += 2.0
                        if tok in key_folded:
                            score += 1.5
                    elif any(st in hay for st in stems):
                        score += 1.2
                if score <= 0.0:
                    continue
                score += float(rec.confidence) * 0.3
            else:
                score = 1.0 + float(rec.confidence) * 0.3
            seen_keys.add(rec.key)
            parts = rec.key.split(":", 2)
            item_cat = parts[1] if len(parts) > 1 else "general"
            scored_lessons.append((
                score,
                {
                    "key": rec.key,
                    "category": item_cat,
                    "layer": rec.layer,
                    "content": rec.content,
                    "source": rec.source,
                    "confidence": rec.confidence,
                },
            ))

        if q_clean and len(scored_lessons) < safe_top_k:
            for m in self.store.query_memory(q_clean, limit=max(4, safe_top_k)):
                if m.key in seen_keys:
                    continue
                if category and category.strip():
                    exp_cat = category.strip().lower()
                    if not (m.key.startswith(f"learn:{exp_cat}:") or str(m.project_id or "").lower().endswith(exp_cat)):
                        continue
                seen_keys.add(m.key)
                scored_lessons.append((
                    0.9 + float(m.confidence) * 0.2,
                    {
                        "key": m.key,
                        "category": m.project_id or "general",
                        "layer": m.layer,
                        "content": m.content,
                        "source": m.source,
                        "confidence": m.confidence,
                    },
                ))

        scored_lessons.sort(key=lambda x: x[0], reverse=True)
        lessons = [item for _s, item in scored_lessons[:safe_top_k]]

        rag_hits: list[dict[str, Any]] = []
        if q_clean:
            rag_res = self.retriever.search(q_clean, top_k=safe_top_k)
            rag_hits = [
                {
                    "path": h.get("path"),
                    "score": h.get("score"),
                    "text": h.get("text"),
                }
                for h in (rag_res.get("hits") or [])
                if "knowledge" in str(h.get("path") or "").lower() or float(h.get("score") or 0) >= 0.08
            ][:safe_top_k]

        if not lessons and not rag_hits and not norm_tokens:
            # Fallback empty query: list latest general/semantic memories if no learn: prefix yet
            fallback_mems = self.store.query_memory("", limit=safe_top_k)
            lessons = [
                {
                    "key": m.key,
                    "category": m.project_id or "general",
                    "layer": m.layer,
                    "content": m.content,
                    "source": m.source,
                    "confidence": m.confidence,
                }
                for m in fallback_mems[:safe_top_k]
            ]

        summary_lines = [f"[{x['category']}] {x['content']}" for x in lessons[:4]]
        return {
            "ok": True,
            "query": q_clean,
            "count": len(lessons),
            "lessons": lessons,
            "rag_hits": rag_hits,
            "summary": " | ".join(summary_lines) if summary_lines else "Todavía no hay aprendizajes registrados para esa consulta.",
        }

    def recall_for_prompt(self, query: str = "", *, limit: int = 6) -> list[str]:
        res = self.recall(query, top_k=limit)
        out: list[str] = []
        for item in res.get("lessons") or []:
            txt = str(item.get("content") or "").strip()[:180]
            if txt:
                out.append(f"[{item.get('category', 'general')}] {txt}")
        return out[:limit]

    def record_experience(
        self,
        *,
        topic: str,
        summary: str,
        outcome: str = "success",
        lesson: str = "",
        confidence: float = 0.9,
        category: str = "procedimiento",
    ) -> dict[str, Any]:
        """Records an experiential outcome + reusable lesson in SQLite/RAG (explicitly distinct from model weight fine-tuning)."""
        combined = f"[{outcome}] {summary}".strip()
        if lesson.strip():
            combined = f"{combined} | Lección: {lesson.strip()}"
        return self.learn(topic, combined, category=category, source="experiential_memory", confidence=confidence)

    def status(self) -> dict[str, Any]:
        learned_count = self.store.count_memories(key_prefix="learn:")
        return {
            "experiential_memory_not_weight_training": True,
            "learned_records": learned_count,
            "storage_backends": ["sqlite_wal", "hybrid_rag_fts5_markdown"],
            "knowledge_dir": str(self.knowledge_dir),
        }

    def capture_mission_lesson(self, task: TaskState) -> dict[str, Any] | None:
        """Automatically extracts useful procedural or error-avoidance lessons after a mission finishes."""
        tools_used = [
            step.tool_name
            for step in (task.plan.steps if task.plan else [])
            if step.tool_name
        ]
        if any(t in ("learn_knowledge", "recall_learned_knowledge") for t in tools_used):
            return None

        if task.status == TaskStatus.FAILED and task.error:
            topic = f"Evitar fallo en {tools_used[-1] if tools_used else 'mision'}"
            detail = f"En '{task.goal[:90]}', ocurrió error ({task.error.code}): {task.error.message[:180]}"
            return self.learn(topic, detail, category="procedimiento", source="mission_failure", confidence=0.8)

        if task.status == TaskStatus.SUCCEEDED and (
            len(task.completed_steps) >= 2 or any(t in _HIGH_VALUE_ACTION_TOOLS for t in tools_used)
        ):
            chain = " -> ".join(tools_used[:4])
            topic = f"Flujo verificado: {task.goal[:52]}"
            detail = f"Objetivo resuelto usando herramientas [{chain}]. Resultado: {(task.response_text or '')[:180]}"
            return self.learn(topic, detail, category="procedimiento", source="mission_experience", confidence=0.88)

        return None


def register_learning_tools(
    registry: InMemoryToolRegistry,
    *,
    engine: ContinuousLearningEngine,
) -> None:
    def learn_tool(args: dict[str, Any]) -> dict[str, Any]:
        topic = str(args.get("topic") or "").strip()
        knowledge = str(args.get("knowledge") or args.get("content") or "").strip()
        category = str(args.get("category") or "auto").strip()
        source = str(args.get("source") or "user_taught").strip()
        raw_tags = args.get("tags")
        tags = [str(t) for t in raw_tags] if isinstance(raw_tags, list) else []
        return engine.learn(topic, knowledge, category=category, source=source, tags=tags)

    def verify_learn(_args: dict[str, Any], out: Any) -> VerificationResult:
        ok = isinstance(out, dict) and bool(out.get("ok")) and bool(out.get("memory_key"))
        return VerificationResult(
            verified=ok,
            strategy="sqlite_and_rag_knowledge_persisted",
            evidence={"memory_key": (out or {}).get("memory_key"), "category": (out or {}).get("category")},
        )

    def recall_tool(args: dict[str, Any]) -> dict[str, Any]:
        query = str(args.get("query") or "").strip()
        cat = str(args.get("category") or "").strip() or None
        top_k = int(args.get("top_k") or 6)
        return engine.recall(query, category=cat, top_k=top_k)

    def verify_recall(_args: dict[str, Any], out: Any) -> VerificationResult:
        ok = isinstance(out, dict) and bool(out.get("ok"))
        return VerificationResult(
            verified=ok,
            strategy="learned_knowledge_recalled",
            evidence={"count": (out or {}).get("count", 0)},
        )

    registry.register(
        ToolSpec(
            name="learn_knowledge",
            description="Aprende y capta permanentemente cualquier nuevo conocimiento, regla, preferencia, estrategia de trading, código o procedimiento en memoria SQLite y base RAG.",
            risk_level=RiskLevel.R1,
            verification_strategy="sqlite_and_rag_knowledge_persisted",
            parameters_schema={"topic": "string", "knowledge": "string", "category": "string", "tags": "list"},
        ),
        learn_tool,
        verify_learn,
    )
    registry.register(
        ToolSpec(
            name="recall_learned_knowledge",
            description="Consulta conocimientos, reglas, preferencias, técnicas o lecciones aprendidas previamente por JARVIS.",
            risk_level=RiskLevel.R0,
            verification_strategy="learned_knowledge_recalled",
            parameters_schema={"query": "string", "category": "string", "top_k": "integer"},
        ),
        recall_tool,
        verify_recall,
    )
