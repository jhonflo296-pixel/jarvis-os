from __future__ import annotations

import io
import json
import shutil
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from PIL import Image

import jarvis.tools.visual_agent as vis_mod
from jarvis.app import build_runtime
from jarvis.core.contracts import OperatingMode, RiskLevel
from jarvis.tools.visual_agent import (
    _VALID_OPERATOR_ACTIONS,
    _detect_physical_mouse_takeover,
    clear_visual_safety_stop,
    decide_next_visual_step,
    is_visual_safety_stop_set,
    locate_guidance_targets,
    parse_visual_operator_step,
    trigger_visual_safety_stop,
)


def _isolated_repo(tmp_path: Path, name: str = "jarvis_v85") -> Path:
    repo_src = Path(__file__).resolve().parents[2]
    tmp_repo = tmp_path / name
    tmp_repo.mkdir(parents=True, exist_ok=True)
    shutil.copytree(repo_src / "configs", tmp_repo / "configs")
    return tmp_repo


def _make_fake_capture(
    monkeypatch: pytest.MonkeyPatch,
    rt: Any,
    *,
    window_title: str = "Panel - Google Chrome",
    screen_changed: bool | list[bool] = True,
) -> None:
    calls = {"n": 0}

    def _cap(**_kw: Any) -> dict[str, Any]:
        if isinstance(screen_changed, list):
            idx = min(calls["n"], len(screen_changed) - 1)
            changed = bool(screen_changed[idx])
        else:
            changed = bool(screen_changed)
        calls["n"] += 1
        return {
            "ok": True,
            "blocked": False,
            "width": 1920,
            "height": 1080,
            "jpeg_bytes": b"fake-jpeg-1080p",
            "screen_changed": changed,
            "window_title": window_title,
        }

    monkeypatch.setattr(rt.capture, "capture_screen", _cap)


def test_locate_guidance_targets_validation_and_http_contract(monkeypatch: pytest.MonkeyPatch) -> None:
    # Offline override clamps coords, enforces 1..4 cap, fills defaults, and exposes both px/py and x/y
    raw_override = {
        "summary_es": "Sigue estos pasos en el panel.",
        "annotations": [
            {"kind": "circle", "x_norm": 500, "y_norm": 250, "w_norm": 100, "h_norm": 80, "label": "Guardar", "note": "Pulsa aquí", "step_number": 1, "color": "#22d3ee"},
            {"kind": "unknown_kind", "x_norm": -50, "y_norm": 1200, "label": "Clamp", "note": "Esquina", "color": "not-a-color"},
            {"kind": "arrow", "x_norm": 200, "y_norm": 300, "label": "Paso 3", "note": "Siguiente"},
            {"kind": "note", "x_norm": 700, "y_norm": 600, "label": "Nota", "note": "Revisa el resumen"},
            {"kind": "box", "x_norm": 800, "y_norm": 800, "label": "Extra descartado", "note": "No debe entrar"},
            {"kind": "box", "x_norm": None, "y_norm": None, "label": "Inválido"},
        ],
    }
    parsed = locate_guidance_targets(b"fake", 1920, 1080, "Cómo guardar", api_key="", override_result=raw_override)
    assert parsed["ok"] is True
    assert parsed["summary_es"] == "Sigue estos pasos en el panel."
    anns = parsed["annotations"]
    assert len(anns) == 4
    first = anns[0]
    assert first["kind"] == "circle"
    assert (first["x_norm"], first["y_norm"]) == (500, 250)
    assert (first["px"], first["py"]) == (960, 270)
    assert (first["x"], first["y"]) == (960, 270)
    assert first["width"] == 192 and first["height"] == 86
    assert first["color"] == "#22d3ee" and first["step_number"] == 1
    assert anns[1]["kind"] == "circle"
    assert (anns[1]["x_norm"], anns[1]["y_norm"]) == (0, 1000)
    assert anns[1]["color"] == "#38bdf8"

    # Missing API key returns clean error
    no_key = locate_guidance_targets(b"fake", 1920, 1080, "Dónde clic", api_key="")
    assert no_key["ok"] is False and no_key["annotations"] == []

    # HTTP call uses gemini-3.1-flash-lite, store=False, and 1280x720 JPEG downscale
    img = Image.new("RGB", (1920, 1080), color=(20, 30, 50))
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=90)
    captured_req: list[dict[str, Any]] = []

    def _fake_post(url: str, *, headers: Any = None, json: Any = None) -> Any:
        captured_req.append({"url": url, "json": json})
        return SimpleNamespace(
            status_code=200,
            json=lambda: {
                "steps": [
                    {
                        "type": "model_output",
                        "content": [
                            {
                                "type": "text",
                                "text": '{"found":true, "confidence":0.98, "summary_es": "Haz clic en Añadir.", "annotations": [{"kind": "box", "w_norm":60, "h_norm":28, "confidence":0.98, "x_norm": 400, "y_norm": 500, "label": "Añadir", "note": "Botón azul", "step_number": 1}]}',
                            }
                        ],
                    }
                ]
            },
        )

    monkeypatch.setattr(vis_mod._VISION_HTTP, "post", _fake_post)
    res_http = locate_guidance_targets(
        buf.getvalue(),
        1920,
        1080,
        "Dónde añado un sitio",
        api_key="test-key",
        window_title="Cloudflare",
        target_app="Chrome",
    )
    assert res_http["ok"] is True
    assert len(res_http["annotations"]) == 1
    assert res_http["annotations"][0]["kind"] == "box"
    assert captured_req[0]["json"]["model"] == "gemini-3.1-flash-lite"
    assert captured_req[0]["json"]["store"] is False


def test_guide_on_screen_show_clear_and_zero_clicks(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    rt = build_runtime(_isolated_repo(tmp_path, "v85_guide"), offline=True)
    guidance_events: list[dict[str, Any]] = []
    sub = rt.event_bus.subscribe("agent.guidance", lambda _t, p: guidance_events.append(p))
    win32_calls: list[str] = []
    try:
        spec = rt.registry.get_spec("guide_on_screen")
        assert spec is not None and spec.risk_level == RiskLevel.R0

        _make_fake_capture(monkeypatch, rt, window_title="ChatGPT")
        monkeypatch.setattr(vis_mod, "perform_click_at", lambda *_a, **_kw: win32_calls.append("click") or (0, 0))
        monkeypatch.setattr(vis_mod, "send_unicode_text", lambda *_a, **_kw: win32_calls.append("type") or 0)
        monkeypatch.setattr(vis_mod, "send_vk_combo", lambda *_a, **_kw: win32_calls.append("key") or True)

        res_show, _, _ = rt.executor.execute_step(
            task_id="t_v85_g1",
            step_id="s1",
            correlation_id="c1",
            tool_name="guide_on_screen",
            arguments={
                "goal": "Muéstrame dónde enviar el mensaje",
                "target_app": "ChatGPT",
                "ttl_seconds": 15.0,
                "dry_run": True,
                "override_guidance": {
                    "summary_es": "El botón Enviar está abajo a la derecha.",
                    "annotations": [
                        {
                            "kind": "circle",
                            "x_norm": 850,
                            "y_norm": 900,
                            "label": "Enviar",
                            "note": "Haz clic aquí para enviar",
                            "step_number": 1,
                        }
                    ],
                },
            },
            mode=OperatingMode.COPILOT,
        )
        assert res_show.ok and res_show.verified
        out = res_show.output
        assert out["mode"] == "guide"
        assert out["count"] == 1
        assert out["can_escalate"] is True
        assert out["target_app"] == "ChatGPT"
        assert win32_calls == []
        assert len(guidance_events) == 1
        assert guidance_events[0]["action"] == "show"
        assert guidance_events[0]["ttl_seconds"] == 15.0
        assert guidance_events[0]["goal"] == "Muéstrame dónde enviar el mensaje"
        assert guidance_events[0]["annotations"][0]["px"] == 1632

        # Persisted last_guided_target saved in latest_session.json
        session_file = rt.data_dir / "workspace" / "visual_sessions" / "latest_session.json"
        saved = json.loads(session_file.read_text(encoding="utf-8"))
        assert saved["last_guided_target"]["goal"] == "Muéstrame dónde enviar el mensaje"
        assert saved["last_guided_target"]["target_app"] == "ChatGPT"

        # Clear publishes agent.guidance clear
        res_clear, _, _ = rt.executor.execute_step(
            task_id="t_v85_g2",
            step_id="s1",
            correlation_id="c2",
            tool_name="guide_on_screen",
            arguments={"action": "clear"},
            mode=OperatingMode.COPILOT,
        )
        assert res_clear.ok and res_clear.verified
        cleared = res_clear.output
        assert cleared["ok"] and cleared["cleared"] and cleared["mode"] == "guide_cleared"
        assert cleared["marks_drawn"] == 0 and cleared["annotations"] == []
        assert not cleared["capture_performed"] and cleared["status"] == "cleared"
        assert "quité las marcas" in cleared["summary_es"]
        assert guidance_events[-1] == {"action": "clear", "reason": "user_clear"}
        assert win32_calls == []
    finally:
        rt.event_bus.unsubscribe(sub)
        rt.shutdown()


def test_operate_mode_guide_and_escalate_last_guide(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    rt = build_runtime(_isolated_repo(tmp_path, "v85_escalate"), offline=True)
    guidance_events: list[dict[str, Any]] = []
    sub = rt.event_bus.subscribe("agent.guidance", lambda _t, p: guidance_events.append(p))
    try:
        spec = rt.registry.get_spec("operate_screen_and_web")
        assert spec is not None
        assert spec.parameters_schema.get("mode") == "string"
        assert spec.parameters_schema.get("speed") == "string"

        _make_fake_capture(monkeypatch, rt, window_title="Cloudflare - Google Chrome")
        # Escalating with no saved guide returns no_guided_target
        res_empty, _, _ = rt.executor.execute_step(
            task_id="t_v85_e0",
            step_id="s1",
            correlation_id="c0",
            tool_name="operate_screen_and_web",
            arguments={"action": "escalate_last_guide", "dry_run": True},
            mode=OperatingMode.OPERATOR,
        )
        assert res_empty.ok is False
        assert res_empty.output["status"] == "no_guided_target"

        # 1. mode='guide' delegates to guide_on_screen without clicking
        clicks: list[Any] = []
        monkeypatch.setattr(vis_mod, "perform_click_at", lambda *_a, **_kw: clicks.append(1) or (0, 0))
        res_g, _, _ = rt.executor.execute_step(
            task_id="t_v85_e1",
            step_id="s1",
            correlation_id="c1",
            tool_name="operate_screen_and_web",
            arguments={
                "mode": "guide",
                "goal": "Señala el botón Add a site",
                "start_url": "https://dash.cloudflare.com",
                "target_app": "Chrome",
                "dry_run": True,
                "override_guidance": {
                    "summary_es": "Aquí está Add a site.",
                    "annotations": [
                        {"kind": "box", "x_norm": 300, "y_norm": 200, "label": "Add a site", "note": "Clic para agregar"},
                    ],
                },
            },
            mode=OperatingMode.OPERATOR,
        )
        assert res_g.ok and res_g.output["mode"] == "guide"
        assert res_g.output["can_escalate"] is True
        assert clicks == []
        assert guidance_events[-1]["action"] == "show"

        # 2. escalate_last_guide clears overlay and clicks direct first guided target without api_key/override_steps
        #    and also stays offline when dry_run=True even if an API key is configured.
        monkeypatch.setattr(rt.secrets, "get_secret", lambda _k: "")
        res_esc, _, _ = rt.executor.execute_step(
            task_id="t_v85_e2",
            step_id="s1",
            correlation_id="c2",
            tool_name="operate_screen_and_web",
            arguments={"action": "escalate_last_guide", "speed": "turbo", "dry_run": True},
            mode=OperatingMode.OPERATOR,
        )
        assert res_esc.ok and res_esc.verified
        out = res_esc.output
        assert out["status"] == "completed"
        assert out["escalated_from_guide"] is True
        assert out["speed"] == "turbo"
        assert out["goal"] == "Señala el botón Add a site"
        assert out["steps_completed"] == 1
        assert out["steps_log"][0]["action"] == "click"
        assert out["steps_log"][0]["target_xy"] == [576, 216]
        assert guidance_events[-1] == {"action": "clear"}

        # 2b. With a non-empty API key in dry_run=True, escalate_last_guide still uses guided target offline
        res_g2, _, _ = rt.executor.execute_step(
            task_id="t_v85_e2g",
            step_id="s1",
            correlation_id="c2g",
            tool_name="guide_on_screen",
            arguments={
                "goal": "Señala Guardar",
                "dry_run": True,
                "override_guidance": {
                    "annotations": [{"kind": "circle", "x_norm": 250, "y_norm": 500, "label": "Guardar"}],
                },
            },
            mode=OperatingMode.COPILOT,
        )
        assert res_g2.ok
        monkeypatch.setattr(rt.secrets, "get_secret", lambda _k: "fake-env-key")
        res_esc_dry, _, _ = rt.executor.execute_step(
            task_id="t_v85_e2d",
            step_id="s1",
            correlation_id="c2d",
            tool_name="operate_screen_and_web",
            arguments={"action": "escalate_last_guide", "dry_run": True},
            mode=OperatingMode.OPERATOR,
        )
        assert res_esc_dry.ok and res_esc_dry.output["status"] == "completed"
        assert res_esc_dry.output["steps_log"][0]["target_xy"] == [480, 540]

        # 3. action='clear_guide' cleans overlay
        res_cg, _, _ = rt.executor.execute_step(
            task_id="t_v85_e3",
            step_id="s1",
            correlation_id="c3",
            tool_name="operate_screen_and_web",
            arguments={"action": "clear_guide"},
            mode=OperatingMode.OPERATOR,
        )
        assert res_cg.ok and res_cg.output["cleared"] is True
    finally:
        rt.event_bus.unsubscribe(sub)
        rt.shutdown()


def test_operate_steer_redirects_paused_session(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    rt = build_runtime(_isolated_repo(tmp_path, "v85_steer"), offline=True)
    try:
        _make_fake_capture(monkeypatch, rt, window_title="ChatGPT")
        opened_urls: list[str] = []
        monkeypatch.setattr(
            vis_mod,
            "_open_url_for_operator",
            lambda url, *_a, **_kw: opened_urls.append(url) or {"opened": url, "dry_run": True},
        )

        # Pause initial session with target_app and start_url
        res_pause, _, _ = rt.executor.execute_step(
            task_id="t_v85_s1",
            step_id="s1",
            correlation_id="c1",
            tool_name="operate_screen_and_web",
            arguments={
                "goal": "Abrir configuración general",
                "target_app": "ChatGPT",
                "start_url": "https://chatgpt.com",
                "dry_run": True,
                "override_steps": [
                    {"status": "continue", "action": "click", "x_norm": 100, "y_norm": 100, "element_label": "Menú"},
                    {"status": "awaiting_user_input", "blocker_type": "login_required", "user_action_prompt": "Inicia sesión."},
                ],
            },
            mode=OperatingMode.OPERATOR,
        )
        assert res_pause.ok and res_pause.output["status"] == "awaiting_user_input"
        assert len(opened_urls) == 1

        # Steer redirects goal without re-opening start_url and preserves steps_log & target_app
        seen_resume_notes: list[str] = []
        orig_decide = vis_mod.decide_next_visual_step

        def _spy_decide(*a: Any, **kw: Any) -> dict[str, Any]:
            if kw.get("resume_note"):
                seen_resume_notes.append(str(kw["resume_note"]))
            return orig_decide(*a, **kw)

        monkeypatch.setattr(vis_mod, "decide_next_visual_step", _spy_decide)
        res_steer, _, _ = rt.executor.execute_step(
            task_id="t_v85_s2",
            step_id="s1",
            correlation_id="c2",
            tool_name="operate_screen_and_web",
            arguments={
                "action": "steer",
                "goal": "Mejor abre historial de chats",
                "dry_run": True,
                "override_steps": [
                    {"status": "continue", "action": "click", "x_norm": 150, "y_norm": 400, "element_label": "Historial"},
                    {"status": "completed", "action": "done", "thought": "Historial abierto."},
                ],
            },
            mode=OperatingMode.OPERATOR,
        )
        assert res_steer.ok and res_steer.output["status"] == "completed"
        assert res_steer.output["goal"] == "Mejor abre historial de chats"
        assert res_steer.output["target_app"] == "ChatGPT"
        assert res_steer.output["steered_from_goal"] == "Abrir configuración general"
        assert len(opened_urls) == 1  # did NOT re-open start_url
        assert [s["element_label"] for s in res_steer.output["steps_log"]] == ["https://chatgpt.com", "Menú", "Historial"]
        assert seen_resume_notes and "historial" in seen_resume_notes[0].lower()
    finally:
        rt.shutdown()


def test_speed_turbo_and_drag_drop_dry_run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, synthetic_verifier) -> None:
    assert "drag_drop" in _VALID_OPERATOR_ACTIONS
    parsed_drag = parse_visual_operator_step(
        {
            "status": "continue",
            "action": "drag_drop",
            "x_norm": 200,
            "y_norm": 300,
            "end_x_norm": 700,
            "end_y_norm": 600,
            "element_label": "Tarjeta A",
        },
        1920,
        1080,
    )
    assert parsed_drag["ok"] is True
    assert parsed_drag["action"] == "drag_drop"
    assert (parsed_drag["px"], parsed_drag["py"]) == (384, 324)
    assert (parsed_drag["end_px"], parsed_drag["end_py"]) == (1344, 648)
    assert parsed_drag["has_end_coords"] is True

    # Generic drag may be parsed for a dry run but must not be proposed for real execution.
    captured_prompts: list[str] = []
    monkeypatch.setattr(
        vis_mod._VISION_HTTP,
        "post",
        lambda _url, *, headers=None, json=None: (
            captured_prompts.append(json["input"][0]["content"][1]["text"])
            or SimpleNamespace(
                status_code=200,
                json=lambda: {
                    "steps": [
                        {
                            "type": "model_output",
                            "content": [
                                {
                                    "type": "text",
                                    "text": '{"status": "continue", "action": "drag_drop", "x_norm": 100, "y_norm": 100, "end_x_norm": 500, "end_y_norm": 500}',
                                }
                            ],
                        }
                    ]
                },
            )
        ),
    )
    res_http = decide_next_visual_step(b"fake", 1920, 1080, "Arrastrar tarjeta", api_key="k")
    assert res_http["action"] == "drag_drop" and res_http["has_end_coords"] is True
    assert "drag_drop" not in captured_prompts[0] and "end_x_norm" in captured_prompts[0]

    rt = build_runtime(_isolated_repo(tmp_path, "v85_drag"), offline=True)
    decisions = synthetic_verifier(rt, lambda frame, title: "click" in win32_calls and "App" in title)
    cursor_events: list[dict[str, Any]] = []
    sub = rt.event_bus.subscribe("agent.cursor", lambda _t, p: cursor_events.append(p))
    win32_calls: list[str] = []
    sleeps: list[float] = []
    try:
        monkeypatch.setattr(vis_mod, "perform_click_at", lambda *_a, **_kw: win32_calls.append("click") or (0, 0))
        monkeypatch.setattr(vis_mod, "smooth_move_cursor", lambda *_a, **_kw: win32_calls.append("move") or (0, 0))
        monkeypatch.setattr(vis_mod, "_visual_interruptible_wait", lambda s: sleeps.append(float(s)) or True)

        # 1. drag_drop in dry_run emits move -> click -> move and makes zero Win32 calls
        _make_fake_capture(monkeypatch, rt, window_title="Kanban", screen_changed=True)
        res_drag, _, _ = rt.executor.execute_step(
            task_id="t_v85_d1",
            step_id="s1",
            correlation_id="c1",
            tool_name="operate_screen_and_web",
            arguments={
                "goal": "Arrastra tarjeta a Hecho",
                "speed": "turbo",
                "dry_run": True,
                "override_steps": [
                    {
                        "status": "continue",
                        "action": "drag_drop",
                        "x_norm": 200,
                        "y_norm": 300,
                        "end_x_norm": 700,
                        "end_y_norm": 600,
                        "element_label": "Tarjeta A",
                    },
                    {"status": "completed", "action": "done", "thought": "Tarjeta movida."},
                ],
            },
            mode=OperatingMode.OPERATOR,
        )
        assert res_drag.ok and res_drag.output["status"] == "completed"
        assert res_drag.output["speed"] == "turbo"
        assert res_drag.output["steps_log"][0]["action"] == "drag_drop"
        assert res_drag.output["steps_log"][0]["target_xy"] == [384, 324]
        assert res_drag.output["steps_log"][0]["end_xy"] == [1344, 648]
        assert win32_calls == []
        assert any(ev.get("x") == 1344 and ev.get("y") == 648 for ev in cursor_events)

        # 2. speed='turbo' uses 0.08s adaptive pause when screen changes, 0.08 + 0.10 when unchanged
        sleeps.clear()
        _make_fake_capture(monkeypatch, rt, window_title="App", screen_changed=[True, True, True])
        res_t_fast, _, _ = rt.executor.execute_step(
            task_id="t_v85_t1",
            step_id="s1",
            correlation_id="c2",
            tool_name="operate_screen_and_web",
            arguments={
                "goal": "Clic rápido",
                "speed": "turbo",
                "dry_run": False,
                "override_steps": [
                    {"status": "continue", "action": "click", "x_norm": 500, "y_norm": 500, "element_label": "OK"},
                    {"status": "completed", "action": "done"},
                ],
            },
            mode=OperatingMode.OPERATOR,
        )
        assert res_t_fast.ok and res_t_fast.output["status"] == "completed"
        assert sleeps == [pytest.approx(0.08)]

        sleeps.clear()
        _make_fake_capture(monkeypatch, rt, window_title="App", screen_changed=[True, False, True])
        res_t_adapt, _, _ = rt.executor.execute_step(
            task_id="t_v85_t2",
            step_id="s1",
            correlation_id="c3",
            tool_name="operate_screen_and_web",
            arguments={
                "goal": "Clic lento",
                "speed": "turbo",
                "dry_run": False,
                "override_steps": [
                    {"status": "continue", "action": "click", "x_norm": 500, "y_norm": 500, "element_label": "OK"},
                    {"status": "completed", "action": "done"},
                ],
            },
            mode=OperatingMode.OPERATOR,
        )
        assert res_t_adapt.ok and res_t_adapt.output["status"] == "completed"
        assert sleeps == [pytest.approx(0.08), pytest.approx(0.10)]

        # 3. drag_drop missing end coords fails cleanly
        _make_fake_capture(monkeypatch, rt, window_title="Kanban", screen_changed=True)
        res_bad, _, _ = rt.executor.execute_step(
            task_id="t_v85_d_bad",
            step_id="s1",
            correlation_id="c4",
            tool_name="operate_screen_and_web",
            arguments={
                "goal": "Arrastre incompleto",
                "dry_run": True,
                "override_steps": [{"status": "continue", "action": "drag_drop", "x_norm": 100, "y_norm": 100}],
            },
            mode=OperatingMode.OPERATOR,
        )
        assert res_bad.ok is False
        assert "drag_drop" in res_bad.output["error"]
        assert decisions == [True, True]
    finally:
        rt.event_bus.unsubscribe(sub)
        rt.shutdown()


def test_human_mouse_takeover_yields_immediately(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    assert _detect_physical_mouse_takeover((500, 500), cursor_pos_fn=lambda: (520, 510)) is False
    assert _detect_physical_mouse_takeover((500, 500), cursor_pos_fn=lambda: (600, 500)) is True
    assert _detect_physical_mouse_takeover(None, cursor_pos_fn=lambda: (0, 0)) is False
    assert _detect_physical_mouse_takeover((500, 500), cursor_pos_fn=lambda: None) is False

    rt = build_runtime(_isolated_repo(tmp_path, "v85_yield"), offline=True)
    try:
        _make_fake_capture(monkeypatch, rt, window_title="Navegador")
        res_yield, _, _ = rt.executor.execute_step(
            task_id="t_v85_y1",
            step_id="s1",
            correlation_id="c1",
            tool_name="operate_screen_and_web",
            arguments={
                "goal": "Completar formulario web",
                "dry_run": True,
                "cursor_pos_override": (100, 100),  # >45px away from (960, 540)
                "override_steps": [
                    {"status": "continue", "action": "click", "x_norm": 500, "y_norm": 500, "element_label": "Campo 1"},
                    {"status": "continue", "action": "click", "x_norm": 600, "y_norm": 600, "element_label": "Campo 2"},
                ],
            },
            mode=OperatingMode.OPERATOR,
        )
        assert not res_yield.ok and not res_yield.verified
        out = res_yield.output
        assert out["status"] == "yielded_to_user"
        assert out["can_resume"] is True
        assert out["steps_completed"] == 1
        assert len(out["steps_log"]) == 1
        assert "moviste el mouse" in out["summary_es"].lower()
    finally:
        rt.shutdown()


def test_safety_stop_event_bus_and_trigger_helper(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    clear_visual_safety_stop()
    assert is_visual_safety_stop_set() is False

    rt = build_runtime(_isolated_repo(tmp_path, "v85_stop"), offline=True)
    guidance_events: list[dict[str, Any]] = []
    safety_events: list[dict[str, Any]] = []
    sub_g = rt.event_bus.subscribe("agent.guidance", lambda _t, p: guidance_events.append(p))
    sub_s = rt.event_bus.subscribe("agent.safety_stop", lambda _t, p: safety_events.append(p))
    try:
        # 1. trigger_visual_safety_stop sets flag and publishes safety_stop + guidance clear
        trigger_visual_safety_stop(rt.event_bus)
        assert is_visual_safety_stop_set() is True
        assert len(safety_events) == 1
        assert guidance_events[-1] == {"action": "clear"}

        clear_visual_safety_stop()
        assert is_visual_safety_stop_set() is False

        # 2. Publishing 'agent.safety_stop' during loop halts immediately with status='stopped_by_user'
        guidance_events.clear()
        orig_decide = vis_mod.decide_next_visual_step
        calls = {"n": 0}

        def _stop_on_step_1(*a: Any, **kw: Any) -> dict[str, Any]:
            calls["n"] += 1
            res = orig_decide(*a, **kw)
            rt.event_bus.publish("agent.safety_stop", {"source": "double_escape"})
            return res

        _make_fake_capture(monkeypatch, rt, window_title="Editor")
        monkeypatch.setattr(vis_mod, "decide_next_visual_step", _stop_on_step_1)
        res_stop, _, _ = rt.executor.execute_step(
            task_id="t_v85_st1",
            step_id="s1",
            correlation_id="c1",
            tool_name="operate_screen_and_web",
            arguments={
                "goal": "Editar documento",
                "dry_run": True,
                "override_steps": [
                    {"status": "continue", "action": "click", "x_norm": 500, "y_norm": 500, "element_label": "Botón"},
                    {"status": "completed", "action": "done"},
                ],
            },
            mode=OperatingMode.OPERATOR,
        )
        assert not res_stop.ok and not res_stop.verified
        out = res_stop.output
        assert out["status"] == "stopped_by_user"
        assert out["can_resume"] is True
        assert out["summary_es"] == "Detuve el control visual al instante por tu señal de seguridad."
        assert calls["n"] == 1
        assert guidance_events[-1] == {"action": "clear"}
        assert is_visual_safety_stop_set() is True

        # 3. A subsequent explicit 'resume' clears safety stop and continues cleanly
        monkeypatch.setattr(vis_mod, "decide_next_visual_step", orig_decide)
        res_resume, _, _ = rt.executor.execute_step(
            task_id="t_v85_st2",
            step_id="s1",
            correlation_id="c2",
            tool_name="operate_screen_and_web",
            arguments={
                "action": "resume",
                "dry_run": True,
                "override_steps": [{"status": "completed", "action": "done", "thought": "Reanudado y completado."}],
            },
            mode=OperatingMode.OPERATOR,
        )
        assert res_resume.ok and res_resume.output["status"] == "completed"
        assert is_visual_safety_stop_set() is False
    finally:
        clear_visual_safety_stop()
        rt.event_bus.unsubscribe(sub_g)
        rt.event_bus.unsubscribe(sub_s)
        rt.shutdown()
