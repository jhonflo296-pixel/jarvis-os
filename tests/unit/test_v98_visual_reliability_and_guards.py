from __future__ import annotations

import base64
import io
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from PIL import Image

import jarvis.tools.visual_agent as vis_mod
from jarvis.security.persistent_permissions import PersistentPermissionManager
from jarvis.tools.registry import InMemoryToolRegistry
from jarvis.tools.visual_agent import (
    _VALID_OPERATOR_ACTIONS,
    _check_visual_action_duplicate,
    _compute_frame_hash,
    _enforce_credential_and_captcha_guard,
    _record_visual_action_fingerprint,
    _refine_coords_with_ocr,
    _scale_norm_coords,
    _wait_for_ui_settle,
    clear_visual_pause,
    clear_visual_safety_stop,
    decide_next_visual_step,
    is_visual_pause_set,
    is_visual_safety_stop_set,
    parse_visual_operator_step,
    register_visual_agent_tools,
    reset_visual_action_dedup,
    trigger_visual_pause,
    trigger_visual_safety_stop,
)


def _make_jpeg(rgb: tuple[int, int, int], size: tuple[int, int] = (400, 200)) -> bytes:
    img = Image.new("RGB", size, color=rgb)
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=90)
    return buf.getvalue()


class _DummyEventBus:
    def __init__(self) -> None:
        self.events: list[tuple[str, dict[str, Any]]] = []
        self._subs: dict[str, list[Any]] = {}

    def publish(self, topic: str, payload: dict[str, Any]) -> None:
        self.events.append((topic, dict(payload)))
        for fn in list(self._subs.get(topic) or []):
            fn(topic, payload)

    def subscribe(self, topic: str, fn: Any) -> Any:
        self._subs.setdefault(topic, []).append(fn)
        return fn


def _build_visual_tools(
    tmp_path: Path,
    *,
    capture_fn: Any = None,
    api_key: str = "test-key",
    persistent_permissions: Any = None,
) -> tuple[InMemoryToolRegistry, _DummyEventBus, SimpleNamespace]:
    reg = InMemoryToolRegistry()
    bus = _DummyEventBus()
    cap_svc = SimpleNamespace(
        screen_enabled=True,
        last_window_title="",
        capture_screen=capture_fn
        or (
            lambda **_kw: {
                "ok": True,
                "blocked": False,
                "width": 1920,
                "height": 1080,
                "monitor_left": 0,
                "monitor_top": 0,
                "jpeg_bytes": b"fake-jpeg",
                "screen_changed": True,
                "window_title": "Portal QA - Google Chrome",
            }
        ),
    )
    secrets = SimpleNamespace(get_secret=lambda k: api_key if k == "GEMINI_API_KEY" else "")
    register_visual_agent_tools(
        reg,
        capture_service=cap_svc,  # type: ignore[arg-type]
        secrets=secrets,  # type: ignore[arg-type]
        event_bus=bus,
        data_dir=tmp_path,
        persistent_permissions=persistent_permissions,
    )
    return reg, bus, cap_svc


def _patch_desktop_noop(monkeypatch: pytest.MonkeyPatch) -> dict[str, list[Any]]:
    calls: dict[str, list[Any]] = {"click": [], "type": [], "hotkey": [], "release": [], "wheel": []}
    monkeypatch.setattr(vis_mod, "_snapshot_foreground_uia_controls", lambda *_a, **_kw: [])
    monkeypatch.setattr(vis_mod, "_focus_target_environment", lambda **_kw: {"ok": True})
    monkeypatch.setattr(vis_mod, "_focus_any_browser_or_previous_window", lambda **_kw: {"ok": True})
    monkeypatch.setattr(vis_mod, "_get_physical_cursor_pos", lambda: None)
    monkeypatch.setattr(vis_mod, "get_foreground_window_title", lambda: "Portal QA - Google Chrome")
    monkeypatch.setattr(vis_mod.time, "sleep", lambda _s: None)
    monkeypatch.setattr(
        vis_mod,
        "perform_click_at",
        lambda x, y, action="click", **_kw: calls["click"].append((action, int(x), int(y))) or (int(x), int(y)),
    )
    monkeypatch.setattr(
        vis_mod,
        "send_unicode_text",
        lambda txt: calls["type"].append(str(txt)) or len(str(txt)),
    )
    monkeypatch.setattr(
        vis_mod,
        "send_vk_combo",
        lambda combo: calls["hotkey"].append(str(combo)) or True,
    )
    monkeypatch.setattr(
        vis_mod,
        "send_mouse_wheel",
        lambda delta, **kw: calls["wheel"].append((delta, kw.get("x"), kw.get("y"))) or {"ok": True, "x": kw.get("x"), "y": kw.get("y")},
    )
    monkeypatch.setattr(
        vis_mod,
        "release_all_held_inputs",
        lambda: calls["release"].append(True) or {"ok": True, "released_keys": [], "released_buttons": []},
    )
    monkeypatch.setattr(vis_mod, "_detect_physical_keyboard_takeover", lambda **_kw: False)
    return calls


# ---------------------------------------------------------------------------
# 1. Pre-Action Focus Verification, Held-Input Release, Cancel Fix & Pause
# ---------------------------------------------------------------------------


def test_focus_lost_pauses_before_single_and_batch_actions_and_releases_inputs(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clear_visual_safety_stop()
    clear_visual_pause()
    reset_visual_action_dedup()
    calls = _patch_desktop_noop(monkeypatch)
    reg, _bus, _cap = _build_visual_tools(tmp_path)
    op = reg.get("operate_screen_and_web").handler

    # 1a. Single action blocked when focus stolen
    monkeypatch.setattr(vis_mod, "get_foreground_hwnd", lambda: 1001)
    monkeypatch.setattr(vis_mod, "verify_foreground_hwnd", lambda exp: False)
    res_single = op(
        {
            "goal": "Haz clic en el botón Abrir",
            "speed": "turbo",
            "dry_run": False,
            "override_steps": [
                {"status": "continue", "action": "click", "x_norm": 500, "y_norm": 500, "element_label": "Abrir"},
            ],
        }
    )
    assert res_single["ok"] is True
    assert res_single["status"] == "focus_lost"
    assert res_single["can_resume"] is True
    assert calls["click"] == []
    assert len(calls["release"]) >= 1

    # 1b. Batch actions: sub-action #1 allowed, focus lost right before sub-action #2 -> halts cleanly!
    calls["click"].clear()
    calls["type"].clear()
    calls["release"].clear()
    verify_seq = iter([True, False])
    monkeypatch.setattr(vis_mod, "verify_foreground_hwnd", lambda _exp: next(verify_seq, False))
    res_batch = op(
        {
            "goal": "Llena dos campos del formulario",
            "speed": "turbo",
            "dry_run": False,
            "override_steps": [
                {
                    "status": "continue",
                    "action": "batch_actions",
                    "actions": [
                        {"action": "clear_and_type", "x_norm": 300, "y_norm": 200, "element_label": "Campo 1", "text": "Alfa"},
                        {"action": "clear_and_type", "x_norm": 300, "y_norm": 300, "element_label": "Campo 2", "text": "Beta"},
                    ],
                }
            ],
        }
    )
    assert res_batch["ok"] is True
    assert res_batch["status"] == "focus_lost"
    assert res_batch["can_resume"] is True
    assert calls["type"] == ["Alfa"]
    assert len(calls["release"]) >= 1

    # 1c. Skips focus verification cleanly when expected_hwnd == 0 or dry_run=True
    calls["click"].clear()
    monkeypatch.setattr(vis_mod, "get_foreground_hwnd", lambda: 0)
    monkeypatch.setattr(vis_mod, "verify_foreground_hwnd", lambda _exp: (_ for _ in ()).throw(AssertionError("should skip")))
    res_zero = op(
        {
            "goal": "Clic con hwnd 0",
            "speed": "turbo",
            "dry_run": False,
            "override_steps": [
                {"status": "continue", "action": "click", "x_norm": 400, "y_norm": 400, "element_label": "Pestaña"},
                {"status": "completed", "action": "done", "thought": "Listo."},
            ],
        }
    )
    assert res_zero["ok"] is True
    assert res_zero["status"] == "completed"
    assert len(calls["click"]) == 1


def test_cancel_and_pause_actions_stop_release_inputs_bump_generation_and_publish_events(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clear_visual_safety_stop()
    clear_visual_pause()
    reset_visual_action_dedup()
    calls = _patch_desktop_noop(monkeypatch)
    monkeypatch.setattr(vis_mod, "get_foreground_hwnd", lambda: 2020)
    monkeypatch.setattr(vis_mod, "verify_foreground_hwnd", lambda _exp: True)
    reg, bus, _cap = _build_visual_tools(tmp_path)
    op = reg.get("operate_screen_and_web").handler

    # 1. action="pause" saves paused_by_user, can_resume=True, publishes agent.paused, releases inputs
    res_pause = op({"action": "pause"})
    assert res_pause["ok"] is True
    assert res_pause["status"] == "paused_by_user"
    assert res_pause["can_resume"] is True
    assert is_visual_pause_set() is True
    assert ("agent.paused", {"paused": True}) in bus.events
    assert len(calls["release"]) >= 1

    # 2. Mid-loop pause stops cleanly before step #2
    calls["click"].clear()
    calls["release"].clear()
    bus.events.clear()

    def _click_then_pause(x: int, y: int, action: str = "click", **_kw: Any) -> tuple[int, int]:
        calls["click"].append((action, int(x), int(y)))
        trigger_visual_pause(event_bus=bus)
        return int(x), int(y)

    monkeypatch.setattr(vis_mod, "perform_click_at", _click_then_pause)
    res_mid_pause = op(
        {
            "goal": "Dos clics pero pausar tras el primero",
            "speed": "turbo",
            "dry_run": False,
            "override_steps": [
                {"status": "continue", "action": "click", "x_norm": 200, "y_norm": 200, "element_label": "Primero"},
                {"status": "continue", "action": "click", "x_norm": 300, "y_norm": 300, "element_label": "Segundo"},
            ],
        }
    )
    assert res_mid_pause["status"] == "paused_by_user"
    assert res_mid_pause["can_resume"] is True
    assert len(calls["click"]) == 1

    # 3. action="cancel" trips safety stop, increments _VISUAL_OP_GENERATION, releases inputs, writes can_resume=False
    calls["release"].clear()
    bus.events.clear()
    gen_before = vis_mod._VISUAL_OP_GENERATION
    res_cancel = op({"action": "cancel"})
    assert res_cancel["ok"] is True
    assert res_cancel["status"] == "cancelled"
    assert res_cancel["can_resume"] is False
    assert is_visual_safety_stop_set() is True
    assert is_visual_pause_set() is False
    assert vis_mod._VISUAL_OP_GENERATION == gen_before + 1
    assert vis_mod._VISUAL_OP_GEN == vis_mod._VISUAL_OP_GENERATION
    assert len(calls["release"]) >= 1
    assert any(t == "agent.safety_stop" for t, _ in bus.events)
    assert any(t == "agent.guidance" and p.get("action") == "clear" for t, p in bus.events)

    # 4. Direct trigger_visual_safety_stop also calls release_all_held_inputs
    calls["release"].clear()
    clear_visual_safety_stop()
    trigger_visual_safety_stop()
    assert is_visual_safety_stop_set() is True
    assert len(calls["release"]) == 1
    clear_visual_safety_stop()


# ---------------------------------------------------------------------------
# 2. Takeover Race Window + Human Intervention Re-Evaluation
# ---------------------------------------------------------------------------


def test_takeover_detected_immediately_after_vlm_http_return_before_click(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clear_visual_safety_stop()
    clear_visual_pause()
    reset_visual_action_dedup()
    calls = _patch_desktop_noop(monkeypatch)
    monkeypatch.setattr(vis_mod, "get_foreground_hwnd", lambda: 3030)
    monkeypatch.setattr(vis_mod, "verify_foreground_hwnd", lambda _exp: True)
    reg, _bus, _cap = _build_visual_tools(tmp_path)
    op = reg.get("operate_screen_and_web").handler

    # 2a. Mouse moves DURING the VLM HTTP call -> MUST yield BEFORE clicking (0 clicks!)
    cursor_state = {"pos": (100, 100)}

    def _fake_vlm_mouse_moves(*_a: Any, **_kw: Any) -> dict[str, Any]:
        # Simulate user grabbing the mouse while waiting for Gemini Vision HTTP response
        cursor_state["pos"] = (1450, 820)
        return parse_visual_operator_step(
            {"status": "continue", "action": "click", "x_norm": 500, "y_norm": 500, "element_label": "Abrir"},
            1920,
            1080,
        )

    monkeypatch.setattr(vis_mod, "decide_next_visual_step", _fake_vlm_mouse_moves)
    res_mouse = op(
        {
            "goal": "Haz clic en Abrir",
            "speed": "turbo",
            "dry_run": False,
            "cursor_pos_override": lambda: cursor_state["pos"],
        }
    )
    assert res_mouse["ok"] is True
    assert res_mouse["status"] == "yielded_to_user"
    assert res_mouse["can_resume"] is True
    assert calls["click"] == []
    assert len(calls["release"]) >= 1

    # 2b. Keyboard pressed DURING the VLM HTTP call -> MUST yield BEFORE clicking (0 clicks!)
    calls["click"].clear()
    calls["release"].clear()
    kb_state = {"pressed": False}

    def _fake_vlm_kb_pressed(*_a: Any, **_kw: Any) -> dict[str, Any]:
        kb_state["pressed"] = True
        return parse_visual_operator_step(
            {"status": "continue", "action": "click", "x_norm": 500, "y_norm": 500, "element_label": "Abrir"},
            1920,
            1080,
        )

    monkeypatch.setattr(vis_mod, "decide_next_visual_step", _fake_vlm_kb_pressed)
    monkeypatch.setattr(vis_mod, "_detect_physical_keyboard_takeover", lambda **_kw: kb_state["pressed"])
    res_kb = op(
        {
            "goal": "Haz clic en Abrir",
            "speed": "turbo",
            "dry_run": False,
        }
    )
    assert res_kb["ok"] is True
    assert res_kb["status"] == "yielded_to_user"
    assert "teclado" in res_kb["summary_es"].lower()
    assert calls["click"] == []
    assert len(calls["release"]) >= 1


def test_resume_after_yield_or_pause_injects_human_intervention_reevaluation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clear_visual_safety_stop()
    clear_visual_pause()
    reset_visual_action_dedup()
    _patch_desktop_noop(monkeypatch)
    monkeypatch.setattr(vis_mod, "get_foreground_hwnd", lambda: 4040)
    monkeypatch.setattr(vis_mod, "verify_foreground_hwnd", lambda _exp: True)

    frame_before = _make_jpeg((200, 40, 40))
    frame_after = _make_jpeg((40, 180, 80))
    cap_state = {"jpeg": frame_before, "title": "Formulario Paso 1 - Google Chrome"}

    reg, bus, _cap = _build_visual_tools(
        tmp_path,
        capture_fn=lambda **_kw: {
            "ok": True,
            "blocked": False,
            "width": 1920,
            "height": 1080,
            "monitor_left": 0,
            "monitor_top": 0,
            "jpeg_bytes": cap_state["jpeg"],
            "screen_changed": True,
            "window_title": cap_state["title"],
        },
    )
    op = reg.get("operate_screen_and_web").handler

    # Step 1: pause during run after filling one field
    def _click_then_pause(x: int, y: int, **_kw: Any) -> tuple[int, int]:
        trigger_visual_pause(event_bus=bus)
        return int(x), int(y)

    monkeypatch.setattr(vis_mod, "perform_click_at", _click_then_pause)
    res_paused = op(
        {
            "goal": "Completa el formulario de contacto",
            "speed": "turbo",
            "dry_run": False,
            "override_steps": [
                {"status": "continue", "action": "clear_and_type", "x_norm": 300, "y_norm": 200, "element_label": "Nombre", "text": "Ana"},
                {"status": "continue", "action": "clear_and_type", "x_norm": 300, "y_norm": 300, "element_label": "Correo", "text": "ana@test.com"},
            ],
        }
    )
    assert res_paused["status"] == "paused_by_user"
    assert res_paused["pre_yield_frame_hash"] == _compute_frame_hash(frame_before)[0]

    # User manually changed the screen while paused
    cap_state["jpeg"] = frame_after
    cap_state["title"] = "Formulario Paso 2 - Google Chrome"
    bus.events.clear()
    seen_history: list[dict[str, Any]] = []
    seen_resume_note: list[str] = []

    def _spy_decide(_jpg: bytes, w: int, h: int, _goal: str, **kw: Any) -> dict[str, Any]:
        seen_history.extend(list(kw.get("history") or []))
        seen_resume_note.append(str(kw.get("resume_note") or ""))
        return parse_visual_operator_step(
            {"status": "completed", "action": "done", "thought": "Pantalla reevaluada; paso ya completo."},
            w,
            h,
        )

    monkeypatch.setattr(vis_mod, "decide_next_visual_step", _spy_decide)
    res_resumed = op({"action": "resume", "speed": "turbo", "dry_run": False})
    assert res_resumed["ok"] is True
    assert res_resumed["status"] == "completed"
    assert ("agent.paused", {"paused": False}) in bus.events
    assert any("HUMAN_INTERVENTION_REEVALUATION" in str(item.get("diagnostic") or "") for item in seen_history)
    assert any("HUMAN_INTERVENTION_REEVALUATION" in note for note in seen_resume_note)
    assert any("cambio_durante_pausa=True" in str(item.get("diagnostic") or "") for item in seen_history)


# ---------------------------------------------------------------------------
# 3. Dynamic UI Settle Wait + Anti-Duplicate Click/Submit Guard
# ---------------------------------------------------------------------------


def test_wait_for_ui_settle_detects_change_and_waits_for_two_stable_frames(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clear_visual_safety_stop()
    clear_visual_pause()
    monkeypatch.setattr(vis_mod.time, "sleep", lambda _s: None)

    pre_img = _make_jpeg((220, 20, 20))
    loading_img = _make_jpeg((20, 200, 40))
    final_img = _make_jpeg((30, 80, 220))
    never_reached = _make_jpeg((250, 250, 20))
    pre_hash, _ = _compute_frame_hash(pre_img)

    frames = [loading_img, final_img, final_img, never_reached]
    reads = {"n": 0}

    def _cap(**_kw: Any) -> dict[str, Any]:
        idx = min(reads["n"], len(frames) - 1)
        reads["n"] += 1
        return {"ok": True, "jpeg_bytes": frames[idx], "screen_changed": True, "window_title": "App"}

    cap_svc = SimpleNamespace(capture_screen=_cap)
    settled = _wait_for_ui_settle(cap_svc, pre_hash, speed="fast", is_submit=False)
    assert settled["ok"] is True
    # Reads loading_img (change #1), final_img (change #2, stable=1), final_img (stable=2 -> DONE!)
    assert reads["n"] == 3
    assert settled["jpeg_bytes"] == final_img


def test_anti_duplicate_submit_guard_blocks_rapid_double_submit_but_allows_scroll_and_type(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clear_visual_safety_stop()
    clear_visual_pause()
    reset_visual_action_dedup()

    # Unit checks on helper functions
    assert _check_visual_action_duplicate("click", "Guardar borrador", (500, 600), "Editor") is None
    _record_visual_action_fingerprint("click", "Guardar borrador", (500, 600), "Editor")
    dup = _check_visual_action_duplicate("click", "Guardar borrador", (504, 598), "Editor")
    assert dup is not None and dup["duplicate"] is True
    # Different window is not blocked
    assert _check_visual_action_duplicate("click", "Guardar borrador", (500, 600), "Otra Ventana") is None
    # Legitimate repeated scroll/type/hotkey/non-submit clicks are NEVER blocked
    for non_submit_act, lbl in (
        ("scroll_down", "Guardar borrador"),
        ("type_text", "Guardar borrador"),
        ("hotkey", "Confirmar"),
        ("click", "Siguiente pestaña"),
    ):
        _record_visual_action_fingerprint(non_submit_act, lbl, (500, 600), "Editor")
        assert _check_visual_action_duplicate(non_submit_act, lbl, (500, 600), "Editor") is None

    # End-to-end inside operate_screen_and_web: rapid duplicate click on "Guardar borrador" only clicks ONCE
    reset_visual_action_dedup()
    calls = _patch_desktop_noop(monkeypatch)
    monkeypatch.setattr(vis_mod, "get_foreground_hwnd", lambda: 5050)
    monkeypatch.setattr(vis_mod, "verify_foreground_hwnd", lambda _exp: True)
    reg, _bus, _cap = _build_visual_tools(tmp_path)
    op = reg.get("operate_screen_and_web").handler

    res = op(
        {
            "goal": "Guarda el borrador sin duplicar envíos",
            "speed": "turbo",
            "dry_run": False,
            "override_steps": [
                {"status": "continue", "action": "click", "x_norm": 500, "y_norm": 500, "element_label": "Guardar borrador"},
                {"status": "continue", "action": "click", "x_norm": 500, "y_norm": 500, "element_label": "Guardar borrador"},
                {"status": "completed", "action": "done", "thought": "Guardado una sola vez."},
            ],
        }
    )
    assert res["ok"] is True
    assert res["status"] == "completed"
    assert len(calls["click"]) == 1
    assert any(st.get("duplicate_blocked") is True for st in res["steps_log"])


# ---------------------------------------------------------------------------
# 4. HD Detail View (inspect_region) & Multi-Monitor Offsets
# ---------------------------------------------------------------------------


def test_inspect_region_crops_hd_and_maps_roi_coordinates_to_fullscreen_with_negative_monitor_offset(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clear_visual_safety_stop()
    clear_visual_pause()
    reset_visual_action_dedup()
    assert "inspect_region" in _VALID_OPERATOR_ACTIONS

    parsed_roi = parse_visual_operator_step(
        {"action": "inspect_region", "x_norm": 250, "y_norm": 250, "w_norm": 500, "h_norm": 500, "element_label": "Icono diminuto"},
        1920,
        1080,
    )
    assert parsed_roi["ok"] is True
    assert parsed_roi["action"] == "inspect_region"
    assert parsed_roi["roi"] == {"x_norm": 250, "y_norm": 250, "w_norm": 500, "h_norm": 500}

    calls = _patch_desktop_noop(monkeypatch)
    monkeypatch.setattr(vis_mod, "get_foreground_hwnd", lambda: 6060)
    monkeypatch.setattr(vis_mod, "verify_foreground_hwnd", lambda _exp: True)

    full_jpeg = _make_jpeg((120, 140, 160), size=(1920, 1080))
    captured_mon_indices: list[int] = []

    def _cap_left_monitor(**kw: Any) -> dict[str, Any]:
        captured_mon_indices.append(int(kw.get("monitor_index", 1)))
        return {
            "ok": True,
            "blocked": False,
            "width": 1920,
            "height": 1080,
            "monitor_left": -1920,
            "monitor_top": 0,
            "jpeg_bytes": full_jpeg,
            "screen_changed": True,
            "window_title": "Panel Secundario - Google Chrome",
        }

    reg, _bus, _cap = _build_visual_tools(tmp_path, capture_fn=_cap_left_monitor)
    op = reg.get("operate_screen_and_web").handler

    res = op(
        {
            "goal": "Haz zoom HD en el icono diminuto y haz clic",
            "speed": "turbo",
            "monitor_index": 2,
            "dry_run": False,
            "override_steps": [
                {"status": "continue", "action": "inspect_region", "x_norm": 250, "y_norm": 250, "w_norm": 500, "h_norm": 500},
                {"status": "continue", "action": "click", "x_norm": 500, "y_norm": 500, "element_label": "Icono diminuto"},
                {"status": "completed", "action": "done", "thought": "Clic HD ejecutado."},
            ],
        }
    )
    assert res["ok"] is True
    assert res["status"] == "completed"
    assert 2 in captured_mon_indices
    # Crop is x=480..1440 (w=960), y=270..810 (h=540); ROI center (500, 500) -> rel (960, 540) -> virtual (-960, 540)
    assert calls["click"] == [("click", -960, 540)]


def test_multimonitor_offsets_across_scale_ocr_guidance_and_finder(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clear_visual_safety_stop()
    clear_visual_pause()
    _patch_desktop_noop(monkeypatch)

    # 1. _scale_norm_coords backward compatibility + negative/positive offsets
    assert _scale_norm_coords(500, 500, 1920, 1080) == (500, 500, 960, 540)
    assert _scale_norm_coords(500, 500, 1920, 1080, offset_x=-1920, offset_y=-1080) == (500, 500, -960, -540)
    assert _scale_norm_coords(500, 500, 1920, 1080, offset_x=1920, offset_y=120) == (500, 500, 2880, 660)

    # 2. _refine_coords_with_ocr adds monitor_left/monitor_top
    ocr_boxes = {
        "ok": True,
        "width": 1920,
        "height": 1080,
        "lines": [{"text": "Dominios", "x": 100, "y": 200, "w": 80, "h": 18}],
        "words": [],
    }
    ref_0 = _refine_coords_with_ocr(80, 190, "Dominios", "", ocr_boxes, 1920, 1080)
    ref_right = _refine_coords_with_ocr(80, 190, "Dominios", "", ocr_boxes, 1920, 1080, offset_x=1920, offset_y=-200)
    assert ref_0["snapped"] is True and ref_right["snapped"] is True
    assert ref_right["px"] == ref_0["px"] + 1920
    assert ref_right["py"] == ref_0["py"] - 200

    # 3. guide_on_screen & find_on_screen honor monitor_index & monitor offsets
    seen_mons: list[int] = []

    def _cap_mon2(**kw: Any) -> dict[str, Any]:
        seen_mons.append(int(kw.get("monitor_index", 1)))
        return {
            "ok": True,
            "blocked": False,
            "width": 1920,
            "height": 1080,
            "monitor_left": -1920,
            "monitor_top": 100,
            "jpeg_bytes": b"mon2",
            "screen_changed": True,
            "window_title": "Monitor Izquierdo",
        }

    monkeypatch.setattr(vis_mod, "recognize_ocr_boxes_windows", lambda *_a, **_kw: ocr_boxes)
    reg, _bus, _cap = _build_visual_tools(tmp_path, capture_fn=_cap_mon2)

    guide_res = reg.get("guide_on_screen").handler(
        {
            "goal": "Señala el centro",
            "monitor_index": 2,
            "dry_run": True,
            "override_guidance": {
                "summary_es": "Centro del monitor 2.",
                "annotations": [{"kind": "circle", "x_norm": 500, "y_norm": 500, "label": "Centro"}],
            },
        }
    )
    assert guide_res["ok"] is True
    assert (guide_res["annotations"][0]["px"], guide_res["annotations"][0]["py"]) == (-960, 640)

    find_res = reg.get("find_on_screen").handler({"query": "Dominios", "monitor_index": 2, "highlight": False})
    assert find_res["ok"] is True and find_res["found"] is True
    assert find_res["px"] == ref_0["px"] - 1920
    assert find_res["py"] == ref_0["py"] + 100
    assert seen_mons == [2, 2]


# ---------------------------------------------------------------------------
# 5. Sensitive Guards, Password Pixel Masking, Checkpoints & Permissions
# ---------------------------------------------------------------------------


def test_hardened_sensitive_guard_generic_confirm_and_password_uia_control() -> None:
    # 1. Generic confirmation buttons in destructive/financial context MUST pause with confirmation_required
    for lbl, thought, win_title, uia in (
        ("Confirmar", "Confirmar borrado definitivo", "Configuración", None),
        ("Sí", "Continuar con el modal", "Eliminar cuenta permanentemente - Chrome", None),
        ("Aceptar", "Finalizar checkout", "Pasarela de pago", None),
        ("Submit", "Enviar formulario", "Portal", [{"name": "Cancelar cuenta y suscripción", "role": "Text", "x_norm": 500, "y_norm": 300}]),
        ("OK", "Confirmar transferencia de dinero", "Banco", None),
    ):
        guarded = _enforce_credential_and_captcha_guard(
            {"ok": True, "status": "continue", "blocker_type": "none", "action": "click", "element_label": lbl, "thought": thought},
            window_title=win_title,
            uia_controls=uia,
        )
        assert guarded["status"] == "awaiting_user_input", (lbl, win_title)
        assert guarded["blocker_type"] == "confirmation_required", (lbl, win_title)
        assert guarded["action"] == "wait"

    # 2. Ordinary "Enviar" on benign chat/draft MUST remain green (v94 parity contract)
    ok_send = _enforce_credential_and_captcha_guard(
        {"ok": True, "status": "continue", "blocker_type": "none", "action": "click", "element_label": "Enviar", "thought": "Enviar mensaje pedido."}
    )
    assert ok_send["status"] == "continue" and ok_send["blocker_type"] == "none"

    # 3. Benign "Aceptar" on cookie notice passes
    ok_cookie = _enforce_credential_and_captcha_guard(
        {"ok": True, "status": "continue", "blocker_type": "none", "action": "click", "element_label": "Aceptar", "thought": "Aceptar cookies"},
        window_title="Noticias de hoy",
    )
    assert ok_cookie["status"] == "continue" and ok_cookie["blocker_type"] == "none"

    # 4. Clicking or typing inside an is_password=True UIA control pauses with credentials_required
    pw_uia = [{"name": "Input Box", "role": "Edit", "x_norm": 500, "y_norm": 400, "w_norm": 200, "h_norm": 40, "is_password": True}]
    pw_step = _enforce_credential_and_captcha_guard(
        {
            "ok": True,
            "status": "continue",
            "blocker_type": "none",
            "action": "click",
            "x_norm": 510,
            "y_norm": 405,
            "element_label": "Caja de entrada",
            "thought": "Enfocar campo",
        },
        uia_controls=pw_uia,
    )
    assert pw_step["status"] == "awaiting_user_input"
    assert pw_step["blocker_type"] == "credentials_required"
    assert pw_step["action"] == "wait"


def test_decide_next_visual_step_masks_password_uia_pixels_before_gemini_upload(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    white_jpeg = _make_jpeg((250, 250, 250), size=(400, 200))
    uploaded_b64: list[str] = []

    def _fake_post(_url: str, *, headers: Any = None, json: Any = None) -> Any:
        uploaded_b64.append(json["input"][0]["content"][0]["data"])
        return SimpleNamespace(
            status_code=200,
            json=lambda: {
                "steps": [
                    {
                        "type": "model_output",
                        "content": [{"type": "text", "text": '{"status": "completed", "action": "done", "thought": "Pantalla leída."}'}],
                    }
                ]
            },
        )

    monkeypatch.setattr(vis_mod._VISION_HTTP, "post", _fake_post)
    monkeypatch.setattr(vis_mod, "recognize_ocr_boxes_windows", lambda *_a, **_kw: {"ok": False})

    pw_controls = [
        {"name": "Password", "role": "Edit", "x_norm": 500, "y_norm": 500, "w_norm": 300, "h_norm": 200, "is_password": True}
    ]
    step = decide_next_visual_step(
        white_jpeg,
        400,
        200,
        "Revisa la pantalla de acceso",
        api_key="test-key",
        window_title="Login",
        uia_controls=pw_controls,
    )
    assert step["ok"] is True
    assert len(uploaded_b64) == 1
    sent_bytes = base64.b64decode(uploaded_b64[0])
    with Image.open(io.BytesIO(sent_bytes)) as img:
        center_px = img.convert("RGB").getpixel((200, 100))
        corner_px = img.convert("RGB").getpixel((10, 10))
    # Password rect center is masked dark; outside corner remains bright white
    assert max(center_px) < 40
    assert min(corner_px) > 220


def test_session_persistence_saves_research_context_filled_fields_and_sessions_index(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clear_visual_safety_stop()
    clear_visual_pause()
    reset_visual_action_dedup()
    _patch_desktop_noop(monkeypatch)
    monkeypatch.setattr(vis_mod, "get_foreground_hwnd", lambda: 7070)
    monkeypatch.setattr(vis_mod, "verify_foreground_hwnd", lambda _exp: True)

    reg, _bus, _cap = _build_visual_tools(tmp_path)
    op = reg.get("operate_screen_and_web").handler

    secret_val = "ValorPrivado9981"
    res = op(
        {
            "goal": "Completa el formulario de soporte",
            "research_context": "Portal oficial: llenar Nombre completo y Motivo",
            "speed": "turbo",
            "dry_run": False,
            "override_steps": [
                {
                    "status": "continue",
                    "action": "batch_actions",
                    "actions": [
                        {"action": "clear_and_type", "x_norm": 300, "y_norm": 200, "element_label": "Nombre completo", "text": secret_val},
                        {"action": "select_option", "x_norm": 300, "y_norm": 300, "element_label": "Motivo", "text": "Reembolso"},
                    ],
                },
                {"status": "completed", "action": "done", "thought": "Campos llenados."},
            ],
        }
    )
    assert res["ok"] is True
    assert res["filled_fields"] == ["Nombre completo", "Motivo"]
    assert res["research_context"] == "Portal oficial: llenar Nombre completo y Motivo"

    latest_path = tmp_path / "workspace" / "visual_sessions" / "latest_session.json"
    index_path = tmp_path / "workspace" / "visual_sessions" / "sessions_index.json"
    assert latest_path.is_file()
    assert index_path.is_file()

    latest_raw = latest_path.read_text(encoding="utf-8")
    index_raw = index_path.read_text(encoding="utf-8")
    # Field values must NEVER be persisted in latest_session.json or sessions_index.json!
    assert secret_val not in latest_raw
    assert secret_val not in index_raw

    latest_data = json.loads(latest_raw)
    assert latest_data["filled_fields"] == ["Nombre completo", "Motivo"]
    assert latest_data["research_context"] == "Portal oficial: llenar Nombre completo y Motivo"

    index_data = json.loads(index_raw)
    sid1 = res["session_id"]
    assert sid1 in index_data
    assert index_data[sid1]["filled_fields"] == ["Nombre completo", "Motivo"]

    # Create 22 more sessions -> sessions_index.json keeps at most last 20 keyed by session_id!
    tick = {"t": 2000.0}
    monkeypatch.setattr(vis_mod.time, "time", lambda: (tick.__setitem__("t", tick["t"] + 1.0) or tick["t"]))
    for i in range(22):
        op(
            {
                "goal": f"Sesión {i}",
                "speed": "turbo",
                "dry_run": True,
                "override_steps": [{"status": "completed", "action": "done", "thought": f"Hecho {i}"}],
            }
        )
    capped_index = json.loads(index_path.read_text(encoding="utf-8"))
    assert len(capped_index) == 20
    assert sid1 not in capped_index


def test_persistent_permissions_enforced_in_operate_guide_and_find(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clear_visual_safety_stop()
    clear_visual_pause()
    reset_visual_action_dedup()
    calls = _patch_desktop_noop(monkeypatch)
    monkeypatch.setattr(vis_mod, "get_foreground_hwnd", lambda: 8080)
    monkeypatch.setattr(vis_mod, "verify_foreground_hwnd", lambda _exp: True)
    monkeypatch.setattr(
        vis_mod,
        "recognize_ocr_boxes_windows",
        lambda *_a, **_kw: {
            "ok": True,
            "width": 1920,
            "height": 1080,
            "lines": [{"text": "NOVA AGENT", "x": 50, "y": 120, "w": 90, "h": 14}],
            "words": [],
        },
    )

    perms = PersistentPermissionManager(tmp_path / "permissions_state.json")
    reg, _bus, _cap = _build_visual_tools(tmp_path, persistent_permissions=perms)

    # 1. screen=False blocks operate_screen_and_web, guide_on_screen, and find_on_screen
    perms.set_resource_permission("screen", False)
    r_op = reg.get("operate_screen_and_web").handler({"goal": "Clic en Abrir", "dry_run": True})
    r_guide = reg.get("guide_on_screen").handler({"goal": "Señala Abrir", "dry_run": True})
    r_find = reg.get("find_on_screen").handler({"query": "NOVA AGENT"})
    for out in (r_op, r_guide, r_find):
        assert out["ok"] is False
        assert out["blocked"] is True
        assert out["permission_denied"] is True
        assert out["resource"] == "screen"

    # 2. screen=True, keyboard_mouse=False allows read-only guide & find, blocks operate (non-dry) & find(click_when_found=True)
    perms.set_resource_permission("screen", True)
    perms.set_resource_permission("keyboard_mouse", False)

    r_guide_ok = reg.get("guide_on_screen").handler(
        {
            "goal": "Señala Abrir",
            "dry_run": True,
            "override_guidance": {
                "summary_es": "Aquí está Abrir.",
                "annotations": [{"kind": "circle", "x_norm": 500, "y_norm": 500, "label": "Abrir"}],
            },
        }
    )
    assert r_guide_ok["ok"] is True

    r_find_ro = reg.get("find_on_screen").handler({"query": "NOVA AGENT", "click_when_found": False, "highlight": False})
    assert r_find_ro["ok"] is True and r_find_ro["found"] is True and r_find_ro["clicked"] is False

    r_find_click = reg.get("find_on_screen").handler({"query": "NOVA AGENT", "click_when_found": True})
    assert r_find_click["ok"] is False
    assert r_find_click["permission_denied"] is True
    assert r_find_click["resource"] == "keyboard_mouse"

    r_op_km = reg.get("operate_screen_and_web").handler({"goal": "Haz clic en Abrir", "dry_run": False})
    assert r_op_km["ok"] is False
    assert r_op_km["permission_denied"] is True
    assert r_op_km["resource"] == "keyboard_mouse"
    assert calls["click"] == []


def test_identical_real_frames_with_noisy_screen_changed_trigger_needs_guidance(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clear_visual_safety_stop()
    clear_visual_pause()
    reset_visual_action_dedup()
    _patch_desktop_noop(monkeypatch)
    monkeypatch.setattr(vis_mod, "get_foreground_hwnd", lambda: 9090)
    monkeypatch.setattr(vis_mod, "verify_foreground_hwnd", lambda _exp: True)

    static_jpg = _make_jpeg((90, 90, 90), size=(320, 180))
    reg, _bus, _cap = _build_visual_tools(
        tmp_path,
        capture_fn=lambda **_kw: {
            "ok": True,
            "blocked": False,
            "width": 1920,
            "height": 1080,
            "monitor_left": 0,
            "monitor_top": 0,
            "jpeg_bytes": static_jpg,
            # Noisy True even though pixels never change!
            "screen_changed": True,
            "window_title": "Zona Muerta - Chrome",
        },
    )
    op = reg.get("operate_screen_and_web").handler
    dead_click = {"status": "continue", "action": "click", "x_norm": 400, "y_norm": 400, "element_label": "Zona Muerta"}
    res = op(
        {
            "goal": "Haz clic en Zona Muerta",
            "speed": "turbo",
            "dry_run": False,
            "override_steps": [dead_click, dead_click, dead_click, {"status": "completed", "action": "done"}],
        }
    )
    assert res["ok"] is True
    assert res["status"] == "needs_guidance"
    assert res["steps_completed"] == 3
    assert all(st["screen_changed"] is False for st in res["steps_log"])

