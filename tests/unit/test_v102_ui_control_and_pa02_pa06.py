from __future__ import annotations

import base64
import io
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from PIL import Image

import jarvis.perception.uia_worker as uia_worker_mod
import jarvis.tools.visual_agent as vis_mod
import jarvis.tools.windows_control as wc_mod
from jarvis.core.screen_consent import ScreenShareConsent
from jarvis.core.state import CancellationToken
from jarvis.security.persistent_permissions import PersistentPermissionManager
from jarvis.tools.registry import InMemoryToolRegistry
from jarvis.tools.visual_agent import (
    _GlobalEscapeMonitor,
    _prepare_qa_screenshot_b64,
    _visual_interruptible_wait,
    clear_visual_pause,
    clear_visual_safety_stop,
    is_screen_image_cloud_eligible,
    parse_visual_operator_step,
    register_visual_agent_tools,
    register_visual_stop_hook,
    trigger_visual_pause,
    trigger_visual_safety_stop,
    unregister_visual_stop_hook,
)


def _make_jpeg(rgb: tuple[int, int, int] = (200, 40, 40), size: tuple[int, int] = (400, 240)) -> bytes:
    img = Image.new("RGB", size, color=rgb)
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=88)
    return buf.getvalue()


def _build_tools(
    tmp_path: Path,
    *,
    capture_fn: Any = None,
    screen_enabled: bool = True,
    persistent_permissions: Any = None,
    decision_router: Any = None,
    cancel_token: CancellationToken | None = None,
    event_bus: Any = None,
) -> tuple[InMemoryToolRegistry, SimpleNamespace]:
    reg = InMemoryToolRegistry()
    cap_svc = SimpleNamespace(
        screen_enabled=screen_enabled,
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
                "monitor_index": 1,
                "monitors_count": 1,
                "screen_changed": True,
                "change_ratio": 0.4,
                "window_title": "NOVA Agent v2.0",
                "ocr_text": "",
                "jpeg_bytes": _make_jpeg(),
            }
        ),
    )
    secrets = SimpleNamespace(get_secret=lambda _k: "")
    register_visual_agent_tools(
        reg,
        capture_service=cap_svc,  # type: ignore[arg-type]
        secrets=secrets,  # type: ignore[arg-type]
        event_bus=event_bus,
        data_dir=tmp_path,
        persistent_permissions=persistent_permissions,
        decision_router=decision_router,
        cancel_token=cancel_token,
    )
    return reg, cap_svc


def _patch_safe_desktop(monkeypatch: pytest.MonkeyPatch) -> None:
    clear_visual_safety_stop()
    clear_visual_pause()
    monkeypatch.setattr(vis_mod, "_get_physical_cursor_pos", lambda: (500, 500))
    monkeypatch.setattr(vis_mod, "_detect_physical_mouse_takeover", lambda *_a, **_kw: False)
    monkeypatch.setattr(vis_mod, "_detect_physical_keyboard_takeover", lambda *_a, **_kw: False)
    monkeypatch.setattr(vis_mod, "_visual_interruptible_wait", lambda _s: not vis_mod.is_visual_safety_stop_set())
    monkeypatch.setattr(wc_mod.time, "sleep", lambda _s: None)


# ---------------------------------------------------------------------------
# 1. OCR tuple corruption fix, cloud consent gating, parallel QA & single-pass JPEG
# ---------------------------------------------------------------------------


def test_analyze_screen_and_uia_unpacks_ocr_tuple_cleanly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        vis_mod,
        "inspect_window_uia_tree",
        lambda *_a, **_kw: {"found": True, "window_title": "NOVA", "controls": []},
    )

    # Empty OCR must stay "" (never "('', False)")
    reg_empty, _ = _build_tools(
        tmp_path,
        capture_fn=lambda **_kw: {
            "ok": True,
            "blocked": False,
            "width": 1280,
            "height": 720,
            "window_title": "NOVA",
            "ocr_text": "",
            "jpeg_bytes": _make_jpeg(),
        },
    )
    out_empty = reg_empty.get("analyze_screen_and_uia").handler({"with_ocr": True})
    assert isinstance(out_empty["ocr_text"], str)
    assert out_empty["ocr_text"] == ""
    assert out_empty["ocr_redacted"] is False
    assert out_empty["capture_meta"]["ocr_text"] == ""

    # Sensitive OCR must return clean redacted string + ocr_redacted=True (never tuple repr)
    reg_sec, _ = _build_tools(
        tmp_path,
        capture_fn=lambda **_kw: {
            "ok": True,
            "blocked": False,
            "width": 1280,
            "height": 720,
            "window_title": "Editor",
            "ocr_text": "DETENER (STOP) key=AIzaSyDummySecretToken123456789012345",
            "jpeg_bytes": _make_jpeg(),
        },
    )
    out_sec = reg_sec.get("analyze_screen_and_uia").handler({"with_ocr": True})
    assert isinstance(out_sec["ocr_text"], str)
    assert not out_sec["ocr_text"].startswith("(")
    assert "DETENER (STOP)" in out_sec["ocr_text"]
    assert "AIzaSyDummySecretToken123456789012345" not in out_sec["ocr_text"]
    assert out_sec["ocr_redacted"] is True


def test_screen_image_cloud_eligibility_gating_and_single_pass_masking(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    consent = ScreenShareConsent()
    consent.grant()
    perms = PersistentPermissionManager(tmp_path / "perms.json")

    # offline_only=True router with screen_cloud_allowed()=False must NOT emit screenshot_b64
    router_offline = SimpleNamespace(
        screen_consent=consent,
        offline_only=True,
        screen_cloud_allowed=lambda: False,
    )
    ok_off, reason_off = is_screen_image_cloud_eligible(
        router_offline,
        capture_service=SimpleNamespace(screen_enabled=True),
        persistent_permissions=perms,
    )
    assert ok_off is False
    assert reason_off == "offline_only"

    monkeypatch.setattr(
        vis_mod,
        "inspect_window_uia_tree",
        lambda *_a, **_kw: {"found": True, "window_title": "NOVA", "controls": []},
    )
    reg, _ = _build_tools(tmp_path, decision_router=router_offline, persistent_permissions=perms)
    out = reg.get("analyze_screen_and_uia").handler({"with_ocr": True})
    assert out["screen_consent_active"] is False
    assert out["screenshot_included"] is False
    assert out["screenshot_b64"] == ""
    assert out["screenshot_reason"] == "offline_only"

    # Single-pass masking + resize masks password region in-place without redundant passes
    raw_jpg = _make_jpeg(rgb=(240, 240, 240), size=(1600, 900))
    b64, nbytes, err = _prepare_qa_screenshot_b64(
        raw_jpg,
        [{"x_norm": 400.0, "y_norm": 400.0, "w_norm": 200.0, "h_norm": 200.0}],
        max_bytes=240_000,
    )
    assert err == ""
    assert b64 and nbytes > 0
    decoded = base64.b64decode(b64)
    with Image.open(io.BytesIO(decoded)) as img:
        center_px = img.getpixel((img.width // 2, img.height // 2))
        corner_px = img.getpixel((5, 5))
    # Masked center is dark ~(12, 14, 18); unmasked corner remains light ~(240, 240, 240)
    assert sum(center_px) < 90
    assert sum(corner_px) > 600


def test_analyze_screen_and_uia_parallelizes_capture_and_uia_with_warm_worker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    barrier_seen = {"capture": 0.0, "uia": 0.0}

    def _slow_capture(**_kw: Any) -> dict[str, Any]:
        barrier_seen["capture"] = time.perf_counter()
        time.sleep(0.12)
        return {
            "ok": True,
            "blocked": False,
            "width": 1280,
            "height": 720,
            "window_title": "NOVA",
            "ocr_text": "BOTON ROJO",
            "jpeg_bytes": _make_jpeg(),
        }

    def _slow_uia(*_a: Any, **_kw: Any) -> dict[str, Any]:
        barrier_seen["uia"] = time.perf_counter()
        time.sleep(0.12)
        return {
            "found": True,
            "window_title": "NOVA",
            "controls": [
                {
                    "name": "DETENER (STOP)",
                    "automation_id": "btnStop",
                    "control_type": "ControlType.Button",
                    "is_password": False,
                    "rect": {"x": 1100, "y": 10, "w": 140, "h": 36},
                }
            ],
        }

    monkeypatch.setattr(vis_mod, "inspect_window_uia_tree", _slow_uia)
    reg, _ = _build_tools(tmp_path, capture_fn=_slow_capture)
    t0 = time.perf_counter()
    out = reg.get("analyze_screen_and_uia").handler({"with_ocr": True})
    elapsed = time.perf_counter() - t0
    assert out["ok"] is True
    assert len(out["uia_elements"]) == 1
    assert out["uia_elements"][0]["name"] == "DETENER (STOP)"
    # Concurrent execution: both started nearly together and finished well under 0.24s sequential sum
    assert abs(barrier_seen["capture"] - barrier_seen["uia"]) < 0.09
    assert elapsed < 0.23

    # Warm PersistentUIAWorker path when inspect_window_uia_tree is default (not monkeypatched)
    monkeypatch.setattr(vis_mod, "inspect_window_uia_tree", vis_mod._DEFAULT_INSPECT_WINDOW_UIA_TREE)
    monkeypatch.setattr(vis_mod, "get_foreground_hwnd", lambda: 9090)
    warm_calls: list[dict[str, Any]] = []
    monkeypatch.setattr(
        uia_worker_mod.WORKER,
        "desktop_action",
        lambda hwnd, desktop, **_kw: warm_calls.append({"hwnd": hwnd, **desktop})
        or {
            "ok": True,
            "found": True,
            "window_title": "NOVA",
            "controls": [
                {
                    "name": "DETENER (STOP)",
                    "automation_id": "btnStop",
                    "control_type": "ControlType.Button",
                    "is_password": False,
                    "rect": {"x": 1100, "y": 12, "w": 120, "h": 32},
                }
            ],
        },
    )
    reg2, _ = _build_tools(
        tmp_path,
        capture_fn=lambda **_kw: {
            "ok": True,
            "blocked": False,
            "width": 1280,
            "height": 720,
            "window_title": "NOVA",
            "ocr_text": "DETENER (STOP)",
            "jpeg_bytes": _make_jpeg(),
        },
    )
    out_warm = reg2.get("analyze_screen_and_uia").handler({"with_ocr": True})
    assert out_warm["ok"] is True
    assert warm_calls and warm_calls[0]["action"] == "inspect_tree"
    assert out_warm["uia"].get("worker") == "persistent"


# ---------------------------------------------------------------------------
# 2. GUI operate_desktop_app: no false 4ms takeover & stale pause/stop clearing
# ---------------------------------------------------------------------------


def test_operate_desktop_app_clears_stale_pause_and_stop_and_arms_takeover_post_focus(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _patch_safe_desktop(monkeypatch)
    reg, _ = _build_tools(tmp_path, cancel_token=CancellationToken())
    tool = reg.get("operate_desktop_app")
    assert tool is not None

    # Simulate stale prior pause + stale prior STOP (>2s old)
    trigger_visual_pause()
    trigger_visual_safety_stop()
    vis_mod._VISUAL_SAFETY_STOP_TS = time.perf_counter() - 5.0

    # Simulate clicking "Enviar" in GUI: cursor moves BEFORE/DURING focus, then stays still AFTER focus!
    cursor_state = {"pos": (100, 100)}
    monkeypatch.setattr(vis_mod, "_get_physical_cursor_pos", lambda: cursor_state["pos"])
    monkeypatch.setattr(
        vis_mod,
        "_detect_physical_mouse_takeover",
        vis_mod._DEFAULT_DETECT_PHYSICAL_MOUSE_TAKEOVER,
    )

    def _focus_while_user_finishes_enviar_click(app: str, **_kw: Any) -> dict[str, Any]:
        cursor_state["pos"] = (420, 380)  # big mouse move from clicking Enviar!
        return {
            "ok": True,
            "focused": True,
            "verified_foreground": True,
            "launched": False,
            "app": app,
            "window": "Calculadora",
            "hwnd": 5501,
            "pid": 6601,
            "cancelled": False,
            "error": "",
        }

    a, b = 19, 24
    expected = str(a * b)
    monkeypatch.setattr(vis_mod, "wait_for_app_window_and_focus", _focus_while_user_finishes_enviar_click)
    monkeypatch.setattr(
        vis_mod,
        "invoke_uia_calculator_sequence",
        lambda *_a, **_kw: {
            "ok": True,
            "method": "uia_invoke",
            "display_raw": f"La pantalla muestra {expected}",
            "display_value": expected,
            "error": "",
        },
    )

    out = tool.handler({"app": "calculadora", "action": "calculate", "expression": f"{a} por {b}"})
    assert out["ok"] is True
    assert out["verified"] is True
    assert out["status"] == "completed"
    assert out["verified_result"] == expected

    # Now verify REAL mouse movement AFTER focus settles STILL aborts with paused_human_takeover!
    released: list[bool] = []
    monkeypatch.setattr(vis_mod, "release_all_held_inputs", lambda: released.append(True) or {"ok": True})

    def _move_mouse_during_calc(*_a: Any, **_kw: Any) -> dict[str, Any]:
        cursor_state["pos"] = (900, 800)  # real user takeover AFTER focus!
        return {"ok": True, "method": "uia_invoke", "display_raw": f"Display is {expected}", "display_value": expected}

    monkeypatch.setattr(vis_mod, "invoke_uia_calculator_sequence", _move_mouse_during_calc)
    out_takeover = tool.handler({"app": "calculadora", "action": "calculate", "expression": f"{a} por {b}"})
    assert out_takeover["ok"] is False
    assert out_takeover["verified"] is False
    assert out_takeover["status"] == "paused_human_takeover"
    assert out_takeover["human_takeover"] is True
    assert released


# ---------------------------------------------------------------------------
# 3. Calculator Clear, Bounded 1 Retry, Honest Mismatch Failure & Warm UIA Worker
# ---------------------------------------------------------------------------


def test_calculator_retries_once_with_clean_clear_and_fails_truthfully_on_persistent_171(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _patch_safe_desktop(monkeypatch)
    reg, _ = _build_tools(tmp_path)
    tool = reg.get("operate_desktop_app")
    assert tool is not None

    monkeypatch.setattr(
        vis_mod,
        "wait_for_app_window_and_focus",
        lambda *_a, **_kw: {
            "ok": True,
            "focused": True,
            "verified_foreground": True,
            "launched": False,
            "app": "calculadora",
            "window": "Calculadora",
            "hwnd": 7001,
            "pid": 8001,
            "cancelled": False,
            "error": "",
        },
    )

    # Case A: Attempt 1 returns stale "171", retry clears & returns evaluated expression -> succeeds with retries_attempted=1
    a, b = 17, 23
    expected = str(a * b)
    calls_a: list[bool] = []

    def _flaky_then_good(_hwnd: int, _tokens: list[str], **kw: Any) -> dict[str, Any]:
        calls_a.append(bool(kw.get("clear_first", True)))
        if len(calls_a) == 1:
            return {"ok": True, "method": "uia_invoke", "display_raw": "La pantalla muestra 171", "display_value": "171"}
        return {
            "ok": True,
            "method": "uia_invoke",
            "display_raw": f"La pantalla muestra {expected}",
            "display_value": expected,
        }

    monkeypatch.setattr(vis_mod, "invoke_uia_calculator_sequence", _flaky_then_good)
    out_recovered = tool.handler({"app": "calculadora", "action": "calculate", "expression": f"{a} * {b}"})
    assert out_recovered["ok"] is True
    assert out_recovered["verified"] is True
    assert out_recovered["verified_result"] == expected
    assert out_recovered["retries_attempted"] == 1
    assert calls_a == [True, True]

    # Case B: Both attempts show "171" -> bounded to 1 retry, returns ok=False, verified=False, display_value="171"
    calls_b = {"n": 0}

    def _always_171(_hwnd: int, _tokens: list[str], **_kw: Any) -> dict[str, Any]:
        calls_b["n"] += 1
        return {"ok": True, "method": "uia_invoke", "display_raw": "La pantalla muestra 171", "display_value": "171"}

    monkeypatch.setattr(vis_mod, "invoke_uia_calculator_sequence", _always_171)
    out_fail = tool.handler({"app": "calculadora", "action": "calculate", "expression": f"{a} * {b}"})
    assert calls_b["n"] == 2  # initial + 1 bounded retry
    assert out_fail["ok"] is False
    assert out_fail["verified"] is False
    assert out_fail["status"] == "verification_failed"
    assert out_fail["display_value"] == "171"
    assert out_fail["verified_result"] == ""
    assert "171" in out_fail["error"]
    assert out_fail["retries_attempted"] == 1


def test_calculator_keyboard_fallback_sends_second_escape_when_display_still_171(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _patch_safe_desktop(monkeypatch)
    reg, _ = _build_tools(tmp_path)
    tool = reg.get("operate_desktop_app")
    assert tool is not None

    monkeypatch.setattr(
        vis_mod,
        "wait_for_app_window_and_focus",
        lambda *_a, **_kw: {
            "ok": True,
            "focused": True,
            "verified_foreground": True,
            "launched": False,
            "app": "calculadora",
            "window": "Calculadora",
            "hwnd": 7002,
            "pid": 8002,
            "cancelled": False,
            "error": "",
        },
    )
    monkeypatch.setattr(vis_mod, "invoke_uia_calculator_sequence", lambda *_a, **_kw: {"ok": False, "error": "uia err"})
    monkeypatch.setattr(wc_mod, "verify_foreground_hwnd", lambda hwnd: hwnd == 7002)

    events: list[tuple[str, str]] = []
    display_state = {"val": "171", "escapes": 0}

    def _send_vk(key: str) -> bool:
        events.append(("vk", key))
        if key == "escape":
            display_state["escapes"] += 1
            if display_state["escapes"] >= 2:
                display_state["val"] = "0"
        elif key == "enter":
            # Only yields correct product if cleared to 0 before typing!
            display_state["val"] = "336" if display_state["val"] == "0" else "1711"
        return True

    monkeypatch.setattr(vis_mod, "send_vk_combo", _send_vk)
    monkeypatch.setattr(vis_mod, "send_unicode_text", lambda t: events.append(("text", t)) or len(t))
    monkeypatch.setattr(
        vis_mod,
        "read_uia_window_state",
        lambda *_a, **_kw: {
            "ok": True,
            "found": True,
            "text": f"La pantalla muestra {display_state['val']}",
            "display_raw": f"La pantalla muestra {display_state['val']}",
        },
    )

    out = tool.handler({"app": "calculadora", "action": "calculate", "expression": "14 * 24"})
    assert out["ok"] is True
    assert out["verified"] is True
    assert out["display_value"] == "336"
    assert events == [("vk", "escape"), ("vk", "escape"), ("text", "14*24"), ("vk", "enter")]


def test_warm_uia_worker_preferred_with_cold_ps_fallback_and_validation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    worker = uia_worker_mod.PersistentUIAWorker()
    # Invalid actions/ids are rejected locally before touching any subprocess
    assert worker.desktop_action(0, {"action": "read_state"}) is None
    assert worker.desktop_action(123, {"action": "eval_arbitrary"}) is None
    assert worker.desktop_action(123, {"action": "calc_sequence", "steps": [{"id": "bad;id"}]}) is None
    assert worker.desktop_action(123, {"action": "invoke_control"}) is None

    # 1) Warm worker hit -> zero cold PowerShell calls!
    cold_calls: list[str] = []
    monkeypatch.setattr(
        wc_mod,
        "_try_warm_uia_desktop_action",
        lambda hwnd, desktop, **_kw: (
            {"ok": True, "invoked_count": 7, "cleared": True, "display_raw": "Display is 144"}
            if desktop["action"] == "calc_sequence"
            else (
                {"ok": True, "found": True, "text": "Hola", "display_raw": "Hola"}
                if desktop["action"] == "read_state"
                else {"ok": True, "invoked": True, "pattern": "InvokePattern", "name": "Clear"}
            )
        ),
    )
    monkeypatch.setattr(wc_mod, "_run_ps_uia_json", lambda s, **_kw: cold_calls.append(s) or {"ok": False})

    r_calc = wc_mod.invoke_uia_calculator_sequence(1234, ["1", "2", "*", "1", "2", "="])
    assert r_calc["ok"] is True and r_calc["display_value"] == "144" and r_calc["worker"] == "persistent"
    r_read = wc_mod.read_uia_window_state(1234, automation_id="CalculatorResults")
    assert r_read["ok"] is True and r_read["text"] == "Hola"
    r_inv = wc_mod.invoke_uia_control_by_name(1234, automation_id="clearButton")
    assert r_inv["ok"] is True and r_inv["invoked"] is True
    assert cold_calls == []

    # 2) Warm worker returns None -> automatic cold PS fallback works seamlessly
    monkeypatch.setattr(wc_mod, "_try_warm_uia_desktop_action", lambda *_a, **_kw: None)
    monkeypatch.setattr(
        wc_mod,
        "_run_ps_uia_json",
        lambda _s, **_kw: {"ok": True, "invoked_count": 6, "cleared": True, "display_raw": "Display is 144"},
    )
    r_fb = wc_mod.invoke_uia_calculator_sequence(1234, ["1", "2", "*", "1", "2", "="])
    assert r_fb["ok"] is True and r_fb["display_value"] == "144" and r_fb["worker"] == "cold_ps"


# ---------------------------------------------------------------------------
# 4. Global Esc×2 stop hooks, truthful operate_screen_and_web, VLM prompt, pa02 & pa06
# ---------------------------------------------------------------------------


def test_global_escape_monitor_releases_inputs_and_runs_stop_hooks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clear_visual_safety_stop()
    events: list[tuple[str, dict[str, Any]]] = []
    bus = SimpleNamespace(publish=lambda t, p: events.append((t, p)))
    released: list[bool] = []
    hook_calls: list[str] = []

    monkeypatch.setattr(vis_mod, "release_all_held_inputs", lambda: released.append(True) or {"ok": True})
    # Sequence of GetAsyncKeyState(VK_ESCAPE): down, up, down -> triggers Esc×2!
    seq = iter([0x8000, 0x0000, 0x8000, 0x0000])
    fake_user32 = SimpleNamespace(GetAsyncKeyState=lambda _vk: next(seq, 0))
    monkeypatch.setattr(vis_mod.ctypes, "windll", SimpleNamespace(user32=fake_user32))

    register_visual_stop_hook("broken_hook", lambda: (_ for _ in ()).throw(RuntimeError("boom")))
    register_visual_stop_hook("good_hook", lambda: hook_calls.append("stopped"))
    try:
        mon = _GlobalEscapeMonitor(event_bus=bus, window_s=1.0, poll_s=0.015)
        mon._loop()
        assert vis_mod.is_visual_safety_stop_set() is True
        assert released == [True]
        assert hook_calls == ["stopped"]
        assert any(t == "agent.safety_stop" for t, _ in events)
        assert any(t == "agent.guidance" and p.get("action") == "clear" for t, p in events)
    finally:
        unregister_visual_stop_hook("broken_hook")
        unregister_visual_stop_hook("good_hook")
        clear_visual_safety_stop()


def test_operate_screen_and_web_truthful_verification_and_no_drag_drop_in_prompt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    reg, _ = _build_tools(tmp_path)
    op = reg.get("operate_screen_and_web")
    assert op is not None and op.verifier is not None

    # Never mark verified=True on interrupted/stopped/cancelled/takeover outputs
    for status in ("paused_human_takeover", "stopped_by_user", "cancelled", "yielded_to_user", "unverified"):
        ver = op.verifier({}, {"ok": True, "status": status})
        assert ver.verified is False, f"Status {status!r} must NEVER verify True!"

    # Safety stop during execution returns ok=False and verified=False
    clear_visual_safety_stop()
    clear_visual_pause()
    monkeypatch.setattr(vis_mod, "get_foreground_hwnd", lambda: 0)
    monkeypatch.setattr(vis_mod, "_snapshot_foreground_uia_controls", lambda *_a, **_kw: [])
    monkeypatch.setattr(
        vis_mod,
        "decide_next_visual_step",
        lambda *_a, **_kw: (
            trigger_visual_safety_stop(),
            parse_visual_operator_step({"status": "continue", "action": "click", "x_norm": 500, "y_norm": 500}, 1280, 720),
        )[1],
    )
    res_stop = op.handler({"goal": "Pulsa botón", "dry_run": True, "speed": "turbo"})
    clear_visual_safety_stop()
    assert res_stop["status"] == "stopped_by_user"
    assert res_stop["ok"] is False
    assert res_stop["verified"] is False
    assert op.verifier({}, res_stop).verified is False

    # Prompt sent to VLM must NOT ask it to emit disabled drag_drop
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
    vis_mod._DEFAULT_DECIDE_NEXT_VISUAL_STEP(_make_jpeg(), 1280, 720, "Haz clic en Aceptar", api_key="test-key")
    assert len(captured_prompts) == 1
    assert "drag_drop" not in captured_prompts[0]


def test_interruptible_wait_never_spins_when_time_monotonic_is_frozen(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clear_visual_safety_stop()
    clear_visual_pause()
    monkeypatch.setattr(vis_mod.time, "monotonic", lambda: 500.8)

    result_box: list[bool] = []
    t = threading.Thread(target=lambda: result_box.append(_visual_interruptible_wait(0.05)))
    t0 = time.perf_counter()
    t.start()
    t.join(timeout=1.5)
    elapsed = time.perf_counter() - t0
    assert not t.is_alive(), "_visual_interruptible_wait hung with frozen time.monotonic()"
    assert result_box == [True]
    assert elapsed < 0.8


def test_pa06_harness_mode_completes_without_weakening_configured_decision_router(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    clear_visual_safety_stop()
    clear_visual_pause()
    monkeypatch.setattr(vis_mod, "get_foreground_hwnd", lambda: 0)
    monkeypatch.setattr(vis_mod, "_snapshot_foreground_uia_controls", lambda *_a, **_kw: [])
    monkeypatch.setattr(
        vis_mod,
        "decide_next_visual_step",
        lambda *_a, **_kw: parse_visual_operator_step(
            {"status": "completed", "action": "done", "thought": "Paso 2 confirmado."}, 1280, 720
        ),
    )

    # 1) Harness mode (decision_router=None + monkeypatched decide_next_visual_step) -> completes cleanly
    reg_harness, _ = _build_tools(tmp_path / "harness", decision_router=None)
    res_harness = reg_harness.get("operate_screen_and_web").handler(
        {"goal": "Continuar en paso 2", "dry_run": False, "speed": "turbo"}
    )
    assert res_harness["ok"] is True
    assert res_harness["status"] == "completed"
    assert res_harness["verification_mode"] == "simulation"

    # 2) Configured decision_router (offline_only=True) -> STILL strictly enforced (never weakened!)
    strict_router = SimpleNamespace(
        offline_only=True,
        allow_cloud_for_private=False,
        screen_cloud_allowed=lambda: False,
        governor=None,
    )
    reg_strict, _ = _build_tools(tmp_path / "strict", decision_router=strict_router)
    res_strict = reg_strict.get("operate_screen_and_web").handler(
        {"goal": "Continuar en paso 2", "dry_run": False, "speed": "turbo"}
    )
    assert res_strict["ok"] is False
    assert res_strict["status"] == "unverified"
