"""Unit tests for v145 visual stall detection and selector-free replanning hook."""

from __future__ import annotations

import io
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from PIL import Image

import jarvis.tools.visual_agent as vis_mod
from jarvis.tools.registry import InMemoryToolRegistry
from jarvis.tools.visual_agent import (
    clear_visual_pause,
    clear_visual_safety_stop,
    compute_visual_stall_hint,
    decide_next_visual_step,
    register_visual_agent_tools,
    reset_visual_action_dedup,
)


def _make_jpeg(rgb: tuple[int, int, int] = (240, 240, 240), size: tuple[int, int] = (320, 180)) -> bytes:
    img = Image.new("RGB", size, color=rgb)
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=85)
    return buf.getvalue()


def _build_registry(
    tmp_path: Path,
    capture_fn: Any,
    *,
    api_key: str = "test-key",
) -> InMemoryToolRegistry:
    reg = InMemoryToolRegistry()
    cap_svc = SimpleNamespace(screen_enabled=True, last_window_title="", capture_screen=capture_fn)
    secrets = SimpleNamespace(get_secret=lambda k: api_key if k == "GEMINI_API_KEY" else "")
    register_visual_agent_tools(
        reg,
        capture_service=cap_svc,  # type: ignore[arg-type]
        secrets=secrets,  # type: ignore[arg-type]
        event_bus=SimpleNamespace(publish=lambda *_a, **_kw: None),
        data_dir=tmp_path,
    )
    return reg


def _setup_visual_env(monkeypatch: pytest.MonkeyPatch) -> None:
    clear_visual_safety_stop()
    clear_visual_pause()
    reset_visual_action_dedup()
    monkeypatch.setattr(vis_mod, "get_foreground_window_title", lambda: "Portal Demo - Google Chrome")
    monkeypatch.setattr(vis_mod, "get_foreground_hwnd", lambda: 7701)
    monkeypatch.setattr(vis_mod, "verify_foreground_hwnd", lambda exp: exp <= 0 or exp == 7701)
    monkeypatch.setattr(vis_mod, "_get_window_rect_for_hwnd", lambda _h: {"x": 0, "y": 0, "w": 1920, "h": 1080})
    monkeypatch.setattr(vis_mod, "_get_foreground_process_name", lambda _h=0: "chrome.exe")
    monkeypatch.setattr(vis_mod, "_get_physical_cursor_pos", lambda: None)
    monkeypatch.setattr(vis_mod, "_detect_physical_mouse_takeover", lambda *_a, **_kw: False)
    monkeypatch.setattr(vis_mod, "_detect_physical_keyboard_takeover", lambda **_kw: False)
    monkeypatch.setattr(vis_mod, "_snapshot_foreground_uia_controls", lambda *_a, **_kw: [])
    monkeypatch.setattr(vis_mod, "_focus_target_environment", lambda **_kw: {"ok": True, "focused": True})
    monkeypatch.setattr(vis_mod, "_focus_any_browser_or_previous_window", lambda **_kw: {"ok": True, "focused": True})
    monkeypatch.setattr(vis_mod, "perform_click_at", lambda x, y, **_kw: (int(x), int(y)))
    monkeypatch.setattr(vis_mod, "_GlobalEscapeMonitor", lambda **_kw: SimpleNamespace(start=lambda: None, stop=lambda: None))
    monkeypatch.setattr(vis_mod.time, "sleep", lambda _s: None)
    monkeypatch.setattr(vis_mod, "_wait_for_ui_settle", lambda cap_svc, *_a, **_kw: cap_svc.capture_screen(with_local_ocr=False))


def test_compute_visual_stall_hint_detects_similar_unchanged_actions() -> None:
    steps = [
        {"action": "click", "element_label": "Enviar", "target_xy": [500, 400], "screen_changed": False},
        {"action": "click", "element_label": "Enviar", "target_xy": [512, 396], "screen_changed": False},
    ]
    hint = compute_visual_stall_hint(steps, screen_changed=False, threshold=2)
    assert hint != ""
    assert "ESTANCAMIENTO_VISUAL" in hint
    assert "pantalla completa" in hint
    assert "selectores" in hint
    assert "drag_drop" not in hint


def test_compute_visual_stall_hint_detects_stall_without_step_flag_and_on_labels_or_bare_actions() -> None:
    bare_scroll = [{"action": "scroll_down"}, {"action": "scroll_down"}]
    assert "scroll_down" in compute_visual_stall_hint(bare_scroll, screen_changed=False, threshold=2)

    same_label = [
        {"action": "click", "element_label": "Aceptar"},
        {"action": "click", "element_label": "  aceptar "},
    ]
    assert compute_visual_stall_hint(same_label, screen_changed=False, threshold=2) != ""

    same_url = [
        {"action": "open_url", "url": "https://example.com/a"},
        {"action": "open_url", "url": "https://example.com/a"},
    ]
    assert compute_visual_stall_hint(same_url, screen_changed=False, threshold=2) != ""

    same_app = [
        {"action": "open_app", "app_name": "Paint"},
        {"action": "open_app", "app_name": "paint"},
    ]
    assert compute_visual_stall_hint(same_app, screen_changed=False, threshold=2) != ""


def test_compute_visual_stall_hint_resets_when_screen_changes() -> None:
    steps = [
        {"action": "click", "element_label": "Siguiente", "target_xy": [600, 450], "screen_changed": False},
        {"action": "click", "element_label": "Siguiente", "target_xy": [600, 450], "screen_changed": False},
    ]
    assert compute_visual_stall_hint(steps, screen_changed=True, threshold=2) == ""

    # Prior step changed the screen -> only 1 consecutive unchanged step so far.
    partial_reset = [
        {"action": "click", "element_label": "Siguiente", "target_xy": [600, 450], "screen_changed": True},
        {"action": "click", "element_label": "Siguiente", "target_xy": [600, 450], "screen_changed": False},
    ]
    assert compute_visual_stall_hint(partial_reset, screen_changed=False, threshold=2) == ""


def test_compute_visual_stall_hint_ignores_non_stalled_or_invalid_inputs() -> None:
    assert compute_visual_stall_hint([], screen_changed=False, threshold=2) == ""
    assert compute_visual_stall_hint([{"action": "click"}], screen_changed=False, threshold=2) == ""
    assert compute_visual_stall_hint([{"action": "click"}, {"action": "click"}], screen_changed=False, threshold=0) == ""

    # Different actions
    diff_actions = [
        {"action": "click", "target_xy": [400, 300], "screen_changed": False},
        {"action": "scroll_down", "target_xy": [400, 300], "screen_changed": False},
    ]
    assert compute_visual_stall_hint(diff_actions, screen_changed=False, threshold=2) == ""

    # Same action but far coordinates
    far_clicks = [
        {"action": "click", "target_xy": [100, 100], "screen_changed": False},
        {"action": "click", "target_xy": [800, 600], "screen_changed": False},
    ]
    assert compute_visual_stall_hint(far_clicks, screen_changed=False, threshold=2) == ""

    # Different labels without coordinates
    diff_labels = [
        {"action": "click", "element_label": "Cancelar", "screen_changed": False},
        {"action": "click", "element_label": "Guardar", "screen_changed": False},
    ]
    assert compute_visual_stall_hint(diff_labels, screen_changed=False, threshold=2) == ""

    # Target presence mismatch
    target_mismatch = [
        {"action": "click", "element_label": "Menu", "screen_changed": False},
        {"action": "click", "screen_changed": False},
    ]
    assert compute_visual_stall_hint(target_mismatch, screen_changed=False, threshold=2) == ""

    # Passive actions do not count toward stall threshold
    with_passive = [
        {"action": "click", "target_xy": [200, 200], "screen_changed": False},
        {"action": "wait", "screen_changed": False},
        {"action": "reevaluate", "screen_changed": False},
    ]
    assert compute_visual_stall_hint(with_passive, screen_changed=False, threshold=2) == ""

    # Custom threshold=3 requires 3 similar unchanged steps
    two_clicks = [
        {"action": "click", "target_xy": [200, 200], "screen_changed": False},
        {"action": "click", "target_xy": [205, 198], "screen_changed": False},
    ]
    assert compute_visual_stall_hint(two_clicks, screen_changed=False, threshold=3) == ""
    three_clicks = [*two_clicks, {"action": "click", "target_xy": [202, 201], "screen_changed": False}]
    assert compute_visual_stall_hint(three_clicks, screen_changed=False, threshold=3) != ""

    # Non-finite coordinates fall back safely
    bad_xy = [
        {"action": "click", "target_xy": [float("nan"), 100], "screen_changed": False},
        {"action": "click", "target_xy": [100, 100], "screen_changed": False},
    ]
    assert compute_visual_stall_hint(bad_xy, screen_changed=False, threshold=2) == ""


def test_decide_next_visual_step_prompt_has_no_drag_drop_and_passes_resume_note(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured_prompts: list[str] = []

    def _fake_post(_url: str, *, headers: Any = None, json: Any = None) -> Any:
        captured_prompts.append(json["input"][0]["content"][1]["text"])
        return SimpleNamespace(
            status_code=200,
            json=lambda: {
                "steps": [
                    {
                        "type": "model_output",
                        "content": [
                            {
                                "type": "text",
                                "text": '{"status":"completed","blocker_type":"none","action":"done","thought":"Listo."}',
                            }
                        ],
                    }
                ]
            },
        )

    monkeypatch.setattr(vis_mod._VISION_HTTP, "post", _fake_post)

    normal = decide_next_visual_step(
        _make_jpeg(),
        1920,
        1080,
        "Abre el panel",
        api_key="test-key",
        window_title="Portal Demo - Google Chrome",
    )
    assert normal["ok"] is True
    assert normal["status"] == "completed"
    assert "drag_drop" not in captured_prompts[0]
    assert "ESTANCAMIENTO_VISUAL" not in captured_prompts[0]

    stall_note = compute_visual_stall_hint(
        [
            {"action": "click", "target_xy": [400, 300], "screen_changed": False},
            {"action": "click", "target_xy": [402, 301], "screen_changed": False},
        ],
        screen_changed=False,
        threshold=2,
    )
    replanned = decide_next_visual_step(
        _make_jpeg(),
        1920,
        1080,
        "Abre el panel",
        api_key="test-key",
        window_title="Portal Demo - Google Chrome",
        resume_note=stall_note,
    )
    assert replanned["ok"] is True
    assert "drag_drop" not in captured_prompts[1]
    assert "ESTANCAMIENTO_VISUAL" in captured_prompts[1]

    # override_result path remains intact
    ov = decide_next_visual_step(
        b"",
        1920,
        1080,
        "Prueba override",
        api_key="",
        override_result={"status": "completed", "action": "done", "thought": "OK override."},
    )
    assert ov["ok"] is True
    assert ov["status"] == "completed"


def test_operate_screen_and_web_injects_stall_hint_only_when_stalled_and_resets(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _setup_visual_env(monkeypatch)
    static_jpg = _make_jpeg((220, 220, 220))
    changed_jpg = _make_jpeg((20, 40, 80))
    frame_state = {"changed": False, "jpg": static_jpg}

    def _capture(**_kw: Any) -> dict[str, Any]:
        return {
            "ok": True,
            "blocked": False,
            "width": 1920,
            "height": 1080,
            "monitor_left": 0,
            "monitor_top": 0,
            "jpeg_bytes": frame_state["jpg"],
            "screen_changed": frame_state["changed"],
            "window_title": "Portal Demo - Google Chrome",
        }

    seen_resume_notes: list[str] = []
    scripted = [
        # Step 1: click -> unchanged
        {
            "ok": True,
            "status": "continue",
            "blocker_type": "none",
            "action": "click",
            "x_norm": 500,
            "y_norm": 400,
            "px": 960,
            "py": 432,
            "has_coords": True,
            "element_label": "Botón A",
            "thought": "Intento 1.",
        },
        # Step 2: similar click -> unchanged (triggers stall for step 3!)
        {
            "ok": True,
            "status": "continue",
            "blocker_type": "none",
            "action": "click",
            "x_norm": 502,
            "y_norm": 401,
            "px": 964,
            "py": 433,
            "has_coords": True,
            "element_label": "Botón A",
            "thought": "Intento 2.",
        },
        # Step 3: model receives stall_hint, switches strategy to different control -> screen changes!
        {
            "ok": True,
            "status": "continue",
            "blocker_type": "none",
            "action": "click",
            "x_norm": 200,
            "y_norm": 700,
            "px": 384,
            "py": 756,
            "has_coords": True,
            "element_label": "Menú alternativo",
            "thought": "Cambio de enfoque visual.",
        },
        # Step 4: stall_hint MUST be cleared after screen change!
        {
            "ok": True,
            "status": "completed",
            "blocker_type": "none",
            "action": "done",
            "thought": "Objetivo completado tras cambiar de enfoque.",
        },
    ]
    idx_box = {"i": 0}

    def _fake_decide(*_a: Any, **kw: Any) -> dict[str, Any]:
        seen_resume_notes.append(str(kw.get("resume_note") or ""))
        step_idx = idx_box["i"]
        idx_box["i"] += 1
        if step_idx == 2:
            frame_state["changed"] = True
            frame_state["jpg"] = changed_jpg
        return scripted[min(step_idx, len(scripted) - 1)]

    monkeypatch.setattr(vis_mod, "decide_next_visual_step", _fake_decide)
    reg = _build_registry(tmp_path, _capture)
    tool = reg.get("operate_screen_and_web")
    assert tool is not None

    out = tool.handler({"goal": "Abre el menú del portal", "speed": "turbo", "dry_run": False})
    assert out["ok"] is True
    assert out["status"] == "completed"
    assert len(seen_resume_notes) == 4
    assert seen_resume_notes[0] == ""
    assert seen_resume_notes[1] == ""
    assert "ESTANCAMIENTO_VISUAL" in seen_resume_notes[2]
    assert "drag_drop" not in seen_resume_notes[2]
    assert seen_resume_notes[3] == ""


def test_operate_screen_and_web_http_prompt_gets_stall_hint_without_drag_drop(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _setup_visual_env(monkeypatch)
    static_jpg = _make_jpeg((215, 215, 215))
    prompts_seen: list[str] = []
    replies = [
        '{"status":"continue","blocker_type":"none","action":"click","x_norm":500,"y_norm":400,"element_label":"Abrir panel","thought":"Clic 1"}',
        '{"status":"continue","blocker_type":"none","action":"click","x_norm":503,"y_norm":401,"element_label":"Abrir panel","thought":"Clic 2"}',
        '{"status":"awaiting_user_input","blocker_type":"confirmation_required","action":"wait","user_action_prompt":"Confirma para continuar.","thought":"Pido confirmación."}',
    ]
    idx_box = {"i": 0}

    def _fake_post(_url: str, *, headers: Any = None, json: Any = None) -> Any:
        prompts_seen.append(json["input"][0]["content"][1]["text"])
        text = replies[min(idx_box["i"], len(replies) - 1)]
        idx_box["i"] += 1
        return SimpleNamespace(
            status_code=200,
            json=lambda: {"steps": [{"type": "model_output", "content": [{"type": "text", "text": text}]}]},
        )

    monkeypatch.setattr(vis_mod._VISION_HTTP, "post", _fake_post)
    reg = _build_registry(
        tmp_path,
        lambda **_kw: {
            "ok": True,
            "blocked": False,
            "width": 1920,
            "height": 1080,
            "monitor_left": 0,
            "monitor_top": 0,
            "jpeg_bytes": static_jpg,
            "screen_changed": False,
            "window_title": "Portal Demo - Google Chrome",
        },
    )
    tool = reg.get("operate_screen_and_web")
    assert tool is not None

    # Exercise planner diagnostics without dispatching duplicate physical clicks.
    out = tool.handler({"goal": "Completa la acción en el portal", "speed": "turbo", "dry_run": True})
    assert out["ok"] is True
    assert out["status"] == "awaiting_user_input"
    assert len(prompts_seen) == 3
    assert all("drag_drop" not in p for p in prompts_seen)
    assert "ESTANCAMIENTO_VISUAL" not in prompts_seen[0]
    assert "ESTANCAMIENTO_VISUAL" not in prompts_seen[1]
    assert "ESTANCAMIENTO_VISUAL" in prompts_seen[2]
    assert "STAGNATION_DETECTED" in prompts_seen[2]


def test_operate_screen_and_web_normal_override_path_stays_green(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _setup_visual_env(monkeypatch)
    reg = _build_registry(
        tmp_path,
        lambda **_kw: {
            "ok": True,
            "blocked": False,
            "width": 1920,
            "height": 1080,
            "monitor_left": 0,
            "monitor_top": 0,
            "jpeg_bytes": _make_jpeg(),
            "screen_changed": True,
            "window_title": "Portal Demo - Google Chrome",
        },
    )
    tool = reg.get("operate_screen_and_web")
    assert tool is not None

    out = tool.handler(
        {
            "goal": "Revisa el resumen del panel",
            "speed": "turbo",
            "dry_run": True,
            "override_steps": [{"status": "completed", "action": "done", "thought": "Resumen verificado."}],
        }
    )
    assert out["ok"] is True
    assert out["status"] == "completed"
