"""Unit tests for v144: prevent draw_on_canvas self-cancellation while keeping real STOP/takeover guards."""

from __future__ import annotations

import io
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from PIL import Image

import jarvis.tools.visual_agent as vis_mod
import jarvis.tools.windows_control as wc_mod
from jarvis.tools.registry import InMemoryToolRegistry
from jarvis.tools.visual_agent import (
    _detect_physical_keyboard_takeover,
    _get_pressed_takeover_vks,
    clear_visual_pause,
    clear_visual_safety_stop,
    register_visual_agent_tools,
    reset_visual_action_dedup,
    trigger_visual_pause,
    trigger_visual_safety_stop,
)


def _make_jpeg(rgb: tuple[int, int, int] = (250, 250, 250), size: tuple[int, int] = (320, 180)) -> bytes:
    img = Image.new("RGB", size, color=rgb)
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=85)
    return buf.getvalue()


def _build_registry(tmp_path: Path, *, cancel_token: Any = None) -> InMemoryToolRegistry:
    reg = InMemoryToolRegistry()
    cap_calls = {"n": 0}

    def _capture(**_kw: Any) -> dict[str, Any]:
        cap_calls["n"] += 1
        color = (250, 250, 250) if cap_calls["n"] % 2 == 1 else (18, 18, 18)
        return {
            "ok": True,
            "blocked": False,
            "width": 1920,
            "height": 1080,
            "monitor_left": 0,
            "monitor_top": 0,
            "jpeg_bytes": _make_jpeg(color),
            "screen_changed": True,
            "window_title": "Sin título - Paint",
        }

    cap_svc = SimpleNamespace(screen_enabled=True, last_window_title="", capture_screen=_capture)
    secrets = SimpleNamespace(get_secret=lambda _k: "test-key")
    register_visual_agent_tools(
        reg,
        capture_service=cap_svc,  # type: ignore[arg-type]
        secrets=secrets,  # type: ignore[arg-type]
        event_bus=SimpleNamespace(publish=lambda *_a, **_kw: None),
        data_dir=tmp_path,
        cancel_token=cancel_token,
    )
    return reg


def _setup_canvas_env(
    monkeypatch: pytest.MonkeyPatch,
    *,
    pressed_vks: set[int],
    hwnd: int = 4401,
) -> dict[str, int]:
    clear_visual_safety_stop()
    clear_visual_pause()
    reset_visual_action_dedup()
    monkeypatch.delenv("QT_QPA_PLATFORM", raising=False)

    stats = {"released": 0}
    monkeypatch.setattr(vis_mod, "get_foreground_window_title", lambda: "Sin título - Paint")
    monkeypatch.setattr(vis_mod, "get_foreground_hwnd", lambda: hwnd)
    monkeypatch.setattr(vis_mod, "verify_foreground_hwnd", lambda exp: exp <= 0 or exp == hwnd)
    monkeypatch.setattr(wc_mod, "get_foreground_hwnd", lambda: hwnd)
    monkeypatch.setattr(wc_mod, "verify_foreground_hwnd", lambda exp: exp <= 0 or exp == hwnd)
    monkeypatch.setattr(vis_mod, "_get_window_rect_for_hwnd", lambda _h: {"x": 0, "y": 0, "w": 1920, "h": 1080})
    monkeypatch.setattr(vis_mod, "_get_foreground_process_name", lambda _h=0: "mspaint.exe")
    monkeypatch.setattr(vis_mod, "_get_physical_cursor_pos", lambda: None)
    monkeypatch.setattr(vis_mod, "_detect_physical_mouse_takeover", lambda *_a, **_kw: False)
    monkeypatch.setattr(vis_mod, "_snapshot_foreground_uia_controls", lambda *_a, **_kw: [])
    monkeypatch.setattr(vis_mod, "_focus_target_environment", lambda **_kw: {"ok": True, "focused": True})
    monkeypatch.setattr(vis_mod, "_focus_any_browser_or_previous_window", lambda **_kw: {"ok": True, "focused": True})
    monkeypatch.setattr(vis_mod, "release_all_held_inputs", lambda: (stats.__setitem__("released", stats["released"] + 1) or {"ok": True}))
    monkeypatch.setattr(vis_mod.time, "sleep", lambda _s: None)
    monkeypatch.setattr(vis_mod, "_GlobalEscapeMonitor", lambda **_kw: SimpleNamespace(start=lambda: None, stop=lambda: None))
    # Route GetAsyncKeyState through the fake pressed_vks set without touching real Win32 state.
    monkeypatch.setattr(
        vis_mod,
        "_resolve_key_state_fn",
        lambda key_state_fn=None: key_state_fn or (lambda vk: 0x8000 if vk in pressed_vks else 0),
    )
    return stats


def _install_stroke_driver(
    monkeypatch: pytest.MonkeyPatch,
    pressed_vks: set[int],
    *,
    on_stroke: Any = None,
    hold_left_button: bool = True,
) -> dict[str, int]:
    calls = {"n": 0}

    def _fake_dispatch(
        points_px: list[tuple[int, int]],
        *,
        cancel_check: Any = None,
        point_guard: Any = None,
        **_kw: Any,
    ) -> dict[str, Any]:
        calls["n"] += 1
        stroke_idx = calls["n"]
        if hold_left_button:
            pressed_vks.add(0x01)  # Real SendInput(MOUSEEVENTF_LEFTDOWN) sets VK_LBUTTON down.
        try:
            for pt_idx, (px, py) in enumerate(points_px):
                if callable(on_stroke):
                    on_stroke(stroke_idx, pt_idx)
                if callable(cancel_check) and cancel_check():
                    return {
                        "ok": False,
                        "error": "cancelled",
                        "points_drawn": pt_idx,
                        "total_points": len(points_px),
                        "cancelled": True,
                        "released": True,
                        "end_xy": [px, py],
                    }
                if callable(point_guard) and not point_guard(px, py):
                    return {
                        "ok": False,
                        "error": "point_guard_rejected",
                        "points_drawn": pt_idx,
                        "total_points": len(points_px),
                        "cancelled": False,
                        "released": True,
                        "end_xy": [px, py],
                    }
            return {
                "ok": True,
                "points_drawn": len(points_px),
                "total_points": len(points_px),
                "cancelled": False,
                "released": True,
                "end_xy": list(points_px[-1]),
            }
        finally:
            if hold_left_button:
                pressed_vks.discard(0x01)

    monkeypatch.setattr(wc_mod, "_dispatch_canvas_stroke_points", _fake_dispatch)
    return calls


def test_ignore_vks_preserves_default_takeover_detection() -> None:
    def _lbutton_down(vk: int) -> int:
        return 0x8000 if vk == 0x01 else 0

    def _lbutton_and_key_a(vk: int) -> int:
        return 0x8000 if vk in (0x01, 0x41) else 0

    # Default callers still detect VK_LBUTTON (0x01) as takeover.
    assert _detect_physical_keyboard_takeover(key_state_fn=_lbutton_down) is True
    assert _get_pressed_takeover_vks(key_state_fn=_lbutton_down) == {0x01}

    # Canvas drawing ignores VK_LBUTTON while still detecting real keyboard keys & right/middle buttons.
    assert _detect_physical_keyboard_takeover(key_state_fn=_lbutton_down, ignore_vks={0x01}) is False
    assert _get_pressed_takeover_vks(key_state_fn=_lbutton_and_key_a, ignore_vks={0x01}) == {0x41}


def test_draw_on_canvas_completes_all_strokes_with_left_mouse_held(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pressed: set[int] = set()
    _setup_canvas_env(monkeypatch, pressed_vks=pressed)
    calls = _install_stroke_driver(monkeypatch, pressed, hold_left_button=True)
    reg = _build_registry(tmp_path)

    out = reg.get("draw_on_canvas").handler({"subject": "reloj", "target_app": "Paint"})
    assert out["ok"] is True
    assert out["verified"] is True
    assert out["status"] == "completed"
    assert out["strokes_drawn"] == 16
    assert out["strokes_total"] == 16
    assert calls["n"] == 16


def test_draw_on_canvas_ignores_residual_key_held_before_start(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pressed: set[int] = {0x0D, 0x20}  # Residual Enter + Space held when command started.
    _setup_canvas_env(monkeypatch, pressed_vks=pressed)
    calls = _install_stroke_driver(monkeypatch, pressed, hold_left_button=True)
    reg = _build_registry(tmp_path)

    out = reg.get("draw_on_canvas").handler({"subject": "reloj", "target_app": "Paint"})
    assert out["ok"] is True
    assert out["verified"] is True
    assert out["status"] == "completed"
    assert out["strokes_drawn"] == 16
    assert calls["n"] == 16


def test_draw_on_canvas_detects_baseline_key_pressed_again_as_new(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pressed: set[int] = {0x20}  # Space held before start.
    _setup_canvas_env(monkeypatch, pressed_vks=pressed)

    def _release_then_repress(stroke_idx: int, pt_idx: int) -> None:
        if stroke_idx == 2 and pt_idx == 0:
            pressed.discard(0x20)  # User releases lingering Space.
        elif stroke_idx == 4 and pt_idx == 0:
            pressed.add(0x20)  # User presses Space again -> MUST yield!

    _install_stroke_driver(monkeypatch, pressed, on_stroke=_release_then_repress, hold_left_button=True)
    reg = _build_registry(tmp_path)

    out = reg.get("draw_on_canvas").handler({"subject": "reloj", "target_app": "Paint"})
    assert out["ok"] is False
    assert out["status"] == "yielded_to_user"
    assert out["aborted_by"] == "human_keyboard"
    assert out["released"] is True
    assert out["strokes_drawn"] == 3


def test_draw_on_canvas_stops_on_new_key_press_mid_stroke(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pressed: set[int] = set()
    stats = _setup_canvas_env(monkeypatch, pressed_vks=pressed)

    def _press_a_on_stroke_3(stroke_idx: int, pt_idx: int) -> None:
        if stroke_idx == 3 and pt_idx == 0:
            pressed.add(0x41)  # New 'A' press mid-stroke.

    _install_stroke_driver(monkeypatch, pressed, on_stroke=_press_a_on_stroke_3, hold_left_button=True)
    reg = _build_registry(tmp_path)

    out = reg.get("draw_on_canvas").handler({"subject": "reloj", "target_app": "Paint"})
    assert out["ok"] is False
    assert out["status"] == "yielded_to_user"
    assert out["aborted_by"] == "human_keyboard"
    assert out["released"] is True
    assert out["strokes_drawn"] == 2
    assert stats["released"] >= 1


def test_draw_on_canvas_never_masks_escape_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pressed: set[int] = {0x1B}  # VK_ESCAPE must never be suppressed into baseline.
    _setup_canvas_env(monkeypatch, pressed_vks=pressed)
    calls = _install_stroke_driver(monkeypatch, pressed, hold_left_button=True)
    reg = _build_registry(tmp_path)

    out = reg.get("draw_on_canvas").handler({"subject": "reloj", "target_app": "Paint"})
    assert out["ok"] is False
    assert out["status"] == "yielded_to_user"
    assert out["aborted_by"] == "human_keyboard"
    assert out["released"] is True
    assert out["strokes_drawn"] == 0
    assert calls["n"] == 0


def test_draw_on_canvas_respects_real_stop_pause_and_clears_stale_stop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pressed: set[int] = set()
    _setup_canvas_env(monkeypatch, pressed_vks=pressed)
    _install_stroke_driver(
        monkeypatch,
        pressed,
        on_stroke=lambda s, p: trigger_visual_safety_stop() if (s == 3 and p == 0) else None,
        hold_left_button=True,
    )
    reg = _build_registry(tmp_path)
    try:
        out_stop = reg.get("draw_on_canvas").handler({"subject": "reloj", "target_app": "Paint"})
        assert out_stop["ok"] is False
        assert out_stop["status"] == "stopped_by_user"
        assert out_stop["aborted_by"] == "stop"
        assert out_stop["released"] is True
        assert out_stop["strokes_drawn"] == 2

        # Stale STOP (>= 2.0s old) clears automatically on next command.
        vis_mod._VISUAL_SAFETY_STOP_TS = 10.0
        monkeypatch.setattr(vis_mod.time, "perf_counter", lambda: 15.0)
        _install_stroke_driver(monkeypatch, pressed, hold_left_button=True)
        out_after_stale = reg.get("draw_on_canvas").handler({"subject": "reloj", "target_app": "Paint"})
        assert out_after_stale["ok"] is True
        assert out_after_stale["status"] == "completed"
        assert out_after_stale["strokes_drawn"] == 16

        # Real PAUSE still aborts immediately.
        _install_stroke_driver(
            monkeypatch,
            pressed,
            on_stroke=lambda s, p: trigger_visual_pause() if (s == 2 and p == 0) else None,
            hold_left_button=True,
        )
        out_pause = reg.get("draw_on_canvas").handler({"subject": "reloj", "target_app": "Paint"})
        assert out_pause["ok"] is False
        assert out_pause["status"] == "paused_by_user"
        assert out_pause["aborted_by"] == "pause"
        assert out_pause["released"] is True
        assert out_pause["strokes_drawn"] == 1
    finally:
        clear_visual_safety_stop()
        clear_visual_pause()


def test_draw_on_canvas_supports_strict_signature_monkeypatched_takeover(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pressed: set[int] = set()
    _setup_canvas_env(monkeypatch, pressed_vks=pressed)
    _install_stroke_driver(monkeypatch, pressed, hold_left_button=True)
    # Strict signature accepting ONLY skip=False (no ignore_vks kwarg).
    monkeypatch.setattr(vis_mod, "_detect_physical_keyboard_takeover", lambda *, skip=False: False)
    reg = _build_registry(tmp_path)

    out = reg.get("draw_on_canvas").handler({"subject": "reloj", "target_app": "Paint"})
    assert out["ok"] is True
    assert out["strokes_drawn"] == 16


def test_draw_on_canvas_yields_on_physical_mouse_move_between_strokes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pressed: set[int] = set()
    _setup_canvas_env(monkeypatch, pressed_vks=pressed)
    _install_stroke_driver(monkeypatch, pressed, hold_left_button=True)
    mouse_checks = {"n": 0}

    def _mouse_moves_after_stroke_2(*_a: Any, **_kw: Any) -> bool:
        mouse_checks["n"] += 1
        return mouse_checks["n"] >= 2

    monkeypatch.setattr(vis_mod, "_detect_physical_mouse_takeover", _mouse_moves_after_stroke_2)
    reg = _build_registry(tmp_path)

    out = reg.get("draw_on_canvas").handler({"subject": "reloj", "target_app": "Paint"})
    assert out["ok"] is False
    assert out["status"] == "yielded_to_user"
    assert out["aborted_by"] == "human_mouse"
    assert out["released"] is True
    assert out["strokes_drawn"] == 2


def test_draw_on_canvas_inter_stroke_keyboard_takeover_reports_yielded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pressed: set[int] = set()
    _setup_canvas_env(monkeypatch, pressed_vks=pressed)
    calls = {"n": 0}

    def _fake_dispatch(points_px: list[tuple[int, int]], **_kw: Any) -> dict[str, Any]:
        calls["n"] += 1
        if calls["n"] == 1:
            pressed.add(0x41)  # New 'A' key pressed right after stroke 1 completes.
        return {
            "ok": True,
            "points_drawn": len(points_px),
            "total_points": len(points_px),
            "cancelled": False,
            "released": True,
            "end_xy": list(points_px[-1]),
        }

    monkeypatch.setattr(wc_mod, "_dispatch_canvas_stroke_points", _fake_dispatch)
    reg = _build_registry(tmp_path)

    out = reg.get("draw_on_canvas").handler({"subject": "reloj", "target_app": "Paint"})
    assert out["ok"] is False
    assert out["status"] == "yielded_to_user"
    assert out["aborted_by"] == "human_keyboard"
    assert out["released"] is True
    assert out["strokes_drawn"] == 1
