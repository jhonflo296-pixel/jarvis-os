from __future__ import annotations

import base64
import io
import shutil
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from PIL import Image

import jarvis.tools.visual_agent as vis_mod
import jarvis.tools.windows_control as wc_mod
from jarvis.app import build_runtime
from jarvis.core.screen_consent import ScreenShareConsent
from jarvis.core.state import CancellationToken
from jarvis.security.persistent_permissions import PersistentPermissionManager
from jarvis.tools.registry import InMemoryToolRegistry
from jarvis.tools.visual_agent import (
    clear_visual_pause,
    clear_visual_safety_stop,
    register_visual_agent_tools,
    trigger_visual_safety_stop,
)
from jarvis.tools.windows_control import (
    calculator_values_match,
    parse_calculator_display_text,
    parse_calculator_expression,
    wait_for_app_window_and_focus,
)


def _make_jpeg(rgb: tuple[int, int, int] = (220, 30, 30), size: tuple[int, int] = (320, 180)) -> bytes:
    img = Image.new("RGB", size, color=rgb)
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=85)
    return buf.getvalue()


def _build_tools(
    tmp_path: Path,
    *,
    capture_fn: Any = None,
    screen_enabled: bool = True,
    persistent_permissions: Any = None,
    decision_router: Any = None,
    cancel_token: CancellationToken | None = None,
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
                "change_ratio": 0.5,
                "window_title": "NOVA Agent v2.0",
                "ocr_text": "NOVA STOP Panel Principal",
                "jpeg_bytes": _make_jpeg((220, 20, 40), (640, 360)),
            }
        ),
    )
    secrets = SimpleNamespace(get_secret=lambda _k: "")
    register_visual_agent_tools(
        reg,
        capture_service=cap_svc,  # type: ignore[arg-type]
        secrets=secrets,  # type: ignore[arg-type]
        event_bus=None,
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
# 1. Calculator expression & display readback parsing (ES + EN)
# ---------------------------------------------------------------------------


def test_parse_calculator_expression_spanish_english_and_invalid() -> None:
    p1 = parse_calculator_expression("Usa la Calculadora para calcular 17 por 23.")
    assert p1["ok"] is True
    assert p1["expression"] == "17*23"
    assert p1["tokens"] == ["1", "7", "*", "2", "3", "="]
    assert p1["expected_value"] == "391"

    p2 = parse_calculator_expression("Multiplica 17 y 23 en la calculadora")
    assert p2["ok"] is True and p2["expression"] == "17*23" and p2["expected_value"] == "391"

    p3 = parse_calculator_expression("Divide 144 entre 12")
    assert p3["ok"] is True and p3["expression"] == "144/12" and p3["expected_value"] == "12"

    p4 = parse_calculator_expression("12,5 más 7,5")
    assert p4["ok"] is True and p4["expression"] == "12.5+7.5" and p4["expected_value"] == "20"

    p5 = parse_calculator_expression("(10 + 5) times 2")
    assert p5["ok"] is True and p5["expression"] == "(10+5)*2" and p5["expected_value"] == "30"

    p_bad = parse_calculator_expression("abre calculadora sin numeros")
    assert p_bad["ok"] is False and p_bad["error"]


def test_parse_calculator_display_spanish_english_ocr_and_errors() -> None:
    assert parse_calculator_display_text("La pantalla muestra 391") == "391"
    assert parse_calculator_display_text("Display is 391") == "391"
    assert parse_calculator_display_text("La pantalla muestra 1.234,5") == "1234.5"
    assert parse_calculator_display_text("Display is 1,234.5") == "1234.5"
    assert parse_calculator_display_text("Display is −42") == "-42"
    assert parse_calculator_display_text("Estándar\n17 × 23 =\n391\nMC MR M+") == "391"
    assert parse_calculator_display_text("No se puede dividir entre cero") is None
    assert parse_calculator_display_text("Cannot divide by zero") is None
    assert calculator_values_match("391", "391.0") is True
    assert calculator_values_match("1,234", "1234") is True
    assert calculator_values_match("400", "391") is False


# ---------------------------------------------------------------------------
# 2. Focus -> wait -> verify foreground HWND primitive
# ---------------------------------------------------------------------------


def test_wait_for_app_window_and_focus_existing_and_launch_poll(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(wc_mod.time, "sleep", lambda _s: None)
    monkeypatch.setattr(wc_mod, "_enum_visible_windows", lambda: [{"hwnd": 777, "title": "Calculadora", "pid": 4321}])
    monkeypatch.setattr(wc_mod, "_focus_hwnd_win32", lambda hwnd: hwnd == 777)
    monkeypatch.setattr(wc_mod, "verify_foreground_hwnd", lambda hwnd: hwnd == 777)

    res = wait_for_app_window_and_focus("calculadora", launch_if_missing=True, timeout_s=2.0)
    assert res["ok"] is True
    assert res["focused"] is True
    assert res["verified_foreground"] is True
    assert res["launched"] is False
    assert res["hwnd"] == 777

    # Launch + bounded poll path (window appears on 3rd poll)
    poll_count = {"n": 0}
    launched_cmds: list[Any] = []

    def _poll_windows() -> list[dict[str, Any]]:
        poll_count["n"] += 1
        if poll_count["n"] >= 3:
            return [{"hwnd": 888, "title": "Calculator", "pid": 5555}]
        return []

    monkeypatch.setattr(wc_mod, "_enum_visible_windows", _poll_windows)
    monkeypatch.setattr(wc_mod, "_resolve_installed_app_launch_target", lambda _a: ("exe", r"C:\Windows\System32\calc.exe"))
    monkeypatch.setattr(wc_mod.subprocess, "Popen", lambda cmd, **_kw: launched_cmds.append(cmd) or SimpleNamespace(pid=5555))
    monkeypatch.setattr(wc_mod, "_focus_hwnd_win32", lambda hwnd: hwnd == 888)
    monkeypatch.setattr(wc_mod, "verify_foreground_hwnd", lambda hwnd: hwnd == 888)

    res2 = wait_for_app_window_and_focus("calculadora", launch_if_missing=True, timeout_s=2.0)
    assert res2["ok"] is True
    assert res2["launched"] is True
    assert res2["hwnd"] == 888
    assert launched_cmds == [[r"C:\Windows\System32\calc.exe"]]


def test_wait_for_app_window_and_focus_failure_and_cancel(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(wc_mod.time, "sleep", lambda _s: None)
    monkeypatch.setattr(wc_mod, "_enum_visible_windows", lambda: [{"hwnd": 777, "title": "Calculadora", "pid": 4321}])
    monkeypatch.setattr(wc_mod, "_focus_hwnd_win32", lambda _hwnd: True)
    monkeypatch.setattr(wc_mod, "verify_foreground_hwnd", lambda _hwnd: False)

    fail_res = wait_for_app_window_and_focus("calculadora", launch_if_missing=False, timeout_s=1.0)
    assert fail_res["ok"] is False
    assert fail_res["verified_foreground"] is False
    assert "foco" in fail_res["error"].lower()

    cancel_res = wait_for_app_window_and_focus("calculadora", cancel_check=lambda: True)
    assert cancel_res["ok"] is False
    assert cancel_res["cancelled"] is True


# ---------------------------------------------------------------------------
# 3. operate_desktop_app: Calculator happy paths, fallbacks, failures, STOP & takeover
# ---------------------------------------------------------------------------


def test_operate_desktop_app_calculator_spanish_and_english_uia_verified(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _patch_safe_desktop(monkeypatch)
    reg, _ = _build_tools(tmp_path)
    tool = reg.get("operate_desktop_app")
    assert tool is not None and tool.verifier is not None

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
            "hwnd": 1001,
            "pid": 2002,
            "cancelled": False,
            "error": "",
        },
    )
    monkeypatch.setattr(
        vis_mod,
        "invoke_uia_calculator_sequence",
        lambda hwnd, tokens, **_kw: {
            "ok": True,
            "method": "uia_invoke",
            "invoked_count": len(tokens) + 1,
            "display_raw": "La pantalla muestra 391",
            "display_value": "391",
            "error": "",
        },
    )

    out_es = tool.handler({"app": "calculadora", "action": "calculate", "expression": "17 por 23"})
    assert out_es["ok"] is True
    assert out_es["verified"] is True
    assert out_es["display_value"] == "391"
    assert out_es["verified_result"] == "391"
    assert out_es["verification_method"] == "uia_readback"
    assert "391" in out_es["summary_es"]
    ver_es = tool.verifier({}, out_es)
    assert ver_es.verified is True

    # English Calculator display readback
    monkeypatch.setattr(
        vis_mod,
        "invoke_uia_calculator_sequence",
        lambda hwnd, tokens, **_kw: {
            "ok": True,
            "method": "uia_invoke",
            "invoked_count": len(tokens) + 1,
            "display_raw": "Display is 391",
            "display_value": "391",
            "error": "",
        },
    )
    out_en = tool.handler({"app": "calculator", "goal": "Calculate 17 times 23"})
    assert out_en["ok"] is True and out_en["verified"] is True and out_en["display_value"] == "391"


def test_operate_desktop_app_calculator_keyboard_fallback_and_ocr_verification(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _patch_safe_desktop(monkeypatch)
    reg, _ = _build_tools(
        tmp_path,
        capture_fn=lambda **_kw: {
            "ok": True,
            "blocked": False,
            "window_title": "Calculadora",
            "ocr_text": "Estándar\n17 × 23 =\n391\nMC MR M+",
        },
    )
    tool = reg.get("operate_desktop_app")
    assert tool is not None and tool.verifier is not None

    sent_events: list[tuple[str, str]] = []
    monkeypatch.setattr(
        vis_mod,
        "wait_for_app_window_and_focus",
        lambda *_a, **_kw: {
            "ok": True,
            "focused": True,
            "verified_foreground": True,
            "launched": True,
            "app": "calculadora",
            "window": "Calculadora",
            "hwnd": 1002,
            "pid": 2003,
            "cancelled": False,
            "error": "",
        },
    )
    monkeypatch.setattr(vis_mod, "invoke_uia_calculator_sequence", lambda *_a, **_kw: {"ok": False, "error": "no uia"})
    monkeypatch.setattr(wc_mod, "verify_foreground_hwnd", lambda hwnd: hwnd == 1002)
    monkeypatch.setattr(vis_mod, "send_vk_combo", lambda k: sent_events.append(("vk", k)) or True)
    monkeypatch.setattr(vis_mod, "send_unicode_text", lambda t: sent_events.append(("text", t)) or len(t))
    monkeypatch.setattr(vis_mod, "read_uia_window_state", lambda *_a, **_kw: {"ok": False, "found": False, "text": ""})

    out = tool.handler({"app": "calculadora", "action": "calculate", "expression": "17 * 23"})
    assert out["ok"] is True
    assert out["verified"] is True
    assert out["method"] == "keyboard_verified"
    assert out["verification_method"] == "ocr_readback"
    assert out["verified_result"] == "391"
    assert sent_events == [("vk", "escape"), ("text", "17*23"), ("vk", "enter")]
    assert tool.verifier({}, out).verified is True


def test_operate_desktop_app_focus_failure_never_types_or_fakes_success(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _patch_safe_desktop(monkeypatch)
    reg, _ = _build_tools(tmp_path)
    tool = reg.get("operate_desktop_app")
    assert tool is not None and tool.verifier is not None

    typed: list[str] = []
    monkeypatch.setattr(
        vis_mod,
        "wait_for_app_window_and_focus",
        lambda *_a, **_kw: {
            "ok": False,
            "focused": False,
            "verified_foreground": False,
            "launched": False,
            "app": "calculadora",
            "window": "",
            "hwnd": 0,
            "pid": 0,
            "cancelled": False,
            "error": "No se pudo verificar foco.",
        },
    )
    monkeypatch.setattr(vis_mod, "send_unicode_text", lambda t: typed.append(t) or len(t))
    monkeypatch.setattr(vis_mod, "send_vk_combo", lambda k: typed.append(k) or True)

    out = tool.handler({"app": "calculadora", "action": "calculate", "expression": "17 * 23"})
    assert out["ok"] is False
    assert out["verified"] is False
    assert out["status"] == "focus_failed"
    assert out["error"]
    assert typed == []
    assert tool.verifier({}, out).verified is False


def test_operate_desktop_app_readback_mismatch_returns_unverified(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _patch_safe_desktop(monkeypatch)
    reg, _ = _build_tools(tmp_path)
    tool = reg.get("operate_desktop_app")
    assert tool is not None and tool.verifier is not None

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
            "hwnd": 1003,
            "pid": 2004,
            "cancelled": False,
            "error": "",
        },
    )
    monkeypatch.setattr(
        vis_mod,
        "invoke_uia_calculator_sequence",
        lambda *_a, **_kw: {
            "ok": True,
            "method": "uia_invoke",
            "display_raw": "La pantalla muestra 999",
            "display_value": "999",
            "error": "",
        },
    )

    out = tool.handler({"app": "calculadora", "action": "calculate", "expression": "17 * 23"})
    assert out["ok"] is False
    assert out["verified"] is False
    assert out["status"] == "verification_failed"
    assert out["display_value"] == "999"
    assert out["expected_value"] == "391"
    assert "discrepancia" in out["error"].lower()
    assert tool.verifier({}, out).verified is False


def test_operate_desktop_app_stop_and_human_takeover_abort(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _patch_safe_desktop(monkeypatch)
    cancel_tok = CancellationToken()
    reg, _ = _build_tools(tmp_path, cancel_token=cancel_tok)
    tool = reg.get("operate_desktop_app")
    assert tool is not None and tool.verifier is not None

    # 1) Visual safety STOP event active
    trigger_visual_safety_stop()
    try:
        out_stop = tool.handler({"app": "calculadora", "action": "calculate", "expression": "17 * 23"})
        assert out_stop["ok"] is False
        assert out_stop["verified"] is False
        assert out_stop["status"] == "cancelled"
        assert out_stop["aborted_by"] == "stop"
        assert tool.verifier({}, out_stop).verified is False
    finally:
        clear_visual_safety_stop()

    # 2) Runtime CancellationToken cancelled
    cancel_tok.cancel()
    out_tok = tool.handler({"app": "calculadora", "action": "calculate", "expression": "17 * 23"})
    assert out_tok["ok"] is False and out_tok["verified"] is False and out_tok["status"] == "cancelled"

    # 3) Human mouse takeover abort
    reg2, _ = _build_tools(tmp_path, cancel_token=CancellationToken())
    tool2 = reg2.get("operate_desktop_app")
    assert tool2 is not None
    released: list[bool] = []
    monkeypatch.setattr(vis_mod, "_detect_physical_mouse_takeover", lambda *_a, **_kw: True)
    monkeypatch.setattr(vis_mod, "release_all_held_inputs", lambda: released.append(True) or {"ok": True})

    out_human = tool2.handler({"app": "calculadora", "action": "calculate", "expression": "17 * 23"})
    assert out_human["ok"] is False
    assert out_human["verified"] is False
    assert out_human["status"] == "paused_human_takeover"
    assert out_human["human_takeover"] is True
    assert released


def test_operate_desktop_app_permission_denied_and_general_notepad_verify(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _patch_safe_desktop(monkeypatch)
    perms = PersistentPermissionManager(tmp_path / "perms.json")
    perms.set_resource_permission("keyboard_mouse", False)
    reg_denied, _ = _build_tools(tmp_path, persistent_permissions=perms)
    tool_denied = reg_denied.get("operate_desktop_app")
    assert tool_denied is not None
    res_denied = tool_denied.handler({"app": "calculadora", "action": "calculate", "expression": "2 + 2"})
    assert res_denied["ok"] is False
    assert res_denied["verified"] is False
    assert res_denied["status"] == "blocked_by_permission"
    assert res_denied["permission_denied"] is True

    # General app (Notepad) type_text + UIA readback verification
    reg_ok, _ = _build_tools(tmp_path)
    tool_ok = reg_ok.get("operate_desktop_app")
    assert tool_ok is not None
    monkeypatch.setattr(
        vis_mod,
        "wait_for_app_window_and_focus",
        lambda *_a, **_kw: {
            "ok": True,
            "focused": True,
            "verified_foreground": True,
            "launched": False,
            "app": "bloc de notas",
            "window": "Sin título: Bloc de notas",
            "hwnd": 2001,
            "pid": 3001,
            "cancelled": False,
            "error": "",
        },
    )
    monkeypatch.setattr(wc_mod, "verify_foreground_hwnd", lambda hwnd: hwnd == 2001)
    monkeypatch.setattr(vis_mod, "send_unicode_text", lambda txt: len(txt))
    monkeypatch.setattr(
        vis_mod,
        "read_uia_window_state",
        lambda *_a, **_kw: {"ok": True, "found": True, "text": "Hola NOVA verificado", "display_raw": "Hola NOVA verificado"},
    )
    res_np = tool_ok.handler({"app": "bloc de notas", "action": "type_text", "text": "Hola NOVA verificado"})
    assert res_np["ok"] is True
    assert res_np["verified"] is True
    assert res_np["verified_result"] == "Hola NOVA verificado"


# ---------------------------------------------------------------------------
# 4. analyze_screen_and_uia: structured regions, privacy & screen_consent
# ---------------------------------------------------------------------------


def test_analyze_screen_and_uia_regions_and_screen_consent_gating(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    consent = ScreenShareConsent()
    fake_router = SimpleNamespace(screen_consent=consent)
    reg, _ = _build_tools(tmp_path, decision_router=fake_router)
    tool = reg.get("analyze_screen_and_uia")
    assert tool is not None and tool.verifier is not None

    monkeypatch.setattr(
        vis_mod,
        "inspect_window_uia_tree",
        lambda *_a, **_kw: {
            "found": True,
            "window_title": "NOVA Agent v2.0",
            "controls": [
                {
                    "name": "STOP",
                    "automation_id": "btnStopTop",
                    "control_type": "ControlType.Button",
                    "rect": {"x": 1750, "y": 14, "w": 110, "h": 36},
                },
                {
                    "name": "Contraseña",
                    "automation_id": "txtPassword",
                    "control_type": "ControlType.Edit",
                    "rect": {"x": 800, "y": 500, "w": 240, "h": 34},
                },
                {
                    "name": "Enviar",
                    "automation_id": "btnSend",
                    "control_type": "ControlType.Button",
                    "rect": {"x": 120, "y": 960, "w": 120, "h": 40},
                },
            ],
        },
    )

    # Without screen_consent granted: local UIA + OCR returned, NO screenshot_b64 exposed!
    out_no_consent = tool.handler(
        {
            "with_ocr": True,
            "question": "¿Qué texto aparece en el botón rojo de la parte superior?",
        }
    )
    assert out_no_consent["ok"] is True
    assert out_no_consent["window_title"] == "NOVA Agent v2.0"
    assert "STOP" in out_no_consent["ocr_text"]
    assert out_no_consent["screen_consent_active"] is False
    assert out_no_consent["screenshot_included"] is False
    assert out_no_consent["screenshot_b64"] == ""
    assert out_no_consent["screenshot_reason"] == "screen_consent_inactive"
    assert out_no_consent["capture_meta"]["ok"] is True
    assert out_no_consent["uia"]["found"] is True

    els = out_no_consent["uia_elements"]
    assert len(els) == 3
    stop_btn = els[0]
    assert stop_btn["name"] == "STOP"
    assert stop_btn["role"] == "Button"
    assert stop_btn["v_region"] == "top"
    assert stop_btn["h_region"] == "right"
    assert stop_btn["region"] == "top-right"
    assert stop_btn["is_interactive"] is True

    pw_el = els[1]
    assert pw_el["is_password"] is True
    assert pw_el["name"] == "[campo sensible oculto]"
    assert pw_el["v_region"] == "middle"

    send_btn = els[2]
    assert send_btn["v_region"] == "bottom"
    assert send_btn["h_region"] == "left"
    assert send_btn["region"] == "bottom-left"

    # With screen_consent granted: screenshot_b64 included, valid JPEG, password rect masked
    consent.grant()
    out_with_consent = tool.handler({"with_ocr": True, "question": "¿Qué dice el botón rojo arriba?"})
    assert out_with_consent["ok"] is True
    assert out_with_consent["screen_consent_active"] is True
    assert out_with_consent["screenshot_included"] is True
    assert out_with_consent["screenshot_mime"] == "image/jpeg"
    assert out_with_consent["screenshot_bytes"] > 0
    decoded = base64.b64decode(out_with_consent["screenshot_b64"])
    assert decoded[:2] == b"\xff\xd8"
    ver = tool.verifier({}, out_with_consent)
    assert ver.verified is True
    assert ver.evidence["screenshot_included"] is True


def test_analyze_screen_and_uia_respects_screen_permission_and_blocked_capture(tmp_path: Path) -> None:
    perms = PersistentPermissionManager(tmp_path / "perms.json")
    perms.set_resource_permission("screen", False)
    reg, _ = _build_tools(tmp_path, persistent_permissions=perms)
    tool = reg.get("analyze_screen_and_uia")
    assert tool is not None and tool.verifier is not None

    out_denied = tool.handler({"with_ocr": True})
    assert out_denied["ok"] is False
    assert out_denied["blocked"] is True
    assert out_denied["screenshot_b64"] == ""
    assert tool.verifier({}, out_denied).verified is False

    # Excluded window blocked by capture_service
    reg_excl, _ = _build_tools(
        tmp_path,
        capture_fn=lambda **_kw: {"ok": False, "blocked": True, "reason": "Ventana excluida: KeePass"},
    )
    tool_excl = reg_excl.get("analyze_screen_and_uia")
    assert tool_excl is not None and tool_excl.verifier is not None
    out_excl = tool_excl.handler({"with_ocr": True})
    assert out_excl["ok"] is False and out_excl["blocked"] is True and out_excl["screenshot_b64"] == ""
    assert tool_excl.verifier({}, out_excl).verified is False


def test_isolated_runtime_registers_v101_tools(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_safe_desktop(monkeypatch)
    repo_root = Path(__file__).resolve().parents[2]
    shutil.copytree(repo_root / "configs", tmp_path / "configs")
    rt = build_runtime(tmp_path, offline=True)
    try:
        op_spec = rt.registry.get_spec("operate_desktop_app")
        an_spec = rt.registry.get_spec("analyze_screen_and_uia")
        assert op_spec is not None
        assert "expression" in op_spec.parameters_schema
        assert an_spec is not None
        assert "question" in an_spec.parameters_schema

        # Verify real runtime cancel_token is NOT falsely cancelled on normal operation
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
                "hwnd": 3001,
                "pid": 4001,
                "cancelled": False,
                "error": "",
            },
        )
        monkeypatch.setattr(
            vis_mod,
            "invoke_uia_calculator_sequence",
            lambda *_a, **_kw: {
                "ok": True,
                "method": "uia_invoke",
                "display_raw": "La pantalla muestra 391",
                "display_value": "391",
                "error": "",
            },
        )
        op_tool = rt.registry.get("operate_desktop_app")
        assert op_tool is not None
        ok_res = op_tool.handler({"app": "calculadora", "action": "calculate", "expression": "17 * 23"})
        assert ok_res["ok"] is True and ok_res["verified"] is True and ok_res["verified_result"] == "391"

        rt.cancel_token.cancel()
        canc_res = op_tool.handler({"app": "calculadora", "action": "calculate", "expression": "17 * 23"})
        assert canc_res["ok"] is False and canc_res["verified"] is False and canc_res["status"] == "cancelled"
    finally:
        rt.shutdown()
