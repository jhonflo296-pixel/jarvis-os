from __future__ import annotations

import asyncio
import io
import json
import shutil
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from PIL import Image

from jarvis.app import build_runtime
from jarvis.core.contracts import OperatingMode, TaskState, TaskStatus
from jarvis.core.orchestrator import _format_mission_results
from jarvis.core.planner import CognitivePlanner
from jarvis.core.router import ModelRouter
from jarvis.providers.llm import LocalHeuristicPlannerProvider
from jarvis.tools.browser import PLATFORM_SHORTCUTS
from jarvis.tools.registry import InMemoryToolRegistry
from jarvis.tools.visual_agent import (
    _downscale_jpeg_for_grounding,
    decide_next_visual_step,
    parse_visual_operator_step,
)
from jarvis.ui.agent_cursor import JarvisAgentCursorWidget
from jarvis.voice.live_session import (
    LIVE_FAST_TOOLS,
    VOICE_LIVE_COMPACT_INSTRUCTION,
    VOICE_SYSTEM_INSTRUCTION,
    LiveVoiceBridge,
)


def _isolated_repo(tmp_path: Path, name: str = "jarvis_v83") -> Path:
    repo_src = Path(__file__).resolve().parents[2]
    tmp_repo = tmp_path / name
    tmp_repo.mkdir(parents=True, exist_ok=True)
    shutil.copytree(repo_src / "configs", tmp_repo / "configs")
    return tmp_repo


def _make_fake_capture(monkeypatch: pytest.MonkeyPatch, rt: Any, *, screen_changed: bool = True) -> None:
    monkeypatch.setattr(
        rt.capture,
        "capture_screen",
        lambda **_kw: {
            "ok": True,
            "blocked": False,
            "width": 1920,
            "height": 1080,
            "jpeg_bytes": b"fake-jpeg-1080p",
            "screen_changed": screen_changed,
            "window_title": "Cloudflare Dashboard - Google Chrome",
        },
    )


def test_downscale_grounding_preserves_hd_720p_quality() -> None:
    img = Image.new("RGB", (1920, 1080), color=(24, 48, 80))
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=85)
    out_bytes = _downscale_jpeg_for_grounding(buf.getvalue())
    with Image.open(io.BytesIO(out_bytes)) as scaled:
        assert scaled.width == 1280
        assert scaled.height == 720


def test_parse_and_guard_blocks_captcha_and_sensitive_fields() -> None:
    parsed = parse_visual_operator_step(
        '```json\n{"status": "continue", "action": "click", "x_norm": 500, "y_norm": 250, "element_label": "Add a site", "thought": "Botón principal"}\n```',
        1920,
        1080,
    )
    assert parsed["ok"] is True
    assert parsed["px"] == 960
    assert parsed["py"] == 270
    assert parsed["has_coords"] is True

    captcha_guarded = decide_next_visual_step(
        b"",
        1920,
        1080,
        "Entrar a Cloudflare",
        api_key="",
        override_result={
            "status": "continue",
            "blocker_type": "none",
            "action": "click",
            "x_norm": 400,
            "y_norm": 500,
            "element_label": "Verify you are human Cloudflare Turnstile checkbox",
            "thought": "Intentar marcar Turnstile CAPTCHA",
        },
    )
    assert captcha_guarded["status"] == "awaiting_user_input"
    assert captcha_guarded["blocker_type"] == "captcha_required"
    assert captcha_guarded["action"] == "wait"
    assert "CAPTCHA" in captcha_guarded["user_action_prompt"]

    pw_guarded = decide_next_visual_step(
        b"",
        1920,
        1080,
        "Iniciar sesión en Yunamo",
        api_key="",
        override_result={
            "status": "continue",
            "blocker_type": "none",
            "action": "type_text",
            "x_norm": 500,
            "y_norm": 420,
            "element_label": "Campo Contraseña / Password",
            "text": "123456",
            "thought": "Rellenar contraseña del usuario",
        },
    )
    assert pw_guarded["status"] == "awaiting_user_input"
    assert pw_guarded["blocker_type"] == "credentials_required"
    assert pw_guarded["action"] == "wait"
    assert pw_guarded["user_action_prompt"]


def test_operate_screen_and_web_multistep_pause_resume_and_stuck_guard(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rt = build_runtime(_isolated_repo(tmp_path, "v83_loop"), offline=True)
    events: list[dict[str, Any]] = []
    sub = rt.event_bus.subscribe("agent.cursor", lambda _t, p: events.append(p))
    try:
        _make_fake_capture(monkeypatch, rt, screen_changed=True)

        # 1. Multi-step dry_run flow ending cleanly
        res_ok, _, _ = rt.executor.execute_step(
            task_id="t_v83_1",
            step_id="s1",
            correlation_id="c1",
            tool_name="operate_screen_and_web",
            arguments={
                "goal": "Enlazar dominio Yunamo con Cloudflare",
                "start_url": "https://yunamo.com",
                "dry_run": True,
                "max_steps": 6,
                "override_steps": [
                    {"status": "continue", "action": "click", "x_norm": 300, "y_norm": 200, "element_label": "Add a site", "thought": "Abrir formulario de dominio"},
                    {"status": "continue", "action": "type_text", "x_norm": 500, "y_norm": 350, "text": "midominio.loc.cc", "element_label": "Dominio", "thought": "Ingresar dominio"},
                    {"status": "continue", "action": "paste_text", "x_norm": 500, "y_norm": 420, "text": "ns1.cloudflare.com", "element_label": "Nameserver", "thought": "Pegar nameserver"},
                    {"status": "continue", "action": "scroll_down", "scroll_amount": 360, "element_label": "Bajar", "thought": "Ver botón guardar"},
                    {"status": "completed", "action": "done", "thought": "Dominio enlazado correctamente con Cloudflare."},
                ],
            },
            mode=OperatingMode.OPERATOR,
        )
        assert res_ok.ok and res_ok.verified
        out = res_ok.output
        assert out["status"] == "completed"
        assert out["can_resume"] is False
        assert out["steps_completed"] == 5  # start_url + 4 UI steps
        assert any(ev.get("state") == "thinking" for ev in events)
        assert any(ev.get("state") == "click" for ev in events)
        assert events[-1].get("state") == "idle"

        # 2. Pause on login -> check status -> resume to completion
        events.clear()
        res_pause, _, _ = rt.executor.execute_step(
            task_id="t_v83_2",
            step_id="s1",
            correlation_id="c2",
            tool_name="operate_screen_and_web",
            arguments={
                "goal": "Configurar DNS en Cloudflare",
                "dry_run": True,
                "max_steps": 4,
                "override_steps": [
                    {"status": "continue", "action": "click", "x_norm": 600, "y_norm": 120, "element_label": "Log in", "thought": "Abrir acceso"},
                    {
                        "status": "awaiting_user_input",
                        "blocker_type": "login_required",
                        "user_action_prompt": "Inicia sesión en Cloudflare con tu correo y contraseña, y dime 'listo'.",
                        "x_norm": 500,
                        "y_norm": 450,
                        "element_label": "Email/Password",
                    },
                ],
            },
            mode=OperatingMode.OPERATOR,
        )
        assert res_pause.ok and res_pause.verified
        assert res_pause.output["status"] == "awaiting_user_input"
        assert res_pause.output["can_resume"] is True
        assert res_pause.output["steps_completed"] == 1
        assert any(ev.get("state") == "waiting_user" for ev in events)

        res_status, _, _ = rt.executor.execute_step(
            task_id="t_v83_2s",
            step_id="s1",
            correlation_id="c2",
            tool_name="operate_screen_and_web",
            arguments={"action": "status"},
            mode=OperatingMode.OPERATOR,
        )
        assert res_status.ok and res_status.output["status"] == "awaiting_user_input"

        res_resume, _, _ = rt.executor.execute_step(
            task_id="t_v83_2r",
            step_id="s1",
            correlation_id="c2",
            tool_name="operate_screen_and_web",
            arguments={
                "action": "resume",
                "resume_note": "Ya inicié sesión",
                "dry_run": True,
                "override_steps": [
                    {"status": "continue", "action": "click", "x_norm": 700, "y_norm": 500, "element_label": "Continuar Plan Gratis", "thought": "Seleccionar plan"},
                    {"status": "completed", "action": "done", "thought": "DNS completado en Cloudflare."},
                ],
            },
            mode=OperatingMode.OPERATOR,
        )
        assert res_resume.ok and res_resume.output["status"] == "completed"
        assert res_resume.output["steps_completed"] == 2
        assert res_resume.output["goal"] == "Configurar DNS en Cloudflare"

        res_cancel, _, _ = rt.executor.execute_step(
            task_id="t_v83_cancel",
            step_id="s1",
            correlation_id="c2c",
            tool_name="operate_screen_and_web",
            arguments={"action": "cancel"},
            mode=OperatingMode.OPERATOR,
        )
        assert not res_cancel.ok and not res_cancel.verified and res_cancel.output["status"] == "cancelled"

        # 3. Stuck-loop detection when 3 consecutive identical actions yield screen_changed=False
        _make_fake_capture(monkeypatch, rt, screen_changed=False)
        stuck_step = {"status": "continue", "action": "click", "x_norm": 400, "y_norm": 400, "element_label": "Mismo Botón", "thought": "Click repetido"}
        res_stuck, _, _ = rt.executor.execute_step(
            task_id="t_v83_stuck",
            step_id="s1",
            correlation_id="c3",
            tool_name="operate_screen_and_web",
            arguments={
                "goal": "Probar bloqueo sin cambio",
                "dry_run": True,
                "max_steps": 5,
                "override_steps": [stuck_step, stuck_step, stuck_step, stuck_step],
            },
            mode=OperatingMode.OPERATOR,
        )
        assert res_stuck.ok and res_stuck.output["status"] == "needs_guidance"
        assert res_stuck.output["can_resume"] is True
        assert res_stuck.output["steps_completed"] == 3
    finally:
        rt.event_bus.unsubscribe(sub)
        rt.shutdown()


def test_agent_cursor_waiting_user_state_and_dpi_scaling(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from PySide6.QtGui import QGuiApplication, QPixmap
    from PySide6.QtWidgets import QApplication

    app = QApplication.instance() or QApplication([])
    rt = build_runtime(_isolated_repo(tmp_path, "v83_cursor"), offline=True)
    cur = JarvisAgentCursorWidget(rt)
    moved_to: list[tuple[int, int]] = []

    fake_screen = SimpleNamespace(devicePixelRatio=lambda: 1.5)
    try:
        with monkeypatch.context() as mp:
            mp.setattr(QGuiApplication, "primaryScreen", staticmethod(lambda: fake_screen))
            mp.setattr(cur, "move", lambda x, y: moved_to.append((int(x), int(y))))
            rt.event_bus.publish("agent.cursor", {"state": "waiting_user", "x": 1500, "y": 900, "label": "Tu turno: login"})
            cur.process_pending_events()

        assert cur._state == "waiting_user"
        assert cur._target_x == 1500.0 and cur._target_y == 900.0
        # Physical (1500, 900) / 1.5 DPR = logical (1000, 600) minus HOTSPOT (18, 18) -> (982, 582)
        assert moved_to and moved_to[-1] == (982, 582)
        pix = QPixmap(cur.size())
        cur.render(pix)
        assert not pix.isNull()
        app.processEvents()
    finally:
        cur.close()
        rt.shutdown()


def test_planner_and_heuristic_routes_universal_web_and_cursor_without_regressions() -> None:
    heuristic = LocalHeuristicPlannerProvider()
    router = ModelRouter({"local_offline": heuristic}, priority=["local_offline"], offline_only=True)
    planner = CognitivePlanner(router, InMemoryToolRegistry())

    assert "cloudflare" in PLATFORM_SHORTCUTS
    assert "yunamo" in PLATFORM_SHORTCUTS
    assert "vercel" in PLATFORM_SHORTCUTS

    # Positive visual automation & click routes
    s_link, ok_link = heuristic._plan_clauses("Enlaza mi dominio de Yunamo con Cloudflare")
    assert ok_link and len(s_link) == 1
    assert s_link[0]["tool_name"] == "operate_screen_and_web"
    assert s_link[0]["arguments"]["action"] == "run"
    assert s_link[0]["arguments"]["start_url"] == "https://yunamo.com"
    assert planner.classify_intent("Enlaza mi dominio de Yunamo con Cloudflare").requires_tools is True

    s_reg, ok_reg = heuristic._plan_clauses("Regístrate en Vercel y crea una cuenta")
    assert ok_reg and len(s_reg) == 1
    assert s_reg[0]["tool_name"] == "operate_screen_and_web"
    assert s_reg[0]["arguments"]["start_url"] == "https://vercel.com"

    s_click, ok_click = heuristic._plan_clauses("Haz clic en el botón Add a site")
    assert ok_click and len(s_click) == 1
    assert s_click[0]["tool_name"] == "interact_with_screen"
    assert s_click[0]["arguments"]["focus_browser"] is True

    s_res, ok_res = heuristic._plan_clauses("Ya inicié sesión, continúa con la tarea")
    assert ok_res and len(s_res) == 1
    assert s_res[0]["tool_name"] == "operate_screen_and_web"
    assert s_res[0]["arguments"]["action"] == "resume"

    # Zero regression on existing deterministic domains
    s_open, ok_open = heuristic._plan_clauses("Abre https://www.cloudflare.com")
    assert ok_open and len(s_open) == 1 and s_open[0]["tool_name"] == "open_browser_url"

    s_web, ok_web = heuristic._plan_clauses("Busca en la web cómo enlazar Yunamo con Cloudflare")
    assert ok_web and len(s_web) == 1 and s_web[0]["tool_name"] == "web_search"

    s_anime, ok_anime = heuristic._plan_clauses("Genera un video de anime de 1 minuto sobre samuráis")
    assert ok_anime and len(s_anime) == 1 and s_anime[0]["tool_name"] == "produce_anime_video_google_flow"

    s_wa, ok_wa = heuristic._plan_clauses("Envía un mensaje en WhatsApp a Ana diciendo hola")
    assert ok_wa and len(s_wa) == 1 and s_wa[0]["tool_name"] == "send_social_message"


def test_orchestrator_formats_visual_operator_pause_and_completion() -> None:
    t_pause = TaskState(
        correlation_id="c_vp",
        source="voice",
        scope="local",
        goal="Enlazar Cloudflare",
        status=TaskStatus.SUCCEEDED,
        mode=OperatingMode.OPERATOR,
        step_results={
            "s1": {
                "output": {
                    "ok": True,
                    "status": "awaiting_user_input",
                    "blocker_type": "login_required",
                    "user_action_prompt": "Ingresa tu contraseña de Cloudflare y dime 'listo'.",
                    "steps_completed": 2,
                    "can_resume": True,
                }
            }
        },
    )
    txt_pause = _format_mission_results(t_pause)
    assert "Pausa visual (login_required)" in txt_pause
    assert "contraseña de Cloudflare" in txt_pause

    t_done = TaskState(
        correlation_id="c_vd",
        source="voice",
        scope="local",
        goal="Enlazar Cloudflare",
        status=TaskStatus.SUCCEEDED,
        mode=OperatingMode.OPERATOR,
        step_results={
            "s1": {
                "output": {
                    "ok": True,
                    "status": "completed",
                    "blocker_type": "none",
                    "summary_es": "Dominio añadido y nameservers copiados.",
                    "steps_completed": 4,
                    "can_resume": False,
                }
            }
        },
    )
    txt_done = _format_mission_results(t_done)
    assert "Operador visual [completed, 4 pasos]" in txt_done
    assert "Dominio añadido" in txt_done


@pytest.mark.asyncio
async def test_live_voice_v83_budgets_dispatch_and_timeout(tmp_path: Path) -> None:
    assert len(LIVE_FAST_TOOLS) <= 8
    raw_compact = json.dumps([t.model_dump(exclude_none=True) for t in LIVE_FAST_TOOLS], ensure_ascii=False)
    assert len(raw_compact) < 3950
    assert len(VOICE_LIVE_COMPACT_INSTRUCTION) < 3970
    assert len(VOICE_LIVE_COMPACT_INSTRUCTION) * 3 < len(VOICE_SYSTEM_INSTRUCTION)
    assert "operate_screen_and_web" in [t.name for t in LIVE_FAST_TOOLS]
    assert "no tengo cursor" in VOICE_LIVE_COMPACT_INSTRUCTION
    assert "operate_screen_and_web" in VOICE_LIVE_COMPACT_INSTRUCTION

    op_args = LiveVoiceBridge._extract_run_jarvis_tool_args(
        "operate_screen_and_web",
        {
            "tool_name": "operate_screen_and_web",
            "query": "Enlaza Yunamo con Cloudflare",
            "url": "https://dash.cloudflare.com",
            "max_steps": "10",
            "arguments": {},
        },
    )
    assert op_args["goal"] == "Enlaza Yunamo con Cloudflare"
    assert op_args["start_url"] == "https://dash.cloudflare.com"
    assert op_args["max_steps"] == 10

    rt = build_runtime(_isolated_repo(tmp_path, "v83_voice"), offline=True)
    bridge = LiveVoiceBridge(rt, model="gemini-3.8-live")
    try:
        # Backward compatibility: change_jarvis_voice still works both directly and via run_jarvis_tool
        v_list = await bridge._run_voice_tool_body("run_jarvis_tool", {"tool_name": "change_jarvis_voice", "arguments": {"action": "list"}})
        assert v_list["ok"] is True and len(v_list["available_voices"]) >= 6

        # Timeout check: operate_screen_and_web receives 75s instead of 25s
        seen_timeouts: list[float] = []
        real_wait_for = asyncio.wait_for

        async def _spy_wait_for(coro: Any, timeout: float | None = None) -> Any:
            seen_timeouts.append(float(timeout or 0.0))
            return await real_wait_for(coro, timeout=timeout)

        bridge_call = SimpleNamespace(id="c_op_1", name="operate_screen_and_web", args={"action": "status"})
        orig_wait_for = asyncio.wait_for
        asyncio.wait_for = _spy_wait_for  # type: ignore[assignment]
        try:
            resp = await bridge._execute_single_voice_call(bridge_call)
        finally:
            asyncio.wait_for = orig_wait_for  # type: ignore[assignment]
        assert seen_timeouts == [75.0]
        assert resp.response["result"]["ok"] is True
    finally:
        bridge.stop()
        rt.shutdown()
