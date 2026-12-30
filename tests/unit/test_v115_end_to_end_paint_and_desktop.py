from __future__ import annotations

import asyncio
import inspect
import io
import json
import math
import os
import shutil
import threading
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from PIL import Image

import jarvis.tools.visual_agent as vis_mod
import jarvis.tools.windows_control as wc_mod
from jarvis.app import build_runtime
from jarvis.tools.visual_agent import (
    clear_visual_pause,
    clear_visual_safety_stop,
    estimate_app_canvas_bounds,
    parse_visual_operator_step,
    reset_visual_action_dedup,
    trigger_visual_pause,
    trigger_visual_safety_stop,
)
from jarvis.voice.live_session import (
    LIVE_FAST_TOOLS,
    VOICE_LIVE_COMPACT_INSTRUCTION,
    VOICE_SYSTEM_INSTRUCTION,
    VOICE_TOOLS,
    LiveVoiceBridge,
    classify_canvas_drawing_request,
    classify_passive_utterance,
)


def _isolated_repo(tmp_path: Path, name: str) -> Path:
    repo_root = Path(__file__).resolve().parents[2]
    dst = tmp_path / name
    (dst / "configs").mkdir(parents=True, exist_ok=True)
    for fname in ("defaults.json", "permissions.json", "providers.json"):
        shutil.copy2(repo_root / "configs" / fname, dst / "configs" / fname)
    return dst


def _make_jpeg(rgb: tuple[int, int, int], size: tuple[int, int] = (320, 180)) -> bytes:
    img = Image.new("RGB", size, color=rgb)
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=85)
    return buf.getvalue()


def _fake_live_server_msg(
    *,
    in_text: str = "",
    out_text: str = "",
    turn_complete: bool = False,
) -> SimpleNamespace:
    in_tr = SimpleNamespace(text=in_text) if in_text else None
    out_tr = SimpleNamespace(text=out_text) if out_text else None
    sc = SimpleNamespace(
        interrupted=False,
        model_turn=None,
        input_transcription=in_tr,
        output_transcription=out_tr,
        turn_complete=turn_complete,
        interaction_status=None,
    )
    return SimpleNamespace(
        server_content=sc,
        interaction_status=None,
        session_resumption_update=None,
        go_away=None,
        tool_call=None,
    )


class _ScriptedLiveSession:
    def __init__(self, messages: list[Any]) -> None:
        self._messages = list(messages)
        self._served = False

    async def receive(self):
        if self._served:
            return
        self._served = True
        for msg in self._messages:
            yield msg


def _patch_isolated_paint_env(
    monkeypatch: pytest.MonkeyPatch,
    *,
    window_title: str = "Sin título - Paint",
    process_name: str = "mspaint.exe",
    hwnd: int = 5150,
    window_rect: dict[str, int] | None = None,
) -> None:
    os.environ["QT_QPA_PLATFORM"] = "offscreen"
    clear_visual_safety_stop()
    clear_visual_pause()
    reset_visual_action_dedup()

    rect = window_rect or {"x": 0, "y": 0, "w": 1920, "h": 1080}
    monkeypatch.setattr(vis_mod, "get_foreground_window_title", lambda: window_title)
    monkeypatch.setattr(vis_mod, "get_foreground_hwnd", lambda: hwnd)
    monkeypatch.setattr(vis_mod, "verify_foreground_hwnd", lambda exp: exp <= 0 or exp == hwnd)
    monkeypatch.setattr(wc_mod, "get_foreground_hwnd", lambda: hwnd)
    monkeypatch.setattr(wc_mod, "verify_foreground_hwnd", lambda exp: exp <= 0 or exp == hwnd)
    monkeypatch.setattr(vis_mod, "_get_window_rect_for_hwnd", lambda _h: dict(rect))
    monkeypatch.setattr(vis_mod, "_get_foreground_process_name", lambda _h=0: process_name)
    monkeypatch.setattr(vis_mod, "_get_physical_cursor_pos", lambda: None)
    monkeypatch.setattr(vis_mod, "_detect_physical_mouse_takeover", lambda *_a, **_kw: False)
    monkeypatch.setattr(vis_mod, "_detect_physical_keyboard_takeover", lambda *_a, **_kw: False)
    monkeypatch.setattr(vis_mod, "_snapshot_foreground_uia_controls", lambda *_a, **_kw: [])
    monkeypatch.setattr(vis_mod, "_focus_target_environment", lambda **_kw: {"ok": True, "focused": True})
    monkeypatch.setattr(vis_mod, "_focus_any_browser_or_previous_window", lambda **_kw: {"ok": True, "focused": True})
    monkeypatch.setattr(vis_mod, "release_all_held_inputs", lambda: {"ok": True})
    monkeypatch.setattr(
        vis_mod,
        "_visual_interruptible_wait",
        lambda _s: not (vis_mod.is_visual_safety_stop_set() or vis_mod.is_visual_pause_set()),
    )
    monkeypatch.setattr(vis_mod.time, "sleep", lambda _s: None)


def _assert_zero_saved_images(root: Path) -> None:
    saved_imgs = [
        p
        for p in root.rglob("*")
        if p.is_file() and p.suffix.lower() in (".jpg", ".jpeg", ".png", ".bmp", ".webp")
    ]
    assert saved_imgs == [], f"Unexpected saved screenshots found: {saved_imgs}"


# ---------------------------------------------------------------------------
# E2E Test 1: "Dibuja un reloj en Paint" full pipeline
# LiveVoiceBridge -> draw_on_canvas -> Paint bounds -> 16 clock strokes ->
# mocked _dispatch_canvas_stroke_points (0 Win32 calls) -> frame verification
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_v115_e2e_draw_clock_in_paint_full_pipeline_and_frame_verification(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_isolated_paint_env(monkeypatch, window_title="Sin título - Paint", hwnd=5151)

    dispatched_strokes: list[list[tuple[int, int]]] = []

    def _mock_dispatch_canvas_stroke_points(
        points_px: list[tuple[int, int]],
        *,
        step_delay_s: float = 0.004,
        cancel_check: Any = None,
        expected_hwnd: int = 0,
        point_guard: Any = None,
        event_bus: Any = None,
        label: str = "Dibujando",
    ) -> dict[str, Any]:
        for px, py in points_px:
            if cancel_check and cancel_check():
                return {"ok": False, "points_drawn": 0, "cancelled": True, "released": True}
            if point_guard and not point_guard(px, py):
                return {"ok": False, "points_drawn": 0, "cancelled": False, "released": True, "error": "point_guard_rejected"}
        dispatched_strokes.append([(int(x), int(y)) for x, y in points_px])
        return {
            "ok": True,
            "points_drawn": len(points_px),
            "total_points": len(points_px),
            "cancelled": False,
            "released": True,
            "start_xy": [int(points_px[0][0]), int(points_px[0][1])],
            "end_xy": [int(points_px[-1][0]), int(points_px[-1][1])],
        }

    monkeypatch.setattr(wc_mod, "_dispatch_canvas_stroke_points", _mock_dispatch_canvas_stroke_points)

    repo_dir = _isolated_repo(tmp_path, "e2e_paint_clock")
    rt = build_runtime(repo_dir, offline=True)
    rt.screen_consent.grant()
    bridge = LiveVoiceBridge(rt, model="synthetic-only")
    monkeypatch.setattr(bridge, "_get_effective_active_window_title", lambda: "Sin título - Paint")

    guide_calls: list[dict[str, Any]] = []
    guide_tool = rt.registry.get("guide_on_screen")
    assert guide_tool is not None
    orig_guide = guide_tool.handler
    guide_tool.handler = lambda a: guide_calls.append(dict(a)) or orig_guide(a)

    # Frame sequence: first pair changes (blank -> drawn clock), second pair stays unchanged.
    frame_pairs: dict[str, Any] = {
        "frames": [_make_jpeg((255, 255, 255)), _make_jpeg((30, 30, 30))],
        "idx": 0,
    }

    def _ram_capture(**_kw: Any) -> dict[str, Any]:
        frames = frame_pairs["frames"]
        idx = min(frame_pairs["idx"], len(frames) - 1)
        frame_pairs["idx"] += 1
        return {
            "ok": True,
            "blocked": False,
            "width": 1920,
            "height": 1080,
            "monitor_left": 0,
            "monitor_top": 0,
            "jpeg_bytes": frames[idx],
            "window_title": "Sin título - Paint",
        }

    rt.capture.screen_enabled = True
    rt.capture.capture_screen = _ram_capture  # type: ignore[method-assign]

    pills: list[dict[str, Any]] = []
    pill_done = threading.Event()

    def _on_pill(_topic: str, payload: dict[str, Any]) -> None:
        pills.append(dict(payload))
        if payload.get("phase") == "done":
            pill_done.set()

    rt.event_bus.subscribe("agent.task_pill", _on_pill)

    try:
        # 1) Voice receive_loop: "Dibuja un reloj en Paint" MUST NOT force heard.guide = True
        bridge.running = True
        await bridge._receive_loop(
            _ScriptedLiveSession([_fake_live_server_msg(in_text="Dibuja un reloj en Paint", turn_complete=True)]),
            asyncio.Lock(),
        )
        cur_turn = bridge._turns.current()
        assert cur_turn is not None
        assert cur_turn.guide is False

        # 2) LiveVoiceBridge.submit_text_command routes to real draw_on_canvas (NEVER guide_on_screen)
        submit_res = bridge.submit_text_command("Dibuja un reloj en Paint")
        assert submit_res["ok"] is True
        assert submit_res["route"] == "draw_on_canvas"
        assert submit_res["target_app"] == "Paint"
        assert submit_res["shape"] == "clock"
        assert pill_done.wait(timeout=5.0)
        assert guide_calls == []

        # Verify all 16 analog clock strokes were generated & dispatched strictly inside Paint canvas bounds
        expected_bounds = estimate_app_canvas_bounds((0, 0, 1920, 1080), "Sin título - Paint")
        cl, ct, cr, cb = expected_bounds
        assert ct >= max(150, int(1080 * 0.24))  # strictly below MS Paint top ribbon
        assert len(dispatched_strokes) == 16

        # Geometry check: Stroke 1 closed bezel (49 pts), 12 ticks (cardinal longer), hub, hour & minute hands
        bezel = dispatched_strokes[0]
        assert len(bezel) == 49 and bezel[0] == bezel[-1]
        ticks = dispatched_strokes[1:13]
        assert len(ticks) == 12
        card_lens = [math.hypot(t[0][0] - t[1][0], t[0][1] - t[1][1]) for i, t in enumerate(ticks) if i in (0, 3, 6, 9)]
        std_lens = [math.hypot(t[0][0] - t[1][0], t[0][1] - t[1][1]) for i, t in enumerate(ticks) if i not in (0, 3, 6, 9)]
        assert min(card_lens) > max(std_lens) + 5.0
        hub = dispatched_strokes[13]
        assert hub[0] == hub[-1]
        assert len(dispatched_strokes[14]) == 2  # hour hand
        assert len(dispatched_strokes[15]) == 2  # minute hand

        for stroke in dispatched_strokes:
            for px, py in stroke:
                assert cl <= px <= cr and ct <= py <= cb, f"Point ({px},{py}) outside Paint canvas {expected_bounds}"

        assert any(p["phase"] == "running" and p["label"] == "Dibujando reloj en Paint" for p in pills)
        assert any(p["phase"] == "done" and p["status"] == "succeeded" and p["verified"] is True for p in pills)

        # 3) Dispatch via run_jarvis_tool on changed frame -> verified=True
        dispatched_strokes.clear()
        frame_pairs["frames"] = [_make_jpeg((250, 250, 250)), _make_jpeg((45, 45, 45))]
        frame_pairs["idx"] = 0
        ok_res = await bridge._dispatch_run_jarvis_tool(
            {"tool_name": "draw_on_canvas", "query": "Dibuja un reloj en Paint"}
        )
        assert ok_res["ok"] is True
        assert ok_res["verified"] is True
        assert ok_res["visual_decision_verified"] is True
        assert ok_res["strokes_drawn"] == 16
        assert ok_res["strokes_total"] == 16
        assert tuple(ok_res["canvas_bounds"]) == expected_bounds
        assert len(dispatched_strokes) == 16
        assert guide_calls == []

        # 4) Unchanged RAM frame -> MUST return verified=False and ok=False honestly
        dispatched_strokes.clear()
        same_frame = _make_jpeg((240, 240, 240))
        frame_pairs["frames"] = [same_frame, same_frame]
        frame_pairs["idx"] = 0
        unver_res = await bridge._dispatch_run_jarvis_tool(
            {"tool_name": "draw_on_canvas", "query": "Dibuja un reloj en Paint"}
        )
        assert unver_res["ok"] is False
        assert unver_res["verified"] is False
        assert unver_res["must_report_failure_honestly"] is True
        assert unver_res["strokes_drawn"] == 16
        assert len(dispatched_strokes) == 16

        # 5) ZERO screenshots saved anywhere under tmp_path
        _assert_zero_saved_images(tmp_path)
    finally:
        bridge.stop()
        rt.shutdown()


# ---------------------------------------------------------------------------
# E2E Test 2: canvas_stroke & canvas_shape inside operate_screen_and_web +
# Safety / Takeover / STOP / Pause / Focus-loss / Sensitive windows / drag_drop
# ---------------------------------------------------------------------------


def test_v115_e2e_operator_canvas_actions_safety_takeover_stop_and_drag_drop_guard(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_isolated_paint_env(monkeypatch, window_title="Sin título - Paint", hwnd=5201)

    dispatched: list[list[tuple[int, int]]] = []

    def _ok_dispatch(points_px: list[tuple[int, int]], **kw: Any) -> dict[str, Any]:
        c_chk = kw.get("cancel_check")
        p_grd = kw.get("point_guard")
        for px, py in points_px:
            if c_chk and c_chk():
                return {"ok": False, "points_drawn": 0, "cancelled": True, "released": True, "error": "cancelled"}
            if p_grd and not p_grd(px, py):
                return {"ok": False, "points_drawn": 0, "cancelled": False, "released": True, "error": "point_guard_rejected"}
        dispatched.append([(int(x), int(y)) for x, y in points_px])
        return {
            "ok": True,
            "points_drawn": len(points_px),
            "total_points": len(points_px),
            "cancelled": False,
            "released": True,
            "start_xy": [int(points_px[0][0]), int(points_px[0][1])],
            "end_xy": [int(points_px[-1][0]), int(points_px[-1][1])],
        }

    monkeypatch.setattr(wc_mod, "_dispatch_canvas_stroke_points", _ok_dispatch)

    repo_dir = _isolated_repo(tmp_path, "e2e_operator_safety")
    rt = build_runtime(repo_dir, offline=True)
    rt.screen_consent.grant()
    monkeypatch.setattr(vis_mod, "_visual_cloud_block_reason", lambda _r: "")
    monkeypatch.setattr(rt.secrets, "get_secret", lambda k: "test-key" if k == "GEMINI_API_KEY" else "")
    monkeypatch.setattr(
        rt.router,
        "route_screen_decision",
        lambda *_a, **_kw: {"ok": True, "answers": {"visual_check": {"noul": 0.96, "confidence": 0.95, "value": True}}},
    )
    cap_state: dict[str, Any] = {"title": "Sin título - Paint", "proc": "mspaint.exe"}

    def _cap(**_kw: Any) -> dict[str, Any]:
        return {
            "ok": True,
            "blocked": False,
            "width": 1920,
            "height": 1080,
            "monitor_left": 0,
            "monitor_top": 0,
            "jpeg_bytes": _make_jpeg((250, 250, 250)),
            "screen_changed": True,
            "window_title": cap_state["title"],
            "process_name": cap_state["proc"],
        }

    rt.capture.screen_enabled = True
    rt.capture.capture_screen = _cap  # type: ignore[method-assign]
    op = rt.registry.get("operate_screen_and_web")
    assert op is not None

    try:
        # 1) VLM emits canvas_stroke & canvas_shape -> executes strictly inside Paint canvas bounds
        res_ok = op.handler(
            {
                "goal": "Traza una línea y un triángulo en Paint",
                "target_app": "Paint",
                "speed": "turbo",
                "dry_run": False,
                "override_steps": [
                    {"status": "continue", "action": "canvas_stroke", "points": [[250, 350], [700, 600]], "element_label": "Línea"},
                    {"status": "continue", "action": "canvas_shape", "shape": "triangle", "x_norm": 500, "y_norm": 550, "rx_norm": 120, "element_label": "Triángulo"},
                    {"status": "completed", "action": "done", "thought": "Trazos completados en Paint."},
                ],
            }
        )
        assert res_ok["ok"] is True and res_ok["status"] == "completed"
        assert len(dispatched) == 2
        cl, ct, cr, cb = estimate_app_canvas_bounds((0, 0, 1920, 1080), "Sin título - Paint")
        for st in dispatched:
            for px, py in st:
                assert cl <= px <= cr and ct <= py <= cb

        # 2) Mid-stroke STOP inside operate_screen_and_web -> aborts immediately with released=True
        dispatched.clear()

        def _dispatch_triggers_stop(points_px: list[tuple[int, int]], **_kw: Any) -> dict[str, Any]:
            trigger_visual_safety_stop()
            return {"ok": False, "points_drawn": 1, "cancelled": True, "released": True, "error": "cancelled"}

        monkeypatch.setattr(wc_mod, "_dispatch_canvas_stroke_points", _dispatch_triggers_stop)
        try:
            res_stop = op.handler(
                {
                    "goal": "Traza línea",
                    "speed": "turbo",
                    "dry_run": False,
                    "override_steps": [
                        {"status": "continue", "action": "canvas_stroke", "points": [[300, 400], [600, 500]]},
                        {"status": "completed", "action": "done", "thought": "No debería llegar aquí"},
                    ],
                }
            )
            assert res_stop["ok"] is False
            assert res_stop["status"] == "stopped_by_user"
            assert res_stop["released"] is True
        finally:
            clear_visual_safety_stop()

        # 3) Mid-stroke Pause -> aborts immediately with released=True
        def _dispatch_triggers_pause(points_px: list[tuple[int, int]], **_kw: Any) -> dict[str, Any]:
            trigger_visual_pause()
            return {"ok": False, "points_drawn": 1, "cancelled": True, "released": True, "error": "cancelled"}

        monkeypatch.setattr(wc_mod, "_dispatch_canvas_stroke_points", _dispatch_triggers_pause)
        try:
            res_pause = op.handler(
                {
                    "goal": "Traza figura",
                    "speed": "turbo",
                    "dry_run": False,
                    "override_steps": [
                        {"status": "continue", "action": "canvas_shape", "shape": "clock"},
                        {"status": "completed", "action": "done", "thought": "No debería llegar aquí"},
                    ],
                }
            )
            assert res_pause["status"] == "paused_by_user"
            assert res_pause["released"] is True
        finally:
            clear_visual_pause()

        # 4) Mid-stroke Focus-Loss during canvas_stroke AND canvas_shape -> immediate focus_lost + released=True
        def _dispatch_focus_lost(_pts: list[tuple[int, int]], **_kw: Any) -> dict[str, Any]:
            return {"ok": False, "points_drawn": 1, "cancelled": False, "released": True, "error": "focus_lost"}

        monkeypatch.setattr(wc_mod, "_dispatch_canvas_stroke_points", _dispatch_focus_lost)
        for step_payload in (
            {"status": "continue", "action": "canvas_stroke", "points": [[300, 400], [600, 500]]},
            {"status": "continue", "action": "canvas_shape", "shape": "circle"},
        ):
            res_fl = op.handler(
                {
                    "goal": "Dibujo interrumpido por foco",
                    "speed": "turbo",
                    "dry_run": False,
                    "override_steps": [
                        step_payload,
                        {"status": "completed", "action": "done", "thought": "No debe llegar aquí"},
                    ],
                }
            )
            assert res_fl["status"] == "focus_lost", (step_payload, res_fl)
            assert res_fl["released"] is True

        # 5) Human mouse takeover -> yielded_to_user + released=True
        monkeypatch.setattr(wc_mod, "_dispatch_canvas_stroke_points", _ok_dispatch)
        takeover_checks = {"n": 0}

        def _takeover_after_first(*_a: Any, **_kw: Any) -> bool:
            takeover_checks["n"] += 1
            return takeover_checks["n"] >= 2

        monkeypatch.setattr(vis_mod, "_detect_physical_mouse_takeover", _takeover_after_first)
        res_yield = op.handler(
            {
                "goal": "Dos trazos con takeover humano",
                "speed": "turbo",
                "dry_run": False,
                "override_steps": [
                    {"status": "continue", "action": "canvas_stroke", "points": [[300, 400], [500, 400]]},
                    {"status": "continue", "action": "canvas_stroke", "points": [[300, 500], [500, 500]]},
                    {"status": "completed", "action": "done", "thought": "Fin"},
                ],
            }
        )
        assert res_yield["status"] == "yielded_to_user"
        assert res_yield["released"] is True
        monkeypatch.setattr(vis_mod, "_detect_physical_mouse_takeover", lambda *_a, **_kw: False)

        # 6) Sensitive windows (1Password, Incógnito) & NOVA own window -> 0 strokes, released=True
        for win_title, proc_name, expect_status in (
            ("1Password — Bóveda", "1Password.exe", "awaiting_user_input"),
            ("Nueva pestaña - Google Chrome (Incógnito)", "chrome.exe", "awaiting_user_input"),
            ("NOVA Agent — Panel Principal", "pythonw.exe", "blocked_own_window"),
        ):
            dispatched.clear()
            cap_state["title"] = win_title
            cap_state["proc"] = proc_name
            monkeypatch.setattr(vis_mod, "get_foreground_window_title", lambda _t=win_title: _t)
            monkeypatch.setattr(vis_mod, "_get_foreground_process_name", lambda _h=0, _p=proc_name: _p)
            res_priv = op.handler(
                {
                    "goal": "Traza en ventana protegida",
                    "speed": "turbo",
                    "dry_run": False,
                    "override_steps": [
                        {"status": "continue", "action": "canvas_stroke", "points": [[300, 400], [600, 500]]},
                    ],
                }
            )
            assert res_priv["status"] == expect_status, (win_title, res_priv)
            assert res_priv["released"] is True, (win_title, res_priv)
            assert dispatched == [], f"Dispatched strokes on protected window {win_title}!"

        # 7) Generic drag_drop STILL blocked (v88 invariant) & "drag_drop" STILL absent from VLM prompt (v102 invariant)
        cap_state["title"] = "Sin título - Paint"
        cap_state["proc"] = "mspaint.exe"
        monkeypatch.setattr(vis_mod, "get_foreground_window_title", lambda: "Sin título - Paint")
        monkeypatch.setattr(vis_mod, "_get_foreground_process_name", lambda _h=0: "mspaint.exe")

        res_drag = op.handler(
            {
                "goal": "Arrastra elemento",
                "speed": "turbo",
                "dry_run": False,
                "override_steps": [
                    {"status": "continue", "action": "drag_drop", "x_norm": 200, "y_norm": 200, "end_x_norm": 600, "end_y_norm": 600},
                ],
            }
        )
        assert res_drag["ok"] is False and res_drag["status"] == "failed"
        assert "Arrastre físico desactivado" in res_drag["error"]

        captured_prompts: list[str] = []

        class _FakeVlmResp:
            status_code = 200

            def json(self) -> dict[str, Any]:
                return {
                    "steps": [
                        {
                            "type": "model_output",
                            "content": [{"type": "text", "text": '{"status": "completed", "action": "done", "thought": "OK"}'}],
                        }
                    ]
                }

        def _capture_prompt(_url: str, *, headers: dict[str, str], json: dict[str, Any]) -> _FakeVlmResp:
            for blk in json["input"][0]["content"]:
                if blk.get("type") == "text":
                    captured_prompts.append(str(blk["text"]))
            return _FakeVlmResp()

        monkeypatch.setattr(vis_mod._VISION_HTTP, "post", _capture_prompt)
        monkeypatch.setattr(vis_mod, "recognize_ocr_boxes_windows", lambda *_a, **_kw: {"ok": False, "boxes": []})
        vis_mod._DEFAULT_DECIDE_NEXT_VISUAL_STEP(_make_jpeg((250, 250, 250)), 1280, 720, "Dibuja un reloj en Paint", api_key="test-key")
        assert len(captured_prompts) == 1
        assert "drag_drop" not in captured_prompts[0]
        assert "canvas_stroke" in captured_prompts[0] and "canvas_shape" in captured_prompts[0]

        _assert_zero_saved_images(tmp_path)
    finally:
        rt.shutdown()


# ---------------------------------------------------------------------------
# E2E Test 3: Universal Desktop Apps E2E
# Paint -> draw_on_canvas, PowerPoint/Excel/CapCut/Blender -> operate_screen_and_web,
# Calculator & Notepad -> deterministic UIA fast-path preserved
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_v115_e2e_universal_desktop_apps_paint_office_creative_and_calc_notepad_uia(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_isolated_paint_env(monkeypatch, window_title="Sin título - Paint", hwnd=5301)

    dispatched_strokes: list[list[tuple[int, int]]] = []

    def _mock_dispatch(points_px: list[tuple[int, int]], **_kw: Any) -> dict[str, Any]:
        dispatched_strokes.append([(int(x), int(y)) for x, y in points_px])
        return {
            "ok": True,
            "points_drawn": len(points_px),
            "total_points": len(points_px),
            "cancelled": False,
            "released": True,
            "start_xy": [int(points_px[0][0]), int(points_px[0][1])],
            "end_xy": [int(points_px[-1][0]), int(points_px[-1][1])],
        }

    monkeypatch.setattr(wc_mod, "_dispatch_canvas_stroke_points", _mock_dispatch)

    repo_dir = _isolated_repo(tmp_path, "e2e_universal_desktop")
    rt = build_runtime(repo_dir, offline=True)
    rt.screen_consent.grant()
    monkeypatch.setattr(vis_mod, "_visual_cloud_block_reason", lambda _r: "")
    monkeypatch.setattr(rt.secrets, "get_secret", lambda k: "test-key" if k == "GEMINI_API_KEY" else "")
    monkeypatch.setattr(
        rt.router,
        "route_screen_decision",
        lambda *_a, **_kw: {"ok": True, "answers": {"visual_check": {"noul": 0.96, "confidence": 0.95, "value": True}}},
    )
    bridge = LiveVoiceBridge(rt, model="synthetic-only")

    cap_state: dict[str, Any] = {
        "title": "Sin título - Paint",
        "frames": [_make_jpeg((255, 255, 255)), _make_jpeg((25, 25, 25))],
        "idx": 0,
    }

    def _cap(**_kw: Any) -> dict[str, Any]:
        frames = cap_state["frames"]
        idx = min(cap_state["idx"], len(frames) - 1)
        cap_state["idx"] += 1
        return {
            "ok": True,
            "blocked": False,
            "width": 1920,
            "height": 1080,
            "monitor_left": 0,
            "monitor_top": 0,
            "jpeg_bytes": frames[idx],
            "screen_changed": True,
            "window_title": cap_state["title"],
        }

    rt.capture.screen_enabled = True
    rt.capture.capture_screen = _cap  # type: ignore[method-assign]
    monkeypatch.setattr(bridge, "_get_effective_active_window_title", lambda: cap_state["title"])

    # Patch deterministic UIA hooks for Calculator & Notepad
    monkeypatch.setattr(
        vis_mod,
        "wait_for_app_window_and_focus",
        lambda app, **_kw: {
            "ok": True,
            "focused": True,
            "verified_foreground": True,
            "launched": False,
            "app": app,
            "window": "Calculadora" if "calc" in app.lower() else "Sin título: Bloc de notas",
            "hwnd": 5301,
            "pid": 2222,
            "cancelled": False,
            "error": "",
        },
    )
    monkeypatch.setattr(
        vis_mod,
        "invoke_uia_calculator_sequence",
        lambda _h, _t, **_kw: {
            "ok": True,
            "method": "uia_invoke",
            "display_raw": "La pantalla muestra 391",
            "display_value": "391",
            "error": "",
        },
    )
    monkeypatch.setattr(vis_mod, "send_unicode_text", lambda txt: len(txt))
    monkeypatch.setattr(
        vis_mod,
        "read_uia_window_state",
        lambda *_a, **_kw: {"ok": True, "found": True, "text": "Hola NOVA E2E", "display_raw": "Hola NOVA E2E"},
    )

    try:
        # 1) Paint drawing via LiveVoiceBridge operate_desktop_app (forensic failure query) -> draw_on_canvas!
        res_paint_voice = await bridge._dispatch_run_jarvis_tool(
            {
                "tool_name": "operate_desktop_app",
                "query": "Dibujar las manecillas del reloj dentro del círculo",
            }
        )
        assert res_paint_voice["ok"] is True
        assert res_paint_voice["verified"] is True
        assert res_paint_voice["strokes_drawn"] == 16
        assert len(dispatched_strokes) == 16

        # Also directly via operate_desktop_app tool -> delegated_to == "draw_on_canvas"
        dispatched_strokes.clear()
        cap_state["idx"] = 0
        desk_tool = rt.registry.get("operate_desktop_app")
        assert desk_tool is not None
        res_paint_direct = desk_tool.handler({"query": "Dibujar las manecillas del reloj dentro del círculo"})
        assert res_paint_direct["ok"] is True and res_paint_direct["verified"] is True
        assert res_paint_direct["delegated_to"] == "draw_on_canvas"
        assert len(dispatched_strokes) == 16

        # 2) Universal desktop apps (PowerPoint, Excel, CapCut, Blender) delegate to operate_screen_and_web
        for app_name, goal_text, title_str in (
            ("PowerPoint", "Crea una presentación de 3 diapositivas", "Presentación1 - PowerPoint"),
            ("Excel", "Escribe Ventas en la celda A1", "Libro1 - Excel"),
            ("CapCut", "Reproduce la línea de tiempo", "Proyecto1 - CapCut"),
            ("Blender", "Agrega un cubo en la escena", "Blender 4.2"),
        ):
            cap_state["title"] = title_str
            cap_state["idx"] = 0
            monkeypatch.setattr(vis_mod, "get_foreground_window_title", lambda _t=title_str: _t)
            monkeypatch.setattr(
                vis_mod,
                "decide_next_visual_step",
                lambda *_a, _app=app_name, **_kw: parse_visual_operator_step(
                    {"status": "completed", "action": "done", "thought": f"Listo en {_app}."}, 1920, 1080
                ),
            )
            # Via direct operate_desktop_app tool
            res_direct = desk_tool.handler({"app": app_name, "goal": goal_text, "dry_run": False})
            assert res_direct["ok"] is True and res_direct["verified"] is True, (app_name, res_direct)
            assert res_direct["delegated_to"] == "operate_screen_and_web"
            assert res_direct["app"] == app_name

            # Via LiveVoiceBridge._dispatch_run_jarvis_tool
            cap_state["idx"] = 0
            res_voice = await bridge._dispatch_run_jarvis_tool(
                {"tool_name": "operate_desktop_app", "app": app_name, "goal": goal_text, "dry_run": False}
            )
            assert res_voice["ok"] is True and res_voice["verified"] is True, (app_name, res_voice)

        # 3) Calculator & Notepad deterministic UIA fast-path 100% preserved (never delegated!)
        cap_state["title"] = "Calculadora"
        monkeypatch.setattr(vis_mod, "get_foreground_window_title", lambda: "Calculadora")
        res_calc = await bridge._dispatch_run_jarvis_tool(
            {
                "tool_name": "operate_desktop_app",
                "app": "calculadora",
                "action": "calculate",
                "expression": "17*23",
            }
        )
        assert res_calc["ok"] is True and res_calc["verified"] is True
        assert res_calc["verified_result"] == "391"
        assert "delegated_to" not in res_calc

        cap_state["title"] = "Sin título: Bloc de notas"
        monkeypatch.setattr(vis_mod, "get_foreground_window_title", lambda: "Sin título: Bloc de notas")
        res_note = await bridge._dispatch_run_jarvis_tool(
            {
                "tool_name": "operate_desktop_app",
                "app": "bloc de notas",
                "action": "type_text",
                "text": "Hola NOVA E2E",
            }
        )
        assert res_note["ok"] is True and res_note["verified"] is True
        assert res_note["verified_result"] == "Hola NOVA E2E"
        assert "delegated_to" not in res_note

        _assert_zero_saved_images(tmp_path)
    finally:
        bridge.stop()
        rt.shutdown()


# ---------------------------------------------------------------------------
# E2E Test 4: Coexistence with v112 passive listening + v114 checklists /
# video controls + guide_only block + cross-module schema & budget audit
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_v115_e2e_coexistence_v112_v114_guide_only_and_schema_budget_parity(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    os.environ["QT_QPA_PLATFORM"] = "offscreen"
    repo_dir = _isolated_repo(tmp_path, "e2e_coexistence")
    rt = build_runtime(repo_dir, offline=True)
    bridge = LiveVoiceBridge(rt, model="synthetic-only")
    monkeypatch.setattr(bridge, "_get_effective_active_window_title", lambda: "Sin título - Paint")

    # Ensure zero real media keys or mouse strokes ever fire
    media_sent: list[str] = []
    monkeypatch.setattr(
        bridge,
        "_execute_instant_media_command",
        lambda act, *, source="": media_sent.append(act) or {"ok": True, "route": "instant_media", "media_action": act},
    )
    strokes_fired: list[Any] = []
    monkeypatch.setattr(
        wc_mod,
        "_dispatch_canvas_stroke_points",
        lambda pts, **_kw: strokes_fired.append(pts) or {"ok": True, "released": True},
    )

    widget_events: list[dict[str, Any]] = []
    rt.event_bus.subscribe("agent.floating_widget", lambda _t, p: widget_events.append(dict(p)))

    try:
        # 1) v112 passive listening coexistence
        assert classify_passive_utterance("dibuja un reloj en Paint", passive_mode=True)["should_respond"] is True
        assert classify_passive_utterance("crea una presentación en PowerPoint", passive_mode=True)["should_respond"] is True
        assert classify_passive_utterance("si está todo correcto ahí nomás ya", passive_mode=True)["should_respond"] is False
        assert classify_passive_utterance("ok perfecto gracias", passive_mode=True)["should_respond"] is False

        # 2) v114 checklist widget & video controls work cleanly without tripping draw_on_canvas or STOP
        chk_res = bridge.submit_text_command("pon un checklist: abrir Paint, dibujar reloj")
        assert chk_res["ok"] is True
        assert chk_res["route"] == "screen_widget_control"
        assert chk_res["action"] == "checklist_upsert"
        assert any(ev.get("action") == "checklist_upsert" for ev in widget_events)

        for vid_phrase, expected_act in (
            ("pausa el video", "toggle_video_pause"),
            ("sube el volumen", "volume_up"),
            ("pon el video más rápido", "speed_up"),
        ):
            v_res = bridge.submit_text_command(vid_phrase)
            assert v_res["ok"] is True
            assert v_res["route"] == "instant_media"
            assert v_res["media_action"] == expected_act
            assert bridge.voice_control_state == "listening"  # NEVER trips global STOP or PAUSE!
        assert media_sent == ["toggle_video_pause", "volume_up", "speed_up"]

        # Screen overlay guidance STILL routes to guide_on_screen (never draw_on_canvas)
        assert classify_canvas_drawing_request("Encierra el botón Guardar en pantalla") is None
        guide_res = bridge.submit_text_command("Encierra el botón Guardar en pantalla")
        assert guide_res["ok"] is True and guide_res["route"] == "guide_on_screen"

        # 3) guide_only mode strictly blocks draw_on_canvas across ALL entry points
        rt.voice.skydive_action_mode = "guide"
        r1 = await bridge._run_voice_tool_body("draw_on_canvas", {"subject": "reloj", "target_app": "Paint"})
        r2 = await bridge._dispatch_run_jarvis_tool({"tool_name": "draw_on_canvas", "query": "Dibuja un reloj en Paint"})
        r3 = await bridge._dispatch_run_jarvis_tool(
            {"tool_name": "operate_desktop_app", "query": "Dibujar las manecillas del reloj dentro del círculo"}
        )
        r4 = bridge.submit_text_command("Dibuja un reloj en Paint")
        assert r1["ok"] is False and r1["blocked"] is True
        assert r2["ok"] is False and r2["blocked"] is True
        assert r3["ok"] is False and r3["blocked"] is True
        assert r4.get("route") != "draw_on_canvas"
        assert strokes_fired == []

        # 4) Cross-module signature, OpenAPI schema & strict Live budget parity audit
        assert len(VOICE_LIVE_COMPACT_INSTRUCTION) <= 3920
        assert len(VOICE_LIVE_COMPACT_INSTRUCTION) * 3 < len(VOICE_SYSTEM_INSTRUCTION)
        assert len(LIVE_FAST_TOOLS) <= 8
        raw_fast = json.dumps(
            [t.model_dump(exclude_none=True) for t in LIVE_FAST_TOOLS],
            ensure_ascii=False,
        )
        assert len(raw_fast.encode("utf-8")) < 3940

        va_spec = rt.registry.get_spec("draw_on_canvas")
        assert va_spec is not None
        va_props = set(va_spec.parameters_schema.keys())
        vt_draw = next(t for t in VOICE_TOOLS if t.name == "draw_on_canvas")
        vt_dump = vt_draw.model_dump(exclude_none=True)
        vt_props = set(vt_dump["parameters"]["properties"].keys())
        assert vt_props.issubset(va_props), f"Schema mismatch: {vt_props - va_props}"
        # Gemini Live ARRAY schema validity: strokes MUST declare nested items
        strokes_schema = vt_dump["parameters"]["properties"]["strokes"]
        assert strokes_schema["type"] == "ARRAY"
        assert strokes_schema["items"]["type"] == "ARRAY"
        assert strokes_schema["items"]["items"]["type"] == "ARRAY"
        assert strokes_schema["items"]["items"]["items"]["type"] == "INTEGER"

        # Signature parity between windows_control.py and visual_agent.py wrappers
        assert list(inspect.signature(wc_mod.perform_canvas_stroke).parameters.keys()) == list(
            inspect.signature(vis_mod.perform_canvas_stroke).parameters.keys()
        )
        assert list(inspect.signature(wc_mod.generate_canvas_shape_strokes).parameters.keys()) == list(
            inspect.signature(vis_mod.generate_canvas_shape_strokes).parameters.keys()
        )

        _assert_zero_saved_images(tmp_path)
    finally:
        bridge.stop()
        rt.shutdown()
