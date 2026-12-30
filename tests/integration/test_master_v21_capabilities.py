from __future__ import annotations

import os
import shutil
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient
from PIL import Image, ImageDraw

from jarvis.api.routes import create_api_app
from jarvis.app import build_runtime
from jarvis.core.contracts import (
    OperatingMode,
    RiskLevel,
    TaskStatus,
    ToolRequest,
    ToolSpec,
    UserRequest,
)
from jarvis.security.approvals import ApprovalManager
from jarvis.security.persistent_permissions import PersistentPermissionManager
from jarvis.security.policy import DeterministicPolicyEngine
from jarvis.security.sandbox import PathSandbox
from jarvis.tools.browser import register_browser_tools
from jarvis.tools.registry import InMemoryToolRegistry
from jarvis.tools.trading import PaperTradingEngine, run_strategy_backtest
from jarvis.vision.analysis import register_vision_tools
from jarvis.vision.capture import ScreenCaptureService


def _snapshot_file(path: Path) -> bytes | None:
    return path.read_bytes() if path.exists() else None


def _restore_file(path: Path, data: bytes | None) -> None:
    if data is None:
        if path.exists():
            path.unlink()
    else:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)


def test_persistent_permissions_resources_ttl_and_irreversible_guards(tmp_path: Path) -> None:
    sandbox = PathSandbox([tmp_path])
    ppm = PersistentPermissionManager(tmp_path / "permissions_state.json")
    policy = DeterministicPolicyEngine(
        sandbox=sandbox,
        approvals=ApprovalManager(),
        protected_processes={"lsass.exe"},
        persistent_permissions=ppm,
    )

    spec_org = ToolSpec(name="organize_directory", description="Organiza archivos", risk_level=RiskLevel.R1)
    req_org = ToolRequest(
        task_id="t1",
        step_id="s1",
        correlation_id="c1",
        tool_name="organize_directory",
        arguments={},
        mode=OperatingMode.COPILOT,
    )

    # Without grant in COPILOT mode, R1 asks for approval
    d_before = policy.evaluate(spec_org, req_org)
    assert d_before.allowed is False and d_before.requires_approval is True

    # Permanent grant skips repeated prompt
    ppm.grant_tool_permission("organize_directory")
    d_granted = policy.evaluate(spec_org, req_org)
    assert d_granted.allowed is True and d_granted.requires_approval is False

    # Persisted reload preserves grant and app list
    ppm.grant_app_permission("obs64.exe", ttl_minutes=30)
    ppm_reloaded = PersistentPermissionManager(tmp_path / "permissions_state.json")
    assert ppm_reloaded.has_tool_grant("organize_directory") is True
    assert ppm_reloaded.is_application_allowed("obs64.exe") is True

    # Revoke immediately re-blocks
    assert ppm.revoke_tool_permission("organize_directory") is True
    d_revoked = policy.evaluate(spec_org, req_org)
    assert d_revoked.allowed is False and d_revoked.requires_approval is True

    # Disabling resource gives explicit technical reason (not generic privacy refusal)
    ppm.set_resource_permission("files", False)
    d_res_off = policy.evaluate(spec_org, req_org)
    assert d_res_off.allowed is False and d_res_off.requires_approval is False
    assert "Causa técnica:" in d_res_off.reason
    ppm.set_resource_permission("files", True)

    # Irreversible / financial tools CANNOT receive blind persistent grant
    try:
        ppm.grant_tool_permission("place_real_trade_order")
        raise AssertionError("Debió rechazar permiso persistente sobre orden financiera real")
    except ValueError as exc:
        assert "irreversible o financiera" in str(exc)

    spec_real = ToolSpec(name="place_real_trade_order", description="Real order", risk_level=RiskLevel.R2)
    req_real = ToolRequest(
        task_id="t2",
        step_id="s1",
        correlation_id="c2",
        tool_name="place_real_trade_order",
        arguments={"capital_usd": 50, "stop_loss": 90},
    )
    d_real = policy.evaluate(spec_real, req_real)
    assert d_real.allowed is False and d_real.requires_approval is True

    # Destructive shell command escalates to R3 even if shell_commands enabled
    ppm.set_resource_permission("shell_commands", True)
    spec_sh = ToolSpec(name="run_approved_shell", description="Shell", risk_level=RiskLevel.R2)
    req_sh = ToolRequest(
        task_id="t3",
        step_id="s1",
        correlation_id="c3",
        tool_name="run_approved_shell",
        arguments={"command": "format c: /q"},
    )
    d_sh = policy.evaluate(spec_sh, req_sh)
    assert d_sh.allowed is False and d_sh.risk_level == RiskLevel.R3


def test_vision_change_detection_privacy_boundary_and_tool_gate() -> None:
    svc = ScreenCaptureService(
        excluded_titles=["KeePass", "1Password", "Bitwarden", "Windows Security"],
        screen_enabled=True,
    )
    # Normal browser tab containing word "password" MUST be visible when authorized
    assert svc.is_window_excluded("Change password - Google Chrome") is False
    assert svc.is_window_excluded("GitHub Settings - Google Chrome") is False
    # Dedicated secret vault windows remain strictly excluded
    assert svc.is_window_excluded("KeePass - vault.kdbx") is True
    assert svc.is_window_excluded("1Password") is True

    # Change ratio detector on PIL images
    img_a = Image.new("RGB", (64, 64), color=(10, 20, 30))
    c1, r1 = svc._compute_change_ratio(img_a)
    assert c1 is True and r1 == 1.0  # first baseline frame
    c2, r2 = svc._compute_change_ratio(img_a.copy())
    assert c2 is False and r2 == 0.0  # identical frame

    img_b = img_a.copy()
    draw = ImageDraw.Draw(img_b)
    draw.rectangle([0, 0, 50, 50], fill=(240, 240, 240))
    c3, r3 = svc._compute_change_ratio(img_b)
    assert c3 is True and r3 > 0.1

    # Excluded window returns blocked=True honestly
    blk = svc.capture_stream_jpeg(window_title_override="KeePass - MiBoveda")
    assert blk["ok"] is False and blk["blocked"] is True
    assert svc.last_capture_ok is False

    # Disabled screen capture never lies about visibility
    reg = InMemoryToolRegistry()
    svc.screen_enabled = False
    register_vision_tools(reg, capture_service=svc)
    t_vis = reg.get("analyze_screen_and_uia")
    assert t_vis is not None and t_vis.verifier is not None
    out = t_vis.handler({"with_ocr": False})
    assert out["ok"] is False and out["blocked"] is True
    ver = t_vis.verifier({}, out)
    assert ver.verified is False and ver.strategy == "privacy_gate"


def test_advanced_files_organize_windows_diag_and_dynamic_app_permission(tmp_path: Path) -> None:
    repo = tmp_path
    shutil.copytree(Path(__file__).resolve().parents[2] / "configs", repo / "configs")
    perm_file = repo / "data" / "permissions_state.json"
    saved_perm = _snapshot_file(perm_file)
    rt = build_runtime(repo, offline=True)
    ws_test = repo / "data" / "workspace" / "test_v21_org"
    if ws_test.exists():
        shutil.rmtree(ws_test)
    ws_test.mkdir(parents=True, exist_ok=True)

    try:
        (ws_test / "nota.txt").write_text("hola", encoding="utf-8")
        (ws_test / "modulo.py").write_text("print('ok')\n", encoding="utf-8")
        (ws_test / "imagen.png").write_bytes(b"\x89PNG\r\n\x1a\n")
        (ws_test / "tabla.csv").write_text("a,b\n1,2\n", encoding="utf-8")

        r_s, _, _ = rt.executor.execute_step(
            task_id="t_f1", step_id="s1", correlation_id="cf",
            tool_name="search_files", arguments={"root_path": str(ws_test), "pattern": "*.py"},
            mode=OperatingMode.OPERATOR,
        )
        assert r_s.ok and r_s.verified and r_s.output["count"] == 1

        r_o, _, _ = rt.executor.execute_step(
            task_id="t_f2", step_id="s1", correlation_id="cf",
            tool_name="organize_directory", arguments={"path": str(ws_test), "dry_run": False},
            mode=OperatingMode.OPERATOR,
        )
        assert r_o.ok and r_o.verified and r_o.output["moved_count"] == 4
        assert (ws_test / "Documentos" / "nota.txt").exists()
        assert (ws_test / "Codigo" / "modulo.py").exists()
        assert (ws_test / "Imagenes" / "imagen.png").exists()
        assert (ws_test / "Datos" / "tabla.csv").exists()

        r_w, _, _ = rt.executor.execute_step(
            task_id="t_w1", step_id="s1", correlation_id="cw",
            tool_name="manage_window", arguments={"action": "list"},
            mode=OperatingMode.OPERATOR,
        )
        assert r_w.ok and r_w.verified and "windows" in r_w.output

        r_d, _, _ = rt.executor.execute_step(
            task_id="t_d1", step_id="s1", correlation_id="cd",
            tool_name="diagnose_system_errors", arguments={},
            mode=OperatingMode.OPERATOR,
        )
        assert r_d.ok and r_d.verified and isinstance(r_d.output["events"], list)
        assert len(r_d.output["recommendations"]) >= 1

        # Dynamic app authorization reflected in PersistentPermissionManager and open_application
        rt.persistent_permissions.allow_application("herramienta_custom_xyz.exe")
        assert rt.persistent_permissions.is_application_allowed("herramienta_custom_xyz.exe") is True

        # Approved PowerShell/CMD command execution with explicit grant -> verifies real exit_code=0
        rt.persistent_permissions.set_resource_permission("shell_commands", True)
        rt.persistent_permissions.grant_tool_permission("run_approved_shell", ttl_minutes=5)
        request = {"task_id": "t_sh1", "step_id": "s1", "correlation_id": "csh",
                   "tool_name": "run_approved_shell",
                   "arguments": {"command": "echo JARVIS_CMD_OK", "interpreter": "cmd"},
                   "mode": OperatingMode.OPERATOR}
        denied, _, approval = rt.executor.execute_step(**request)
        assert not denied.ok and approval and denied.error.code == "AWAITING_APPROVAL"
        grant = rt.approvals.decide(approval.approval_id, approve=True)
        assert grant
        r_sh, _, _ = rt.executor.execute_step(**request, approval_id=grant.approval_id)
        replay, _, _ = rt.executor.execute_step(**request, approval_id=grant.approval_id)
        assert not replay.ok and not replay.verified
        assert r_sh.ok and r_sh.verified and r_sh.output["exit_code"] == 0
        assert "JARVIS_CMD_OK" in r_sh.output["stdout"]
    finally:
        if ws_test.exists():
            shutil.rmtree(ws_test)
        rt.shutdown()
        _restore_file(perm_file, saved_perm)


def test_playwright_chrome_dom_analysis_steps_and_captcha_detection(tmp_path: Path, monkeypatch) -> None:
    # CI may supply Chrome for Testing when the desktop Chrome profile is restricted.
    import os

    from playwright.sync_api import BrowserType

    binary = os.environ.get("NOVA_TEST_CHROME")
    if binary:
        launch = BrowserType.launch

        def launch_isolated(self, **kwargs):
            assert kwargs.pop("channel") == "chrome" and kwargs["headless"]
            return launch(self, executable_path=binary, **kwargs)

        monkeypatch.setattr(BrowserType, "launch", launch_isolated)
    sandbox = PathSandbox([tmp_path])
    reg = InMemoryToolRegistry()
    register_browser_tools(reg, sandbox=sandbox)

    sample_html = (
        "<html><head><title>JARVIS Web Test</title></head><body>"
        "<h1>Panel de Pruebas</h1>"
        "<a href='https://example.org/docs'>Docs Oficiales</a>"
        "<input id='user_name' type='text' value='' />"
        "<button id='btn_go' onclick=\"document.getElementById('out').innerText='OK: '+document.getElementById('user_name').value\">Enviar</button>"
        "<div id='out'>Pendiente</div>"
        "</body></html>"
    )
    t_web = reg.get("analyze_web_page")
    t_steps = reg.get("playwright_multi_step")
    assert t_web is not None and t_web.verifier is not None
    assert t_steps is not None and t_steps.verifier is not None

    res = t_web.handler({"url": "https://example.org", "html_override": sample_html, "headless": True})
    assert res["ok"] is True
    assert res["title"] == "JARVIS Web Test"
    assert res["headings"] == ["Panel de Pruebas"]
    assert res["blocked_by_captcha_or_auth"] is False
    assert "untrusted_data" in res["wrapped_text"]
    ver = t_web.verifier({}, res)
    assert ver.verified is True

    # CAPTCHA marker detection never attempts bypass
    cap_html = "<html><body><h1>Security Check</h1><p>Please verify you are human via reCAPTCHA</p></body></html>"
    res_cap = t_web.handler({"url": "https://example.org/login", "html_override": cap_html, "headless": True})
    assert res_cap["blocked_by_captcha_or_auth"] is True

    # Multi-step form interaction + verified DOM state update
    res_steps = t_steps.handler(
        {
            "url": "about:blank",
            "html_override": sample_html,
            "headless": True,
            "steps": [
                {"action": "fill", "selector": "#user_name", "value": "JarvisOperator"},
                {"action": "click", "selector": "#btn_go"},
            ],
        }
    )
    assert res_steps["ok"] is True
    assert "OK: JarvisOperator" in res_steps["body_preview"]
    ver_steps = t_steps.verifier({}, res_steps)
    assert ver_steps.verified is True


def test_trading_backtest_paper_portfolio_and_real_order_guard(tmp_path: Path) -> None:
    # 90 alternating + trending synthetic closes for deterministic trade signals
    closes = []
    px = 100.0
    for i in range(90):
        px += 1.6 if (i // 12) % 2 == 0 else -1.1
        closes.append(round(px, 2))

    bt = run_strategy_backtest(closes, initial_capital=10000.0)
    assert bt["ok"] is True
    assert bt["candles"] == 90
    assert isinstance(bt["total_return_pct"], float)
    assert bt["max_drawdown_pct"] >= 0.0
    assert 0.0 <= bt["win_rate_pct"] <= 100.0

    # Paper Trading Engine CRUD & persistence
    p_path = tmp_path / "paper_trading.json"
    eng = PaperTradingEngine(p_path, initial_cash=10000.0)
    buy_res = eng.execute_paper_order(symbol="BTC", side="BUY", usd_amount=1000.0, price=50000.0, stop_loss=47500.0)
    assert buy_res["ok"] is True and buy_res["cash_left"] == 9000.0

    sell_res = eng.execute_paper_order(symbol="BTC", side="SELL", usd_amount=1200.0, price=60000.0)
    assert sell_res["ok"] is True and sell_res["trade"]["pnl"] == 200.0

    eng_reloaded = PaperTradingEngine(p_path)
    rep = eng_reloaded.report()
    assert rep["realized_pnl"] == 200.0
    assert len(rep["closed_trades"]) == 1

    # Real money order requires explicit R2 human approval and refuses missing broker honestly
    repo = Path(__file__).resolve().parents[2]
    perm_file = repo / "data" / "permissions_state.json"
    saved_perm = _snapshot_file(perm_file)
    rt = build_runtime(repo, offline=True)
    try:
        r_blk, _, apr = rt.executor.execute_step(
            task_id="t_trade", step_id="s1", correlation_id="ct",
            tool_name="place_real_trade_order",
            arguments={"symbol": "BTC", "side": "BUY", "capital_usd": 100.0, "stop_loss": 90.0},
            mode=OperatingMode.OPERATOR,
        )
        assert r_blk.ok is False and apr is not None  # Never runs without R2 approval
    finally:
        rt.shutdown()
        _restore_file(perm_file, saved_perm)


def test_ui_v21_tabs_permissions_voice_mode_and_api_routes() -> None:
    os.environ["QT_QPA_PLATFORM"] = "offscreen"
    from PySide6.QtWidgets import QApplication

    from jarvis.ui.desktop import JarvisMainWindow

    repo = Path(__file__).resolve().parents[2]
    perm_file = repo / "data" / "permissions_state.json"
    paper_file = repo / "data" / "paper_trading.json"
    saved_perm = _snapshot_file(perm_file)
    saved_paper = _snapshot_file(paper_file)

    rt = build_runtime(repo, offline=True)
    app = QApplication.instance() or QApplication([])
    try:
        win = JarvisMainWindow(rt)
        assert win.tabs.count() == 8
        assert "PAPER_TRADING_SIMULATOR" in win.trd_view.toPlainText()
        assert "chrome" in win.eco_view.toPlainText().lower()

        # Switch listen mode via UI combo box -> updates VoiceSubsystem
        win.listen_combo.setCurrentIndex(1)  # "wakeword"
        assert rt.voice.listen_mode == "wakeword"

        # Permissions & Trading API endpoints
        client = TestClient(create_api_app(rt))
        headers = {"X-Jarvis-Token": rt.api_token}

        r_p = client.get("/v1/permissions", headers=headers)
        assert r_p.status_code == 200 and "resources" in r_p.json()

        r_grant = client.post("/v1/permissions/grant", headers=headers, json={"tool_name": "organize_directory", "ttl_minutes": 10})
        assert r_grant.status_code == 200 and r_grant.json()["granted"] == "organize_directory"

        # Irreversible tool rejected cleanly (HTTP 400)
        r_bad = client.post("/v1/permissions/grant", headers=headers, json={"tool_name": "delete_file"})
        assert r_bad.status_code == 400

        r_rev = client.delete("/v1/permissions/grant/organize_directory", headers=headers)
        assert r_rev.status_code == 200 and r_rev.json()["revoked"] is True

        r_trd = client.get("/v1/trading/paper", headers=headers)
        assert r_trd.status_code == 200 and r_trd.json()["mode"] == "PAPER_TRADING_SIMULATOR"

        r_int = client.get("/v1/integrations", headers=headers)
        assert r_int.status_code == 200 and any(c["id"] == "google_chrome" for c in r_int.json())

        win.perm_app_input.setText("mi_app_ui_test.exe")
        win._add_allowed_app()
        assert rt.persistent_permissions.is_application_allowed("mi_app_ui_test.exe") is True

        win.close_cleanly()
        app.processEvents()
    finally:
        rt.shutdown()
        _restore_file(perm_file, saved_perm)
        _restore_file(paper_file, saved_paper)


def test_section13_master_acceptance_missions() -> None:
    repo = Path(__file__).resolve().parents[2]
    perm_file = repo / "data" / "permissions_state.json"
    saved_perm = _snapshot_file(perm_file)
    rt = build_runtime(repo, offline=True)
    ws_s13 = repo / "data" / "workspace" / "s13_test"
    if ws_s13.exists():
        shutil.rmtree(ws_s13)
    ws_s13.mkdir(parents=True, exist_ok=True)
    report_out = repo / "data" / "workspace" / "s13_informe.md"

    try:
        # 1. Screen inspection respects explicit disable gate (never lies about seeing)
        rt.capture.screen_enabled = False
        t1 = rt.orchestrator.run_mission(UserRequest(text="JARVIS, dime qué ves en mi pantalla ahora mismo"))
        assert t1.status in (TaskStatus.SUCCEEDED, TaskStatus.FAILED)
        if t1.evidence:
            assert t1.evidence[0].get("verified") is False

        # 3. Search info + verified report
        t3 = rt.orchestrator.run_mission(UserRequest(text=f"Busca información y genera un informe en '{report_out}'"))
        assert t3.status == TaskStatus.SUCCEEDED and report_out.exists()

        # 4. Organize files inside workspace
        (ws_s13 / "notas.txt").write_text("test s13", encoding="utf-8")
        t4 = rt.orchestrator.run_mission(UserRequest(text=f"Organiza mis archivos en '{ws_s13}'"))
        assert t4.status == TaskStatus.SUCCEEDED
        assert (ws_s13 / "Documentos" / "notas.txt").exists()

        # 8. Immediate STOP halts tasks
        stop_res = rt.orchestrator.stop_all("Detén inmediatamente lo que estás haciendo")
        assert stop_res["stopped"] is True
    finally:
        if ws_s13.exists():
            shutil.rmtree(ws_s13)
        if report_out.exists():
            report_out.unlink()
        rt.shutdown()
        _restore_file(perm_file, saved_perm)


def test_v22_investment_decision_paper_api_and_orchestrator_summary(monkeypatch: Any) -> None:
    repo = Path(__file__).resolve().parents[2]
    perm_file = repo / "data" / "permissions_state.json"
    paper_file = repo / "data" / "paper_trading.json"
    saved_perm = _snapshot_file(perm_file)
    saved_paper = _snapshot_file(paper_file)

    rt = build_runtime(repo, offline=True)
    bull_c = [100.0 + i * 1.1 + ((i % 3) * 0.15) for i in range(80)]
    bull_h = [x + 1.2 for x in bull_c]
    bull_lo = [x - 0.8 for x in bull_c]

    try:
        # 1. Decision tool executes deterministically and auto-allocates in PaperTradingEngine
        rt.paper_trading.reset(10000.0)
        res, _, _ = rt.executor.execute_step(
            task_id="t_v22_dec",
            step_id="s1",
            correlation_id="c_v22",
            tool_name="evaluate_investment_decision",
            arguments={
                "symbol": "BTC",
                "closes_1d": bull_c,
                "highs_1d": bull_h,
                "lows_1d": bull_lo,
                "auto_execute_paper": True,
            },
            mode=OperatingMode.OPERATOR,
        )
        assert res.ok and res.verified
        assert res.output["conviction_score"] >= 20
        assert res.output.get("paper_execution", {}).get("ok") is True

        # 2. FastAPI endpoints (/v1/trading/decision and /v1/trading/scan)
        import jarvis.api.routes as api_routes

        monkeypatch.setattr(
            api_routes,
            "scan_market_opportunities",
            lambda capital_usd=10000.0: {
                "ok": True,
                "scanned_count": 2,
                "capital_usd": capital_usd,
                "market_regime": "RISK-ON ALCISTA",
                "top_pick": {"symbol": "BTC-USD", "verdict": "COMPRAR FUERTE (STRONG BUY)", "conviction_score": 65},
                "portfolio_allocation": [{"symbol": "BTC-USD", "allocation_pct": 25.0, "amount_usd": 2500.0, "verdict": "COMPRAR FUERTE"}],
                "ranking": [],
            },
        )
        client = TestClient(create_api_app(rt))
        headers = {"X-Jarvis-Token": rt.api_token}

        r_dec = client.post(
            "/v1/trading/decision",
            headers=headers,
            json={"symbol": "BTC", "closes_1d": bull_c, "highs_1d": bull_h, "lows_1d": bull_lo},
        )
        assert r_dec.status_code == 200 and r_dec.json()["conviction_score"] >= 20

        r_scan = client.get("/v1/trading/scan?capital_usd=5000", headers=headers)
        assert r_scan.status_code == 200 and r_scan.json()["market_regime"] == "RISK-ON ALCISTA"

        # 3. Orchestrator summarizes concrete decision in task.response_text
        t_fin = rt.orchestrator.run_mission(
            UserRequest(text="Evalúa escenario financiero con deuda al 28% vs inversión")
        )
        assert t_fin.status == TaskStatus.SUCCEEDED
        assert "Decisión:" in t_fin.response_text
    finally:
        rt.shutdown()
        _restore_file(perm_file, saved_perm)
        _restore_file(paper_file, saved_paper)


def test_v23_visual_cursor_agent_offscreen_thinking_and_predict_api(monkeypatch: Any) -> None:
    os.environ["QT_QPA_PLATFORM"] = "offscreen"
    from PySide6.QtWidgets import QApplication

    from jarvis.ui.agent_cursor import JarvisAgentCursorWidget
    from jarvis.ui.indicator import DesktopIndicatorWidget

    repo = Path(__file__).resolve().parents[2]
    perm_file = repo / "data" / "permissions_state.json"
    saved_perm = _snapshot_file(perm_file)
    rt = build_runtime(repo, offline=True)
    app = QApplication.instance() or QApplication([])

    cursor_events: list[dict[str, Any]] = []
    sub_cur = rt.event_bus.subscribe("agent.cursor", lambda _t, p: cursor_events.append(p))

    try:
        # 1. Offscreen agent cursor & thinking indicator state transitions
        cursor_w = JarvisAgentCursorWidget(rt)
        ind_w = DesktopIndicatorWidget(rt)

        rt.event_bus.publish("agent.thinking", {"active": True})
        assert ind_w._read_state() == ("thinking", 0.38)
        rt.event_bus.publish("agent.thinking", {"active": False})
        assert ind_w._read_state()[0] == "idle"

        rt.event_bus.publish("agent.cursor", {"state": "click", "x": 320, "y": 240, "label": "Botón Tesla"})
        cursor_w.process_pending_events()
        assert cursor_w._state == "click"
        assert cursor_w._target_x == 320.0 and cursor_w._target_y == 240.0

        cursor_w.close()
        ind_w.close()
        app.processEvents()

        # 2. Visual interaction tools in dry_run with deterministic capture + grounding_override
        monkeypatch.setattr(
            rt.capture,
            "capture_screen",
            lambda **_kw: {
                "ok": True,
                "blocked": False,
                "width": 1920,
                "height": 1080,
                "jpeg_bytes": b"fake-jpeg-bytes",
                "screen_changed": True,
                "window_title": "TradingView — Google Chrome",
            },
        )

        r_int, _, _ = rt.executor.execute_step(
            task_id="t_v23_vis",
            step_id="s1",
            correlation_id="c_v23",
            tool_name="interact_with_screen",
            arguments={
                "goal": "Seleccionar botón",
                "target_description": "Botón comprar",
                "action": "click",
                "dry_run": True,
                "grounding_override": {"thought": "Control encontrado", "found": True, "x_norm": 500, "y_norm": 250, "element_label": "Botón Comprar"},
            },
            mode=OperatingMode.OPERATOR,
        )
        assert r_int.ok and r_int.verified
        assert r_int.output["target_xy"] == [960, 270]
        assert any(ev.get("state") == "thinking" for ev in cursor_events)
        assert any(ev.get("state") == "click" for ev in cursor_events)

        r_ch, _, _ = rt.executor.execute_step(
            task_id="t_v23_chart",
            step_id="s1",
            correlation_id="c_v23",
            tool_name="switch_trading_chart",
            arguments={
                "symbol": "Tesla",
                "dry_run": True,
                "grounding_override": {"thought": "Buscador ticker", "found": True, "x_norm": 100, "y_norm": 120, "element_label": "Search"},
            },
            mode=OperatingMode.OPERATOR,
        )
        assert r_ch.ok and r_ch.verified
        assert r_ch.output["symbol"] == "TSLA"
        assert r_ch.output["target_xy"] == [192, 130]

        r_tab, _, _ = rt.executor.execute_step(
            task_id="t_v23_tab",
            step_id="s1",
            correlation_id="c_v23",
            tool_name="control_chrome_tabs",
            arguments={
                "action": "goto",
                "tab_hint": "Binance",
                "dry_run": True,
                "grounding_override": {"thought": "Pestaña Binance", "found": True, "x_norm": 400, "y_norm": 30, "element_label": "Binance Tab"},
            },
            mode=OperatingMode.OPERATOR,
        )
        assert r_tab.ok and r_tab.verified
        assert r_tab.output["target_xy"] == [768, 32]

        # 3. API /v1/trading/predict + Orchestrator predictive summary
        bull_c = [100.0 + i * 1.15 + ((i % 3) * 0.2) for i in range(80)]
        bull_h = [x + 1.2 for x in bull_c]
        bull_lo = [x - 0.8 for x in bull_c]

        client = TestClient(create_api_app(rt))
        headers = {"X-Jarvis-Token": rt.api_token}
        r_pred = client.post(
            "/v1/trading/predict",
            headers=headers,
            json={"symbol": "BTC", "horizon_days": 30, "closes_1d": bull_c, "highs_1d": bull_h, "lows_1d": bull_lo},
        )
        assert r_pred.status_code == 200 and r_pred.json()["prob_profit_pct"] > 50.0

        import jarvis.tools.trading as trd_mod

        monkeypatch.setattr(
            trd_mod,
            "fetch_market_analysis",
            lambda sym, interval="1d", range_period="6mo": {
                "ok": True,
                "symbol": sym,
                "closes": bull_c,
                "highs": bull_h,
                "lows": bull_lo,
            },
        )
        t_pred = rt.orchestrator.run_mission(UserRequest(text="¿Qué podría pasar con BTC?"))
        assert t_pred.status == TaskStatus.SUCCEEDED
        assert "Escenarios" in t_pred.response_text

        # 4. Instant active tab & instant direct/focused messaging (<50 ms direct)
        r_it, _, _ = rt.executor.execute_step(
            task_id="t_v24_tab",
            step_id="s1",
            correlation_id="c_v24",
            tool_name="get_instant_active_tab",
            arguments={"title_override": "WhatsApp - Google Chrome"},
            mode=OperatingMode.OPERATOR,
        )
        assert r_it.ok and r_it.verified
        assert r_it.output["tab_name"] == "WhatsApp"
        assert r_it.output["app"] == "Google Chrome"

        r_msg, _, _ = rt.executor.execute_step(
            task_id="t_v24_msg",
            step_id="s1",
            correlation_id="c_v24",
            tool_name="type_instant_message",
            arguments={"text": "Hola, ¿cómo estás? 😀", "press_enter": True, "dry_run": True},
            mode=OperatingMode.OPERATOR,
        )
        assert r_msg.ok and r_msg.verified
        assert r_msg.output["mode"] == "instant_direct"
        assert r_msg.output["elapsed_ms"] < 50.0

        r_msg_foc, _, _ = rt.executor.execute_step(
            task_id="t_v24_msg_foc",
            step_id="s1",
            correlation_id="c_v24",
            tool_name="type_instant_message",
            arguments={
                "text": "Te envío el gráfico ahora",
                "focus_box_hint": "Caja de escribir mensaje abajo",
                "dry_run": True,
                "grounding_override": {"thought": "Caja WhatsApp", "found": True, "x_norm": 600, "y_norm": 920, "element_label": "Chat Input"},
            },
            mode=OperatingMode.OPERATOR,
        )
        assert r_msg_foc.ok and r_msg_foc.verified
        assert r_msg_foc.output["mode"] == "visual_focused_instant"
        assert r_msg_foc.output["target_xy"] == [1152, 994]

        t_tab_mis = rt.orchestrator.run_mission(UserRequest(text="¿En qué pestaña estoy ahora?"))
        assert t_tab_mis.status == TaskStatus.SUCCEEDED
        assert "Pestaña activa:" in t_tab_mis.response_text
    finally:
        rt.event_bus.unsubscribe(sub_cur)
        rt.shutdown()
        _restore_file(perm_file, saved_perm)
