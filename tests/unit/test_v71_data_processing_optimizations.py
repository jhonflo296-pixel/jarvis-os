from __future__ import annotations

import csv
import random
from pathlib import Path

from jarvis.core.contracts import MemoryRecord
from jarvis.intelligence.cognitive_engine import CognitiveReasoningEngine
from jarvis.intelligence.data_analytics import analyze_dataset_core
from jarvis.intelligence.realtime_adaptation import ProactiveAnticipationCoordinator
from jarvis.memory.indexing import fold_accents, local_hash_embedding, tokenize_normalized
from jarvis.memory.ingestion import RagIngestionPipeline
from jarvis.memory.retrieval import HybridRagRetriever
from jarvis.memory.store import SQLiteMemoryStore
from jarvis.security.sandbox import PathSandbox


def test_accent_folding_embeddings_and_rag_cache_invalidation(tmp_path: Path) -> None:
    assert fold_accents("Optimización Rápida Ñoño") == "optimizacion rapida nono"
    assert "optimizacion" in tokenize_normalized("La optimización de la memoria")
    assert "de" not in tokenize_normalized("La optimización de la memoria")
    assert local_hash_embedding("optimización de memoria") == local_hash_embedding("optimizacion memoria")

    ws = tmp_path / "ws"
    ws.mkdir()
    store = SQLiteMemoryStore(tmp_path / "rag_opt.db")
    try:
        ing = RagIngestionPipeline(store, PathSandbox(allowed_roots=[ws]))
        ret = HybridRagRetriever(store)

        f1 = ws / "nota_tecnica.md"
        f1.write_text(
            "Guía de optimización estadística para búsqueda vectorial y fusión RRF.",
            encoding="utf-8",
        )
        f2 = ws / "ruido.md"
        f2.write_text("Calendario semanal de mantenimiento general de oficina.", encoding="utf-8")
        assert ing.ingest_file(f1)["ok"]
        assert ing.ingest_file(f2)["ok"]

        r1 = ret.search("optimizacion estadistica busqueda vectorial", top_k=2)
        assert r1["insufficient_evidence"] is False
        assert r1["hits"][0]["path"] == str(f1.resolve())
        assert r1["hits"][0]["token_coverage"] >= 0.75

        # Cached repeat returns identical top hit without mutation bleed
        r1_cached = ret.search("optimizacion estadistica busqueda vectorial", top_k=2)
        assert r1_cached["hits"][0]["chunk_id"] == r1["hits"][0]["chunk_id"]

        # Updating the document MUST invalidate matrix + query caches immediately
        f1.write_text("Manual actualizado sobre arquitectura cuántica experimental.", encoding="utf-8")
        assert ing.ingest_file(f1)["version"] == 2
        r_after = ret.search("optimizacion estadistica busqueda vectorial", top_k=2)
        assert all("fusión RRF" not in h["text"] for h in r_after["hits"])
    finally:
        store.close()


def test_sqlite_memory_query_handles_accents_and_non_contiguous_tokens(tmp_path: Path) -> None:
    store = SQLiteMemoryStore(tmp_path / "mem_opt.db")
    try:
        store.put_memory(MemoryRecord(layer="semantic", key="cafe_favorito", content="Le encanta el café espresso doble por la mañana"))
        store.put_memory(MemoryRecord(layer="semantic", key="regla_trading", content="Usar stop loss dinámico del 2% en operaciones cripto"))
        store.put_memory(MemoryRecord(layer="semantic", key="nota_general", content="Revisar calendario del lunes"))

        res1 = store.query_memory("cafe espresso mañana", limit=3)
        assert len(res1) >= 1
        assert res1[0].key == "cafe_favorito"

        res2 = store.query_memory("stop loss dinamico cripto", limit=3)
        assert len(res2) >= 1
        assert res2[0].key == "regla_trading"
    finally:
        store.close()


def test_data_analytics_columnar_gcv_ridge_and_exact_ols_slope(tmp_path: Path) -> None:
    csv_p = tmp_path / "metrics.csv"
    rng = random.Random(123)
    with csv_p.open("w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(["region", "x_signal", "x_collinear", "target_y"])
        for i in range(600):
            x = float(i) * 0.5 + rng.gauss(0.0, 0.2)
            xc = x * 0.99 + rng.gauss(0.0, 0.05)
            y = 3.0 * x + 10.0 + rng.gauss(0.0, 1.5)
            w.writerow(["norte" if i % 2 == 0 else "sur", f"{x:.4f}", f"{xc:.4f}", f"{y:.4f}"])

    out = analyze_dataset_core(csv_p, target_column="target_y")
    assert out["ok"] is True
    assert out["rows_analyzed"] == 600
    assert abs(out["numeric_stats"]["x_signal"]["trend_slope"] - 0.5) < 0.02
    assert out["categorical_stats"]["region"]["unique_count"] == 2
    reg = out["regression_model"]
    assert reg["r2_score"] > 0.99
    assert reg["ridge_alpha"] in (1e-3, 1e-2, 1e-1, 1.0, 10.0)


def test_vectorized_monte_carlo_and_bayesian_proactive_suggestions() -> None:
    cog = CognitiveReasoningEngine()
    risks = [
        {"name": "timeout", "probability": 0.25, "impact_pct": -15.0, "cost_delta": 4.0},
        {"name": "schema_drift", "probability": 0.10, "impact_pct": -25.0, "cost_delta": 9.0},
    ]
    sim_a = cog.simulate_scenario("migracion", {"score": 90.0}, risks, trials=1000, seed=7)
    sim_b = cog.simulate_scenario("migracion", {"score": 90.0}, risks, trials=1000, seed=7)
    assert sim_a == sim_b
    assert sim_a["p10_downside"] <= sim_a["p50_median"] <= sim_a["p90_upside"]
    assert 0.0 <= sim_a["risk_score_0_100"] <= 100.0

    coord = ProactiveAnticipationCoordinator()
    ctx = {"active_app": "Code.exe", "active_title": "análisis.py", "recent_goals": ["revisión de código"]}
    first = coord.evaluate(ctx, cooldown_s=0.0)
    assert first["proposals"][0]["id"] == "prop_dev_tests"
    assert all(0.0 < p["relevance_score"] <= 1.0 and 0.0 < p["confidence"] <= 1.0 for p in first["proposals"])

    # Repeated user feedback adapts suggestion ranking without auto-executing anything
    for _ in range(5):
        coord.record_proposal_feedback("prop_dev_tests", accepted=False)
        coord.record_proposal_feedback("prop_browser_audit", accepted=True)
    second = coord.evaluate(ctx, cooldown_s=0.0)
    assert second["proposals"][0]["id"] == "prop_browser_audit"
    assert second["proposals"][0]["authorized"] is False
    assert second["proposals"][0]["auto_execute"] is False
    assert coord.stats()["feedback_tracked"] == 2
