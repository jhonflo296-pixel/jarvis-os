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
    decision_router: Any = None,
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
        decision_router=decision_router,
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
        lambda x, y, action="click", **_kw: (
            calls["click"].append((action, int(x), int(y))) or (int(x), int(y))
        ),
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
        lambda delta, **kw: (
            calls["wheel"].append((delta, kw.get("x"), kw.get("y")))
            or {"ok": True, "x": kw.get("x"), "y": kw.get("y")}
        ),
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
                {
                    "status": "continue",
                    "action": "click",
                    "x_norm": 500,
                    "y_norm": 500,
                    "element_label": "Abrir",
                },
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
                        {
                            "action": "clear_and_type",
                            "x_norm": 300,
                            "y_norm": 200,
                            "element_label": "Campo 1",
                            "text": "Alfa",
                        },
                        {
                            "action": "clear_and_type",
                            "x_norm": 300,
                            "y_norm": 300,
                            "element_label": "Campo 2",
                            "text": "Beta",
                        },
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
    monkeypatch.setattr(
        vis_mod, "verify_foreground_hwnd", lambda _exp: (_ for _ in ()).throw(AssertionError("should skip"))
    )
    res_zero = op(
        {
            "goal": "Clic con hwnd 0",
            "speed": "turbo",
            "dry_run": False,
            "override_steps": [
                {
                    "status": "continue",
                    "action": "click",
                    "x_norm": 400,
                    "y_norm": 400,
                    "element_label": "Pestaña",
                },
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
                {
                    "status": "continue",
                    "action": "click",
                    "x_norm": 200,
                    "y_norm": 200,
                    "element_label": "Primero",
                },
                {
                    "status": "continue",
                    "action": "click",
                    "x_norm": 300,
                    "y_norm": 300,
                    "element_label": "Segundo",
                },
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
        decision_router=_MockVisualDecisionRouter({"noul": 0.96, "confidence": 0.95}),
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
                {
                    "status": "continue",
                    "action": "clear_and_type",
                    "x_norm": 300,
                    "y_norm": 200,
                    "element_label": "Nombre",
                    "text": "Ana",
                },
                {
                    "status": "continue",
                    "action": "clear_and_type",
                    "x_norm": 300,
                    "y_norm": 300,
                    "element_label": "Correo",
                    "text": "ana@test.com",
                },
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
    assert any(
        "HUMAN_INTERVENTION_REEVALUATION" in str(item.get("diagnostic") or "") for item in seen_history
    )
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
                {
                    "status": "continue",
                    "action": "click",
                    "x_norm": 500,
                    "y_norm": 500,
                    "element_label": "Guardar borrador",
                },
                {
                    "status": "continue",
                    "action": "click",
                    "x_norm": 500,
                    "y_norm": 500,
                    "element_label": "Guardar borrador",
                },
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
        {
            "action": "inspect_region",
            "x_norm": 250,
            "y_norm": 250,
            "w_norm": 500,
            "h_norm": 500,
            "element_label": "Icono diminuto",
        },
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
                {
                    "status": "continue",
                    "action": "inspect_region",
                    "x_norm": 250,
                    "y_norm": 250,
                    "w_norm": 500,
                    "h_norm": 500,
                },
                {
                    "status": "continue",
                    "action": "click",
                    "x_norm": 500,
                    "y_norm": 500,
                    "element_label": "Icono diminuto",
                },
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
    ref_right = _refine_coords_with_ocr(
        80, 190, "Dominios", "", ocr_boxes, 1920, 1080, offset_x=1920, offset_y=-200
    )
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

    find_res = reg.get("find_on_screen").handler(
        {"query": "Dominios", "monitor_index": 2, "highlight": False}
    )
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
        (
            "Submit",
            "Enviar formulario",
            "Portal",
            [{"name": "Cancelar cuenta y suscripción", "role": "Text", "x_norm": 500, "y_norm": 300}],
        ),
        ("OK", "Confirmar transferencia de dinero", "Banco", None),
    ):
        guarded = _enforce_credential_and_captcha_guard(
            {
                "ok": True,
                "status": "continue",
                "blocker_type": "none",
                "action": "click",
                "element_label": lbl,
                "thought": thought,
            },
            window_title=win_title,
            uia_controls=uia,
        )
        assert guarded["status"] == "awaiting_user_input", (lbl, win_title)
        assert guarded["blocker_type"] == "confirmation_required", (lbl, win_title)
        assert guarded["action"] == "wait"

    # 2. Ordinary "Enviar" on benign chat/draft MUST remain green (v94 parity contract)
    ok_send = _enforce_credential_and_captcha_guard(
        {
            "ok": True,
            "status": "continue",
            "blocker_type": "none",
            "action": "click",
            "element_label": "Enviar",
            "thought": "Enviar mensaje pedido.",
        }
    )
    assert ok_send["status"] == "continue" and ok_send["blocker_type"] == "none"

    # 3. Benign "Aceptar" on cookie notice passes
    ok_cookie = _enforce_credential_and_captcha_guard(
        {
            "ok": True,
            "status": "continue",
            "blocker_type": "none",
            "action": "click",
            "element_label": "Aceptar",
            "thought": "Aceptar cookies",
        },
        window_title="Noticias de hoy",
    )
    assert ok_cookie["status"] == "continue" and ok_cookie["blocker_type"] == "none"

    # 4. Clicking or typing inside an is_password=True UIA control pauses with credentials_required
    pw_uia = [
        {
            "name": "Input Box",
            "role": "Edit",
            "x_norm": 500,
            "y_norm": 400,
            "w_norm": 200,
            "h_norm": 40,
            "is_password": True,
        }
    ]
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
                        "content": [
                            {
                                "type": "text",
                                "text": '{"status": "completed", "action": "done", "thought": "Pantalla leída."}',
                            }
                        ],
                    }
                ]
            },
        )

    monkeypatch.setattr(vis_mod._VISION_HTTP, "post", _fake_post)
    monkeypatch.setattr(vis_mod, "recognize_ocr_boxes_windows", lambda *_a, **_kw: {"ok": False})

    pw_controls = [
        {
            "name": "Password",
            "role": "Edit",
            "x_norm": 500,
            "y_norm": 500,
            "w_norm": 300,
            "h_norm": 200,
            "is_password": True,
        }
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
                        {
                            "action": "clear_and_type",
                            "x_norm": 300,
                            "y_norm": 200,
                            "element_label": "Nombre completo",
                            "text": secret_val,
                        },
                        {
                            "action": "select_option",
                            "x_norm": 300,
                            "y_norm": 300,
                            "element_label": "Motivo",
                            "text": "Reembolso",
                        },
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
    monkeypatch.setattr(vis_mod.time, "time", lambda: tick.__setitem__("t", tick["t"] + 1.0) or tick["t"])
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

    r_find_ro = reg.get("find_on_screen").handler(
        {"query": "NOVA AGENT", "click_when_found": False, "highlight": False}
    )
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
    dead_click = {
        "status": "continue",
        "action": "click",
        "x_norm": 400,
        "y_norm": 400,
        "element_label": "Zona Muerta",
    }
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


class _MockVisualDecisionRouter:
    offline_only = False
    allow_cloud_for_private = True
    governor = None

    def __init__(self, answer: dict[str, Any]) -> None:
        self.answer = answer
        self.calls: list[dict[str, Any]] = []

    def route_decision(self, blocks, questions, **kwargs):
        self.calls.append({"blocks": blocks, "questions": questions, **kwargs})
        return {"ok": True, "answers": {"visual_check": self.answer}}


@pytest.mark.parametrize(
    "answer,expected",
    [
        ({"noul": 0.96, "confidence": 0.95}, True),
        ({"noul": 0.88, "confidence": 0.55}, False),
        ({"noul": 0.15, "confidence": 0.97}, False),
        ({"noul": "0.98", "confidence": 0.99}, False),
        ({"noul": float("nan"), "confidence": 0.99}, False),
        ({"noul": 0.99}, False),
    ],
)
def test_independent_visual_verifier_checks_confidence_and_private_routing(answer, expected) -> None:
    from jarvis.core.contracts import DataSensitivity

    router = _MockVisualDecisionRouter(answer)
    result = vis_mod._verify_visual_goal_with_decision2(b"dummy image", "Leer etiqueta", router=router)
    assert result["passed"] is expected
    assert router.calls[0]["sensitivity"] == DataSensitivity.PRIVATE
    assert router.calls[0]["max_retries"] == 1


@pytest.mark.parametrize("blocked_by", ["privacy", "offline", "budget"])
def test_independent_visual_verifier_never_sends_blocked_data(blocked_by: str) -> None:
    router = _MockVisualDecisionRouter({"noul": 0.98, "confidence": 0.99})
    if blocked_by == "privacy":
        router.allow_cloud_for_private = False
    elif blocked_by == "offline":
        router.offline_only = True
    else:
        router.governor = SimpleNamespace(is_budget_exceeded=lambda: True)
    result = vis_mod._verify_visual_goal_with_decision2(b"dummy image", "Leer etiqueta", router=router)
    assert result["ok"] is False
    assert router.calls == []


@pytest.mark.parametrize("probability,status", [(0.12, "unverified"), (0.94, "completed")])
def test_actual_operator_does_not_replay_an_unverified_click(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, probability: float, status: str
) -> None:
    clear_visual_safety_stop()
    clear_visual_pause()
    reset_visual_action_dedup()
    calls = _patch_desktop_noop(monkeypatch)
    monkeypatch.setattr(vis_mod, "get_foreground_hwnd", lambda: 0)
    router = _MockVisualDecisionRouter({"noul": probability, "confidence": 0.95})
    reg, _bus, _cap = _build_visual_tools(tmp_path, decision_router=router)
    op = reg.get("operate_screen_and_web")
    result = op.handler(
        {
            "goal": "Haz clic en el botón Abrir",
            "speed": "turbo",
            "dry_run": False,
            "override_steps": [
                {
                    "status": "continue",
                    "action": "click",
                    "x_norm": 400,
                    "y_norm": 400,
                    "element_label": "Abrir",
                },
                {"status": "completed", "action": "done", "thought": "Listo."},
            ],
        }
    )
    assert result["status"] == status
    assert result["ok"] is (status == "completed")
    assert len(calls["click"]) == 1
    assert len(router.calls) == 1
    assert op.verifier({}, result).verified is (status == "completed")
    if status == "unverified":
        assert result["retry_safe"] is False and result["can_resume"] is False
        assert "No pude confirmar" in result["summary_es"]


def test_simulated_completion_is_not_a_real_visual_confirmation() -> None:
    state = vis_mod._visual_completion_fields("Listo", {}, simulated=True)
    assert state["status"] == "completed" and state["verification_mode"] == "simulation"
    assert not state["visual_decision_verified"]


def test_visual_verifier_skips_sensitive_password_controls() -> None:
    router = _MockVisualDecisionRouter({"noul": 0.99, "confidence": 0.99})
    result = vis_mod._verify_visual_goal_with_decision2(
        b"dummy image", "Leer etiqueta", router=router, uia_controls=[{"is_password": True}]
    )
    assert result["ok"] is False and result["skipped"] is True
    assert router.calls == []


def test_offline_operator_does_not_request_remote_visual_plan(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    clear_visual_safety_stop()
    clear_visual_pause()
    reset_visual_action_dedup()
    calls = _patch_desktop_noop(monkeypatch)
    monkeypatch.setattr(vis_mod, "get_foreground_hwnd", lambda: 0)
    monkeypatch.setattr(
        vis_mod, "decide_next_visual_step", lambda *_a, **_kw: pytest.fail("No remote planning allowed")
    )
    router = _MockVisualDecisionRouter({"noul": 0.99, "confidence": 0.99})
    router.offline_only = True
    reg, _bus, _cap = _build_visual_tools(tmp_path, decision_router=router)
    result = reg.get("operate_screen_and_web").handler({"goal": "Lee la etiqueta visible", "speed": "turbo"})
    assert result["status"] == "unverified" and result["retry_safe"] is False
    assert "sin conexión" in result["verification_error"]
    assert calls["click"] == [] and router.calls == []


@pytest.mark.parametrize(
    "initial,after,expected,click_count",
    [
        (False, True, "completed", 1),
        (True, True, "completed", 0),
        (False, False, "unverified", 1),
    ],
)
@pytest.mark.parametrize("goal,role", [
    ("Abre la pestaña Resultados", "TabItem"),
    ("Selecciona la opción de radio Resultados", "RadioButton"),
    ("Selecciona Resultados de la lista", "ListItem"),
])
def test_nova_offline_exact_tab_fast_path_needs_no_model(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    goal: str,
    role: str,
    initial: bool,
    after: bool,
    expected: str,
    click_count: int,
) -> None:
    clear_visual_safety_stop()
    clear_visual_pause()
    reset_visual_action_dedup()
    calls = _patch_desktop_noop(monkeypatch)
    selected = {"value": initial}

    def snapshot(*_a, **_kw):
        return [
            {
                "name": "Resultados",
                "role": role,
                "enabled": True,
                "value": "selected" if selected["value"] else "unselected",
                "x_norm": 500,
                "y_norm": 100,
            }
        ]

    def click(x, y, action="click", **_kw):
        calls["click"].append((action, x, y))
        selected["value"] = after
        return x, y

    monkeypatch.setattr(vis_mod, "_snapshot_foreground_uia_controls", snapshot)
    monkeypatch.setattr(vis_mod, "perform_click_at", click)
    monkeypatch.setattr(vis_mod, "get_foreground_hwnd", lambda: 0)
    monkeypatch.setattr(
        vis_mod, "decide_next_visual_step", lambda *_a, **_kw: pytest.fail("No VLM for local exact tab")
    )
    router = _MockVisualDecisionRouter({"noul": 0.99, "confidence": 0.99})
    router.offline_only = True
    reg, _bus, _cap = _build_visual_tools(tmp_path, decision_router=router, api_key="")
    tool = reg.get("operate_screen_and_web")
    out = tool.handler(
        {"goal": goal, "speed": "turbo", "dry_run": False, "max_steps": 4}
    )
    assert out["status"] == expected and len(calls["click"]) == click_count and router.calls == []
    assert tool.verifier({}, out).verified is (expected == "completed")
    if expected == "completed":
        assert out["verification_mode"] == "local_uia_selection"
    else:
        assert out["retry_safe"] is False


def test_nova_tab_fast_path_refuses_ambiguous_disabled_or_compound_requests() -> None:
    valid = {
        "name": "Resultados",
        "role": "TabItem",
        "enabled": True,
        "value": "unselected",
        "x_norm": 500,
        "y_norm": 100,
    }
    assert vis_mod._local_tab_candidate("Abre la pestaña Resultados", [valid]) is not None
    assert vis_mod._local_tab_candidate("Abre la pestaña Resultados", [valid, valid]) is None
    assert vis_mod._local_tab_candidate("Abre la pestaña Resultados", [{**valid, "enabled": False}]) is None
    assert vis_mod._local_tab_candidate("Abre la pestaña Resultados y elimina todo", [valid]) is None
    assert vis_mod._local_tab_candidate("Pulsa Confirmar", [valid]) is None


@pytest.mark.parametrize("goal", [
    "Selecciona Cusco y borra todo de la lista",
    "Selecciona la opción de radio Aceptar",
    "Selecciona Cusco",
    "Selecciona la casilla de consentimiento",
])
def test_exact_selection_rejects_ambiguous_or_sensitive_goals(goal):
    assert vis_mod._explicit_local_selection(goal) is None

@pytest.mark.parametrize("action,extra", [
    ("type_text", {"text": "Texto QA", "press_enter": True}),
    ("clear_and_type", {"text": "Texto QA", "press_enter": True}),
    ("select_option", {"text": "Cusco"}),
    ("hotkey", {"hotkey": "ctrl+a"}),
])
def test_stop_between_focus_and_secondary_input(tmp_path, monkeypatch, action, extra):
    clear_visual_safety_stop()
    clear_visual_pause()
    reset_visual_action_dedup()
    calls = _patch_desktop_noop(monkeypatch)
    monkeypatch.setattr(vis_mod, "get_foreground_hwnd", lambda: 0)

    def click(x, y, **_kw):
        calls["click"].append((x, y))
        trigger_visual_safety_stop()
        return x, y

    monkeypatch.setattr(vis_mod, "perform_click_at", click)
    reg, _bus, _cap = _build_visual_tools(tmp_path)
    try:
        out = reg.get("operate_screen_and_web").handler({
            "goal": "Prueba local de control",
            "speed": "turbo",
            "override_steps": [
                {"status": "continue", "action": action, "x_norm": 400, "y_norm": 400, "element_label": "Control QA", **extra},
                {"status": "continue", "action": "click", "x_norm": 600, "y_norm": 600, "element_label": "Siguiente"},
            ],
        })
        assert out["status"] == "stopped_by_user"
        assert len(calls["click"]) == 1
        assert calls["hotkey"] == [] and calls["type"] == []
    finally:
        clear_visual_safety_stop()
        clear_visual_pause()


def test_low_level_visual_cancel_scope_does_not_leak():
    from jarvis.tools.windows_control import visual_input_cancel_scope, visual_input_cancelled
    assert not visual_input_cancelled()
    with visual_input_cancel_scope(lambda: True):
        assert visual_input_cancelled()
    assert not visual_input_cancelled()

def test_low_level_mouse_cancel_stops_movement_before_click(monkeypatch):
    from jarvis.tools import windows_control as wc

    moved = []
    clicked = []
    def get_cursor(ptr):
        ptr._obj.x, ptr._obj.y = moved[-1] if moved else (0, 0)
        return 1

    fake = SimpleNamespace(
        GetCursorPos=get_cursor,
        SetCursorPos=lambda x, y: moved.append((x, y)),
    )
    monkeypatch.setattr(wc.ctypes, "windll", SimpleNamespace(user32=fake))
    monkeypatch.setattr(wc, "_ensure_dpi_awareness", lambda: None)
    monkeypatch.setattr(wc, "_send_mouse_click_pulse", lambda *_a, **_kw: clicked.append(True))
    with wc.visual_input_cancel_scope(lambda: len(moved) >= 1):
        wc.perform_click_at(300, 400)
    assert len(moved) == 1
    assert clicked == []


def test_low_level_double_click_cancels_second_pulse(monkeypatch):
    from jarvis.tools import windows_control as wc

    clicked = []
    monkeypatch.setattr(wc.ctypes, "windll", SimpleNamespace(user32=SimpleNamespace()))
    monkeypatch.setattr(wc, "_ensure_dpi_awareness", lambda: None)
    monkeypatch.setattr(wc, "smooth_move_cursor", lambda *_a, **_kw: (300, 400))
    monkeypatch.setattr(wc, "_send_mouse_click_pulse", lambda *_a, **_kw: clicked.append(True))
    with wc.visual_input_cancel_scope(lambda: len(clicked) >= 1):
        wc.perform_click_at(300, 400, action="double_click")
    assert len(clicked) == 1

@pytest.mark.parametrize("kind", ["mouse", "keyboard", "local_uia", "broad_uia"])
def test_latched_transient_human_input_discards_decision(tmp_path, monkeypatch, kind):
    import threading

    clear_visual_safety_stop()
    clear_visual_pause()
    reset_visual_action_dedup()
    calls = _patch_desktop_noop(monkeypatch)
    monkeypatch.setattr(vis_mod, "get_foreground_hwnd", lambda: 0)
    cursor = {"pos": (100, 100)}
    keys = {"pressed": False}

    def transient():
        if kind == "keyboard":
            keys["pressed"] = True
        else:
            cursor["pos"] = (500, 500)
        threading.Event().wait(0.09)
        keys["pressed"] = False
        cursor["pos"] = (100, 100)

    def fake_model(*_a, **_kw):
        assert kind != "broad_uia", "Should yield before contacting model"
        transient()
        return parse_visual_operator_step({
            "status": "continue", "action": "click", "x_norm": 400, "y_norm": 400,
            "element_label": "Abrir",
        }, 1920, 1080)

    def snapshot(*_a, **kw):
        if kind == "broad_uia":
            transient()
            return []
        if kw.get("tab_label"):
            transient()
            return [{"name": "Resultados", "role": "TabItem", "enabled": True,
                     "value": "unselected", "x_norm": 500, "y_norm": 100}]
        return []

    monkeypatch.setattr(vis_mod, "_detect_physical_keyboard_takeover", lambda **_kw: keys["pressed"])
    monkeypatch.setattr(vis_mod, "decide_next_visual_step", fake_model)
    monkeypatch.setattr(vis_mod, "_snapshot_foreground_uia_controls", snapshot)
    reg, bus, _cap = _build_visual_tools(tmp_path)
    result = reg.get("operate_screen_and_web").handler({
        "goal": "Abre la pestaña Resultados" if kind == "local_uia" else "Haz clic en Abrir",
        "speed": "turbo", "cursor_pos_override": lambda: cursor["pos"],
    })
    assert result["status"] == "yielded_to_user"
    assert calls["click"] == [] and calls["hotkey"] == [] and calls["type"] == []
    assert any(topic == "agent.skydive_bar" and "Control cedido" in payload.get("status", "")
               for topic, payload in bus.events)


def test_takeover_latch_does_not_probe_outside_active_decision():
    import threading

    from jarvis.tools.human_takeover import HumanTakeoverLatch

    calls = []
    with HumanTakeoverLatch(lambda: calls.append(True) or False, lambda: False) as latch:
        threading.Event().wait(0.06)
        assert not latch.detected.is_set()
    before = len(calls)
    threading.Event().wait(0.06)
    assert before > 0 and len(calls) == before
    with HumanTakeoverLatch(lambda: calls.append(True) or False, lambda: False, enabled=False):
        threading.Event().wait(0.06)
    assert len(calls) == before

@pytest.mark.parametrize("goal", [
    "Abre la pestaña Resultados.",
    "Selecciona la opción de radio Opción B.",
    "Selecciona Cusco de la lista.",
])
def test_exact_local_goal_uses_deterministic_planner_without_model(tmp_path, monkeypatch, goal):
    from jarvis.core.planner import CognitivePlanner

    reg, _bus, _cap = _build_visual_tools(tmp_path)
    planner = CognitivePlanner(SimpleNamespace(), reg)
    plan = planner.try_fast_build_plan("pilot", goal)
    assert plan is not None and len(plan.steps) == 1
    step = plan.steps[0]
    assert step.tool_name == "operate_screen_and_web"
    assert step.arguments["local_selection_only"] is True and not step.idempotent
    assert step.arguments["focus_browser"] is False


def test_local_only_declines_ambiguous_selection_without_cloud(tmp_path, monkeypatch):
    clear_visual_safety_stop()
    clear_visual_pause()
    calls = _patch_desktop_noop(monkeypatch)
    monkeypatch.setattr(vis_mod, "get_foreground_hwnd", lambda: 0)
    monkeypatch.setattr(vis_mod, "decide_next_visual_step", lambda *_a, **_kw: pytest.fail("Local-only must not call model"))
    reg, _bus, _cap = _build_visual_tools(tmp_path)
    out = reg.get("operate_screen_and_web").handler({
        "goal": "Abre la pestaña Resultados.", "local_selection_only": True, "speed": "turbo",
    })
    assert out["status"] == "unverified" and calls["click"] == []

def test_local_selection_only_never_captures_a_screen(tmp_path, monkeypatch):
    clear_visual_safety_stop()
    clear_visual_pause()
    reset_visual_action_dedup()
    calls = _patch_desktop_noop(monkeypatch)
    monkeypatch.setattr(vis_mod, "get_foreground_hwnd", lambda: 101)
    monkeypatch.setattr(vis_mod, "verify_foreground_hwnd", lambda value: value == 101)
    monkeypatch.setattr(vis_mod, "_capture_screen_for_monitor", lambda *_a, **_kw: pytest.fail("No screenshots in local-only"))
    monkeypatch.setattr(vis_mod, "_local_uia_geometry", lambda _hwnd: {
        "ok": True, "width": 1920, "height": 1080, "window_title": "Synthetic QA", "jpeg_bytes": b"",
    })
    monkeypatch.setattr(vis_mod, "_snapshot_foreground_uia_controls", lambda *_a, **_kw: [{
        "name": "Resultados", "role": "TabItem", "enabled": True,
        "value": "selected" if calls["click"] else "unselected", "x_norm": 500, "y_norm": 100,
    }])
    monkeypatch.setattr(vis_mod, "decide_next_visual_step", lambda *_a, **_kw: pytest.fail("No model"))
    reg, _bus, _cap = _build_visual_tools(tmp_path)
    out = reg.get("operate_screen_and_web").handler({
        "goal": "Abre la pestaña Resultados.", "local_selection_only": True, "speed": "turbo", "max_steps": 3,
    })
    assert out["status"] == "completed" and out["verification_mode"] == "local_uia_selection"
    assert len(calls["click"]) == 1

@pytest.mark.parametrize("goal,replace", [
    ("Escribe: NOVA 123", False),
    ("Reemplaza el contenido por: Texto corregido", True),
    ('Escribe en el campo "Nota": Hola', False),
])
def test_local_edit_text_parser_and_planner(tmp_path, goal, replace):
    from jarvis.core.planner import CognitivePlanner
    from jarvis.tools.local_text_edit import parse_local_text_goal

    parsed = parse_local_text_goal(goal)
    assert parsed is not None and parsed["replace"] is replace
    reg, _bus, _cap = _build_visual_tools(tmp_path)
    plan = CognitivePlanner(SimpleNamespace(), reg).try_fast_build_plan("text", goal)
    assert plan is not None
    assert plan.steps[0].tool_name == "local_edit_text" and not plan.steps[0].idempotent


@pytest.mark.parametrize("goal", [
    "Escribe: contraseña123",
    "Escribe: hola y luego envía",
    "Escribe: https://example.com",
    "Escribe en el campo 'Correo': Hola",
    "Escribe: hola\nsegunda línea",
])
def test_local_edit_text_rejects_sensitive_or_compound_text(goal):
    from jarvis.tools.local_text_edit import parse_local_text_goal

    assert parse_local_text_goal(goal) is None


@pytest.mark.parametrize("initial,final,goal,expected,actions", [
    ("empty", "equal", "Escribe: NOVA 123", True, ["inspect", "commit", "verify"]),
    ("other", "equal", "Reemplaza el contenido por: Texto corregido", True, ["inspect", "commit", "verify"]),
    ("other", "equal", "Escribe: NOVA 123", False, ["inspect"]),
    ("equal", "equal", "Escribe: NOVA 123", True, ["inspect", "verify"]),
    ("empty", "other", "Escribe: NOVA 123", False, ["inspect", "commit", "verify"]),
])
def test_local_edit_typed_worker_verified_and_no_replay(tmp_path, monkeypatch, initial, final, goal, expected, actions):
    from jarvis.perception.uia_worker import WORKER

    clear_visual_safety_stop()
    clear_visual_pause()
    calls = _patch_desktop_noop(monkeypatch)
    monkeypatch.setattr(vis_mod, "get_foreground_hwnd", lambda: 101)
    monkeypatch.setattr(vis_mod, "verify_foreground_hwnd", lambda value: value == 101)
    monkeypatch.setattr(vis_mod, "_local_uia_geometry", lambda _hwnd: {
        "ok": True, "width": 1920, "height": 1080, "monitor_left": 0, "monitor_top": 0,
    })
    monkeypatch.setattr(vis_mod, "_capture_screen_for_monitor", lambda *_a, **_kw: pytest.fail("No screenshot"))
    seen = []
    def query(*_args, **kwargs):
        edit = kwargs["edit"]
        seen.append(edit["action"])
        if edit["action"] == "inspect":
            return [{"ok": True, "state": initial, "identity": "fixture", "revision": "rev"}]
        assert edit["identity"] == "fixture"
        if edit["action"] == "commit":
            assert edit["revision"] == "rev"
            return [{"ok": True, "attempted": True}]
        return [{"ok": True, "state": final}]

    monkeypatch.setattr(WORKER, "query", query)
    reg, _bus, _cap = _build_visual_tools(tmp_path)
    tool = reg.get("local_edit_text")
    out = tool.handler({"goal": goal})
    assert out["ok"] is expected and seen == actions
    assert calls["click"] == [] and calls["hotkey"] == [] and calls["type"] == []
    assert tool.verifier({}, out).verified is expected
    assert "revision" not in out and "identity" not in out

@pytest.mark.parametrize("goal,role,value", [
    ("Marca la casilla Activar prueba.", "CheckBox", "On"),
    ("Desmarca la casilla Activar prueba.", "CheckBox", "Off"),
    ("Establece la cantidad en 7.", "Spinner", "7"),
    ("Ajusta el deslizador a 8.", "Slider", "8"),
    ("Selecciona Verde en el desplegable Colores.", "ComboBox", "Verde"),
])
def test_local_control_parser_and_plan(tmp_path, goal, role, value):
    from jarvis.core.planner import CognitivePlanner
    from jarvis.tools.local_controls import parse_local_control_goal

    parsed = parse_local_control_goal(goal)
    assert parsed is not None and parsed["role"] == role and parsed["value"] == value
    reg, _bus, _cap = _build_visual_tools(tmp_path)
    plan = CognitivePlanner(SimpleNamespace(), reg).try_fast_build_plan("control", goal)
    assert plan is not None and plan.steps[0].tool_name == "local_set_control"
    assert not plan.steps[0].idempotent


@pytest.mark.parametrize("goal", [
    "Marca la casilla Acepto los términos.",
    "Marca la casilla Confirmar compra.",
    "Marca la casilla Compartir información.",
    "Marca la casilla Activar prueba y pulsa Enviar.",
    "Ajusta el deslizador a 99999.",
    "Pulsa Confirmar.",
    "Selecciona Acepto en el desplegable Términos.",
    "Selecciona Verde en el desplegable Colores y envía.",
])
def test_local_control_refuses_protected_or_compound(goal):
    from jarvis.tools.local_controls import parse_local_control_goal

    assert parse_local_control_goal(goal) is None


@pytest.mark.parametrize("initial,final,expected,actions", [
    ("other", "equal", True, ["inspect", "commit", "verify"]),
    ("equal", "equal", True, ["inspect", "verify"]),
    ("other", "other", False, ["inspect", "commit", "verify"]),
])
def test_local_control_requires_independent_state_no_replay(tmp_path, monkeypatch, initial, final, expected, actions):
    from jarvis.perception.uia_worker import WORKER

    clear_visual_safety_stop()
    clear_visual_pause()
    calls = _patch_desktop_noop(monkeypatch)
    monkeypatch.setattr(vis_mod, "get_foreground_hwnd", lambda: 101)
    monkeypatch.setattr(vis_mod, "verify_foreground_hwnd", lambda value: value == 101)
    monkeypatch.setattr(vis_mod, "_local_uia_geometry", lambda _hwnd: {
        "ok": True, "width": 1920, "height": 1080, "monitor_left": 0, "monitor_top": 0,
    })
    monkeypatch.setattr(vis_mod, "_capture_screen_for_monitor", lambda *_a, **_kw: pytest.fail("No screenshot"))
    seen = []
    def query(*_args, **kwargs):
        control = kwargs["control"]
        seen.append(control["action"])
        if control["action"] == "inspect":
            return [{"ok": True, "state": initial, "identity": "fixture", "revision": "Off"}]
        assert control["identity"] == "fixture"
        if control["action"] == "commit":
            assert control["revision"] == "Off"
            return [{"ok": True, "attempted": True}]
        return [{"ok": True, "state": final}]

    monkeypatch.setattr(WORKER, "query", query)
    reg, _bus, _cap = _build_visual_tools(tmp_path)
    tool = reg.get("local_set_control")
    out = tool.handler({"goal": "Marca la casilla Activar prueba."})
    assert out["ok"] is expected and seen == actions
    assert calls["click"] == [] and calls["hotkey"] == [] and calls["type"] == []
    assert tool.verifier({}, out).verified is expected

@pytest.mark.parametrize("candidate,after,expected,clicks", [
    ({"ok": True, "needs_click": True, "x_norm": 500, "y_norm": 400}, "equal", True, 1),
    ({"ok": True, "needs_click": True, "x_norm": 500, "y_norm": 400}, "other", False, 1),
    ({"ok": True, "needs_click": True, "x_norm": -1, "y_norm": 400}, "equal", False, 0),
    (None, "equal", False, 0),
])
def test_combo_exact_candidate_only_one_click_then_verify(tmp_path, monkeypatch, candidate, after, expected, clicks):
    from jarvis.perception.uia_worker import WORKER

    clear_visual_safety_stop()
    clear_visual_pause()
    calls = _patch_desktop_noop(monkeypatch)
    monkeypatch.setattr(vis_mod, "get_foreground_hwnd", lambda: 101)
    monkeypatch.setattr(vis_mod, "verify_foreground_hwnd", lambda value: value == 101)
    monkeypatch.setattr(vis_mod, "_local_uia_geometry", lambda _hwnd: {
        "ok": True, "width": 1920, "height": 1080, "monitor_left": 0, "monitor_top": 0,
    })
    seen = []
    def query(*_args, **kwargs):
        action = kwargs["control"]["action"]
        seen.append(action)
        if action == "inspect":
            return [{"ok": True, "state": "other", "identity": "fixture", "revision": "prior"}]
        if action == "commit":
            return [candidate] if candidate is not None else None
        return [{"ok": True, "state": after}]

    monkeypatch.setattr(WORKER, "query", query)
    reg, _bus, _cap = _build_visual_tools(tmp_path)
    out = reg.get("local_set_control").handler({"goal": "Selecciona Verde en el desplegable Colores."})
    assert out["ok"] is expected and len(calls["click"]) == clicks
    assert seen.count("commit") == 1
    assert seen.count("verify") == clicks

_SEQ = 'En la ventana "Proyecto A", escribe en el campo "Nota": Informe provisional; después reemplaza el contenido por: Informe final'


def test_draft_sequence_parser_routes_even_malformed_scoped_sequence(tmp_path):
    from jarvis.core.planner import CognitivePlanner
    from jarvis.tools.local_text_edit import parse_local_draft_sequence

    parsed = parse_local_draft_sequence(_SEQ)
    assert parsed is not None and parsed["window_title"] == "Proyecto A" and len(parsed["steps"]) == 2
    unsafe = _SEQ.replace("Informe final", "Informe final y luego envía")
    assert parse_local_draft_sequence(unsafe) is None
    reg, _bus, _cap = _build_visual_tools(tmp_path)
    planner = CognitivePlanner(SimpleNamespace(), reg)
    for goal in (_SEQ, unsafe):
        plan = planner.try_fast_build_plan("draft", goal)
        assert plan is not None and plan.steps[0].tool_name == "local_draft_sequence"
        assert not plan.steps[0].idempotent


@pytest.mark.parametrize("mode,passed,commits", [
    ("good", True, 2),
    ("wrong_title", False, 0),
    ("changed_text", False, 1),
    ("changed_identity", False, 1),
    ("changed_window", False, 1),
    ("malformed", False, 0),
])
def test_draft_sequence_bound_focus_and_field_revision(tmp_path, monkeypatch, mode, passed, commits):
    import hashlib

    from jarvis.perception.uia_worker import WORKER

    clear_visual_safety_stop()
    clear_visual_pause()
    calls = _patch_desktop_noop(monkeypatch)
    state = {"hwnd": 101, "title": "Proyecto B" if mode == "wrong_title" else "Proyecto A",
             "value": "", "identity": "fixture"}
    seen = []
    monkeypatch.setattr(vis_mod, "get_foreground_hwnd", lambda: state["hwnd"])
    monkeypatch.setattr(vis_mod, "get_foreground_window_title", lambda: state["title"])
    monkeypatch.setattr(vis_mod, "verify_foreground_hwnd", lambda value: value == state["hwnd"])
    monkeypatch.setattr(vis_mod, "_local_uia_geometry", lambda _hwnd: {
        "ok": True, "width": 1920, "height": 1080, "monitor_left": 0, "monitor_top": 0,
    })
    def query(hwnd, *_args, **kwargs):
        assert hwnd == 101
        edit = kwargs["edit"]
        action, desired = edit["action"], edit["value"]
        seen.append(action)
        if action == "inspect":
            if seen.count("inspect") == 2 and mode == "changed_text":
                state["value"] = "Cambio del usuario"
            if seen.count("inspect") == 2 and mode == "changed_identity":
                state["identity"] = "other"
            current = state["value"]
            return [{"ok": True, "state": "equal" if current == desired else "other" if current else "empty",
                     "identity": state["identity"], "revision": hashlib.sha256(current.encode()).hexdigest()}]
        if action == "commit":
            state["value"] = desired
            return [{"ok": True, "attempted": True}]
        if mode == "changed_window" and seen.count("verify") == 1:
            state["hwnd"] = 202
        return [{"ok": True, "state": "equal" if state["value"] == desired else "other"}]

    monkeypatch.setattr(WORKER, "query", query)
    reg, _bus, _cap = _build_visual_tools(tmp_path)
    goal = _SEQ if mode != "malformed" else _SEQ.replace("Informe final", "Informe final y luego envía")
    out = reg.get("local_draft_sequence").handler({"goal": goal})
    assert out["ok"] is passed and seen.count("commit") == commits
    if passed:
        assert out["steps_completed"] == 2 and state["value"] == "Informe final"
    else:
        assert out["retry_safe"] is False
    assert calls["click"] == [] and calls["type"] == [] and calls["hotkey"] == []

def test_multiline_explicit_literal_and_unsafe_newline_refusal(tmp_path):
    from jarvis.core.planner import CognitivePlanner
    from jarvis.tools.local_text_edit import parse_local_text_goal
    goal = 'Escribe dos líneas en el campo «Nota sintética»: «Primera línea» / «Segunda línea».'
    parsed = parse_local_text_goal(goal)
    assert parsed is not None and parsed["multiline"] is True and parsed["value"] == "Primera línea\nSegunda línea"
    assert parse_local_text_goal('Escribe dos líneas: «Hola» / «pulsa Enviar»') is None
    assert parse_local_text_goal('Escribe dos líneas: «Hola» / «contraseña»') is None
    reg, _bus, _cap = _build_visual_tools(tmp_path)
    plan = CognitivePlanner(SimpleNamespace(), reg).try_fast_build_plan("multiline", goal)
    assert plan is not None and plan.steps[0].tool_name == "local_edit_text"

def test_structured_table_cell_parser_exact_key_and_no_formula(tmp_path):
    from jarvis.core.planner import CognitivePlanner
    from jarvis.tools.local_controls import parse_local_control_goal
    goal = "En la tabla «Inventario», establece «Cantidad» en la fila con «Producto» igual a «Papel» en 9."
    parsed = parse_local_control_goal(goal)
    assert parsed is not None and parsed["role"] == "TableCell" and parsed["key_column"] == "Producto" and parsed["row_value"] == "Papel" and parsed["value"] == "9"
    assert parse_local_control_goal(goal.replace("en 9.", "en =SUMA(A1).")) is None
    assert parse_local_control_goal(goal.replace("«Cantidad»", "«Producto»")) is None
    assert parse_local_control_goal(goal.replace("«Inventario»", "«Pagos»")) is None
    reg, _bus, _cap = _build_visual_tools(tmp_path)
    plan = CognitivePlanner(SimpleNamespace(), reg).try_fast_build_plan("table", goal)
    assert plan is not None and plan.steps[0].tool_name == "local_set_control"


def test_explicit_local_scroll_grammar_and_guards():
    from jarvis.tools.local_controls import parse_local_control_goal

    assert parse_local_control_goal("Desplázate al final de la barra «Desplazamiento vertical».") == {
        "role": "ScrollBar", "label": "Desplazamiento vertical", "value": "End", "replace": True
    }
    assert parse_local_control_goal("Desplázate al inicio de la barra «Lista».")["value"] == "Start"
    assert parse_local_control_goal("Desplázate al final de la barra «Lista» y pulsa Confirmar.") is None
    assert parse_local_control_goal("Desplázate al final de la barra «Privacidad».") is None
    assert parse_local_control_goal("Desplázate al final de la barra «  ».") is None


_FORM = 'En la ventana «Ficha de muestra», prepara el borrador: escribe en el campo «Título»: «Informe»; escribe en el campo «Nota»: «Detalles»; marca la casilla «Vista previa».'


def test_local_draft_form_grammar_and_malformed_routing(tmp_path):
    from jarvis.core.planner import CognitivePlanner
    from jarvis.tools.local_text_edit import parse_local_draft_form

    parsed = parse_local_draft_form(_FORM)
    assert parsed and parsed["window_title"] == "Ficha de muestra" and len(parsed["steps"]) == 3
    malformed = [
        _FORM.replace("«Vista previa»", "«Aceptar términos»"),
        _FORM.replace("«Nota»", "«Título»"),
        _FORM.replace("«Detalles»", "«contraseña»"),
        _FORM.replace("marca la casilla «Vista previa».", "pulsa Enviar."),
        _FORM + " y luego guarda",
    ]
    reg, _bus, _cap = _build_visual_tools(tmp_path)
    for goal in [_FORM, *malformed]:
        plan = CognitivePlanner(SimpleNamespace(), reg).try_fast_build_plan("form", goal)
        assert plan and plan.steps[0].tool_name == "local_draft_form" and not plan.steps[0].idempotent
    assert all(parse_local_draft_form(goal) is None for goal in malformed)


@pytest.mark.parametrize("mode,success,expected_commits", [
    ("normal", True, 3),
    ("missing", False, 0),
    ("nonempty", False, 0),
    ("same_identity", False, 0),
    ("stale", False, 1),
    ("equal_then_changed", False, 1),
    ("changed_identity", False, 1),
    ("dispatch_timeout", False, 1),
    ("later_field_mutates_first", False, 3),
])
def test_local_draft_form_checks_all_initial_and_final_states(tmp_path, monkeypatch, mode, success, expected_commits):
    import hashlib

    from jarvis.perception.uia_worker import WORKER

    clear_visual_safety_stop()
    clear_visual_pause()
    calls = _patch_desktop_noop(monkeypatch)
    monkeypatch.setattr(vis_mod, "get_foreground_hwnd", lambda: 101)
    monkeypatch.setattr(vis_mod, "get_foreground_window_title", lambda: "Ficha de muestra")
    monkeypatch.setattr(vis_mod, "verify_foreground_hwnd", lambda hwnd: hwnd == 101)
    monkeypatch.setattr(vis_mod, "_local_uia_geometry", lambda _hwnd: {
        "ok": True, "width": 1920, "height": 1080, "monitor_left": 0, "monitor_top": 0,
    })
    fields = {"Título": "", "Nota": "Anterior" if mode == "nonempty" else "Detalles" if mode == "equal_then_changed" else "", "Vista previa": "Off"}
    identities = {name: name for name in fields}
    seen, applied = [], []
    def query(hwnd, *_args, **kwargs):
        assert hwnd == 101
        spec = kwargs.get("edit") or kwargs["control"]
        label, action, wanted = spec["label"], spec["action"], spec["value"]
        seen.append((label, action))
        if mode == "missing" and label == "Nota":
            return [{"ok": False, "reason": "missing_edit"}]
        value = fields[label]
        if action == "inspect":
            identity = "Título" if mode == "same_identity" and label == "Nota" else identities[label]
            return [{"ok": True, "identity": identity, "revision": hashlib.sha256(value.encode()).hexdigest(),
                     "state": "equal" if value == wanted else "other" if value else "empty"}]
        if action == "commit":
            if mode == "dispatch_timeout" and label == "Nota":
                return None
            if spec["identity"] != identities[label] or spec["revision"] != hashlib.sha256(value.encode()).hexdigest():
                return [{"ok": False, "reason": "value_changed"}]
            applied.append(label)
            fields[label] = wanted
            if mode in ("stale", "equal_then_changed") and label == "Título":
                fields["Nota"] = "Edición externa"
            if mode == "changed_identity" and label == "Título":
                identities["Nota"] = "replacement"
            if mode == "later_field_mutates_first" and label == "Vista previa":
                fields["Título"] = "Cambio independiente"
            return [{"ok": True, "attempted": True}]
        return [{"ok": True, "state": "equal" if value == wanted else "other"}]

    monkeypatch.setattr(WORKER, "query", query)
    reg, _bus, _cap = _build_visual_tools(tmp_path)
    out = reg.get("local_draft_form").handler({"goal": _FORM})
    assert out["ok"] is success and len(applied) == expected_commits
    if applied:
        assert seen[:3] == [("Título", "inspect"), ("Nota", "inspect"), ("Vista previa", "inspect")]
    if success:
        assert fields == {"Título": "Informe", "Nota": "Detalles", "Vista previa": "On"}
        assert seen[-3:] == [("Título", "inspect"), ("Nota", "inspect"), ("Vista previa", "inspect")]
    else:
        assert out["retry_safe"] is False
    assert not calls["click"] and not calls["type"] and not calls["hotkey"]


_DATE_COMMAND = "Establece la fecha del campo «Fecha de muestra» en 24/12/2026."


def test_local_temporal_parser_and_valid_intermediate_dates(tmp_path):
    from jarvis.core.planner import CognitivePlanner
    from jarvis.tools.local_temporal import parse_local_temporal_goal, parse_temporal_value, temporal_steps

    assert parse_local_temporal_goal(_DATE_COMMAND) == {"role": "DateField", "label": "Fecha de muestra", "value": "24/12/2026"}
    assert parse_local_temporal_goal(_DATE_COMMAND.replace("24/12/2026", "29/02/2026")) is None
    assert parse_local_temporal_goal(_DATE_COMMAND.replace("Fecha de muestra", "Reloj del sistema")) is None
    assert parse_local_temporal_goal("Establece la hora del campo «Hora de muestra» en 25:00.") is None
    assert parse_local_temporal_goal(_DATE_COMMAND + " y luego envía") is None
    for current, target in [("31/01/2026", "28/02/2027"), ("29/02/2024", "30/11/2025"), ("01/01/2026", "24/12/2027")]:
        steps = temporal_steps("DateField", current, target)
        assert steps and steps[-1][2] == target
        assert all(parse_temporal_value("DateField", expected) for _section, _digits, expected in steps)
    assert temporal_steps("DateField", "01/01/2026", "01/01/2026") == []
    reg, _bus, _cap = _build_visual_tools(tmp_path)
    planner = CognitivePlanner(SimpleNamespace(), reg)
    for goal in (_DATE_COMMAND, _DATE_COMMAND.replace("24/12/2026", "31/02/2026"), _DATE_COMMAND+" y luego envía"):
        plan = planner.try_fast_build_plan("date", goal)
        assert plan and plan.steps[0].tool_name == "local_temporal" and not plan.steps[0].idempotent


@pytest.mark.parametrize("mode,expected_ok,keys", [
    ("normal", True, ["2", "4", "1", "2"]),
    ("already_equal", True, []),
    ("invalid_literal", False, []),
    ("protected_window", False, []),
    ("unsupported", False, []),
    ("stale", False, []),
    ("bad_select", False, []),
    ("wrong_first_value", False, ["2", "4"]),
    ("focus_lost", False, []),
    ("input_failure", False, ["2"]),
])
def test_local_temporal_exact_sections_abort_without_retry(tmp_path, monkeypatch, mode, expected_ok, keys):
    from jarvis.perception.uia_worker import WORKER

    clear_visual_safety_stop()
    clear_visual_pause()
    calls = _patch_desktop_noop(monkeypatch)
    state = {"hwnd": 101, "value": "24/12/2026" if mode == "already_equal" else "01/01/2026"}
    monkeypatch.setattr(vis_mod, "get_foreground_hwnd", lambda: state["hwnd"])
    monkeypatch.setattr(vis_mod, "get_foreground_window_title", lambda: "Fecha y hora del sistema" if mode == "protected_window" else "Ficha de muestra")
    monkeypatch.setattr(vis_mod, "verify_foreground_hwnd", lambda hwnd: hwnd == state["hwnd"])
    monkeypatch.setattr(vis_mod, "_local_uia_geometry", lambda _hwnd: {"ok": True, "width": 1920, "height": 1080, "monitor_left": 0, "monitor_top": 0})
    monkeypatch.setattr(vis_mod, "_visual_interruptible_wait", lambda _s: True)

    pressed, events = [], []
    def key(digit):
        pressed.append(digit)
        return mode != "input_failure"
    monkeypatch.setattr(vis_mod, "send_vk_combo", key)

    def query(hwnd, *_a, **kwargs):
        assert hwnd == 101
        spec = kwargs["control"]
        action = spec["action"]
        events.append(action)
        if action == "inspect":
            if mode == "unsupported":
                return [{"ok": False, "reason": "unsupported_temporal_format"}]
            return [{"ok": True, "identity": "exact", "current": state["value"], "state": "other"}]
        assert spec["identity"] == "exact"
        if action == "commit":
            if mode == "stale":
                return [{"ok": False, "reason": "value_changed"}]
            assert spec["expected"] == state["value"]
            if mode == "focus_lost":
                state["hwnd"] = 202
            return [{"ok": True, "selected": mode != "bad_select"}]
        if mode == "wrong_first_value":
            return [{"ok": True, "current": "02/01/2026", "focused": True, "state": "other"}]
        state["value"] = spec["expected"]
        return [{"ok": True, "current": state["value"], "focused": True, "state": "equal" if state["value"] == "24/12/2026" else "other"}]

    monkeypatch.setattr(WORKER, "query", query)
    reg, _bus, _cap = _build_visual_tools(tmp_path)
    goal = _DATE_COMMAND.replace("24/12/2026", "31/02/2026") if mode == "invalid_literal" else _DATE_COMMAND
    out = reg.get("local_temporal").handler({"goal": goal})
    assert out["ok"] is expected_ok and pressed == keys
    assert not calls["click"] and not calls["type"]
    if not expected_ok:
        assert out["retry_safe"] is False
    if mode in ("invalid_literal", "protected_window"):
        assert not events
    if mode == "normal":
        assert events == ["inspect", "commit", "verify", "commit", "verify", "verify"]


_VIEW_BUTTON = "Pulsa el botón «Mostrar resultado final» y comprueba que «Panel pendiente» cambie a «Panel listo»."
_SCROLL_BUTTON = "Desplázate al final de la barra «Desplazamiento vertical»; " + _VIEW_BUTTON


def test_local_view_button_parser_refuses_sensitive_actions_and_reserves_route(tmp_path):
    from jarvis.core.planner import CognitivePlanner
    from jarvis.tools.local_button import parse_local_button_goal, parse_local_navigation_button

    assert parse_local_button_goal(_VIEW_BUTTON)["expected"] == "Panel pendiente"
    assert parse_local_navigation_button(_SCROLL_BUTTON) is not None
    invalid = [
        _VIEW_BUTTON.replace("Mostrar resultado final", "Confirmar"),
        _VIEW_BUTTON.replace("Mostrar resultado final", "Ver archivo y guardar"),
        _VIEW_BUTTON.replace("Panel listo", "Panel pendiente"),
        _VIEW_BUTTON + " y después enviar",
    ]
    reg, _bus, _cap = _build_visual_tools(tmp_path)
    planner = CognitivePlanner(SimpleNamespace(), reg)
    for goal in [_VIEW_BUTTON, _SCROLL_BUTTON, *invalid]:
        plan = planner.try_fast_build_plan("view", goal)
        assert plan and plan.steps[0].tool_name == "local_view_button" and not plan.steps[0].idempotent
    assert all(parse_local_button_goal(x) is None for x in invalid)


@pytest.mark.parametrize("mode,passed,commits", [
    ("normal", True, ["ScrollBar", "ButtonStatus"]),
    ("scroll_failure", False, ["ScrollBar"]),
    ("missing_button", False, ["ScrollBar"]),
    ("button_changed", False, ["ScrollBar", "ButtonStatus"]),
    ("button_unverified", False, ["ScrollBar", "ButtonStatus"]),
    ("button_no_ack", False, ["ScrollBar", "ButtonStatus"]),
    ("focus_changed", False, ["ScrollBar"]),
    ("unsafe", False, []),
])
def test_local_scroll_and_view_button_verified_transition(tmp_path, monkeypatch, mode, passed, commits):
    from jarvis.perception.uia_worker import WORKER
    clear_visual_safety_stop()
    clear_visual_pause()
    calls = _patch_desktop_noop(monkeypatch)
    state = {"hwnd": 101}
    monkeypatch.setattr(vis_mod, "get_foreground_hwnd", lambda: state["hwnd"])
    monkeypatch.setattr(vis_mod, "get_foreground_window_title", lambda: "Ficha de muestra")
    monkeypatch.setattr(vis_mod, "verify_foreground_hwnd", lambda hwnd: hwnd == state["hwnd"])
    monkeypatch.setattr(vis_mod, "_local_uia_geometry", lambda _hwnd: {"ok": True, "width": 1920, "height": 1080, "monitor_left": 0, "monitor_top": 0})
    actual = []
    def query(hwnd, *_a, **kwargs):
        assert hwnd == 101
        spec = kwargs["control"]
        role, action = spec["role"], spec["action"]
        if action == "inspect":
            if role == "ButtonStatus" and mode == "missing_button":
                return [{"ok": False, "reason": "missing_or_ambiguous_button"}]
            return [{"ok": True, "identity": role, "revision": "status-id", "state": "other"}]
        if action == "commit":
            actual.append(role)
            assert spec["identity"] == role and spec["revision"] == "status-id"
            if role == "ButtonStatus" and mode == "button_changed":
                return [{"ok": False}]
            if role == "ButtonStatus" and mode == "button_no_ack":
                return None
            return [{"ok": True, "attempted": True}]
        if role == "ScrollBar" and mode == "focus_changed":
            state["hwnd"] = 202
        if role == "ButtonStatus":
            assert spec["revision"] == "status-id"
        return [{"ok": True, "state": "other" if (role == "ScrollBar" and mode == "scroll_failure") or (role == "ButtonStatus" and mode == "button_unverified") else "equal"}]
    monkeypatch.setattr(WORKER, "query", query)
    reg, _bus, _cap = _build_visual_tools(tmp_path)
    goal = _SCROLL_BUTTON.replace("Mostrar resultado final", "Confirmar") if mode == "unsafe" else _SCROLL_BUTTON
    out = reg.get("local_view_button").handler({"goal": goal})
    assert out["ok"] is passed and actual == commits
    assert not calls["click"] and not calls["type"] and not calls["hotkey"]
    if not passed:
        assert out["retry_safe"] is False


_MENU = "Abre el menú «Herramientas» y selecciona «Mostrar vista de muestra»; comprueba que «Vista pendiente» cambie a «Vista lista»."


def test_local_menu_grammar_and_protected_items(tmp_path):
    from jarvis.core.planner import CognitivePlanner
    from jarvis.tools.local_button import parse_local_menu_goal
    assert parse_local_menu_goal(_MENU)["column"] == "Mostrar vista de muestra"
    bad = [_MENU.replace("Mostrar vista de muestra", "Exportar muestra"),
           _MENU.replace("Mostrar vista de muestra", "Imprimir borrador"),
           _MENU.replace("Herramientas", "Pagos"),
           _MENU + " y luego envía"]
    assert all(parse_local_menu_goal(g) is None for g in bad)
    reg, _bus, _cap = _build_visual_tools(tmp_path)
    planner = CognitivePlanner(SimpleNamespace(), reg)
    for goal in [_MENU, *bad]:
        plan = planner.try_fast_build_plan("menu", goal)
        assert plan and plan.steps[0].tool_name == "local_view_button" and not plan.steps[0].idempotent


@pytest.mark.parametrize("mode,success,click_count", [
    ("normal", True, 1),
    ("no_popup", False, 0),
    ("missing_item", False, 0),
    ("changed_item", False, 0),
    ("bad_coordinates", False, 0),
    ("unverified", False, 1),
    ("focus_changed", False, 0),
])
def test_local_menu_rechecks_popup_and_exact_option(tmp_path, monkeypatch, mode, success, click_count):
    from jarvis.perception.uia_worker import WORKER
    clear_visual_safety_stop()
    clear_visual_pause()
    calls = _patch_desktop_noop(monkeypatch)
    state = {"hwnd": 101}
    monkeypatch.setattr(vis_mod, "get_foreground_hwnd", lambda: state["hwnd"])
    monkeypatch.setattr(vis_mod, "get_foreground_window_title", lambda: "Ficha de muestra")
    monkeypatch.setattr(vis_mod, "verify_foreground_hwnd", lambda hwnd: hwnd == state["hwnd"])
    monkeypatch.setattr(vis_mod, "_local_uia_geometry", lambda _hwnd: {"ok": True, "width": 1920, "height": 1080, "monitor_left": 0, "monitor_top": 0})
    events = []
    def query(hwnd, *_a, **kwargs):
        assert hwnd == 101
        spec = kwargs["control"]
        action = spec["action"]
        events.append(action)
        if action == "inspect":
            return [{"ok": True, "identity": "button", "revision": "status-id", "state": "other"}]
        if action == "commit" and mode in {"no_popup", "missing_item"}:
            return [{"ok": False, "reason": mode}]
        if action == "check":
            assert spec["popup_identity"] == "popup" and spec["option_identity"] == "option"
            assert spec["identity"] == "button" and spec["revision"] == "status-id"
            if mode == "changed_item":
                return [{"ok": False, "reason": "menu_item_changed"}]
            if mode == "focus_changed":
                state["hwnd"] = 202
        if action in {"commit", "check"}:
            return [{"ok": True, "needs_click": True, "popup_identity": "popup", "option_identity": "option",
                     "x_norm": -1 if mode == "bad_coordinates" and action == "check" else 500, "y_norm": 500}]
        assert spec["revision"] == "status-id"
        return [{"ok": True, "state": "other" if mode == "unverified" else "equal"}]
    monkeypatch.setattr(WORKER, "query", query)
    reg, _bus, _cap = _build_visual_tools(tmp_path)
    out = reg.get("local_view_button").handler({"goal": _MENU})
    assert out["ok"] is success and len(calls["click"]) == click_count
    assert events.count("commit") == 1
    if success:
        assert events == ["inspect", "commit", "check", "verify"]
    if not success:
        assert out["retry_safe"] is False


_APPROVED = "En la ventana «Documento de prueba», pulsa el botón «Confirmar»; comprueba que «Muestra pendiente» cambie a «Muestra confirmada»."


def test_local_approved_action_reserved_r2_and_direct_handler_refuses(tmp_path, monkeypatch):
    from jarvis.core.contracts import RiskLevel
    from jarvis.core.planner import CognitivePlanner
    from jarvis.perception.uia_worker import WORKER
    from jarvis.tools.local_approved_action import parse_local_approved_action

    assert parse_local_approved_action(_APPROVED)["role"] == "ApprovedButton"
    shortcut = _APPROVED.replace("pulsa el botón «Confirmar»", "usa Ctrl+S")
    assert parse_local_approved_action(shortcut)["role"] == "ApprovedShortcut"
    invalid = [
        _APPROVED.replace("Documento de prueba", "Pago de prueba"),
        _APPROVED.replace("«Confirmar»", "«Aceptar términos»"),
        _APPROVED.replace("Muestra confirmada", "Muestra enviada"),
        _APPROVED + " y luego envía",
    ]
    assert all(parse_local_approved_action(g) is None for g in invalid)
    reg, _bus, _cap = _build_visual_tools(tmp_path)
    planner = CognitivePlanner(SimpleNamespace(), reg)
    for goal in [_APPROVED, shortcut, *invalid]:
        plan = planner.try_fast_build_plan("approved", goal)
        assert plan and plan.steps[0].tool_name == "local_approved_action" and not plan.steps[0].idempotent
    assert reg.get_spec("local_approved_action").risk_level == RiskLevel.R2
    monkeypatch.setattr(WORKER, "query", lambda *_a, **_kw: pytest.fail("Unapproved handler must not inspect or dispatch"))
    result=reg.get("local_approved_action").handler({"goal": _APPROVED})
    assert not result["ok"] and result["retry_safe"] is False


def test_approved_action_wrong_focus_after_grant_zero_mutation(tmp_path, monkeypatch):
    from jarvis.core.contracts import OperatingMode, TaskStatus
    from jarvis.core.state import ResourceLockManager
    from jarvis.execution.executor import SafeToolExecutor
    from jarvis.observability.metrics import MetricsRegistry
    from jarvis.perception.uia_worker import WORKER
    from jarvis.security.approvals import ApprovalManager
    from jarvis.security.audit import AuditLog
    from jarvis.security.policy import DeterministicPolicyEngine
    from jarvis.security.sandbox import PathSandbox

    clear_visual_safety_stop()
    clear_visual_pause()
    calls = _patch_desktop_noop(monkeypatch)
    monkeypatch.setattr(vis_mod, "get_foreground_hwnd", lambda: 101)
    monkeypatch.setattr(vis_mod, "get_foreground_window_title", lambda: "Documento de prueba copia")
    monkeypatch.setattr(vis_mod, "verify_foreground_hwnd", lambda _hwnd: True)
    monkeypatch.setattr(WORKER, "query", lambda *_a, **_kw: pytest.fail("Wrong title must not inspect or mutate"))
    reg, bus, _cap = _build_visual_tools(tmp_path)
    approvals = ApprovalManager()
    executor = SafeToolExecutor(registry=reg, policy=DeterministicPolicyEngine(sandbox=PathSandbox(allowed_roots=[tmp_path]), approvals=approvals),
                                locks=ResourceLockManager(), audit=AuditLog(), event_bus=bus, metrics=MetricsRegistry())
    request = {"task_id":"qa", "step_id":"s", "correlation_id":"c", "tool_name":"local_approved_action",
               "arguments":{"goal": _APPROVED}, "mode":OperatingMode.OPERATOR}
    result,status,pending=executor.execute_step(**request)
    assert not result.ok and status == TaskStatus.AWAITING_APPROVAL
    grant=approvals.decide(pending.approval_id,approve=True,actor="synthetic-QA")
    assert grant is not None
    result,status,_=executor.execute_step(**request,approval_id=grant.approval_id)
    assert not result.ok and grant.used and not calls["click"] and not calls["hotkey"] and not calls["type"]


_APPROVED_FORM = "En la ventana «Documento de prueba», completa el formulario local: escribe en el campo «Nombre»: «Ana»; selecciona «Datos» en el desplegable «Área»; marca la casilla «Datos revisados»; pulsa el botón «Validar formulario»; comprueba que «Formulario pendiente» cambie a «Formulario válido»."


def test_local_approved_form_parser_and_direct_refusal(tmp_path, monkeypatch):
    from jarvis.core.contracts import RiskLevel
    from jarvis.core.planner import CognitivePlanner
    from jarvis.perception.uia_worker import WORKER
    from jarvis.tools.local_approved_action import parse_local_approved_form

    assert parse_local_approved_form(_APPROVED_FORM)["window_title"] == "Documento de prueba"
    invalid = [_APPROVED_FORM.replace("Nombre", "Correo"),
               _APPROVED_FORM.replace("Área", "Nombre"),
               _APPROVED_FORM.replace("Validar formulario", "Enviar formulario"),
               _APPROVED_FORM.replace("Datos revisados", "Aceptar términos"),
               _APPROVED_FORM + " luego guarda"]
    assert all(parse_local_approved_form(x) is None for x in invalid)
    reg, _bus, _cap = _build_visual_tools(tmp_path)
    planner = CognitivePlanner(SimpleNamespace(), reg)
    for goal in [_APPROVED_FORM, *invalid]:
        plan = planner.try_fast_build_plan("form", goal)
        assert plan and plan.steps[0].tool_name == "local_approved_form"
    assert reg.get_spec("local_approved_form").risk_level == RiskLevel.R2
    monkeypatch.setattr(WORKER, "query", lambda *_a, **_kw: pytest.fail("Unapproved form must not access UIA"))
    assert not reg.get("local_approved_form").handler({"goal": _APPROVED_FORM})["ok"]


@pytest.mark.parametrize("mode,valid,final_attempted,clicks", [
    ("normal", True, True, 1),
    ("preflight_missing_option", False, False, 0),
    ("preflight_missing_field", False, False, 0),
    ("late_change", False, True, 1),
    ("atomic_guard_fail", False, True, 1),
])
def test_approved_form_uses_real_approval_preflight_and_guarded_final_action(tmp_path, monkeypatch, mode, valid, final_attempted, clicks):
    from jarvis.core.contracts import OperatingMode, TaskStatus
    from jarvis.core.state import ResourceLockManager
    from jarvis.execution.executor import SafeToolExecutor
    from jarvis.observability.metrics import MetricsRegistry
    from jarvis.perception.uia_worker import WORKER
    from jarvis.security.approvals import ApprovalManager
    from jarvis.security.audit import AuditLog
    from jarvis.security.policy import DeterministicPolicyEngine
    from jarvis.security.sandbox import PathSandbox

    clear_visual_safety_stop()
    clear_visual_pause()
    calls = _patch_desktop_noop(monkeypatch)
    monkeypatch.setattr(vis_mod, "get_foreground_hwnd", lambda: 101)
    monkeypatch.setattr(vis_mod, "get_foreground_window_title", lambda: "Documento de prueba")
    monkeypatch.setattr(vis_mod, "verify_foreground_hwnd", lambda hwnd: hwnd == 101)
    monkeypatch.setattr(vis_mod, "_local_uia_geometry", lambda _hwnd: {"ok": True, "width": 1920, "height": 1080, "monitor_left": 0, "monitor_top": 0})
    values = {"Nombre": "", "Área": "Elegir", "Datos revisados": "Off", "Validar formulario": "Formulario pendiente"}
    events = []
    def query(hwnd, *_a, **kwargs):
        assert hwnd == 101
        spec = kwargs.get("edit") or kwargs["control"]
        label, action, wanted = spec["label"], spec["action"], spec["value"]
        events.append((label, action))
        value = values[label]
        ident = label
        rev = "prior-" + value
        if spec.get("role") == "ApprovedButton":
            rev = "status-id"
        if action == "inspect":
            if mode == "preflight_missing_option" and label == "Área":
                assert spec["preflight_option"] is True
                return [{"ok": False}]
            if mode == "preflight_missing_field" and label == "Nombre":
                return [{"ok": False}]
            return [{"ok": True, "identity": ident, "revision": rev, "state": "equal" if value == wanted else "other" if value else "empty"}]
        if action == "commit":
            if label == "Validar formulario":
                assert {g["role"] for g in spec["form_guards"]} == {"Edit", "ComboBox", "CheckBox"}
                assert all(g["identity"] == g["label"] for g in spec["form_guards"])
                if mode == "atomic_guard_fail" or any(g["value"] != values[g["label"]] for g in spec["form_guards"]):
                    return [{"ok": False, "reason": "form_guard_failed"}]
            values[label] = wanted
            if label == "Área":
                return [{"ok": True, "needs_click": True, "x_norm": 500, "y_norm": 500}]
            if label == "Datos revisados" and mode == "late_change":
                values["Nombre"] = "Otra edición"
            return [{"ok": True, "attempted": True}]
        return [{"ok": True, "state": "equal" if value == wanted else "other"}]
    monkeypatch.setattr(WORKER, "query", query)
    reg,bus,_cap = _build_visual_tools(tmp_path)
    approvals=ApprovalManager()
    executor=SafeToolExecutor(registry=reg,policy=DeterministicPolicyEngine(sandbox=PathSandbox(allowed_roots=[tmp_path]),approvals=approvals),
                             locks=ResourceLockManager(),audit=AuditLog(),event_bus=bus,metrics=MetricsRegistry())
    request={"task_id":"qa","step_id":"s","correlation_id":"c","tool_name":"local_approved_form","arguments":{"goal":_APPROVED_FORM},"mode":OperatingMode.OPERATOR}
    result,status,pending=executor.execute_step(**request)
    assert not result.ok and status == TaskStatus.AWAITING_APPROVAL and not events
    grant=approvals.decide(pending.approval_id,approve=True,actor="synthetic-QA")
    result,status,_=executor.execute_step(**request,approval_id=grant.approval_id)
    assert result.ok is valid and len(calls["click"]) == clicks
    assert (("Validar formulario","commit") in events) is final_attempted
    if mode.startswith("preflight"):
        assert not any(a=="commit" for _,a in events)
    assert grant.used and not approvals.consume_grant(grant.approval_id)


_DIALOG = "En la ventana «Documento de prueba», abre el diálogo «Diálogo de prueba» con el botón «Abrir diálogo»; escribe en el campo «Código de prueba»: «LAB-42»; pulsa «Aceptar»; comprueba que «Diálogo pendiente» cambie a «Diálogo listo»."


def test_approved_dialog_grammar_and_direct_refusal(tmp_path,monkeypatch):
    from jarvis.core.contracts import RiskLevel
    from jarvis.core.planner import CognitivePlanner
    from jarvis.perception.uia_worker import WORKER
    from jarvis.tools.local_approved_action import parse_local_approved_dialog
    parsed=parse_local_approved_dialog(_DIALOG)
    assert parsed and parsed["field_value"]=="LAB-42"
    bad=[_DIALOG.replace("Diálogo de prueba","Pago de prueba"),
         _DIALOG.replace("Código de prueba","Contraseña"),
         _DIALOG.replace("LAB-42","https://example.com"),
         _DIALOG + " y luego envía"]
    assert all(parse_local_approved_dialog(x) is None for x in bad)
    reg,_bus,_cap=_build_visual_tools(tmp_path)
    planner=CognitivePlanner(SimpleNamespace(),reg)
    for goal in [_DIALOG,*bad]:
        plan=planner.try_fast_build_plan("dialog",goal)
        assert plan and plan.steps[0].tool_name=="local_approved_dialog"
    assert reg.get_spec("local_approved_dialog").risk_level==RiskLevel.R2
    monkeypatch.setattr(WORKER,"query",lambda *_a,**_kw:pytest.fail("Unapproved dialog cannot access UIA"))
    assert not reg.get("local_approved_dialog").handler({"goal":_DIALOG})["ok"]


@pytest.mark.parametrize("mode,success,edit_count,accept_count",[
    ("normal",True,1,1),
    ("wrong_dialog",False,0,0),
    ("opener_failed",False,0,0),
    ("field_missing",False,0,0),
    ("stale_field",False,1,1),
    ("no_parent_return",False,1,1),
    ("wrong_final",False,1,1),
])
def test_approved_dialog_binds_parent_child_and_exact_field(tmp_path,monkeypatch,mode,success,edit_count,accept_count):
    from jarvis.core.contracts import OperatingMode, TaskStatus
    from jarvis.core.state import ResourceLockManager
    from jarvis.execution.executor import SafeToolExecutor
    from jarvis.observability.metrics import MetricsRegistry
    from jarvis.perception.uia_worker import WORKER
    from jarvis.security.approvals import ApprovalManager
    from jarvis.security.audit import AuditLog
    from jarvis.security.policy import DeterministicPolicyEngine
    from jarvis.security.sandbox import PathSandbox

    clear_visual_safety_stop()
    clear_visual_pause()
    calls=_patch_desktop_noop(monkeypatch)
    state={"hwnd":101,"title":"Documento de prueba","value":""}
    monkeypatch.setattr(vis_mod,"get_foreground_hwnd",lambda:state["hwnd"])
    monkeypatch.setattr(vis_mod,"get_foreground_window_title",lambda:state["title"])
    monkeypatch.setattr(vis_mod,"verify_foreground_hwnd",lambda hwnd:hwnd==state["hwnd"])
    monkeypatch.setattr(vis_mod,"_local_uia_geometry",lambda _hwnd:{"ok":True,"width":1920,"height":1080,"monitor_left":0,"monitor_top":0})
    monkeypatch.setattr(vis_mod,"_visual_interruptible_wait",lambda _s:True)
    events=[]
    def query(hwnd,*_a,**kwargs):
        spec=kwargs.get("edit") or kwargs["control"]
        action=spec["action"]
        kind="edit" if "edit" in kwargs else "dialog"
        events.append((kind,action))
        if kind=="edit":
            assert hwnd==202
            if mode=="field_missing":
                return [{"ok":False}]
            if action=="inspect":
                return [{"ok":True,"identity":"field","revision":"prior","state":"empty"}]
            if action=="commit":
                state["value"]=spec["value"]
                return [{"ok":True,"attempted":True}]
            return [{"ok":True,"state":"equal"}]
        assert hwnd==101
        if action=="inspect":
            return [{"ok":True,"identity":"opener","revision":"status-id","state":"other"}]
        if action=="commit":
            if mode=="opener_failed":
                return [{"ok":False}]
            state.update(hwnd=202,title="Otro diálogo" if mode=="wrong_dialog" else "Diálogo de prueba")
            return [{"ok":True,"dialog_hwnd":202,"dialog_identity":"child-id"}]
        assert spec["dialog_hwnd"]==202 and spec["dialog_identity"]=="child-id"
        if action=="accept":
            assert spec["field_identity"]=="field"
            if mode=="stale_field":
                return [{"ok":False,"reason":"dialog_field_or_status_changed"}]
            if mode!="no_parent_return":
                state.update(hwnd=101,title="Documento de prueba")
            return [{"ok":True,"attempted":True}]
        return [{"ok":True,"state":"other" if mode=="wrong_final" else "equal"}]

    monkeypatch.setattr(WORKER,"query",query)
    reg,bus,_cap=_build_visual_tools(tmp_path)
    apr=ApprovalManager()
    exe=SafeToolExecutor(registry=reg,policy=DeterministicPolicyEngine(sandbox=PathSandbox(allowed_roots=[tmp_path]),approvals=apr),
                         locks=ResourceLockManager(),audit=AuditLog(),event_bus=bus,metrics=MetricsRegistry())
    req={"task_id":"qa","step_id":"s","correlation_id":"c","tool_name":"local_approved_dialog","arguments":{"goal":_DIALOG},"mode":OperatingMode.OPERATOR}
    out,status,pending=exe.execute_step(**req)
    assert not out.ok and status==TaskStatus.AWAITING_APPROVAL and not events
    grant=apr.decide(pending.approval_id,approve=True,actor="synthetic-QA")
    out,status,_=exe.execute_step(**req,approval_id=grant.approval_id)
    assert out.ok is success and events.count(("edit","commit"))==edit_count and events.count(("dialog","accept"))==accept_count
    assert events.count(("dialog","commit"))==1
    assert not calls["click"] and not calls["hotkey"] and not calls["type"]


_REORDER = "En la ventana «Documento de prueba», arrastra «Tres» al primer lugar de la lista «Orden de elementos»."


def test_reorder_grammar_and_planner_fail_closed(tmp_path):
    from jarvis.core.planner import CognitivePlanner
    from jarvis.tools.local_reorder import parse_local_reorder
    assert parse_local_reorder(_REORDER)["label"] == "Orden de elementos"
    bad=[_REORDER.replace("Documento de prueba","Pagos de prueba"),
         _REORDER.replace("Orden de elementos","Archivos para borrar"),_REORDER+" y luego envía"]
    assert all(parse_local_reorder(x) is None for x in bad)
    reg,_bus,_cap=_build_visual_tools(tmp_path)
    for goal in [_REORDER,*bad]:
        plan=CognitivePlanner(SimpleNamespace(),reg).try_fast_build_plan("reorder",goal)
        assert plan and plan.steps[0].tool_name=="local_list_reorder" and not plan.steps[0].idempotent


@pytest.mark.parametrize("mode,success,drags",[
    ("normal",True,1),
    ("already_first",True,0),
    ("missing",False,0),
    ("stale",False,0),
    ("wrong_path",False,0),
    ("focus_change",False,0),
    ("interrupted_drag",False,1),
    ("wrong_order",False,1),
])
def test_list_reorder_exact_full_order_and_one_dispatch(tmp_path,monkeypatch,mode,success,drags):
    from jarvis.perception.uia_worker import WORKER
    clear_visual_safety_stop()
    clear_visual_pause()
    calls=_patch_desktop_noop(monkeypatch)
    state={"hwnd":101,"pos":(50,50)}
    monkeypatch.setattr(vis_mod,"get_foreground_hwnd",lambda:state["hwnd"])
    monkeypatch.setattr(vis_mod,"get_foreground_window_title",lambda:"Documento de prueba")
    monkeypatch.setattr(vis_mod,"verify_foreground_hwnd",lambda h:h==state["hwnd"])
    monkeypatch.setattr(vis_mod,"_get_physical_cursor_pos",lambda:state["pos"])
    monkeypatch.setattr(vis_mod,"_detect_physical_keyboard_takeover",lambda **_kw:False)
    monkeypatch.setattr(vis_mod,"_local_uia_geometry",lambda _h:{"ok":True,"width":1000,"height":1000,"monitor_left":0,"monitor_top":0})
    monkeypatch.setattr(vis_mod,"_visual_interruptible_wait",lambda _s:True)
    actions=[]
    def query(hwnd,*_a,**kwargs):
        assert hwnd==101
        spec=kwargs["control"]
        action=spec["action"]
        actions.append(action)
        if action=="inspect":
            if mode=="missing":
                return [{"ok":False}]
            return [{"ok":True,"identity":"list","revision":"old","expected_order":"full-order",
                     "state":"equal" if mode=="already_first" else "other"}]
        assert spec["identity"]=="list" and spec["expected_order"]=="full-order"
        if action=="commit":
            if mode=="stale":
                return [{"ok":False,"reason":"list_order_changed"}]
            if mode=="focus_change":
                state["hwnd"]=202
            return [{"ok":True,"needs_drag":True,"x_norm":500,"y_norm":600,"end_x_norm":501 if mode=="wrong_path" else 500,"end_y_norm":200,"list_bounds":[10,10,900,900]}]
        return [{"ok":mode!="wrong_order","state":"other" if mode=="wrong_order" else "equal"}]
    actual=[]
    def drag(hwnd,title,bounds,origin,sx,sy,ex,ey,**kw):
        assert (sx,sy,ex,ey)==(500,600,500,200)
        assert hwnd==101 and title=="Documento de prueba" and bounds==(10,10,900,900) and origin==(50,50)
        actual.append((sx,sy,ex,ey))
        if mode=="interrupted_drag":
            return (-1,-1)
        state["pos"]=(ex,ey)
        return ex,ey
    monkeypatch.setattr(WORKER,"query",query)
    monkeypatch.setattr(vis_mod,"_run_bound_reorder_drag",drag)
    reg,_bus,_cap=_build_visual_tools(tmp_path)
    result=reg.get("local_list_reorder").handler({"goal":_REORDER})
    assert result["ok"] is success and len(actual)==drags
    if success and mode=="normal":
        assert actions==["inspect","commit","verify"]
    if not success:
        assert result["retry_safe"] is False
    assert not calls["click"] and not calls["type"] and not calls["hotkey"]
