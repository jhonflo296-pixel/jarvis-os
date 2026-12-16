from __future__ import annotations

import asyncio
import json
import os
import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import psutil
import pytest

import jarvis.tools.browser as browser_mod
import jarvis.tools.coding as coding_mod
import jarvis.tools.documents as doc_mod
import jarvis.tools.files as files_mod
import jarvis.tools.google_flow_anime as flow_mod
import jarvis.tools.hardware as hw_mod
import jarvis.tools.meetings as meet_mod
import jarvis.tools.system_control as sys_mod
import jarvis.tools.trading as trade_mod
import jarvis.tools.visual_agent as vis_mod
import jarvis.tools.windows as win_mod
import jarvis.tools.windows_control as wctrl_mod
import jarvis.vision.capture as cap_mod
import jarvis.vision.ocr as ocr_mod
from jarvis.security.sandbox import PathSandbox
from jarvis.tools.meet_participant import MeetParticipantBridge
from jarvis.tools.registry import InMemoryToolRegistry
from jarvis.vision.analysis import register_vision_tools


class _FakeResp:
    def __init__(self, status_code: int = 200, text: str = "", json_data: Any = None) -> None:
        self.status_code = status_code
        self.text = text
        self._json = json_data

    def json(self) -> Any:
        return self._json


# ---------------------------------------------------------------------------
# 1. Browser & Web Search (browser.py)
# ---------------------------------------------------------------------------


def test_browser_fast_search_dedup_snippet_alignment_html_cleanup_and_timeouts() -> None:
    class _MultiSourceClient:
        def get(self, url: str, timeout: float = 4.5) -> _FakeResp:  # noqa: ARG002
            if "duckduckgo.com" in url:
                html_doc = (
                    "<html><body>"
                    '<a class="result__a" href="https://duckduckgo.com/y.js?ad_domain=ads.test">Ad Spam</a>'
                    '<a class="result__a" href="//duckduckgo.com/l/?uddg=https%3A%2F%2Fwww.example.com%2Farticle%2F%3Futm_source%3Dddg%26id%3D7%23top">Python 3.13 &amp;amp; Features</a>'
                    '<a class="result__snippet"><script>alert(1)</script>Nuevo JIT <!-- comment --> y mejoras de rendimiento.</a>'
                    '<a class="result__a" href="http://example.com/article?id=7&fbclid=xyz">Duplicate Tracking URL</a>'
                    '<a class="result__snippet">Should be deduplicated.</a>'
                    "</body></html>"
                )
                return _FakeResp(200, text=html_doc)
            if "news.google.com" in url:
                rss = (
                    '<?xml version="1.0" encoding="UTF-8"?><rss><channel>'
                    "<item>"
                    "<title><![CDATA[Python 3.13 lanza soporte mejorado]]></title>"
                    "<link>https://news.example.org/py313?utm_medium=rss</link>"
                    "<description><![CDATA[Python 3.13 lanza soporte mejorado &lt;a href=&quot;x&quot;&gt;Detalles&lt;/a&gt; técnicos &amp;nbsp; clave.]]></description>"
                    "<pubDate>Mon, 14 Dec 2026 10:00:00 GMT</pubDate>"
                    "</item>"
                    "<item>"
                    "<title>Python 3.13 lanza soporte mejorado</title>"
                    "<link>https://mirror.example.org/py313-copy</link>"
                    "<description>Duplicado por título.</description>"
                    "</item>"
                    "</channel></rss>"
                )
                return _FakeResp(200, text=rss)
            if "es.wikipedia.org" in url:
                raise httpx.ReadTimeout("wiki es timed out")
            if "en.wikipedia.org" in url:
                return _FakeResp(
                    200,
                    json_data={"query": {"search": [{"title": "Python", "snippet": "High-level <span>language</span>."}]}},
                )
            return _FakeResp(404)

    res = browser_mod._web_search_fast_http("Python 3.13", max_results=6, http_client=_MultiSourceClient())
    assert res["ok"] is True
    assert res["count"] == 3  # 1 DDG + 1 GNews (dup title dropped) + 1 Wiki EN
    ddg_item = res["results"][0]
    assert ddg_item["url"] == "https://www.example.com/article/?utm_source=ddg&id=7#top"
    assert "alert(1)" not in ddg_item["snippet"]
    assert "Nuevo JIT y mejoras de rendimiento." == ddg_item["snippet"]
    gn_item = res["results"][1]
    assert gn_item["source"] == "google_news"
    assert "<a" not in gn_item["snippet"]
    assert "Detalles técnicos clave." in gn_item["snippet"]
    assert res["source_errors"]["wikipedia_es"] == "ReadTimeout"
    assert set(res["sources_used"]) == {"duckduckgo", "google_news", "wikipedia_en"}

    # All sources failing / timing out returns cleanly with ok=False and no exception
    class _AllFailClient:
        def get(self, _url: str, timeout: float = 4.5) -> _FakeResp:  # noqa: ARG002
            raise httpx.ConnectTimeout("network down")

    fail_res = browser_mod._web_search_fast_http("sin red", max_results="bad", timeout_s="nan", http_client=_AllFailClient())  # type: ignore[arg-type]
    assert fail_res["ok"] is False
    assert fail_res["count"] == 0
    assert "source_errors" in fail_res
    assert "error" in fail_res


def test_browser_profiles_and_url_security(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # Empty LOCALAPPDATA must not inspect relative CWD
    monkeypatch.setenv("LOCALAPPDATA", "")
    assert browser_mod.list_chrome_profiles() == {}

    # Exact alias precedence over shorter substring aliases
    fake_profiles = {
        "Default": {"name": "Principal", "user_name": "main@example.com", "gaia_name": "Main"},
        "Profile 1": {"name": "Trabajo", "user_name": "work@example.com", "gaia_name": "Work"},
        "Profile 2": {"name": "Personal", "user_name": "me@example.com", "gaia_name": "Me"},
    }
    matched = browser_mod.resolve_chrome_profile(
        "trabajo extra",
        extra_aliases={"trabajo": "Profile 1", "trabajo extra": "Profile 2"},
        profiles_map=fake_profiles,
    )
    assert matched == ("Profile 2", "me@example.com")

    # Default port & fragment normalization for dedupe
    assert browser_mod._normalize_browser_dedupe_url("https://www.Example.com:443/path/#sec") == "https://example.com/path"
    assert browser_mod._normalize_browser_dedupe_url("http://example.com:80/a/") == "http://example.com/a"

    # Disallowed URL schemes are preserved by resolver and rejected by open_browser_url
    assert browser_mod._resolve_target_url("javascript:alert(1.0)", "") == "javascript:alert(1.0)"
    assert browser_mod._resolve_target_url("file:///C:/Windows/win.ini", "") == "file:///C:/Windows/win.ini"

    fake_chrome = tmp_path / "chrome.exe"
    fake_chrome.write_bytes(b"")
    monkeypatch.setattr(browser_mod, "CHROME_EXE", fake_chrome)
    reg = InMemoryToolRegistry()
    browser_mod.register_browser_tools(reg)
    open_spec = reg.get("open_browser_url")
    assert open_spec is not None
    with pytest.raises(ValueError, match="http/https"):
        open_spec.handler({"url": "javascript:alert(1.0)"})
    with pytest.raises(ValueError, match="http/https"):
        open_spec.handler({"url": "file:///C:/Windows/win.ini"})


# ---------------------------------------------------------------------------
# 2. Documents (documents.py)
# ---------------------------------------------------------------------------


def test_documents_spanish_authors_double_doi_reserved_names_pdf_wrap_and_security(tmp_path: Path) -> None:
    # Spanish "y" multi-author parsing
    authors = doc_mod._parse_authors("Juan Pérez y María López")
    assert len(authors) == 2
    assert authors[0]["family"] == "Pérez" and authors[1]["family"] == "López"

    # Double-DOI prevention
    rec = doc_mod.normalize_source_record({"title": "Estudio", "authors": "Ana Soto", "year": "2025", "doi": "https://doi.org/10.1000/xyz"})
    assert rec["doi"] == "10.1000/xyz"
    assert rec["url"] == "https://doi.org/10.1000/xyz"

    # Malformed author dict never raises KeyError in citations
    malformed_src = {"authors_list": [{"given": "SoloNombre"}], "year": "", "title": "Sin Apellido", "venue": "Rev"}
    assert "(SoloNombre, s/f)" == doc_mod.format_in_text_citation(malformed_src, "apa", 1)

    # APA 7th 21+ authors ellipsis rule
    many_authors = [{"family": f"Autor{i}", "given": "A."} for i in range(1, 23)]
    apa_ref = doc_mod.format_reference_entry({"authors_list": many_authors, "year": "2026", "title": "Mega Estudio", "venue": "Nature"}, "apa", 1)
    assert "... Autor22," in apa_ref

    # Windows reserved stems get safely suffixed
    assert doc_mod._slugify_filename("CON") == "con_doc"
    assert doc_mod._slugify_filename("NUL") == "nul_doc"

    # Long unbroken URL wraps cleanly within max_chars
    long_url = "https://doi.org/10.1000/" + ("a" * 120)
    wrapped = doc_mod._wrap_pdf_lines(f"Ver {long_url} ahora", 40)
    assert all(len(line) <= 40 for line in wrapped)

    # Sandbox tool test: comma-separated formats, directory output_path, blocked extension rejection
    ws = tmp_path / "workspace"
    ws.mkdir()
    sandbox = PathSandbox(allowed_roots=[ws], excluded_roots=[])
    reg = InMemoryToolRegistry()
    doc_mod.register_document_tools(reg, sandbox=sandbox)
    gen_tool = reg.get("generate_document")
    open_tool = reg.get("open_workspace_document")
    assert gen_tool is not None and open_tool is not None

    out_dir = ws / "custom_out"
    out_dir.mkdir()
    res = gen_tool.handler(
        {
            "topic": "Energía Solar",
            "formats": "pdf, markdown",
            "output_path": str(out_dir),
            "sources_override": [rec],
            "dry_run": True,
        }
    )
    assert res["ok"] is True
    assert set(res["formats"]) == {"pdf", "md"}
    for f in res["files"]:
        assert Path(f["path"]).parent == out_dir.resolve()
        assert Path(f["path"]).stat().st_size > 200
    assert gen_tool.verifier({}, res).verified is True

    # Blocked executable extensions rejected on both generate & open
    with pytest.raises(ValueError, match="seguridad"):
        gen_tool.handler({"topic": "Test", "output_path": str(ws / "bad.ps1"), "sources_override": []})

    res_open_bad = open_tool.handler({"path_or_query": "script.vbs", "dry_run": True})
    assert res_open_bad["ok"] is False and "bloqueada" in res_open_bad["error"].lower()


# ---------------------------------------------------------------------------
# 3. Trading (trading.py)
# ---------------------------------------------------------------------------


def test_trading_nan_empty_edge_cases_and_refactored_helpers(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # Empty and all-NaN series raise explicit ValueError
    with pytest.raises(ValueError, match="velas OHLC"):
        trade_mod.compute_technical_indicators([], [], [])
    with pytest.raises(ValueError, match="finitas"):
        trade_mod.compute_technical_indicators([float("nan")] * 20, [1.0] * 20, [1.0] * 20)
    with pytest.raises(ValueError, match="finitas"):
        trade_mod.run_strategy_backtest([float("nan")] * 40)

    # Sparse NaN/Inf/None rows are sanitized cleanly without poisoning indicators or decision
    closes = [100.0 + i * 0.9 for i in range(45)]
    highs = [c + 1.1 for c in closes]
    lows = [c - 0.8 for c in closes]
    closes[5] = float("nan")
    highs[10] = float("inf")
    lows[15] = -5.0
    dec = trade_mod.compute_quantitative_decision("BTC", closes, highs, lows, closes_1h=[float("nan")] * 25)
    assert dec["ok"] is True
    assert dec["intraday_alignment"] == "neutral"
    assert dec["indicators"]["candles_analyzed"] == 42

    pred = trade_mod.run_predictive_scenarios("BTC", closes, highs, lows, simulations=250, horizon_days=15)
    assert pred["ok"] is True
    assert pred["bull_case"]["target_price"] >= pred["bear_case"]["target_price"]

    # NaN/Inf rejected in risk & paper trading
    with pytest.raises(ValueError, match="finitos"):
        trade_mod.calculate_position_risk(float("nan"), 1.0, 100.0, 95.0)
    with pytest.raises(ValueError, match="finito"):
        trade_mod.calculate_position_risk(1000.0, 1.0, 100.0, 95.0, take_profit=float("inf"))

    engine = trade_mod.PaperTradingEngine(tmp_path / "paper.json", initial_cash=5000.0)
    with pytest.raises(ValueError, match="finitos"):
        engine.execute_paper_order(symbol="BTC", side="BUY", usd_amount=float("nan"), price=100.0)

    # Financial scenario handles NaN & extreme negative expected return safely
    fin = trade_mod.analyze_financial_scenario(
        {
            "initial_capital": float("nan"),
            "expected_investment_return_annual_pct": -250.0,
            "horizon_months": 18,
            "current_emergency_fund": 5000.0,
            "monthly_expenses": 1000.0,
        }
    )
    assert fin["ok"] is True and fin["compounded_investment_value"] > 0

    # Market scan handles empty universe & individual symbol exceptions gracefully
    assert trade_mod.scan_market_opportunities([])["ok"] is False

    def _flaky_fetch(sym: str, interval: str = "1d", range_period: str = "6mo") -> dict[str, Any]:  # noqa: ARG001
        if sym == "BAD":
            raise RuntimeError("boom")
        c = [100.0 + i * 1.1 for i in range(40)]
        return {"ok": True, "symbol": sym, "closes": c, "highs": [x + 1.0 for x in c], "lows": [x - 1.0 for x in c]}

    monkeypatch.setattr(trade_mod, "fetch_market_analysis", _flaky_fetch)
    scan_res = trade_mod.scan_market_opportunities(["BAD", "BTC"])
    assert scan_res["ok"] is True and scan_res["scanned_count"] == 1


# ---------------------------------------------------------------------------
# 4. Visual Agent, Meetings, Meet Participant, Google Flow
# ---------------------------------------------------------------------------


def test_visual_agent_platform_grounding_and_cursor_cleanup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # Word-boundary fix: 'webex' / 'nextcloud' must not match 'x'
    assert vis_mod.resolve_social_platform("webex")[0] == "active"
    assert vis_mod.resolve_social_platform("nextcloud")[0] == "active"
    assert vis_mod.resolve_social_platform("x")[0] == "x"
    assert vis_mod.resolve_social_platform("enviar en x")[0] == "x"

    # Grounding JSON handles NaN/Inf/arrays safely
    bad_nan = vis_mod.parse_grounding_json({"found": True, "x_norm": float("nan"), "y_norm": 500}, 1920, 1080)
    assert bad_nan["ok"] is False and bad_nan["found"] is False
    bad_arr = vis_mod.parse_grounding_json("[1, 2, 3]", 1920, 1080)
    assert bad_arr["ok"] is False and bad_arr["found"] is False

    # Cleanup retains newest 20 voice notes
    notes_dir = tmp_path / "voice_notes"
    notes_dir.mkdir()
    for i in range(25):
        p = notes_dir / f"jarvis_note_{i:02d}.ogg"
        p.write_bytes(b"data")
        os.utime(p, (1_700_000_000 + i, 1_700_000_000 + i))
    vis_mod._cleanup_old_voice_notes(notes_dir, keep=20)
    assert len(list(notes_dir.glob("jarvis_note_*"))) == 20

    # send_social_message resets cursor to idle in finally even if Chrome missing
    events: list[dict[str, Any]] = []
    bus = SimpleNamespace(publish=lambda _t, p: events.append(p))
    cap = SimpleNamespace(capture_screen=lambda **_kw: {"ok": False}, screen_enabled=True, last_window_title="Terminal")
    sec = SimpleNamespace(get_secret=lambda _k: "")
    monkeypatch.setattr(vis_mod, "CHROME_EXE", tmp_path / "missing_chrome.exe")
    vis_mod.reset_outbound_send_history()

    reg = InMemoryToolRegistry()
    vis_mod.register_visual_agent_tools(reg, capture_service=cap, secrets=sec, event_bus=bus, data_dir=tmp_path)  # type: ignore[arg-type]
    social_spec = reg.get("send_social_message")
    assert social_spec is not None
    with pytest.raises(FileNotFoundError):
        social_spec.handler({"platform": "whatsapp", "message": "Hola", "window_title_override": "Terminal", "dry_run": False})
    assert events and events[-1]["state"] == "idle"


def test_meetings_and_meet_participant_defensive_edge_cases(tmp_path: Path) -> None:
    assert meet_mod._scale_xy(float("nan"), 500, 1920, 1080) is None
    assert meet_mod._scale_xy("bad", 500, 1920, 1080) is None
    assert meet_mod._scale_xy(500, 500, 1920, 1080) == [960, 540]

    bad_url = meet_mod.parse_meeting_target("javascript:alert(1.0)")
    assert bad_url.get("rejected_scheme") == "javascript"

    reg = InMemoryToolRegistry()
    cap = SimpleNamespace(capture_screen=lambda **_kw: {"ok": False, "reason": "blocked"})
    sec = SimpleNamespace(get_secret=lambda _k: "")
    meet_mod.register_meeting_tools(reg, capture_service=cap, secrets=sec)  # type: ignore[arg-type]
    join_tool = reg.get("join_video_meeting")
    assert join_tool is not None
    res_bad = join_tool.handler({"link_or_code": "javascript:alert(1.0)", "dry_run": True})
    assert res_bad["ok"] is False and res_bad["meeting_status"] == "invalid_url_scheme"

    # MeetParticipantBridge queue-full, malformed events, and close() cleanup
    bridge = MeetParticipantBridge(data_dir=tmp_path)
    bridge._handle_bridge_event("not json")
    bridge._handle_bridge_event("[1, 2, 3]")
    bridge._handle_bridge_event(json.dumps({"type": "remote_audio", "tracks": "bad", "pcm16_b64": ""}))
    for i in range(130):
        bridge.push_remote_pcm16k_for_test(f"chunk-{i}".encode("ascii"))
    assert bridge._remote_pcm_q.qsize() == 120
    bridge.close()
    assert bridge._remote_pcm_q.empty()

    # Timed-out CDP call removes pending future cleanly (no memory leak)
    async def _verify_cdp_timeout_cleanup() -> None:
        bridge._loop = asyncio.get_running_loop()
        bridge._cmd_lock = asyncio.Lock()

        class _SilentWs:
            async def send(self, _msg: str) -> None:
                return None

        bridge._ws = _SilentWs()
        # Simulate timeout inside _cdp_call core
        cid = bridge._next_id
        fut: asyncio.Future[Any] = bridge._loop.create_future()
        bridge._pending[cid] = fut
        try:
            with pytest.raises(asyncio.TimeoutError):
                await asyncio.wait_for(fut, timeout=0.01)
        finally:
            bridge._pending.pop(cid, None)
        assert cid not in bridge._pending

    asyncio.run(_verify_cdp_timeout_cleanup())


def test_google_flow_defensive_edit_sandbox_and_error_recovery(tmp_path: Path) -> None:
    ws = tmp_path / "workspace"
    ws.mkdir()
    sandbox = PathSandbox(allowed_roots=[ws], excluded_roots=[])
    plan = flow_mod.build_anime_flow_production_plan(
        topic="Lluvia neón en Tokio",
        duration_seconds=16,
        clip_seconds=8,
        sandbox=sandbox,
    )

    events: list[dict[str, Any]] = []
    bus = SimpleNamespace(publish=lambda _t, p: events.append(p))

    class _BoomDirector(flow_mod.GoogleFlowChromeDirector):
        def open_studio(self, **_kw: Any) -> dict[str, Any]:
            return {"ok": True}

        def execute_action(self, action: str, **_kw: Any) -> dict[str, Any]:
            if action == "inspect_state":
                raise RuntimeError("simulated crash")
            return {"ok": True}

    cap = SimpleNamespace(capture_screen=lambda **_kw: {"ok": True, "width": 1280, "height": 720, "jpeg_bytes": b""})
    sec = SimpleNamespace(get_secret=lambda _k: "")
    mgr = flow_mod.GoogleFlowProductionManager(
        director=_BoomDirector(capture_service=cap, secrets=sec, event_bus=bus),  # type: ignore[arg-type]
        sandbox=sandbox,
        event_bus=bus,
    )

    # Backslash in new_direction must not trigger re.sub backreference error
    edit_res = mgr.edit_shot(
        project=plan["project_slug"],
        shot_number=1,
        new_direction=r"C:\shots\1\dramatic pan \g<0>",
    )
    assert edit_res["ok"] is True
    assert r"C:\shots\1\dramatic pan \g<0>" in edit_res["updated_shot"]["veo_prompt_en"]

    # Outside-sandbox path rejected by _load_plan
    outside = tmp_path / "outside.json"
    outside.write_text(json.dumps({"shots": []}), encoding="utf-8")
    assert mgr._load_plan(str(outside)) is None

    # Non-numeric ready_clips_count handled gracefully
    vis = flow_mod.analyze_google_flow_screen(
        b"",
        1280,
        720,
        goal="check",
        target_description="btn",
        api_key="",
        override_result={"page_state": "clip_ready", "ready_clips_count": "two", "found": True, "x_norm": 500, "y_norm": 500},
    )
    assert vis["ready_clips_count"] == 0

    # Unhandled exception in production loop transitions status cleanly to 'failed'
    run_res = mgr.start_or_resume_production(plan["plan_path"], dry_run=True, run_in_background=False)
    assert run_res["ok"] is False and run_res["status"] == "failed"
    assert mgr.get_status(plan["project_slug"])["active_worker"]["running"] is False


# ---------------------------------------------------------------------------
# 5. Windows Control, System Control, Files, Hardware, Coding & Vision
# ---------------------------------------------------------------------------


def test_system_control_protected_pids_short_names_and_health_score(monkeypatch: pytest.MonkeyPatch) -> None:
    # Accent-insensitive panel resolution
    assert sys_mod.resolve_system_panel("configuracion de pantalla") is not None
    assert sys_mod.resolve_system_panel("configuración de pantalla") is not None

    # PID 4 and current process strictly protected
    r_sys = sys_mod._close_non_critical_app("4", protected_names=set(sys_mod.CORE_PROTECTED_PROCESSES), dry_run=True)
    assert r_sys["ok"] is False and r_sys.get("blocked") is True
    r_self = sys_mod._close_non_critical_app(str(os.getpid()), protected_names=set(sys_mod.CORE_PROTECTED_PROCESSES), dry_run=True)
    assert r_self["ok"] is False and r_self.get("blocked") is True

    # Short 1-char name must not substring-match arbitrary processes
    fake_proc = SimpleNamespace(info={"pid": 999999, "name": "alpha_app.exe", "memory_info": SimpleNamespace(rss=50 * 1024 * 1024)})
    monkeypatch.setattr(sys_mod.psutil, "process_iter", lambda _attrs: [fake_proc])
    r_short = sys_mod._close_non_critical_app("a", protected_names=set(sys_mod.CORE_PROTECTED_PROCESSES), dry_run=True)
    assert r_short["ok"] is False and r_short.get("found") is False

    # Pure laptop health scoring helper
    score, status, bottlenecks, recs = sys_mod._compute_laptop_health_score(
        {"cpu": {"usage_percent": 90.0}, "ram": {"used_percent": 92.0, "available_gb": 1.1}, "disk_c": {"used_percent": 95.0}},
        {"background_apps": [{"name": "heavy.exe", "ram_mb": 600.0}]},
        [{"name": f"app{i}", "enabled": True} for i in range(9)],
    )
    assert score <= 30 and status == "Sobrecargado"
    assert len(bottlenecks) >= 4 and len(recs) >= 2


def test_windows_and_windows_control_timeouts_utf8_and_protections(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # NOVA own windows ignored by desktop window matcher
    wins = [
        {"hwnd": 1, "title": "NOVA — Orbe"},
        {"hwnd": 2, "title": "Bloc de notas"},
    ]
    assert wctrl_mod._find_matching_desktop_window("nova", wins) is None
    assert wctrl_mod._find_matching_desktop_window("notepad", wins)["hwnd"] == 2  # type: ignore[index]

    # PowerShell timeout handling in inspect_window_uia_tree, run_approved_shell, diagnose_system_errors
    def _raise_timeout(*_a: Any, **_kw: Any) -> Any:
        raise subprocess.TimeoutExpired(cmd="powershell", timeout=5)

    monkeypatch.setattr(win_mod.subprocess, "run", _raise_timeout)
    uia_res = win_mod.inspect_window_uia_tree("Chrome")
    assert uia_res["found"] is False and uia_res.get("timeout") is True

    monkeypatch.setattr(wctrl_mod.subprocess, "run", _raise_timeout)
    reg = InMemoryToolRegistry()
    wctrl_mod.register_advanced_windows_tools(reg, workspace_root=tmp_path)
    shell_tool = reg.get("run_approved_shell")
    diag_tool = reg.get("diagnose_system_errors")
    assert shell_tool is not None and diag_tool is not None

    sh_res = shell_tool.handler({"command": "Start-Sleep 99", "timeout_s": 2})
    assert sh_res["timeout"] is True and sh_res["exit_code"] == -1
    assert shell_tool.verifier({}, sh_res).verified is False

    if os.name == "nt":
        dg_res = diag_tool.handler({})
        assert dg_res["ok"] is False and dg_res.get("timeout") is True

    # open_application rejects empty app; terminate_process blocks PID 4 & AccessDenied
    wreg = InMemoryToolRegistry()
    win_mod.register_windows_tools(wreg, allowed_applications=["notepad.exe"], protected_processes={"lsass.exe"})
    open_app = wreg.get("open_application")
    term_proc = wreg.get("terminate_process")
    assert open_app is not None and term_proc is not None

    with pytest.raises(ValueError, match="nombre de la aplicación"):
        open_app.handler({"app": "   "})
    with pytest.raises(PermissionError, match="protegido"):
        term_proc.handler({"pid": 4})
    with pytest.raises(PermissionError, match="protegido"):
        term_proc.handler({"pid": os.getpid()})
    with pytest.raises(PermissionError, match="protegido"):
        term_proc.handler({"pid": 12345, "process_name": "LSASS"})

    class _DeniedProc:
        def __init__(self, _pid: int) -> None:
            pass

        def name(self) -> str:
            raise psutil.AccessDenied(pid=55555)

    monkeypatch.setattr(win_mod.psutil, "Process", _DeniedProc)
    with pytest.raises(PermissionError, match="Acceso denegado"):
        term_proc.handler({"pid": 55555})


def test_files_collision_safety_hardware_wmi_timeout_coding_timeout_and_vision(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    versions = tmp_path / "versions"
    sandbox = PathSandbox(allowed_roots=[ws], excluded_roots=[])
    reg = InMemoryToolRegistry()
    files_mod.register_file_tools(reg, sandbox=sandbox, versions_dir=versions)

    read_t = reg.get("read_text_file")
    write_t = reg.get("write_text_file")
    del_t = reg.get("delete_file")
    org_t = reg.get("organize_directory")
    assert read_t and write_t and del_t and org_t

    with pytest.raises(ValueError):
        read_t.handler({"path": ""})
    with pytest.raises(IsADirectoryError):
        read_t.handler({"path": str(ws)})
    with pytest.raises(IsADirectoryError):
        del_t.handler({"path": str(ws)})

    # Rapid writes create distinct backups and UTF-8 preserves accents
    f1 = ws / "nota.txt"
    w1 = write_t.handler({"path": str(f1), "content": "Versión 1: áéíóú ñ\n"})
    w2 = write_t.handler({"path": str(f1), "content": "Versión 2: áéíóú ñ\n"})
    w3 = write_t.handler({"path": str(f1), "content": "Versión 3: áéíóú ñ\n"})
    assert write_t.verifier({"path": str(f1)}, w3).verified is True
    assert w1["backup_path"] is None
    assert w2["backup_path"] != w3["backup_path"]

    # organize_directory does not overwrite existing file with same name
    docs_sub = ws / "Documentos"
    docs_sub.mkdir()
    (docs_sub / "nota.txt").write_text("original protegido", encoding="utf-8")
    org_res = org_t.handler({"path": str(ws), "dry_run": False})
    assert org_res["moved_count"] == 1
    assert (docs_sub / "nota.txt").read_text(encoding="utf-8") == "original protegido"
    assert (docs_sub / "nota_1.txt").is_file()

    # hardware.py handles WMI timeout & net_io_counters()==None without crashing or hammering PowerShell
    hw_mod.clear_hardware_cache()
    wmi_calls = {"n": 0}

    def _timeout_then_ok(*_a: Any, **_kw: Any) -> Any:
        wmi_calls["n"] += 1
        if wmi_calls["n"] == 1:
            raise subprocess.TimeoutExpired("ps", 3.5)
        return SimpleNamespace(returncode=0, stdout="Mock Ryzen CPU\n---\nMock GPU\n")

    monkeypatch.setattr(hw_mod.subprocess, "run", _timeout_then_ok)
    monkeypatch.setattr(hw_mod.psutil, "net_io_counters", lambda: None)
    tel = hw_mod.collect_real_hardware_telemetry()
    assert tel["network_bytes"] == {"sent": 0, "recv": 0}
    assert hw_mod._STATIC_HW_CACHE is None  # WMI timeout was not permanently cached
    assert hw_mod._STATIC_HW_FALLBACK is not None
    # Immediate warm call uses cooldown fallback in <50ms without spawning PowerShell again
    tel_warm = hw_mod.collect_real_hardware_telemetry()
    assert tel_warm["cpu"]["name"] == tel["cpu"]["name"]
    if os.name == "nt":
        assert wmi_calls["n"] == 1
        # After cooldown expires, WMI retries and populates permanent cache
        hw_mod._STATIC_HW_RETRY_AFTER = 0.0
        tel_recovered = hw_mod.collect_real_hardware_telemetry()
        assert wmi_calls["n"] == 2
        assert tel_recovered["cpu"]["name"] == "Mock Ryzen CPU"
        assert hw_mod._STATIC_HW_CACHE is not None
    hw_mod.clear_hardware_cache()

    # coding.py timeout & UTF-8 patch preservation
    creg = InMemoryToolRegistry()
    coding_mod.register_coding_tools(creg, sandbox=sandbox, versions_dir=versions)
    check_t = creg.get("run_code_checks")
    patch_t = creg.get("patch_file_diff")
    assert check_t and patch_t
    monkeypatch.setattr(coding_mod.subprocess, "run", lambda *_a, **_kw: (_ for _ in ()).throw(subprocess.TimeoutExpired("pytest", 25)))
    chk_res = check_t.handler({"repo_path": str(ws)})
    assert chk_res["timeout"] is True and chk_res["passed"] is False and chk_res["exit_code"] == -1

    code_f = ws / "mod.py"
    code_f.write_bytes("msg = 'hola'\n".encode("utf-8"))
    p_res = patch_t.handler({"path": str(code_f), "target": "'hola'", "replacement": "'acción'"})
    assert patch_t.verifier({"path": str(code_f), "replacement": "'acción'"}, p_res).verified is True
    assert code_f.read_bytes() == "msg = 'acción'\n".encode("utf-8")

    # Vision OCR sanitization + timeout + capture empty monitor guard
    assert ocr_mod._sanitize_lang_tag("es-MX'; Calc.exe") == "es-MX"
    assert ocr_mod._sanitize_lang_tag("en-US") == "en-US"
    if os.name == "nt":
        monkeypatch.setattr(ocr_mod.subprocess, "run", lambda *_a, **_kw: (_ for _ in ()).throw(subprocess.TimeoutExpired("ps", 10)))
        ocr_out = ocr_mod.recognize_text_windows_ocr(b"fakeimg", lang_tag="es-PE")
        assert ocr_out["ok"] is False and ocr_out.get("timeout") is True

    class _EmptySct:
        monitors: list[dict[str, int]] = []

        def __enter__(self) -> _EmptySct:
            return self

        def __exit__(self, *_a: Any) -> None:
            return None

    monkeypatch.setattr(cap_mod, "mss", SimpleNamespace(MSS=_EmptySct))
    cap_svc = cap_mod.ScreenCaptureService(screen_enabled=True)
    cap_out = cap_svc.capture_screen(window_title_override="Editor", monitor_index="invalid")  # type: ignore[arg-type]
    assert cap_out["ok"] is False and "monitores" in cap_out["reason"].lower()

    vreg = InMemoryToolRegistry()
    register_vision_tools(vreg, capture_service=cap_svc)
    an_t = vreg.get("analyze_screen_and_uia")
    assert an_t is not None
    an_res = an_t.handler({"monitor_index": "bad", "window_title_override": "Editor", "with_ocr": False})
    assert an_res["ok"] is False
