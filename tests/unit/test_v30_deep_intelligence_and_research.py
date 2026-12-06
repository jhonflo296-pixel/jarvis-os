from __future__ import annotations

import csv
import math
import os
import shutil
import zlib
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient

from jarvis.api.routes import create_api_app
from jarvis.app import build_runtime
from jarvis.core.contracts import OperatingMode, TaskStatus, UserRequest
from jarvis.intelligence.quant_forecaster import compute_institutional_quant_forecast


def _build_temp_runtime(tmp_path: Path, name: str = "jarvis_v30_repo") -> tuple[Path, Any]:  # type: ignore[name-defined]
    repo_src = Path(__file__).resolve().parents[2]
    tmp_repo = tmp_path / name
    tmp_repo.mkdir(parents=True, exist_ok=True)
    shutil.copytree(repo_src / "configs", tmp_repo / "configs")
    os.environ["QT_QPA_PLATFORM"] = "offscreen"
    return tmp_repo, build_runtime(tmp_repo, offline=True)


def test_deep_world_model_causal_graph_and_deep_self_learning(tmp_path: Path) -> None:
    tmp_repo, rt = _build_temp_runtime(tmp_path, "v30_world")
    try:
        assert len(rt.registry.list_specs()) >= 66

        # 1st-order & 2nd-order causal chain injection via deep_self_learn
        r1, _, _ = rt.executor.execute_step(
            task_id="t_dl1",
            step_id="s1",
            correlation_id="c_dl",
            tool_name="deep_self_learn",
            arguments={
                "topic": "Liquidez y Volatilidad",
                "experience_or_text": (
                    "Cuando la liquidez bancaria cae, aumenta la volatilidad de tasas. "
                    "Paso 1: monitorear spreads de crédito. Luego ajustar tamaño Half-Kelly."
                ),
                "domain": "finanzas",
                "create_skill": True,
            },
            mode=OperatingMode.OPERATOR,
        )
        assert r1.ok and r1.verified
        assert r1.output["total_graph_edges"] >= 1
        assert r1.output["rag_persisted"] is True
        assert r1.output["skill_created"] is True
        assert r1.output["counterfactual_check"].startswith("Contrafactual:")

        r2, _, _ = rt.executor.execute_step(
            task_id="t_dl2",
            step_id="s1",
            correlation_id="c_dl",
            tool_name="deep_self_learn",
            arguments={
                "topic": "Efecto de volatilidad de tasas",
                "experience_or_text": "La volatilidad de tasas reduce los múltiplos de acciones tecnológicas.",
                "domain": "finanzas",
            },
            mode=OperatingMode.OPERATOR,
        )
        assert r2.ok and r2.output["total_graph_edges"] >= 2

        # Deep multi-order reasoning + human context
        rr, _, _ = rt.executor.execute_step(
            task_id="t_dr",
            step_id="s1",
            correlation_id="c_dl",
            tool_name="deep_reason_world_model",
            arguments={
                "problem_or_question": "¿Cómo impacta si la liquidez bancaria cae en tecnología?",
                "domain": "finanzas",
                "constraints": ["No exceder 1.5% de riesgo por operación"],
                "use_cloud_synthesis": False,
            },
            mode=OperatingMode.OPERATOR,
        )
        assert rr.ok and rr.verified
        chains = rr.output["causal_chains"]
        assert len(chains["first_order_effects"]) >= 1
        assert "human_and_social_context" in rr.output
        assert "dialectical_synthesis" in rr.output
        assert 50 <= rr.output["confidence_pct"] <= 95

        # Reload runtime from disk -> world_model_graph.json persists across restarts
        rt.shutdown()
        rt2 = build_runtime(tmp_repo, offline=True)
        try:
            assert len(rt2.world_model.compact_prompt_summary(limit=5)) >= 1
        finally:
            rt2.shutdown()
    except Exception:
        rt.shutdown()
        raise


def test_quant_forecaster_hurst_ewma_cvar_kelly_and_scenarios(tmp_path: Path) -> None:
    # Deterministic persistent uptrend series (120 daily closes)
    closes = []
    px = 100.0
    for i in range(120):
        px *= 1.003 + 0.004 * math.sin(i * 0.25)
        closes.append(round(px, 4))
    highs = [round(c * 1.015, 4) for c in closes]
    lows = [round(c * 0.988, 4) for c in closes]

    q_res = compute_institutional_quant_forecast(
        "NVDA",
        closes,
        highs,
        lows,
        horizon_days=21,
        capital_usd=10000.0,
        risk_percent=1.5,
    )
    assert q_res["ok"] is True
    assert 0.1 <= q_res["hurst_exponent"] <= 0.92
    assert q_res["tail_risk"]["cvar_95_pct"] <= q_res["tail_risk"]["var_95_pct"]
    assert q_res["tail_risk"]["cvar_99_pct"] <= q_res["tail_risk"]["cvar_95_pct"]
    assert 0.0 <= q_res["position_plan"]["half_kelly_pct"] <= 25.0
    assert 0.0 <= q_res["position_plan"]["recommended_position_usd"] <= 2500.0
    assert set(q_res["scenarios"].keys()) == {
        "bull_breakout_p85",
        "base_trajectory_p50",
        "range_consolidation",
        "tail_stress_cvar95",
    }

    # Tool invocation with optional PaperTrading execution
    _tmp_repo, rt = _build_temp_runtime(tmp_path, "v30_quant")
    try:
        rt.paper_trading.reset(10000.0)
        res, _, _ = rt.executor.execute_step(
            task_id="t_q",
            step_id="s1",
            correlation_id="c_q",
            tool_name="forecast_market_regime_and_risk",
            arguments={
                "symbol": "NVDA",
                "closes_1d": closes,
                "highs_1d": highs,
                "lows_1d": lows,
                "horizon_days": 21,
                "auto_execute_paper": False,
            },
            mode=OperatingMode.OPERATOR,
        )
        assert res.ok and res.verified
        assert res.output["symbol"] == "NVDA"
    finally:
        rt.shutdown()


def test_large_scale_complex_dataset_analytics_streaming_outliers_and_ols(tmp_path: Path) -> None:
    tmp_repo, rt = _build_temp_runtime(tmp_path, "v30_data")
    try:
        ws = tmp_repo / "data" / "workspace"
        ws.mkdir(parents=True, exist_ok=True)
        csv_path = ws / "telemetria_masiva.csv"
        report_path = ws / "informe_datos.md"

        # Generate 5,000 synthetic rows with strong linear driver x -> target + injected outliers
        with csv_path.open("w", encoding="utf-8", newline="") as fh:
            w = csv.writer(fh)
            w.writerow(["region", "x_inversion", "z_costo", "y_retorno"])
            for i in range(5000):
                x = float(i % 100) + (i / 1000.0)
                z = (i % 7) * 0.5
                y = 2.5 * x - 0.8 * z + 10.0
                if i in (250, 2500):
                    y += 5000.0  # severe outlier
                w.writerow(["LATAM" if i % 2 == 0 else "EU", round(x, 3), round(z, 3), round(y, 3)])

        res, _, _ = rt.executor.execute_step(
            task_id="t_da",
            step_id="s1",
            correlation_id="c_da",
            tool_name="analyze_complex_dataset",
            arguments={
                "file_path": str(csv_path),
                "target_column": "y_retorno",
                "export_report_path": str(report_path),
            },
            mode=OperatingMode.OPERATOR,
        )
        assert res.ok and res.verified
        out = res.output
        assert out["rows_analyzed"] == 5000
        assert "y_retorno" in out["outliers"] and out["outliers"]["y_retorno"]["count"] >= 2
        assert out["regression_model"]["target"] == "y_retorno"
        assert out["regression_model"]["top_drivers"][0]["feature"] == "x_inversion"
        assert report_path.exists() and "informe" in report_path.read_text(encoding="utf-8").lower()

        # Sandbox traversal check -> blocked as R3
        r_blk, _, _ = rt.executor.execute_step(
            task_id="t_da_blk",
            step_id="s1",
            correlation_id="c_da",
            tool_name="analyze_complex_dataset",
            arguments={"file_path": "C:/Windows/System32/drivers/etc/hosts"},
            mode=OperatingMode.OPERATOR,
        )
        assert not r_blk.ok
    finally:
        rt.shutdown()


def test_scientific_research_corpus_synthesis_latex_pdf_and_online_mock(tmp_path: Path) -> None:
    tmp_repo, rt = _build_temp_runtime(tmp_path, "v30_sci")
    try:
        ws = tmp_repo / "data" / "workspace"
        ws.mkdir(parents=True, exist_ok=True)
        tex_path = ws / "paper_riesgo.tex"
        tex_path.write_text(
            "\\section{Abstract}\n"
            "El modelado mediante simulación Monte Carlo con estimador EWMA $\\sigma_t^2 = \\lambda \\sigma_{t-1}^2 + (1-\\lambda) r_{t-1}^2$ "
            "demuestra una reducción del error de cola en 28% respecto a Gaussianas simples (p < 0.01).\n"
            "Limitación: sensibilidad en ventanas cortas ante cambios bruscos de liquidez.\n",
            encoding="utf-8",
        )
        # Synthetic minimal PDF with zlib /FlateDecode stream containing (Tj) text
        pdf_path = ws / "nota_tecnica.pdf"
        compressed = zlib.compress(b"BT (Adaptive Hurst scaling achieves superior tail robustness) Tj ET")
        pdf_path.write_bytes(b"%PDF-1.4\n1 0 obj\n<< /Length " + str(len(compressed)).encode("ascii") + b" >>\nstream\n" + compressed + b"\nendstream\nendobj\n%%EOF")

        export_md = ws / "sintesis_cientifica.md"
        res, _, _ = rt.executor.execute_step(
            task_id="t_sci",
            step_id="s1",
            correlation_id="c_sci",
            tool_name="synthesize_scientific_research",
            arguments={
                "query_or_topic": "Tail Risk Monte Carlo EWMA Hurst",
                "local_paths": [str(tex_path), str(pdf_path)],
                "include_online": True,
                "save_to_rag": True,
                "export_path": str(export_md),
                "online_papers_override": [
                    {
                        "source_id": "2501.01234",
                        "title": "Regime-Switching Tail Risk in Algorithmic Finance",
                        "authors": "A. Turing, E. Noether",
                        "year": "2025",
                        "origin": "arXiv",
                        "url": "https://arxiv.org/abs/2501.01234",
                        "text": "Empirical results show that block-bootstrap Monte Carlo reduces CVaR underestimation significantly.",
                        "equations": ["$$CVaR_\\alpha = E[L | L \\ge VaR_\\alpha]$$"],
                    }
                ],
            },
            mode=OperatingMode.OPERATOR,
        )
        assert res.ok and res.verified
        out = res.output
        assert out["sources_analyzed"] == 3
        assert len(out["equations_and_models"]) >= 2
        assert len(out["bibliography"]) == 3
        assert any("[1]" in b for b in out["bibliography"])
        assert out["saved_to_rag"] is True
        assert export_md.exists()
        assert rt.learning.recall("Monte Carlo")["count"] >= 1
    finally:
        rt.shutdown()


def test_complex_problem_solver_workflow_pipeline_scheduler_and_specialists(tmp_path: Path) -> None:
    tmp_repo, rt = _build_temp_runtime(tmp_path, "v30_sys")
    try:
        ws = tmp_repo / "data" / "workspace"
        ws.mkdir(parents=True, exist_ok=True)
        report_md = ws / "plan_arquitectura.md"

        # Execute multi-step verified pipeline + recurring schedule + skill crystallization
        res, _, _ = rt.executor.execute_step(
            task_id="t_sys",
            step_id="s1",
            correlation_id="c_sys",
            tool_name="solve_and_automate_complex_workflow",
            arguments={
                "goal": "Automatizar auditoría continua de hardware y modelo causal",
                "constraints": ["Mantener latencia < 500 ms", "Sin llamadas destructivas"],
                "pipeline_steps": [
                    {"tool_name": "get_hardware_telemetry", "arguments": {}},
                    {
                        "tool_name": "deep_self_learn",
                        "arguments": {
                            "topic": "Salud RAM en pipelines",
                            "experience_or_text": "Si RAM supera 90% entonces reducir workers concurrentes.",
                            "domain": "sistemas",
                        },
                    },
                ],
                "schedule_name": "auditoria_sistemas_v3",
                "schedule_interval_minutes": 30,
                "output_report_path": str(report_md),
                "crystallize_skill": True,
            },
            mode=OperatingMode.OPERATOR,
        )
        assert res.ok and res.verified
        out = res.output
        assert out["pipeline_executed_count"] == 2
        assert all(p["ok"] and p["verified"] for p in out["pipeline_results"])
        assert out["scheduled_job_id"] is not None
        assert out["skill_created"] is True
        assert report_md.exists()

        # Verify bounded specialists (`quant`, `data_science`, `research`)
        for role in ("quant", "data_science", "research"):
            assert role in rt.supervisor.specialists
        d_res, _, _ = rt.supervisor.delegate_action(
            role="research",
            task_id="t_del_res",
            step_id="s1",
            correlation_id="c_sys",
            tool_name="deep_reason_world_model",
            arguments={"problem_or_question": "Impacto de reducir workers cuando sube RAM", "use_cloud_synthesis": False},
            mode=OperatingMode.OPERATOR,
        )
        assert d_res.ok and d_res.verified
    finally:
        rt.shutdown()


def test_v30_fast_path_api_endpoints_and_ui_controls(tmp_path: Path) -> None:
    tmp_repo, rt = _build_temp_runtime(tmp_path, "v30_api_ui")
    from PySide6.QtWidgets import QApplication

    from jarvis.ui.desktop import JarvisMainWindow

    _app = QApplication.instance() or QApplication([])
    try:
        # 1. Deterministic offline Fast-Path missions
        t_learn = rt.orchestrator.run_mission(
            UserRequest(text="Autoaprendizaje profundo: Si el ancho de banda cae entonces activar compresión adaptativa")
        )
        assert t_learn.status == TaskStatus.SUCCEEDED
        assert "Autoaprendizaje profundo" in t_learn.response_text

        t_reason = rt.orchestrator.run_mission(
            UserRequest(text="Razona a fondo qué pasa si sube la latencia y baja la compresión")
        )
        assert t_reason.status == TaskStatus.SUCCEEDED
        assert "Razonamiento" in t_reason.response_text

        # 2. API endpoints
        client = TestClient(create_api_app(rt))
        headers = {"X-Jarvis-Token": rt.api_token}

        r_dl = client.post(
            "/v1/intelligence/deep-learn",
            headers=headers,
            json={"topic": "Compresión adaptativa", "experience_or_text": "Compresión alta reduce uso de red", "domain": "redes"},
        )
        assert r_dl.status_code == 200 and r_dl.json()["ok"] is True

        r_rs = client.post(
            "/v1/intelligence/reason",
            headers=headers,
            json={"problem_or_question": "¿Qué efecto tiene la compresión en red saturada?", "domain": "redes", "use_cloud_synthesis": False},
        )
        assert r_rs.status_code == 200 and r_rs.json()["ok"] is True

        r_wf = client.post(
            "/v1/workflows/solve-automate",
            headers=headers,
            json={"goal": "Optimizar pipeline local", "crystallize_skill": False},
        )
        assert r_wf.status_code == 200 and r_wf.json()["ok"] is True

        # 3. Desktop UI keeps 8 tabs and exposes v3.0 handlers cleanly
        win = JarvisMainWindow(rt)
        try:
            assert win.tabs.count() == 8
            win.learn_topic_in.setText("Regla UI")
            win.learn_text_in.setText("Si hay ruido en datos entonces aplicar filtro MAD robusto")
            win._deep_learn_from_ui()
            assert len(rt.world_model.compact_prompt_summary(limit=5)) >= 1
        finally:
            win.close_cleanly()
    finally:
        rt.shutdown()
