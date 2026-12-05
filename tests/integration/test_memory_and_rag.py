from __future__ import annotations

import json
from pathlib import Path

from jarvis.core.contracts import MemoryRecord
from jarvis.memory.ingestion import RagIngestionPipeline
from jarvis.memory.retrieval import HybridRagRetriever
from jarvis.memory.store import SQLiteMemoryStore
from jarvis.security.sandbox import PathSandbox


def test_memory_layers_contradictions_and_v1_migration(tmp_path: Path) -> None:
    db_path = tmp_path / "jarvis.db"
    legacy = tmp_path / "jarvis_memory.json"
    legacy.write_text(
        json.dumps({"user_name": "Richie", "preferences": {"tema": "oscuro"}}),
        encoding="utf-8",
    )

    store = SQLiteMemoryStore(db_path)
    try:
        imported = store.import_legacy_v1_memory(legacy)
        assert imported >= 2
        assert any(m.content == "Richie" for m in store.query_memory("Richie"))

        # Contradiction / preference change tracking
        c1 = store.put_memory(MemoryRecord(layer="semantic", key="tema", content="alto_contraste"))
        assert len(c1) == 1
        assert "oscuro" in c1[0]

        exported = store.export_all_memories()
        assert len(exported["preference_history"]) >= 1

        # Backup verification
        bkp = store.create_backup(tmp_path / "backups")
        assert bkp.exists() and bkp.stat().st_size > 0
    finally:
        store.close()


def test_rag_ingestion_hybrid_retrieval_update_and_total_deletion(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    db_path = tmp_path / "jarvis.db"
    sb = PathSandbox(allowed_roots=[ws])
    store = SQLiteMemoryStore(db_path)

    try:
        ing = RagIngestionPipeline(store, sb)
        ret = HybridRagRetriever(store)

        doc1 = ws / "informe_trimestral.md"
        doc1.write_text(
            "Informe técnico Q4: El proyecto Atlas completó la migración de base de datos SQLite WAL "
            "con una reducción del 42% en latencia de lectura.",
            encoding="utf-8",
        )
        doc2 = ws / "receta_cafe.txt"
        doc2.write_text("Preparar café espresso con molido fino a 9 bares de presión.", encoding="utf-8")

        # Secret file MUST be skipped
        env_file = ws / ".env"
        env_file.write_text("GEMINI_API_KEY=AIzaSySecret1234567890abcdef", encoding="utf-8")
        assert ing.ingest_file(env_file)["skipped"] is True

        r1 = ing.ingest_file(doc1, project_id="atlas")
        r2 = ing.ingest_file(doc2, project_id="personal")
        assert r1["ok"] and r2["ok"]

        # Benchmark recall@1 on reference query
        q_res = ret.search("migración SQLite WAL proyecto Atlas latencia", top_k=3)
        assert q_res["insufficient_evidence"] is False
        assert q_res["hits"][0]["path"] == str(doc1.resolve())
        assert q_res["hits"][0]["char_start"] == 0

        # Update document -> re-index cleanly with new version & no stale text
        doc1.write_text("Informe técnico Q4 actualizado: El proyecto Atlas ahora utiliza índice FTS5 híbrido.", encoding="utf-8")
        upd = ing.ingest_file(doc1, project_id="atlas")
        assert upd["version"] == 2
        q_old = ret.search("42% en latencia", top_k=3)
        assert all("42%" not in h["text"] for h in q_old["hits"])

        # Total deletion -> ZERO residue in rag_documents, rag_chunks, OR rag_chunks_fts!
        assert ing.delete_document_by_path(doc1) is True
        q_after_del = ret.search("FTS5 híbrido Atlas", top_k=5)
        assert all(h["path"] != str(doc1.resolve()) for h in q_after_del["hits"])
    finally:
        store.close()
