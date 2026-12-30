from __future__ import annotations

import io
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from PIL import Image

import jarvis.tools.visual_agent as vis_mod
import jarvis.tools.windows_control as wc_mod
from jarvis.security.persistent_permissions import PersistentPermissionManager
from jarvis.tools.registry import InMemoryToolRegistry
from jarvis.tools.visual_agent import (
    clear_visual_pause,
    clear_visual_safety_stop,
    estimate_app_canvas_bounds,
    parse_canvas_drawing_subject,
    parse_visual_operator_step,
    register_visual_agent_tools,
    reset_visual_action_dedup,
    trigger_visual_pause,
    trigger_visual_safety_stop,
)


def _make_jpeg(rgb: tuple[int, int, int] = (245, 245, 245), size: tuple[int, int] = (320, 180)) -> bytes:
    img = Image.new("RGB", size, color=rgb)
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=85)
    return buf.getvalue()


class _EventCollector:
    def __init__(self) -> None:
        self.events: list[tuple[str, dict[str, Any]]] = []

    def publish(self, topic: str, payload: dict[str, Any]) -> None:
        self.events.append((topic, dict(payload)))


def _build_visual_registry(
    tmp_path: Path,
    *,
    capture_fn: Any = None,
    screen_enabled: bool = True,
    api_key: str = "test-key",
    persistent_permissions: Any = None,
    decision_router: Any = None,
    cancel_token: Any = None,
) -> tuple[InMemoryToolRegistry, _EventCollector, SimpleNamespace]:
    reg = InMemoryToolRegistry()
    bus = _EventCollector()

    def _default_cap(**_kw: Any) -> dict[str, Any]:
        return {
            "ok": True,
            "blocked": False,
            "width": 1920,
            "height": 1080,
            "monitor_left": 0,
            "monitor_top": 0,
            "jpeg_bytes": _make_jpeg((250, 250, 250)),
            "screen_changed": True,
            "window_title": "Sin título - Paint",
        }

    cap_svc = SimpleNamespace(
        screen_enabled=screen_enabled,
        last_window_title="",
        capture_screen=capture_fn or _default_cap,
    )
    secrets = SimpleNamespace(get_secret=lambda k: api_key if k == "GEMINI_API_KEY" else "")
    register_visual_agent_tools(
        reg,
        capture_service=cap_svc,  # type: ignore[arg-type]
        secrets=secrets,  # type: ignore[arg-type]
        event_bus=bus,
        data_dir=tmp_path,
        persistent_permissions=persistent_permissions,
        decision_router=decision_router,
        cancel_token=cancel_token,
    )
    return reg, bus, cap_svc


def _patch_safe_canvas_env(
    monkeypatch: pytest.MonkeyPatch,
    *,
    window_title: str = "Sin título - Paint",
    hwnd: int = 4401,
) -> None:
    clear_visual_safety_stop()
    clear_visual_pause()
    reset_visual_action_dedup()
    monkeypatch.setattr(vis_mod, "get_foreground_window_title", lambda: window_title)
    monkeypatch.setattr(vis_mod, "get_foreground_hwnd", lambda: hwnd)
    monkeypatch.setattr(vis_mod, "verify_foreground_hwnd", lambda exp: exp <= 0 or exp == hwnd)
    monkeypatch.setattr(wc_mod, "get_foreground_hwnd", lambda: hwnd)
    monkeypatch.setattr(wc_mod, "verify_foreground_hwnd", lambda exp: exp <= 0 or exp == hwnd)
    monkeypatch.setattr(vis_mod, "_get_window_rect_for_hwnd", lambda _h: {"x": 0, "y": 0, "w": 1920, "h": 1080})
    monkeypatch.setattr(vis_mod, "_get_foreground_process_name", lambda _h=0: "mspaint.exe")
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


# ---------------------------------------------------------------------------
# 1. estimate_app_canvas_bounds & parse_canvas_drawing_subject
# ---------------------------------------------------------------------------


def test_estimate_app_canvas_bounds_excludes_paint_ribbon_design_chrome_and_supports_uia() -> None:
    # MS Paint 1920x1080 excludes top ribbon (>= 24% / 150px), status bar, and side margins
    l_p, t_p, r_p, b_p = estimate_app_canvas_bounds((0, 0, 1920, 1080), "Sin título - Paint")
    assert l_p >= 24 and l_p == int(1920 * 0.04)
    assert t_p >= max(150, int(1080 * 0.24))
    assert r_p <= 1920 - 24
    assert b_p <= 1080 - max(36, int(1080 * 0.06))
    assert r_p > l_p + 40 and b_p > t_p + 40

    # Design apps (Excalidraw, Canva, Figma, PowerPoint, Photoshop) exclude top chrome & side toolbars
    for title in (
        "Excalidraw - Google Chrome",
        "Diseño - Canva",
        "Proyecto - Figma",
        "Presentación1 - PowerPoint",
        "Lienzo - Adobe Photoshop",
    ):
        l_d, t_d, r_d, b_d = estimate_app_canvas_bounds((0, 0, 1920, 1080), title)
        assert t_d >= int(1080 * 0.18), f"{title} top={t_d}"
        assert l_d >= int(1920 * 0.10), f"{title} left={l_d}"
        assert r_d <= 1920 - int(1920 * 0.09), f"{title} right={r_d}"
        assert r_d > l_d + 40 and b_d > t_d + 40

    # Verified UIA canvas control strictly below Paint ribbon is preferred
    uia_canvas = [
        {"name": "Ribbon", "role": "Pane", "rect": {"x": 0, "y": 0, "w": 1920, "h": 190}},
        {"name": "Using Paint Canvas", "automation_id": "MSPaintView", "role": "Pane", "rect": {"x": 120, "y": 240, "w": 1400, "h": 720}},
    ]
    l_u, t_u, r_u, b_u = estimate_app_canvas_bounds((0, 0, 1920, 1080), "Sin título - Paint", uia_controls=uia_canvas)
    assert l_u >= 120 and t_u >= 240 and r_u <= 1520 and b_u <= 960
    assert r_u > l_u + 40 and b_u > t_u + 40

    # Tiny/degenerate window rect still guarantees valid non-empty bounds
    l_s, t_s, r_s, b_s = estimate_app_canvas_bounds((100, 100, 180, 180), "Sin título - Paint")
    assert r_s > l_s + 40 and b_s > t_s + 40


def test_parse_canvas_drawing_subject_presets_clock_times_and_custom() -> None:
    p_clk = parse_canvas_drawing_subject("Dibuja un reloj en Paint")
    assert p_clk["matched"] is True and p_clk["shape"] == "clock"
    assert p_clk["params"]["hour"] == 10 and p_clk["params"]["minute"] == 10

    p_clk_time = parse_canvas_drawing_subject("Dibuja un reloj suizo a las 3:15")
    assert p_clk_time["matched"] is True and p_clk_time["shape"] == "clock"
    assert p_clk_time["params"]["hour"] == 3 and p_clk_time["params"]["minute"] == 15
    assert p_clk_time["params"]["style"] == "swiss"

    p_hands = parse_canvas_drawing_subject("Dibujar las manecillas del reloj dentro del círculo")
    assert p_hands["matched"] is True and p_hands["shape"] == "clock"

    for text, expected in (
        ("Dibuja un círculo", "circle"),
        ("Traza un óvalo", "oval"),
        ("Dibuja un cuadrado", "rect"),
        ("Haz un triángulo", "triangle"),
        ("Dibuja una estrella", "star"),
        ("Pinta un corazón", "heart"),
        ("Dibuja una casa", "house"),
        ("Dibuja un sol", "sun"),
        ("Dibuja una carita feliz", "smiley"),
        ("Traza una flecha", "arrow"),
        ("Traza una línea", "line"),
    ):
        parsed = parse_canvas_drawing_subject(text)
        assert parsed["matched"] is True and parsed["shape"] == expected, (text, parsed)

    p_custom = parse_canvas_drawing_subject("Dibuja un árbol")
    assert p_custom["matched"] is False and p_custom["is_preset"] is False


# ---------------------------------------------------------------------------
# 2. draw_on_canvas: Paint clock (16 strokes), frame diff, safety, VLM custom
# ---------------------------------------------------------------------------


def test_draw_on_canvas_paint_clock_16_strokes_bounds_frame_verify_and_zero_screenshots(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _patch_safe_canvas_env(monkeypatch, window_title="Sin título - Paint", hwnd=4401)
    dispatched: list[list[tuple[int, int]]] = []

    def _mock_dispatch(
        points_px: list[tuple[int, int]],
        *,
        step_delay_s: float = 0.004,
        cancel_check: Any = None,
        expected_hwnd: int = 0,
        point_guard: Any = None,
        event_bus: Any = None,
        label: str = "",
    ) -> dict[str, Any]:
        for x, y in points_px:
            if cancel_check and cancel_check():
                return {"ok": False, "points_drawn": 0, "cancelled": True, "released": True}
            if point_guard and not point_guard(x, y):
                return {"ok": False, "points_drawn": 0, "cancelled": True, "released": True}
        dispatched.append(list(points_px))
        return {
            "ok": True,
            "points_drawn": len(points_px),
            "cancelled": False,
            "released": True,
            "end_xy": [points_px[-1][0], points_px[-1][1]],
        }

    monkeypatch.setattr(wc_mod, "_dispatch_canvas_stroke_points", _mock_dispatch)

    frames = [_make_jpeg((255, 255, 255)), _make_jpeg((20, 20, 20))]
    cap_idx = {"i": 0}

    def _cap_changed(**_kw: Any) -> dict[str, Any]:
        idx = min(cap_idx["i"], len(frames) - 1)
        cap_idx["i"] += 1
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

    reg, _bus, _cap = _build_visual_registry(tmp_path, capture_fn=_cap_changed)
    tool = reg.get("draw_on_canvas")
    assert tool is not None and tool.verifier is not None

    out = tool.handler({"subject": "reloj", "target_app": "Paint"})
    assert out["ok"] is True
    assert out["verified"] is True
    assert out["visual_decision_verified"] is True
    assert out["strokes_total"] == 16
    assert out["strokes_drawn"] == 16
    assert len(dispatched) == 16
    assert tool.verifier({}, out).verified is True

    bounds = tuple(out["canvas_bounds"])
    expected_bounds = estimate_app_canvas_bounds((0, 0, 1920, 1080), "Sin título - Paint")
    assert bounds == expected_bounds
    cl, ct, cr, cb = bounds
    assert ct >= 259  # strictly below MS Paint top ribbon
    for stroke in dispatched:
        for px, py in stroke:
            assert cl <= px <= cr and ct <= py <= cb, f"Point ({px},{py}) outside Paint canvas {bounds}"

    # Zero screenshots saved anywhere under tmp_path
    saved_imgs = [
        p for p in tmp_path.rglob("*")
        if p.is_file() and p.suffix.lower() in (".jpg", ".jpeg", ".png", ".bmp", ".webp")
    ]
    assert saved_imgs == []

    # Unchanged frame -> MUST return verified=False and ok=False!
    dispatched.clear()
    same_jpeg = _make_jpeg((240, 240, 240))
    reg_same, _, _ = _build_visual_registry(
        tmp_path / "same",
        capture_fn=lambda **_kw: {
            "ok": True,
            "blocked": False,
            "width": 1920,
            "height": 1080,
            "monitor_left": 0,
            "monitor_top": 0,
            "jpeg_bytes": same_jpeg,
            "window_title": "Sin título - Paint",
        },
    )
    tool_same = reg_same.get("draw_on_canvas")
    assert tool_same is not None and tool_same.verifier is not None
    out_unchanged = tool_same.handler({"subject": "reloj", "target_app": "Paint"})
    assert out_unchanged["ok"] is False
    assert out_unchanged["verified"] is False
    assert out_unchanged["visual_decision_verified"] is False
    assert out_unchanged["status"] == "unverified"
    assert out_unchanged["strokes_drawn"] == 16
    assert tool_same.verifier({}, out_unchanged).verified is False


def test_draw_on_canvas_refuses_nova_sensitive_windows_stop_pause_and_permissions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stroke_calls: list[Any] = []
    monkeypatch.setattr(
        vis_mod,
        "perform_canvas_stroke",
        lambda pts, **kw: stroke_calls.append((pts, kw)) or {"ok": True, "released": True, "end_xy": [pts[-1][0], pts[-1][1]]},
    )

    # 1) NOVA own window refused
    _patch_safe_canvas_env(monkeypatch, window_title="NOVA Agent — Panel Principal", hwnd=5001)
    reg_nova, _, _ = _build_visual_registry(
        tmp_path / "nova",
        capture_fn=lambda **_kw: {
            "ok": True,
            "width": 1920,
            "height": 1080,
            "jpeg_bytes": _make_jpeg((10, 10, 10)),
            "window_title": "NOVA Agent — Panel Principal",
        },
    )
    out_nova = reg_nova.get("draw_on_canvas").handler({"subject": "reloj"})
    assert out_nova["ok"] is False and out_nova["verified"] is False and out_nova["blocked"] is True
    assert out_nova["strokes_drawn"] == 0 and stroke_calls == []

    # 2) 1Password & Incógnito refused
    for sens_title in ("1Password — Bóveda", "Nueva pestaña - Google Chrome (Incógnito)"):
        _patch_safe_canvas_env(monkeypatch, window_title=sens_title, hwnd=5002)
        reg_s, _, _ = _build_visual_registry(
            tmp_path / "sens",
            capture_fn=lambda _t=sens_title, **_kw: {
                "ok": True,
                "width": 1920,
                "height": 1080,
                "jpeg_bytes": _make_jpeg((20, 20, 20)),
                "window_title": _t,
            },
        )
        out_s = reg_s.get("draw_on_canvas").handler({"subject": "círculo"})
        assert out_s["ok"] is False and out_s["verified"] is False and out_s["blocked"] is True
        assert out_s["strokes_drawn"] == 0 and stroke_calls == []

    # 3) STOP & Pause refused
    _patch_safe_canvas_env(monkeypatch, window_title="Sin título - Paint", hwnd=5003)
    reg_ok, _, _ = _build_visual_registry(tmp_path / "stop_pause")
    tool_ok = reg_ok.get("draw_on_canvas")

    trigger_visual_safety_stop()
    try:
        out_stop = tool_ok.handler({"subject": "reloj", "target_app": "Paint"})
        assert out_stop["ok"] is False and out_stop["status"] == "stopped_by_user" and out_stop["strokes_drawn"] == 0
    finally:
        clear_visual_safety_stop()

    trigger_visual_pause()
    try:
        out_pause = tool_ok.handler({"subject": "reloj", "target_app": "Paint"})
        assert out_pause["ok"] is False and out_pause["status"] == "paused_by_user" and out_pause["strokes_drawn"] == 0
    finally:
        clear_visual_pause()

    # 4) Permissions disabled refused
    perms = PersistentPermissionManager(tmp_path / "perms.json")
    perms.set_resource_permission("keyboard_mouse", False)
    reg_perm, _, _ = _build_visual_registry(tmp_path / "perm_denied", persistent_permissions=perms)
    out_perm = reg_perm.get("draw_on_canvas").handler({"subject": "reloj", "target_app": "Paint"})
    assert out_perm["ok"] is False and out_perm["blocked"] is True and out_perm["strokes_drawn"] == 0
    assert stroke_calls == []


def test_draw_on_canvas_vlm_custom_strokes_and_offline_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _patch_safe_canvas_env(monkeypatch, window_title="Sin título - Paint", hwnd=4409)
    recorded: list[tuple[list[tuple[int, int]], tuple[int, int, int, int] | None]] = []

    def _fake_stroke(points: Any, **kw: Any) -> dict[str, Any]:
        pts = [(int(p[0]), int(p[1])) for p in points]
        recorded.append((pts, kw.get("window_bounds")))
        return {"ok": True, "points_drawn": len(pts), "total_points": len(pts), "cancelled": False, "released": True, "end_xy": list(pts[-1])}

    monkeypatch.setattr(vis_mod, "perform_canvas_stroke", _fake_stroke)

    class _FakeResp:
        status_code = 200

        def json(self) -> dict[str, Any]:
            return {
                "outputs": [
                    {
                        "type": "text",
                        "text": '{"strokes": [[[500, 880], [500, 520]], [[320, 520], [500, 220], [680, 520], [320, 520]]], "summary_es": "Árbol simple"}',
                    }
                ]
            }

    monkeypatch.setattr(vis_mod._VISION_HTTP, "post", lambda *_a, **_kw: _FakeResp())
    frames = [_make_jpeg((255, 255, 255)), _make_jpeg((40, 120, 40))]
    seq = {"n": 0}

    def _cap(**_kw: Any) -> dict[str, Any]:
        f = frames[min(seq["n"], len(frames) - 1)]
        seq["n"] += 1
        return {"ok": True, "width": 1920, "height": 1080, "jpeg_bytes": f, "window_title": "Sin título - Paint"}

    reg, _, _ = _build_visual_registry(tmp_path / "vlm", capture_fn=_cap, api_key="test-key")
    out = reg.get("draw_on_canvas").handler({"subject": "dibuja un árbol", "target_app": "Paint"})
    assert out["ok"] is True
    assert out["verified"] is True
    assert out["source"] == "vlm_vector"
    assert out["strokes_total"] == 2
    assert out["strokes_drawn"] == 2
    assert len(recorded) == 2

    cl, ct, cr, cb = tuple(out["canvas_bounds"])
    for pts, w_bounds in recorded:
        assert w_bounds == (cl, ct, cr, cb)
        for px, py in pts:
            assert cl <= px <= cr and ct <= py <= cb

    # Offline / missing API key -> honest unverified failure without fake success
    reg_off, _, _ = _build_visual_registry(tmp_path / "off", capture_fn=_cap, api_key="")
    out_off = reg_off.get("draw_on_canvas").handler({"subject": "dibuja un gato", "target_app": "Paint"})
    assert out_off["ok"] is False and out_off["verified"] is False


def test_draw_on_canvas_launches_paint_when_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _patch_safe_canvas_env(monkeypatch, window_title="Escritorio", hwnd=0)
    opened: list[str] = []
    focus_calls = {"n": 0}

    def _fake_wait(app: str, **_kw: Any) -> dict[str, Any]:
        focus_calls["n"] += 1
        if focus_calls["n"] == 1:
            return {"ok": False, "focused": False, "hwnd": 0}
        return {"ok": True, "focused": True, "verified_foreground": True, "hwnd": 7711, "window": "Sin título - Paint"}

    monkeypatch.setattr(vis_mod, "wait_for_app_window_and_focus", _fake_wait)
    monkeypatch.setattr(vis_mod, "open_application", lambda app, dry_run=False: opened.append(app) or {"ok": True, "app": app})
    monkeypatch.setattr(vis_mod, "verify_foreground_hwnd", lambda exp: exp in (0, 7711))
    monkeypatch.setattr(
        vis_mod,
        "perform_canvas_stroke",
        lambda pts, **_kw: {"ok": True, "released": True, "end_xy": [pts[-1][0], pts[-1][1]]},
    )

    frames = [_make_jpeg((255, 255, 255)), _make_jpeg((15, 15, 15))]
    c_i = {"n": 0}

    def _cap_launch(**_kw: Any) -> dict[str, Any]:
        idx = min(c_i["n"], 1)
        c_i["n"] += 1
        return {
            "ok": True,
            "width": 1920,
            "height": 1080,
            "jpeg_bytes": frames[idx],
            "window_title": "Sin título - Paint",
        }

    reg, _, _ = _build_visual_registry(tmp_path / "launch_paint", capture_fn=_cap_launch)
    out = reg.get("draw_on_canvas").handler({"subject": "círculo", "target_app": "Paint"})
    assert opened == ["Paint"]
    assert out["ok"] is True and out["verified"] is True


# ---------------------------------------------------------------------------
# 3. operate_screen_and_web: canvas_stroke & canvas_shape, drag_drop invariant, VLM prompt
# ---------------------------------------------------------------------------


def test_operate_screen_and_web_canvas_stroke_shape_batch_drag_drop_guard_and_vlm_prompt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _patch_safe_canvas_env(monkeypatch, window_title="Sin título - Paint", hwnd=6601)
    strokes_seen: list[dict[str, Any]] = []

    def _fake_stroke(pts: Any, **kw: Any) -> dict[str, Any]:
        strokes_seen.append({"pts": list(pts), "bounds": kw.get("window_bounds"), "hwnd": kw.get("expected_hwnd")})
        return {"ok": True, "points_drawn": len(pts), "total_points": len(pts), "cancelled": False, "released": True, "end_xy": [pts[-1][0], pts[-1][1]]}

    monkeypatch.setattr(vis_mod, "perform_canvas_stroke", _fake_stroke)

    reg, _, _ = _build_visual_registry(
        tmp_path / "op_canvas",
        capture_fn=lambda **_kw: {
            "ok": True,
            "blocked": False,
            "width": 1920,
            "height": 1080,
            "monitor_left": 0,
            "monitor_top": 0,
            "jpeg_bytes": b"synthetic-paint-frame",
            "screen_changed": True,
            "window_title": "Sin título - Paint",
        },
    )
    op = reg.get("operate_screen_and_web")
    assert op is not None

    # A) Standalone canvas_stroke + batch_actions containing canvas_stroke and canvas_shape
    res = op.handler(
        {
            "goal": "Dibuja líneas y un círculo en Paint",
            "target_app": "Paint",
            "speed": "turbo",
            "dry_run": False,
            "override_steps": [
                {"status": "continue", "action": "canvas_stroke", "points": [[300, 400], [600, 500], [700, 650]], "element_label": "Trazo libre"},
                {
                    "status": "continue",
                    "action": "batch_actions",
                    "actions": [
                        {"action": "canvas_stroke", "x_norm": 350, "y_norm": 450, "end_x_norm": 650, "end_y_norm": 450, "element_label": "Línea"},
                        {"action": "canvas_shape", "shape": "circle", "x_norm": 500, "y_norm": 600, "rx_norm": 120, "element_label": "Círculo"},
                    ],
                },
                {"status": "completed", "action": "done", "thought": "Trazos dibujados en Paint."},
            ],
        }
    )
    assert res["ok"] is True and res["status"] == "completed"
    assert len(strokes_seen) == 3
    paint_bounds = estimate_app_canvas_bounds((0, 0, 1920, 1080), "Sin título - Paint")
    for call in strokes_seen:
        assert call["bounds"] == paint_bounds
        assert call["hwnd"] == 6601

    # B) Generic drag_drop MUST STILL BE BLOCKED with exact Spanish safety message!
    res_drag = op.handler(
        {
            "goal": "Arrastra barra",
            "speed": "turbo",
            "dry_run": False,
            "override_steps": [
                {"status": "continue", "action": "drag_drop", "x_norm": 950, "y_norm": 200, "end_x_norm": 950, "end_y_norm": 800, "element_label": "Scrollbar"},
            ],
        }
    )
    assert res_drag["ok"] is False and res_drag["status"] == "failed"
    assert "Arrastre físico desactivado" in res_drag["error"]

    # C) VLM prompt MUST include canvas_stroke/canvas_shape & desktop hints, and MUST NEVER contain "drag_drop"!
    captured_prompts: list[str] = []

    class _FakeResp:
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

    def _fake_post(_url: str, *, headers: dict[str, str], json: dict[str, Any]) -> _FakeResp:
        for block in json["input"][0]["content"]:
            if block.get("type") == "text":
                captured_prompts.append(str(block["text"]))
        return _FakeResp()

    monkeypatch.setattr(vis_mod._VISION_HTTP, "post", _fake_post)
    monkeypatch.setattr(vis_mod, "recognize_ocr_boxes_windows", lambda *_a, **_kw: {"ok": False, "boxes": []})
    vis_mod._DEFAULT_DECIDE_NEXT_VISUAL_STEP(_make_jpeg(), 1280, 720, "Dibuja un círculo en Paint", api_key="test-key")
    assert len(captured_prompts) == 1
    assert "drag_drop" not in captured_prompts[0]
    assert "canvas_stroke" in captured_prompts[0]
    assert "canvas_shape" in captured_prompts[0]
    assert "PowerPoint" in captured_prompts[0] and "Excel" in captured_prompts[0] and "Blender" in captured_prompts[0]


def test_operate_screen_and_web_step0_fastpath_delegates_paint_clock_to_draw_on_canvas(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _patch_safe_canvas_env(monkeypatch, window_title="Sin título - Paint", hwnd=6701)
    strokes_drawn: list[int] = []
    monkeypatch.setattr(
        vis_mod,
        "perform_canvas_stroke",
        lambda pts, **_kw: strokes_drawn.append(len(pts)) or {"ok": True, "released": True, "end_xy": [pts[-1][0], pts[-1][1]]},
    )

    frames = [_make_jpeg((255, 255, 255)), _make_jpeg((10, 10, 10))]
    idx = {"i": 0}

    def _cap(**_kw: Any) -> dict[str, Any]:
        f = frames[min(idx["i"], 1)]
        idx["i"] += 1
        return {"ok": True, "width": 1920, "height": 1080, "jpeg_bytes": f, "window_title": "Sin título - Paint"}

    reg, _, _ = _build_visual_registry(tmp_path / "fastpath", capture_fn=_cap)
    op = reg.get("operate_screen_and_web")
    res = op.handler({"goal": "Dibuja un reloj en Paint", "target_app": "Paint", "dry_run": False})
    assert res["ok"] is True
    assert res["verified"] is True
    assert res["delegated_to"] == "draw_on_canvas"
    assert res["strokes_drawn"] == 16
    assert len(strokes_drawn) == 16


def test_draw_on_canvas_and_operator_abort_mid_stroke_on_stop_focus_loss_and_nova_window(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 1) Mid-stroke STOP inside draw_on_canvas -> aborts immediately with released=True and partial strokes
    _patch_safe_canvas_env(monkeypatch, window_title="Sin título - Paint", hwnd=6901)
    call_cnt = {"n": 0}

    def _dispatch_stop_on_3(points_px: list[tuple[int, int]], **_kw: Any) -> dict[str, Any]:
        call_cnt["n"] += 1
        if call_cnt["n"] == 3:
            trigger_visual_safety_stop()
            return {"ok": False, "points_drawn": 1, "cancelled": True, "released": True}
        return {"ok": True, "points_drawn": len(points_px), "cancelled": False, "released": True, "end_xy": list(points_px[-1])}

    monkeypatch.setattr(wc_mod, "_dispatch_canvas_stroke_points", _dispatch_stop_on_3)
    reg, _, _ = _build_visual_registry(tmp_path / "mid_stop")
    try:
        out_stop = reg.get("draw_on_canvas").handler({"subject": "reloj", "target_app": "Paint"})
        assert out_stop["ok"] is False and out_stop["verified"] is False
        assert out_stop["status"] == "stopped_by_user" and out_stop["released"] is True
        assert out_stop["strokes_drawn"] == 2 and out_stop["strokes_total"] == 16
    finally:
        clear_visual_safety_stop()

    # 2) Mid-stroke focus loss inside draw_on_canvas -> aborts immediately with focus_lost and released=True
    _patch_safe_canvas_env(monkeypatch, window_title="Sin título - Paint", hwnd=6902)
    fg_ok = {"val": True}
    monkeypatch.setattr(vis_mod, "verify_foreground_hwnd", lambda _exp: fg_ok["val"])
    monkeypatch.setattr(wc_mod, "verify_foreground_hwnd", lambda _exp: fg_ok["val"])
    monkeypatch.setattr(wc_mod, "get_foreground_hwnd", lambda: 6902 if fg_ok["val"] else 9999)
    fl_cnt = {"n": 0}

    def _dispatch_focus_loss(points_px: list[tuple[int, int]], **_kw: Any) -> dict[str, Any]:
        fl_cnt["n"] += 1
        if fl_cnt["n"] == 2:
            fg_ok["val"] = False
        return {"ok": True, "points_drawn": len(points_px), "cancelled": False, "released": True, "end_xy": list(points_px[-1])}

    monkeypatch.setattr(wc_mod, "_dispatch_canvas_stroke_points", _dispatch_focus_loss)
    out_fl = reg.get("draw_on_canvas").handler({"subject": "reloj", "target_app": "Paint"})
    assert out_fl["ok"] is False and out_fl["verified"] is False
    assert out_fl["status"] == "focus_lost" and out_fl["released"] is True
    assert out_fl["strokes_drawn"] == 2

    # 3) operate_screen_and_web refuses canvas_stroke on NOVA own window with released=True and 0 strokes
    _patch_safe_canvas_env(monkeypatch, window_title="NOVA Agent — Panel", hwnd=6903)
    dispatched_nova: list[Any] = []
    monkeypatch.setattr(wc_mod, "_dispatch_canvas_stroke_points", lambda pts, **_kw: dispatched_nova.append(pts) or {"ok": True, "released": True})
    reg_nova, _, _ = _build_visual_registry(
        tmp_path / "op_nova",
        capture_fn=lambda **_kw: {
            "ok": True,
            "width": 1920,
            "height": 1080,
            "jpeg_bytes": b"nova-frame",
            "window_title": "NOVA Agent — Panel",
        },
    )
    res_nova = reg_nova.get("operate_screen_and_web").handler(
        {
            "goal": "Traza línea",
            "speed": "turbo",
            "dry_run": False,
            "override_steps": [
                {"status": "continue", "action": "canvas_stroke", "points": [[300, 400], [600, 500]]},
            ],
        }
    )
    assert res_nova["ok"] is False and res_nova["blocked"] is True and res_nova["released"] is True
    assert dispatched_nova == []

    # 4) Mid-stroke focus_lost returned by perform_canvas_stroke propagates to operate_screen_and_web for canvas_stroke & canvas_shape
    _patch_safe_canvas_env(monkeypatch, window_title="Sin título - Paint", hwnd=6904)
    monkeypatch.setattr(
        vis_mod,
        "perform_canvas_stroke",
        lambda *_a, **_kw: {"ok": False, "error": "focus_lost", "points_drawn": 1, "total_points": 2, "cancelled": False, "released": True},
    )
    reg_fl, _, _ = _build_visual_registry(tmp_path / "op_fl")
    res_cs_fl = reg_fl.get("operate_screen_and_web").handler(
        {
            "goal": "Traza línea en Paint",
            "speed": "turbo",
            "dry_run": False,
            "override_steps": [
                {"status": "continue", "action": "canvas_stroke", "points": [[300, 400], [600, 500]]},
            ],
        }
    )
    assert res_cs_fl["status"] == "focus_lost" and res_cs_fl["released"] is True

    res_sh_fl = reg_fl.get("operate_screen_and_web").handler(
        {
            "goal": "Dibuja círculo en Paint",
            "speed": "turbo",
            "dry_run": False,
            "override_steps": [
                {"status": "continue", "action": "canvas_shape", "shape": "circle", "x_norm": 500, "y_norm": 600},
            ],
        }
    )
    assert res_sh_fl["status"] == "focus_lost" and res_sh_fl["released"] is True

    # 5) Human mouse takeover yield includes released=True
    monkeypatch.setattr(
        vis_mod,
        "perform_canvas_stroke",
        lambda pts, **_kw: {"ok": True, "points_drawn": len(pts), "total_points": len(pts), "cancelled": False, "released": True, "end_xy": list(pts[-1])},
    )
    takeover_pos = {"xy": (500, 500)}
    monkeypatch.setattr(vis_mod, "_detect_physical_mouse_takeover", lambda exp, cursor_pos_fn=None: exp is not None)
    res_yield = reg_fl.get("operate_screen_and_web").handler(
        {
            "goal": "Traza línea en Paint",
            "speed": "turbo",
            "dry_run": False,
            "cursor_pos_override": lambda: takeover_pos["xy"],
            "override_steps": [
                {"status": "continue", "action": "canvas_stroke", "points": [[300, 400], [600, 500]]},
                {"status": "completed", "action": "done", "thought": "Listo."},
            ],
        }
    )
    assert res_yield["status"] == "yielded_to_user" and res_yield["released"] is True


# ---------------------------------------------------------------------------
# 4. operate_desktop_app: Calculator/Notepad UIA intact, Paint -> draw_on_canvas, universal delegation
# ---------------------------------------------------------------------------


def test_operate_desktop_app_preserves_calc_notepad_routes_paint_and_delegates_universal_apps(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _patch_safe_canvas_env(monkeypatch, window_title="Sin título - Paint", hwnd=8001)
    frames = [_make_jpeg((255, 255, 255)), _make_jpeg((30, 30, 30))]
    cap_state = {"i": 0, "title": "Sin título - Paint"}

    def _cap(**_kw: Any) -> dict[str, Any]:
        f = frames[min(cap_state["i"], 1)]
        cap_state["i"] += 1
        return {
            "ok": True,
            "blocked": False,
            "width": 1920,
            "height": 1080,
            "monitor_left": 0,
            "monitor_top": 0,
            "jpeg_bytes": f,
            "screen_changed": True,
            "window_title": cap_state["title"],
        }

    reg, _, _ = _build_visual_registry(tmp_path / "universal", capture_fn=_cap)
    desk = reg.get("operate_desktop_app")
    assert desk is not None and desk.verifier is not None

    # 1) Calculator deterministic UIA fast-path 100% preserved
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
            "hwnd": 8101,
            "pid": 1234,
            "cancelled": False,
            "error": "",
        },
    )
    monkeypatch.setattr(
        vis_mod,
        "invoke_uia_calculator_sequence",
        lambda _h, _t, **_kw: {"ok": True, "method": "uia_invoke", "display_raw": "La pantalla muestra 391", "display_value": "391", "error": ""},
    )
    res_calc = desk.handler({"app": "calculadora", "action": "calculate", "expression": "17 * 23"})
    assert res_calc["ok"] is True and res_calc["verified"] is True and res_calc["verified_result"] == "391"
    assert "delegated_to" not in res_calc

    # 2) Notepad deterministic UIA fast-path 100% preserved
    monkeypatch.setattr(wc_mod, "verify_foreground_hwnd", lambda _h: True)
    monkeypatch.setattr(vis_mod, "verify_foreground_hwnd", lambda _h: True)
    monkeypatch.setattr(vis_mod, "send_unicode_text", lambda txt: len(txt))
    monkeypatch.setattr(
        vis_mod,
        "read_uia_window_state",
        lambda *_a, **_kw: {"ok": True, "found": True, "text": "Hola Bloc", "display_raw": "Hola Bloc"},
    )
    res_np = desk.handler({"app": "bloc de notas", "action": "type_text", "text": "Hola Bloc"})
    assert res_np["ok"] is True and res_np["verified"] is True and res_np["verified_result"] == "Hola Bloc"
    assert "delegated_to" not in res_np

    # 3) Forensic failure case: operate_desktop_app(query="Dibujar las manecillas del reloj dentro del círculo") -> draw_on_canvas!
    drawn_strokes: list[int] = []
    monkeypatch.setattr(
        vis_mod,
        "perform_canvas_stroke",
        lambda pts, **_kw: drawn_strokes.append(len(pts)) or {"ok": True, "released": True, "end_xy": [pts[-1][0], pts[-1][1]]},
    )
    cap_state["i"] = 0
    cap_state["title"] = "Sin título - Paint"
    res_paint = desk.handler({"query": "Dibujar las manecillas del reloj dentro del círculo"})
    assert res_paint["ok"] is True
    assert res_paint["verified"] is True
    assert res_paint["delegated_to"] == "draw_on_canvas"
    assert res_paint["strokes_drawn"] == 16
    assert len(drawn_strokes) == 16
    assert desk.verifier({}, res_paint).verified is True

    # 4) Universal desktop apps (PowerPoint, Excel, CapCut, Blender) delegate cleanly to operate_screen_and_web!
    for app_name, goal_text, title_str in (
        ("PowerPoint", "Crea una nueva presentación con título NOVA", "Presentación1 - PowerPoint"),
        ("Excel", "Escribe Ventas en la celda A1", "Libro1 - Excel"),
        ("CapCut", "Reproduce la línea de tiempo del proyecto", "Proyecto1 - CapCut"),
        ("Blender", "Agrega un cubo en la escena principal", "Blender 4.2"),
    ):
        cap_state["i"] = 0
        cap_state["title"] = title_str
        monkeypatch.setattr(vis_mod, "get_foreground_window_title", lambda _t=title_str: _t)
        monkeypatch.setattr(
            vis_mod,
            "decide_next_visual_step",
            lambda *_a, _app=app_name, **_kw: parse_visual_operator_step(
                {"status": "completed", "action": "done", "thought": f"Completado en {_app}."}, 1920, 1080
            ),
        )
        res_app = desk.handler({"app": app_name, "goal": goal_text, "dry_run": False})
        assert res_app["ok"] is True, (app_name, res_app)
        assert res_app["verified"] is True, (app_name, res_app)
        assert res_app["delegated_to"] == "operate_screen_and_web"
        assert res_app["app"] == app_name
        assert desk.verifier({}, res_app).verified is True
