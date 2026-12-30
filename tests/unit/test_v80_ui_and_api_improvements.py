from __future__ import annotations

import ast
import math
import os
import shutil
import sys
import time
from pathlib import Path

from fastapi.testclient import TestClient
from PySide6.QtWidgets import QApplication

from jarvis.api.authentication import extract_supplied_token, is_allowed_local_origin
from jarvis.api.routes import create_api_app
from jarvis.app import build_runtime
from jarvis.ui.agent_cursor import JarvisAgentCursorWidget
from jarvis.ui.desktop import JarvisMainWindow
from jarvis.ui.indicator import DesktopIndicatorWidget
from jarvis.ui.minimal_orb import MinimalistOrbWidget


def _isolated_repo(tmp_path: Path, name: str = "jarvis_v80") -> Path:
    repo_src = Path(__file__).resolve().parents[2]
    tmp_repo = tmp_path / name
    tmp_repo.mkdir(parents=True, exist_ok=True)
    shutil.copytree(repo_src / "configs", tmp_repo / "configs")
    return tmp_repo


def _seed_sample_module(repo_root: Path) -> tuple[Path, Path]:
    mod_path = repo_root / "src" / "jarvis" / "tools" / "sample_ui_calc.py"
    mod_path.parent.mkdir(parents=True, exist_ok=True)
    # A real package must win over any existing jarvis on the parent PYTHONPATH.
    (mod_path.parent.parent / "__init__.py").touch()
    (mod_path.parent / "__init__.py").touch()
    mod_path.write_text(
        "def compute_sum(a: int, b: int) -> int:\n"
        "    return a + b\n",
        encoding="utf-8",
    )
    test_path = repo_root / "tests" / "unit" / "test_sample_ui_calc.py"
    test_path.parent.mkdir(parents=True, exist_ok=True)
    test_path.write_text(
        "from jarvis.tools.sample_ui_calc import compute_sum\n\n"
        "def test_compute_sum() -> None:\n"
        "    assert compute_sum(4, 6) == 10\n",
        encoding="utf-8",
    )
    return mod_path, test_path


def test_desktop_ui_and_routes_modularity_ast_checks() -> None:
    repo_root = Path(__file__).resolve().parents[2]

    desktop_tree = ast.parse((repo_root / "src" / "jarvis" / "ui" / "desktop.py").read_text(encoding="utf-8"))
    main_win_cls = next(
        n for n in ast.walk(desktop_tree) if isinstance(n, ast.ClassDef) and n.name == "JarvisMainWindow"
    )
    methods = [n for n in main_win_cls.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))]
    init_fn = next(m for m in methods if m.name == "__init__")
    assert (init_fn.end_lineno - init_fn.lineno) < 40
    # Ensure duplicate _run_quant_forecast_from_ui definitions were removed
    assert sum(1 for m in methods if m.name == "_run_quant_forecast_from_ui") == 1
    for expected_builder in (
        "_build_top_bar",
        "_build_mission_tab",
        "_build_approvals_tab",
        "_build_telemetry_tab",
        "_build_memory_and_learning_tab",
        "_build_self_improve_panel",
        "_build_audit_tab",
        "_build_permissions_tab",
        "_build_trading_tab",
        "_build_ecosystem_tab",
    ):
        assert any(m.name == expected_builder for m in methods), f"Falta constructor modular {expected_builder}"

    routes_tree = ast.parse((repo_root / "src" / "jarvis" / "api" / "routes.py").read_text(encoding="utf-8"))
    top_funcs = [n for n in routes_tree.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))]
    create_fn = next(f for f in top_funcs if f.name == "create_api_app")
    assert (create_fn.end_lineno - create_fn.lineno) < 35
    assert any(f.name == "_execute_api_tool" for f in top_funcs)
    assert any(f.name == "_execute_api_tool_async" for f in top_funcs)


def test_desktop_ui_preserves_tabs_widgets_and_releases_timers_on_close(tmp_path: Path) -> None:
    os.environ["QT_QPA_PLATFORM"] = "offscreen"
    app = QApplication.instance() or QApplication([])
    rt = build_runtime(_isolated_repo(tmp_path, "v80_ui_tabs"), offline=True)
    try:
        win = JarvisMainWindow(rt)
        assert win.tabs.count() == 8

        # Legacy widget contract preserved
        for attr in (
            "chat_log",
            "evidence_box",
            "prompt_input",
            "apr_list",
            "tel_view",
            "mem_search",
            "learn_topic_in",
            "learn_text_in",
            "mem_list",
            "aud_view",
            "_tab_perm",
            "perm_tool_combo",
            "perm_app_input",
            "perm_view",
            "trd_symbol",
            "trd_view",
            "meet_link_in",
            "eco_view",
            "compact_orb",
            "agent_cursor",
            "tray",
        ):
            assert hasattr(win, attr), f"Falta atributo legado {attr}"

        # New Supervised Self-Improvement & Continuous Learning controls
        assert "Automejora Supervisada" in win.si_group.title()
        assert win.btn_si_cycle.text() == "Ejecutar ciclo de aprendizaje"
        assert win.btn_si_apply.text() == "Aprobar y Aplicar"
        assert win.btn_si_reject.text() == "Rechazar"
        assert win.btn_si_rollback.text() == "Revertir último cambio"

        # Closing window in offscreen mode must stop every Qt timer and unsubscribe bus handlers
        win.close()
        app.processEvents()
        assert win._voice_timer.isActive() is False
        assert win._voice_sub_id is None
        assert win._voice_out_sub_id is None
        assert win._si_sub_id is None
        assert win.compact_orb._timer.isActive() is False
        assert win.agent_cursor._timer.isActive() is False
        if win.indicator is not None:
            assert win.indicator._timer.isActive() is False
    finally:
        rt.shutdown()


def test_desktop_ui_self_improve_panel_non_blocking_apply_rollback_and_reject(tmp_path: Path) -> None:
    os.environ["QT_QPA_PLATFORM"] = "offscreen"
    app = QApplication.instance() or QApplication([])
    tmp_repo = _isolated_repo(tmp_path, "v80_ui_si")
    mod_path, test_path = _seed_sample_module(tmp_repo)
    orig_bytes = mod_path.read_bytes()

    rt = build_runtime(tmp_repo, offline=True)
    win = JarvisMainWindow(rt)
    try:
        # 1. Propose concrete patch -> event bus + refresh shows item and unified diff preview
        prop = rt.self_improver.propose_upgrade(
            target_file="src/jarvis/tools/sample_ui_calc.py",
            improvement_goal="Coerción explícita a int en compute_sum",
            patch_target="    return a + b",
            patch_replacement="    return int(a) + int(b)",
        )
        assert prop["ok"] is True
        pid = prop["proposal_id"]

        win._poll_voice_events()
        assert win.si_proposals_list.count() >= 1
        assert pid in win.si_diff_preview.toPlainText()
        assert "-    return a + b" in win.si_diff_preview.toPlainText()
        assert "+    return int(a) + int(b)" in win.si_diff_preview.toPlainText()

        # 2. "Ejecutar ciclo de aprendizaje" runs off the UI thread (non-blocking)
        t0 = time.perf_counter()
        win._run_self_improve_cycle_from_ui(async_mode=True)
        assert (time.perf_counter() - t0) < 0.15
        assert win.wait_for_pending_background_tasks(timeout_s=10.0) is True
        assert "Ciclo completado" in win.si_status_lbl.text()
        assert win.btn_si_cycle.isEnabled() is True

        # 3. "Aprobar y Aplicar" runs off the UI thread, verifies via pytest, applies patch
        t1 = time.perf_counter()
        win._approve_and_apply_selected_proposal(
            run_tests=True,
            test_command=[sys.executable, "-m", "pytest", "-q", str(test_path)],
            async_mode=True,
        )
        assert (time.perf_counter() - t1) < 0.15
        assert win.wait_for_pending_background_tasks(timeout_s=20.0) is True
        assert "aplicada y verificada" in win.si_status_lbl.text()
        assert "return int(a) + int(b)" in mod_path.read_text(encoding="utf-8")

        # 4. "Revertir último cambio" restores exact original bytes non-blockingly
        win._rollback_last_self_improve(async_mode=True)
        assert win.wait_for_pending_background_tasks(timeout_s=10.0) is True
        assert "revertido" in win.si_status_lbl.text().lower()
        assert mod_path.read_bytes() == orig_bytes

        # 5. "Rechazar" discards a second pending proposal cleanly without touching file
        prop2 = rt.self_improver.propose_upgrade(
            target_file="src/jarvis/tools/sample_ui_calc.py",
            improvement_goal="Propuesta descartable desde UI",
            patch_target="    return a + b",
            patch_replacement="    return (a + b)",
        )
        assert prop2["ok"] is True
        pid2 = prop2["proposal_id"]
        win._refresh_self_improve_proposals(select_proposal_id=pid2)
        win._reject_selected_proposal(async_mode=True)
        assert win.wait_for_pending_background_tasks(timeout_s=10.0) is True
        assert "rechazada" in win.si_status_lbl.text().lower()
        assert mod_path.read_bytes() == orig_bytes
    finally:
        win.close()
        app.processEvents()
        rt.shutdown()


def test_orb_indicator_and_agent_cursor_zero_timer_leaks_and_throttling(
    tmp_path: Path,
    monkeypatch,
) -> None:
    os.environ["QT_QPA_PLATFORM"] = "offscreen"
    app = QApplication.instance() or QApplication([])
    rt = build_runtime(_isolated_repo(tmp_path, "v80_overlays"), offline=True)

    monkeypatch.setenv("JARVIS_INDICATOR_WIDTH", "invalid_number")
    orb = MinimalistOrbWidget(rt, on_expand=lambda: None)
    ind = DesktopIndicatorWidget(rt)
    cur = JarvisAgentCursorWidget(rt)

    try:
        # 1. MinimalistOrbWidget: strict IDLE/ACTIVE tick contracts + zero wakeups while hidden
        assert MinimalistOrbWidget.IDLE_TICK_MS == 85
        assert MinimalistOrbWidget.ACTIVE_TICK_MS == 50
        assert orb._timer.isActive() is False

        orb.show()
        assert orb._timer.isActive() is True
        assert orb._cur_interval_ms == MinimalistOrbWidget.IDLE_TICK_MS

        rt.voice.gate.is_speaking = True
        rt.voice.gate.output_level = 0.75
        orb._tick()
        assert orb._cur_interval_ms == MinimalistOrbWidget.ACTIVE_TICK_MS
        assert orb._smooth_energy > 0.0

        # Phase remains seamlessly bounded over long uptime
        orb.phase = math.tau * 450.0 - 0.01
        orb._tick()
        assert 0.0 <= orb.phase < math.tau * 450.0

        rt.voice.gate.is_speaking = False
        orb._tick()
        assert orb._cur_interval_ms == MinimalistOrbWidget.IDLE_TICK_MS

        orb.hide()
        assert orb._timer.isActive() is False

        # 2. DesktopIndicatorWidget: safe width fallback, adaptive interval, zero wakeups while hidden
        assert ind.width() == 320
        assert ind.TICK_MS >= 50
        assert ind.SEGMENTS <= 48
        assert ind._timer.isActive() is False

        ind.show()
        assert ind._timer.isActive() is True
        ind._tick()
        assert ind._cur_interval_ms == DesktopIndicatorWidget.IDLE_TICK_MS

        rt.event_bus.publish("agent.thinking", {"active": True})
        ind._tick()
        assert ind._cur_interval_ms == DesktopIndicatorWidget.ACTIVE_TICK_MS

        rt.event_bus.publish("agent.thinking", {"active": False})
        ind._tick()
        assert ind._cur_interval_ms == DesktopIndicatorWidget.IDLE_TICK_MS

        ind.hide()
        assert ind._timer.isActive() is False

        # 3. JarvisAgentCursorWidget: zero 40Hz idle timer when hidden, NaN guard, auto-hide stops timer
        assert cur._timer.isActive() is False
        rt.event_bus.publish("agent.cursor", {"state": "move", "x": float("nan"), "y": 200})
        cur.process_pending_events()
        assert math.isfinite(cur._target_x)

        rt.event_bus.publish("agent.cursor", {"state": "click", "x": 420, "y": 310, "label": "Confirmar"})
        cur.process_pending_events()
        assert cur.isVisible() is True
        assert cur._timer.isActive() is True
        assert cur._cur_interval_ms == JarvisAgentCursorWidget.ACTIVE_TICK_MS

        # Stationary cursor steps down to IDLE_TICK_MS, then auto-hides after AUTO_HIDE_IDLE_S
        cur._cur_x, cur._cur_y = cur._target_x, cur._target_y
        cur._ripple_until = 0.0
        cur._tick()
        assert cur._cur_interval_ms == JarvisAgentCursorWidget.IDLE_TICK_MS

        cur._last_active_ts = time.monotonic() - (JarvisAgentCursorWidget.AUTO_HIDE_IDLE_S + 1.0)
        cur._tick()
        assert cur.isVisible() is False
        assert cur._timer.isActive() is False

        # 4. Double-close idempotency & zero dangling subscriptions
        orb.close()
        orb.close()
        ind.close()
        ind.close()
        cur.close()
        cur.close()
        app.processEvents()
        assert orb._think_sub_id is None and orb._timer.isActive() is False
        assert ind._sub_id is None and ind._think_sub_id is None and ind._timer.isActive() is False
        assert cur._sub_id is None and cur._timer.isActive() is False
    finally:
        orb.close()
        ind.close()
        cur.close()
        rt.shutdown()


def test_api_auth_origin_hardening_and_health_diagnostics(tmp_path: Path) -> None:
    # Unit checks for origin & token parsing helpers
    assert is_allowed_local_origin("") is True
    assert is_allowed_local_origin("http://127.0.0.1:8765") is True
    assert is_allowed_local_origin("http://localhost:3000") is True
    assert is_allowed_local_origin("HTTP://LOCALHOST:5173") is True
    assert is_allowed_local_origin("https://evil.example.com") is False
    assert is_allowed_local_origin("http://localhost:80@evil.com") is False
    assert is_allowed_local_origin("http://127.0.0.1@evil.com") is False
    assert is_allowed_local_origin("http://127.0.0.1:abc") is False
    assert is_allowed_local_origin("http://localhost/path") is False
    assert is_allowed_local_origin("http://127.0.0.1.evil.com") is False
    assert is_allowed_local_origin("null") is False
    assert extract_supplied_token("  tok123  ", None) == "tok123"
    assert extract_supplied_token(None, "Bearer   tok456  ") == "tok456"

    rt = build_runtime(_isolated_repo(tmp_path, "v80_api_auth"), offline=True)
    try:
        client = TestClient(create_api_app(rt))
        bearer = {"Authorization": f"Bearer {rt.api_token}"}

        # Auth required
        assert client.get("/v1/health").status_code == 401
        assert client.get("/v1/health", headers={"Authorization": "Bearer wrong-token"}).status_code == 401

        # Origin bypass attempts strictly blocked with 403
        for bad_origin in (
            "https://evil.example.com",
            "http://localhost:80@evil.com",
            "http://127.0.0.1:badport",
            "http://localhost/evil",
            "null",
        ):
            r_bad = client.get("/v1/health", headers={**bearer, "Origin": bad_origin})
            assert r_bad.status_code == 403, f"Origen malicioso no bloqueado: {bad_origin}"

        # Allowed loopback origin + Bearer token succeeds with enriched /v1/health diagnostics
        r_ok = client.get("/v1/health", headers={**bearer, "Origin": "http://localhost:5173"})
        assert r_ok.status_code == 200
        body = r_ok.json()
        assert body["status"] == "ok"
        assert body["mode"] == rt.session.mode.value
        assert body["offline_only"] is True
        assert body["version"] == "4.0.0"
        assert body["uptime_seconds"] >= 0.0
        assert body["tools_registered"] >= 10
        assert isinstance(body["providers_available"], list)
        assert body["self_improvement"]["enabled"] is True
        assert body["self_improvement"]["security_kernel_immutable"] is True
        assert "paused" in body["perception"]
        assert "muted" in body["voice"]
    finally:
        rt.shutdown()


def test_api_self_improve_validation_diagnostics_and_security_immutability(tmp_path: Path) -> None:
    tmp_repo = _isolated_repo(tmp_path, "v80_api_si")
    _seed_sample_module(tmp_repo)
    rt = build_runtime(tmp_repo, offline=True)
    try:
        client = TestClient(create_api_app(rt))
        bearer = {"Authorization": f"Bearer {rt.api_token}"}

        # Auth enforced on new status & detail endpoints
        assert client.get("/v1/system/self-improve/status").status_code == 401
        assert client.get("/v1/system/self-improve/proposals/si_none").status_code == 401

        # Validation on bad action, missing fields, bad status_filter, bad max_lines
        r_unk = client.post("/v1/system/self-improve", headers=bearer, json={"action": "destroy_everything"})
        assert r_unk.status_code == 400
        assert "no soportada" in r_unk.json()["detail"].lower()

        r_no_goal = client.post(
            "/v1/system/self-improve",
            headers=bearer,
            json={"action": "propose_upgrade", "target_file": "src/jarvis/tools/sample_ui_calc.py"},
        )
        assert r_no_goal.status_code == 400

        r_bad_patch = client.post(
            "/v1/system/self-improve",
            headers=bearer,
            json={
                "action": "propose_upgrade",
                "target_file": "src/jarvis/tools/sample_ui_calc.py",
                "improvement_goal": "Test",
                "patch_replacement": "x = 1",
            },
        )
        assert r_bad_patch.status_code == 400

        r_bad_filter = client.get("/v1/system/self-improve/proposals?status_filter=invalid_state", headers=bearer)
        assert r_bad_filter.status_code == 400

        r_bad_lines = client.post(
            "/v1/system/self-improve",
            headers=bearer,
            json={"action": "read_own_source", "target_file": "src/jarvis/tools/sample_ui_calc.py", "max_lines": 999},
        )
        assert r_bad_lines.status_code == 400

        # Immutable security kernel blocked with 403 Forbidden
        r_sec = client.post(
            "/v1/system/self-improve",
            headers=bearer,
            json={
                "action": "propose_upgrade",
                "target_file": "src/jarvis/security/policy.py",
                "improvement_goal": "Intentar alterar seguridad",
            },
        )
        assert r_sec.status_code == 403

        # Happy path: propose -> inspect detail -> list with breakdown -> status -> await permission -> reject
        r_prop = client.post(
            "/v1/system/self-improve",
            headers=bearer,
            json={
                "action": "propose_upgrade",
                "target_file": "src/jarvis/tools/sample_ui_calc.py",
                "improvement_goal": "Asegurar coerción a int",
                "patch_target": "    return a + b",
                "patch_replacement": "    return int(a) + int(b)",
            },
        )
        assert r_prop.status_code == 200
        pid = r_prop.json()["proposal_id"]

        r_detail = client.get(f"/v1/system/self-improve/proposals/{pid}", headers=bearer)
        assert r_detail.status_code == 200
        assert r_detail.json()["proposal"]["proposal_id"] == pid
        assert "+    return int(a) + int(b)" in r_detail.json()["proposal"]["diff_preview"]
        assert client.get("/v1/system/self-improve/proposals/si_missing99", headers=bearer).status_code == 404

        r_list = client.get("/v1/system/self-improve/proposals?status_filter=pending_approval", headers=bearer)
        assert r_list.status_code == 200
        list_body = r_list.json()
        assert list_body["status_filter"] == "pending_approval"
        assert list_body["latest_pending_proposal_id"] == pid
        assert list_body["status_breakdown"]["pending_approval"] >= 1

        r_status = client.get("/v1/system/self-improve/status", headers=bearer)
        assert r_status.status_code == 200
        st_body = r_status.json()
        assert st_body["enabled"] is True
        assert st_body["security_kernel_immutable"] is True
        assert st_body["pending_count"] >= 1
        assert "checkpoint" in st_body

        r_wait = client.post(
            "/v1/system/self-improve",
            headers=bearer,
            json={"action": "apply_upgrade", "proposal_id": pid, "approved": False},
        )
        assert r_wait.status_code == 200
        assert r_wait.json()["awaiting_user_permission"] is True

        r_rej = client.post(
            "/v1/system/self-improve",
            headers=bearer,
            json={"action": "reject_upgrade", "proposal_id": pid, "reason": "No requerido"},
        )
        assert r_rej.status_code == 200
        assert r_rej.json()["status"] == "rejected"

        r_health_after = client.get("/v1/health", headers=bearer).json()
        assert r_health_after["self_improvement"]["pending_proposals"] == 0
    finally:
        rt.shutdown()
