from __future__ import annotations

import io
import shutil
import time
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from jarvis.api.routes import create_api_app
from jarvis.app import build_runtime
from jarvis.core.contracts import OperatingMode, TaskStatus, UserRequest
from jarvis.intelligence.scientific_research import _extract_pdf_text_stdlib
from jarvis.memory.ingestion import RagIngestionPipeline
from jarvis.memory.learning import ContinuousLearningEngine, parse_learning_instruction
from jarvis.memory.retrieval import HybridRagRetriever
from jarvis.memory.store import SQLiteMemoryStore
from jarvis.providers.llm import LocalHeuristicPlannerProvider
from jarvis.security.sandbox import PathSandbox
from jarvis.tools.documents import (
    build_document_model,
    build_sorted_references,
    format_in_text_citation,
)
from jarvis.voice.live_session import LiveVoiceBridge


def _isolated_repo(tmp_path: Path) -> Path:
    repo_src = Path(__file__).resolve().parents[2]
    tmp_repo = tmp_path / "jarvis_v72"
    tmp_repo.mkdir(parents=True, exist_ok=True)
    shutil.copytree(repo_src / "configs", tmp_repo / "configs")
    return tmp_repo


def _sample_verified_sources() -> list[dict[str, Any]]:
    return [
        {
            "title": "Adaptive Artificial Intelligence in Higher Education",
            "authors_list": [
                {"family": "García", "given": "María"},
                {"family": "Pérez", "given": "Juan"},
            ],
            "year": "2024",
            "venue": "Journal of Educational Technology",
            "doi": "10.1000/jet.2024.001",
            "url": "https://doi.org/10.1000/jet.2024.001",
            "abstract": "Empirical evaluations across 14 universities demonstrate significant gains in personalized feedback and student retention.",
            "origin": "Crossref",
        },
        {
            "title": "Evaluación ética de sistemas inteligentes en el aula",
            "authors_list": [
                {"family": "López", "given": "Ana"},
            ],
            "year": "2023",
            "venue": "Revista Iberoamericana de Educación",
            "doi": "10.1000/rie.2023.044",
            "url": "https://doi.org/10.1000/rie.2023.044",
            "abstract": "Se proponen criterios de auditoría algorítmica y transparencia académica para entornos educativos.",
            "origin": "OpenAlex",
        },
        {
            "title": "Large Language Models as Tutoring Copilots",
            "authors_list": [
                {"family": "Chen", "given": "Wei"},
                {"family": "Patel", "given": "Rohan"},
                {"family": "Gomez", "given": "Carlos"},
            ],
            "year": "2025",
            "venue": "arXiv Computer Science",
            "url": "https://arxiv.org/abs/2501.00012",
            "abstract": "Multi-cohort benchmarks confirm higher problem-solving accuracy when tutoring systems cite primary references.",
            "origin": "arXiv",
        },
    ]


def test_fast_incremental_learning_accuracy_and_accent_recall(tmp_path: Path) -> None:
    store = SQLiteMemoryStore(tmp_path / "jarvis.db")
    sandbox = PathSandbox(allowed_roots=[tmp_path], excluded_roots=[])
    ingestion = RagIngestionPipeline(store, sandbox)
    retriever = HybridRagRetriever(store)
    engine = ContinuousLearningEngine(
        store=store,
        ingestion=ingestion,
        retriever=retriever,
        knowledge_dir=tmp_path / "knowledge",
    )

    try:
        topic, knowledge = parse_learning_instruction(
            "Aprende las reglas de la monografía: debe incluir portada, dedicatoria, resumen, marco teórico con citas APA 7 y conclusiones."
        )
        assert "monograf" in topic.lower()
        assert "apa 7" in knowledge.lower()

        t0 = time.perf_counter()
        first = engine.learn(topic, knowledge, tags=["monografia", "apa"])
        assert first["ok"] is True
        assert first["category"] == "academico"
        assert first["rag_status"] == "indexed"

        dup = engine.learn(topic, knowledge, tags=["monografia", "apa"])
        assert dup["rag_status"] == "unchanged"

        for i in range(1, 12):
            out = engine.learn(
                f"Regla académica {i}",
                f"Criterio verificable {i} para artículos científicos con DOI y revisión por pares.",
                category="academico",
            )
            assert out["ok"] is True and out["rag_status"] == "indexed"
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        assert elapsed_ms < 1200.0, f"Incremental learning took too long: {elapsed_ms:.1f} ms"

        # Recall with accent-free plural variations
        recalled = engine.recall("que reglas tienen las monografias y citas", top_k=5)
        assert recalled["ok"] is True and recalled["count"] >= 1
        assert "dedicatoria" in recalled["lessons"][0]["content"].lower()
    finally:
        store.close()


def test_citation_styles_and_no_fabricated_authors() -> None:
    sources = _sample_verified_sources()

    assert format_in_text_citation(sources[1], "apa", 2) == "(López, 2023)"
    assert format_in_text_citation(sources[0], "apa", 1) == "(García & Pérez, 2024)"
    assert format_in_text_citation(sources[2], "apa", 3) == "(Chen et al., 2025)"

    assert format_in_text_citation(sources[0], "ieee", 1) == "[1]"
    assert format_in_text_citation(sources[2], "vancouver", 3) == "(3)"
    assert format_in_text_citation(sources[0], "chicago", 1) == "(García y Pérez 2024)"

    apa_refs = build_sorted_references(sources, "apa")
    assert len(apa_refs) == 3
    assert apa_refs[0].startswith("Chen,"), f"APA bibliography should sort alphabetically by surname: {apa_refs}"
    assert "https://doi.org/10.1000/jet.2024.001" in "\n".join(apa_refs)

    ieee_refs = build_sorted_references(sources, "ieee")
    assert ieee_refs[0].startswith("[1]")
    assert ieee_refs[1].startswith("[2]")

    van_refs = build_sorted_references(sources, "vancouver")
    assert van_refs[0].startswith("1. García M, Pérez J.")

    # Never fabricate authors when no online/local sources exist
    offline_doc = build_document_model(topic="Redes Neuronales", doc_type="monografia", sources=[])
    assert offline_doc["real_sources_count"] == 0
    assert offline_doc["citations_verified"] is False
    assert offline_doc["references"] == []
    assert "no se inventaron autores" in offline_doc["no_sources_notice"].lower()


def test_full_monograph_all_formats_applying_learned_rules(tmp_path: Path) -> None:
    repo = _isolated_repo(tmp_path)
    rt = build_runtime(repo, offline=True)
    try:
        t_learn = rt.orchestrator.run_mission(
            UserRequest(
                text="Aprende esto: Reglas de la monografía: incluir portada, dedicatoria, resumen, marco teórico, citas APA 7 y conclusiones."
            )
        )
        assert t_learn.status == TaskStatus.SUCCEEDED

        out_dir = repo / "data" / "workspace" / "documents"
        res, _, _ = rt.executor.execute_step(
            task_id="doc_all_fmt",
            step_id="s1",
            correlation_id="test",
            tool_name="generate_document",
            arguments={
                "topic": "Inteligencia Artificial en la Educación",
                "doc_type": "monografia",
                "formats": ["docx", "pdf", "txt", "md"],
                "citation_style": "auto",
                "output_path": str(out_dir / "monografia_ia.docx"),
                "sources_override": _sample_verified_sources(),
            },
            mode=OperatingMode.OPERATOR,
        )
        assert res.ok is True and res.verified is True
        out = res.output
        assert out["citation_style"] == "apa"
        assert out["real_sources_count"] == 3
        assert out["citations_verified"] is True
        assert out["applied_rules_count"] >= 1
        assert out["word_count"] >= 500
        assert set(out["formats"]) == {"docx", "pdf", "txt", "md"}

        by_fmt = {f["format"]: Path(f["path"]) for f in out["files"]}
        for fmt in ("docx", "pdf", "txt", "md"):
            assert by_fmt[fmt].is_file() and by_fmt[fmt].stat().st_size > 200

        # Validate DOCX OOXML integrity and content
        docx_bytes = by_fmt["docx"].read_bytes()
        with zipfile.ZipFile(io.BytesIO(docx_bytes), "r") as zf:
            names = set(zf.namelist())
            assert {"[Content_Types].xml", "_rels/.rels", "word/_rels/document.xml.rels", "word/styles.xml", "word/document.xml"}.issubset(names)
            doc_xml = zf.read("word/document.xml").decode("utf-8")
            ET.fromstring(doc_xml)
            assert "Dedicatoria" in doc_xml
            assert "(García &amp; Pérez, 2024)" in doc_xml or "(García & Pérez, 2024)" in doc_xml
            assert "https://doi.org/10.1000/jet.2024.001" in doc_xml

        # Validate PDF 1.4 header, EOF, and compressed text extraction
        pdf_bytes = by_fmt["pdf"].read_bytes()
        assert pdf_bytes.startswith(b"%PDF-1.4")
        assert b"%%EOF" in pdf_bytes[-64:]
        extracted_pdf = _extract_pdf_text_stdlib(pdf_bytes)
        assert "Inteligencia Artificial" in extracted_pdf
        assert "Referencias Bibliogr" in extracted_pdf
        assert "García" in extracted_pdf or "Garc" in extracted_pdf

        # Validate TXT & MD completeness
        txt_body = by_fmt["txt"].read_text(encoding="utf-8")
        md_body = by_fmt["md"].read_text(encoding="utf-8")
        for body in (txt_body, md_body):
            assert "Dedicatoria" in body
            assert "(García & Pérez, 2024)" in body
            assert "(López, 2023)" in body
            assert "(Chen et al., 2025)" in body
            assert "https://doi.org/10.1000/rie.2023.044" in body
    finally:
        rt.shutdown()


def test_open_workspace_document_safe_resolution_and_security(tmp_path: Path) -> None:
    repo = _isolated_repo(tmp_path)
    rt = build_runtime(repo, offline=True)
    try:
        docs_dir = repo / "data" / "workspace" / "documents"
        docs_dir.mkdir(parents=True, exist_ok=True)
        txt_file = docs_dir / "monografia_ia.txt"
        pdf_file = docs_dir / "monografia_ia.pdf"
        evil_bat = docs_dir / "evil.bat"
        txt_file.write_text("Contenido en TXT", encoding="utf-8")
        pdf_file.write_bytes(b"%PDF-1.4\n%%EOF\n")
        evil_bat.write_text("@echo off\n", encoding="utf-8")

        res_txt, _, _ = rt.executor.execute_step(
            task_id="open_txt",
            step_id="s1",
            correlation_id="test",
            tool_name="open_workspace_document",
            arguments={"path_or_query": "abre ese archivo en txt", "format_hint": "txt", "dry_run": True},
            mode=OperatingMode.OPERATOR,
        )
        assert res_txt.ok and res_txt.verified
        assert Path(res_txt.output["path"]).resolve() == txt_file.resolve()

        res_pdf, _, _ = rt.executor.execute_step(
            task_id="open_pdf",
            step_id="s1",
            correlation_id="test",
            tool_name="open_workspace_document",
            arguments={"path_or_query": "abre la monografía en pdf", "dry_run": True},
            mode=OperatingMode.OPERATOR,
        )
        assert res_pdf.ok and res_pdf.verified
        assert Path(res_pdf.output["path"]).resolve() == pdf_file.resolve()

        # Block executable extension and external sandbox escape
        res_bat, _, _ = rt.executor.execute_step(
            task_id="open_bat",
            step_id="s1",
            correlation_id="test",
            tool_name="open_workspace_document",
            arguments={"path_or_query": str(evil_bat), "dry_run": True},
            mode=OperatingMode.OPERATOR,
        )
        assert res_bat.output["ok"] is False

        res_escape, _, _ = rt.executor.execute_step(
            task_id="open_ext",
            step_id="s1",
            correlation_id="test",
            tool_name="open_workspace_document",
            arguments={"path_or_query": "C:/Windows/win.ini", "dry_run": True},
            mode=OperatingMode.OPERATOR,
        )
        assert res_escape.output["ok"] is False
    finally:
        rt.shutdown()


@pytest.mark.asyncio
async def test_planner_api_and_voice_dispatch_for_documents(tmp_path: Path) -> None:
    planner = LocalHeuristicPlannerProvider()

    steps_learn, ok_learn = planner._plan_clauses(
        "Aprende las reglas de la monografía: debe incluir portada, resumen y citas APA 7"
    )
    assert ok_learn and steps_learn[0]["tool_name"] == "learn_knowledge"

    steps_mono, ok_mono = planner._plan_clauses(
        "Escribe una monografía sobre computación cuántica en PDF con citas IEEE y ábrelo"
    )
    assert ok_mono and steps_mono[0]["tool_name"] == "generate_document"
    assert steps_mono[0]["arguments"]["doc_type"] == "monografia"
    assert steps_mono[0]["arguments"]["format"] == "pdf"
    assert steps_mono[0]["arguments"]["citation_style"] == "ieee"
    assert steps_mono[0]["arguments"]["open_after"] is True

    steps_art, ok_art = planner._plan_clauses(
        "Genera un artículo sobre bioética clínica en Word bajo normas Vancouver"
    )
    assert ok_art and steps_art[0]["tool_name"] == "generate_document"
    assert steps_art[0]["arguments"]["doc_type"] == "articulo"
    assert steps_art[0]["arguments"]["format"] == "docx"
    assert steps_art[0]["arguments"]["citation_style"] == "vancouver"

    steps_open, ok_open = planner._plan_clauses("Abre ese archivo en TXT")
    assert ok_open and steps_open[0]["tool_name"] == "open_workspace_document"
    assert steps_open[0]["arguments"]["format_hint"] == "txt"

    repo = _isolated_repo(tmp_path)
    rt = build_runtime(repo, offline=True)
    bridge = LiveVoiceBridge(rt, model="gemini-3.8-live")
    try:
        client = TestClient(create_api_app(rt))
        unauth = client.post("/v1/documents/generate", json={"topic": "Energías Renovables"})
        assert unauth.status_code == 401

        r_gen = client.post(
            "/v1/documents/generate",
            headers={"X-Jarvis-Token": rt.api_token},
            json={
                "topic": "Energías Renovables",
                "doc_type": "monografia",
                "formats": ["docx", "pdf"],
                "citation_style": "apa",
                "sources_override": _sample_verified_sources()[:2],
            },
        )
        assert r_gen.status_code == 200
        body = r_gen.json()
        assert body["ok"] is True
        assert body["real_sources_count"] == 2
        assert Path(body["primary_path"]).is_file()

        res_voice_gen = await bridge._run_voice_tool_body(
            "generate_document",
            {
                "topic": "Robótica Autónoma",
                "doc_type": "articulo",
                "format": "txt",
                "citation_style": "ieee",
                "sources_override": _sample_verified_sources()[:1],
            },
        )
        assert res_voice_gen["ok"] is True
        assert Path(res_voice_gen["primary_path"]).suffix.lower() == ".txt"

        res_voice_open = await bridge._run_voice_tool_body(
            "run_jarvis_tool",
            {
                "tool_name": "open_workspace_document",
                "arguments": {"path_or_query": "robotica en txt", "format_hint": "txt", "dry_run": True},
            },
        )
        assert res_voice_open["ok"] is True
        assert res_voice_open["extension"] == ".txt"
    finally:
        bridge.stop()
        rt.shutdown()
