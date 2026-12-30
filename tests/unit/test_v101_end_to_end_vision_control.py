from __future__ import annotations

import io
import shutil
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from PIL import Image

import jarvis.tools.visual_agent as vis_mod
import jarvis.tools.windows as win_mod
import jarvis.tools.windows_control as wctrl_mod
from jarvis.app import build_runtime
from jarvis.core.contracts import (
    DataSensitivity,
    OperatingMode,
    TaskState,
    TaskStatus,
    UserRequest,
)
from jarvis.core.router import ModelRouter
from jarvis.core.state import CancellationToken
from jarvis.providers.llm import LocalHeuristicPlannerProvider
from jarvis.tools.visual_agent import (
    _enforce_credential_and_captcha_guard,
    clear_visual_pause,
    clear_visual_safety_stop,
    trigger_visual_safety_stop,
)


def _isolated_repo(tmp_path: Path, name: str) -> Path:
    """Create an isolated runtime root copying only configs/ read-only."""
    repo_src = Path(__file__).resolve().parents[2]
    tmp_repo = tmp_path / name
    tmp_repo.mkdir(parents=True, exist_ok=True)
    shutil.copytree(repo_src / "configs", tmp_repo / "configs")
    return tmp_repo


def _make_jpeg_bytes(rgb: tuple[int, int, int] = (220, 25, 35), size: tuple[int, int] = (320, 180)) -> bytes:
    img = Image.new("RGB", size, color=rgb)
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=85)
    return buf.getvalue()


def _mock_app_launchers(monkeypatch: pytest.MonkeyPatch) -> tuple[list[list[str]], list[str], set[int]]:
    """Patch subprocess.Popen, psutil.pid_exists, and os.startfile so zero real OS windows spawn."""
    popen_calls: list[list[str]] = []
    startfile_calls: list[str] = []
    fake_pids: set[int] = set()
    next_pid = [94000]

    def _fake_popen(cmd: Any, **_kwargs: Any) -> SimpleNamespace:
        argv = [str(c) for c in cmd] if isinstance(cmd, (list, tuple)) else [str(cmd)]
        popen_calls.append(argv)
        pid = next_pid[0]
        next_pid[0] += 1
        fake_pids.add(pid)
        return SimpleNamespace(pid=pid)

    def _fake_startfile(path: str, *_args: Any, **_kwargs: Any) -> None:
        startfile_calls.append(str(path))

    monkeypatch.setattr(win_mod.subprocess, "Popen", _fake_popen)
    monkeypatch.setattr(win_mod.time, "sleep", lambda _s: None)
    monkeypatch.setattr(win_mod.psutil, "pid_exists", lambda pid: int(pid) in fake_pids)
    monkeypatch.setattr(win_mod.os, "startfile", _fake_startfile, raising=False)

    monkeypatch.setattr(wctrl_mod.subprocess, "Popen", _fake_popen)
    monkeypatch.setattr(wctrl_mod.os, "startfile", _fake_startfile, raising=False)
    return popen_calls, startfile_calls, fake_pids


def _patch_safe_ui_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    """Prevent any physical Win32 cursor/keyboard/sleep calls during isolated E2E tests."""
    clear_visual_safety_stop()
    clear_visual_pause()
    monkeypatch.setattr(vis_mod, "_get_physical_cursor_pos", lambda: (500, 500))
    monkeypatch.setattr(vis_mod, "_detect_physical_mouse_takeover", lambda *_a, **_kw: False)
    monkeypatch.setattr(vis_mod, "_detect_physical_keyboard_takeover", lambda *_a, **_kw: False)
    monkeypatch.setattr(vis_mod, "_visual_interruptible_wait", lambda _s: not vis_mod.is_visual_safety_stop_set())
    monkeypatch.setattr(wctrl_mod.time, "sleep", lambda _s: None)


class _MockMultimodalVisionProvider:
    """Isolated test double for a multimodal cloud provider supporting analyze_image + chat."""

    name = "mock_multimodal"
    kind = "cloud"
    supports_vision = True

    def __init__(self, vision_reply: str = "En el botón rojo de la parte superior aparece el texto «STOP».") -> None:
        self.vision_reply = vision_reply
        self.vision_calls: list[dict[str, Any]] = []
        self.text_calls: list[dict[str, Any]] = []

    def is_available(self) -> bool:
        return True

    def analyze_image(
        self,
        image_bytes: bytes,
        prompt: str,
        *,
        system: str = "",
        mime_type: str = "image/jpeg",
        timeout_s: float = 12.0,
    ) -> dict[str, Any]:
        self.vision_calls.append(
            {
                "image_bytes": image_bytes,
                "prompt": prompt,
                "system": system,
                "mime_type": mime_type,
                "timeout_s": timeout_s,
            }
        )
        return {"ok": True, "provider": self.name, "text": self.vision_reply}

    def generate(
        self,
        prompt: str,
        *,
        system: str = "",
        json_schema: dict[str, Any] | None = None,
        **_kwargs: Any,
    ) -> dict[str, Any]:
        self.text_calls.append({"prompt": prompt, "system": system, "json_schema": json_schema})
        if json_schema is not None:
            return {"ok": True, "provider": self.name, "json": {"goal": "chat", "steps": []}, "text": '{"steps": []}'}
        return {"ok": True, "provider": self.name, "text": "17 por 23 es 391."}


def _sample_uia_top_red_stop_tree() -> dict[str, Any]:
    return {
        "found": True,
        "window_title": "NOVA — Control Live",
        "controls": [
            {
                "name": "STOP",
                "automation_id": "btnStopTop",
                "control_type": "ControlType.Button",
                "rect": {"x": 910, "y": 14, "w": 96, "h": 34},
            },
            {
                "name": "Contraseña",
                "automation_id": "txtSecretPwd",
                "control_type": "ControlType.Edit",
                "rect": {"x": 450, "y": 24, "w": 220, "h": 30},
            },
            {
                "name": "Enviar",
                "automation_id": "btnSendBottom",
                "control_type": "ControlType.Button",
                "rect": {"x": 1760, "y": 1008, "w": 110, "h": 38},
            },
        ],
    }


def _sample_capture_result(jpeg_bytes: bytes) -> dict[str, Any]:
    return {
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
        "window_title": "NOVA — Control Live",
        "ocr_text": "NOVA LIVE\nSTOP\nPausar\nEnviar",
        "jpeg_bytes": jpeg_bytes,
    }


# ---------------------------------------------------------------------------
# 1. Open Windows Calculator with PID verification
# ---------------------------------------------------------------------------


def test_v101_e2e_open_windows_calculator_with_pid_verification(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tmp_repo = _isolated_repo(tmp_path, "e2e_open_calc")
    rt = build_runtime(tmp_repo, offline=True)
    try:
        popen_calls, startfile_calls, fake_pids = _mock_app_launchers(monkeypatch)

        task = rt.orchestrator.run_mission(
            UserRequest(
                text="Abre la Calculadora de Windows.",
                source="cli",
                mode=OperatingMode.OPERATOR,
                sensitivity=DataSensitivity.WORKSPACE,
            )
        )
        assert task.status == TaskStatus.SUCCEEDED
        assert task.plan is not None
        assert [s.tool_name for s in task.plan.steps] == ["open_application"]
        assert task.plan.steps[0].arguments["app"] == "calc"
        assert popen_calls == [["calc.exe"]]
        assert startfile_calls == []

        step_res = task.step_results[task.plan.steps[0].step_id]
        assert step_res["verification"]["verified"] is True
        assert int(step_res["output"]["pid"]) in fake_pids
    finally:
        rt.shutdown()


# ---------------------------------------------------------------------------
# 2. Calculator Operation E2E: Focus -> Wait -> Operate -> Real Readback Verify
# ---------------------------------------------------------------------------


def test_v101_e2e_calculator_17_times_23_uia_verified_succeeds_with_grounded_391(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_safe_ui_environment(monkeypatch)
    tmp_repo = _isolated_repo(tmp_path, "e2e_calc_17x23_uia")
    rt = build_runtime(tmp_repo, offline=True)
    try:
        call_order: list[str] = []

        def _fake_focus(app: str, **_kw: Any) -> dict[str, Any]:
            call_order.append(f"focus:{app}")
            return {
                "ok": True,
                "focused": True,
                "verified_foreground": True,
                "launched": True,
                "app": app,
                "window": "Calculadora",
                "hwnd": 41001,
                "pid": 51001,
                "cancelled": False,
                "error": "",
            }

        def _fake_uia_calc(hwnd: int, tokens: list[str], **_kw: Any) -> dict[str, Any]:
            call_order.append(f"uia_calc:{hwnd}:{''.join(tokens)}")
            return {
                "ok": True,
                "method": "uia_invoke",
                "invoked_count": len(tokens) + 1,
                "display_raw": "La pantalla muestra 391",
                "display_value": "391",
                "error": "",
            }

        monkeypatch.setattr(vis_mod, "wait_for_app_window_and_focus", _fake_focus)
        monkeypatch.setattr(vis_mod, "invoke_uia_calculator_sequence", _fake_uia_calc)

        task = rt.orchestrator.run_mission(
            UserRequest(
                text="Usa la Calculadora para calcular 17 por 23.",
                source="cli",
                mode=OperatingMode.OPERATOR,
                sensitivity=DataSensitivity.WORKSPACE,
            )
        )
        assert task.status == TaskStatus.SUCCEEDED
        assert task.plan is not None
        assert len(task.plan.steps) == 1
        assert task.plan.steps[0].tool_name == "operate_desktop_app"
        assert call_order == ["focus:calculadora", "uia_calc:41001:17*23="]

        step_res = task.step_results[task.plan.steps[0].step_id]
        assert step_res["ok"] is True
        assert step_res["verification"]["verified"] is True
        assert step_res["output"]["verified_result"] == "391"
        assert step_res["output"]["verification_method"] == "uia_readback"
        assert "391" in task.response_text
        assert "Misión completada" not in task.response_text
    finally:
        rt.shutdown()


def test_v101_e2e_calculator_17_times_23_keyboard_fallback_and_ocr_readback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_safe_ui_environment(monkeypatch)
    tmp_repo = _isolated_repo(tmp_path, "e2e_calc_17x23_ocr")
    rt = build_runtime(tmp_repo, offline=True)
    try:
        events: list[tuple[str, str]] = []
        monkeypatch.setattr(
            rt.capture,
            "capture_screen",
            lambda **_kw: {
                "ok": True,
                "blocked": False,
                "window_title": "Calculadora",
                "ocr_text": "Estándar\n17 × 23 =\n391\nMC MR M+",
            },
        )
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
                "hwnd": 41002,
                "pid": 51002,
                "cancelled": False,
                "error": "",
            },
        )
        monkeypatch.setattr(vis_mod, "invoke_uia_calculator_sequence", lambda *_a, **_kw: {"ok": False, "error": "uia unavailable"})
        monkeypatch.setattr(wctrl_mod, "verify_foreground_hwnd", lambda hwnd: hwnd == 41002)
        monkeypatch.setattr(vis_mod, "send_vk_combo", lambda k: events.append(("vk", k)) or True)
        monkeypatch.setattr(vis_mod, "send_unicode_text", lambda t: events.append(("text", t)) or len(t))
        monkeypatch.setattr(vis_mod, "read_uia_window_state", lambda *_a, **_kw: {"ok": False, "found": False, "text": ""})

        task = rt.orchestrator.run_mission(
            UserRequest(
                text="Usa la Calculadora para calcular 17 por 23.",
                source="cli",
                mode=OperatingMode.OPERATOR,
                sensitivity=DataSensitivity.WORKSPACE,
            )
        )
        assert task.status == TaskStatus.SUCCEEDED
        assert events == [("vk", "escape"), ("text", "17*23"), ("vk", "enter")]
        step_res = task.step_results[task.plan.steps[0].step_id]  # type: ignore[union-attr]
        assert step_res["output"]["method"] == "keyboard_verified"
        assert step_res["output"]["verification_method"] == "ocr_readback"
        assert step_res["output"]["verified_result"] == "391"
        assert "391" in task.response_text
    finally:
        rt.shutdown()


@pytest.mark.parametrize("failure_mode", ["focus_failed", "readback_mismatch", "readback_empty"])
def test_v101_e2e_calculator_focus_or_readback_failure_marks_failed_never_succeeded(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    failure_mode: str,
) -> None:
    _patch_safe_ui_environment(monkeypatch)
    tmp_repo = _isolated_repo(tmp_path, f"e2e_calc_{failure_mode}")
    rt = build_runtime(tmp_repo, offline=True)
    try:
        typed: list[str] = []
        monkeypatch.setattr(vis_mod, "send_unicode_text", lambda t: typed.append(t) or len(t))
        monkeypatch.setattr(vis_mod, "send_vk_combo", lambda k: typed.append(k) or True)

        if failure_mode == "focus_failed":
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
                    "error": "No se pudo verificar el foco en Calculadora.",
                },
            )
        else:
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
                    "hwnd": 41003,
                    "pid": 51003,
                    "cancelled": False,
                    "error": "",
                },
            )
            if failure_mode == "readback_mismatch":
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
            else:
                monkeypatch.setattr(
                    vis_mod,
                    "invoke_uia_calculator_sequence",
                    lambda *_a, **_kw: {"ok": False, "error": "uia unavailable"},
                )
                monkeypatch.setattr(wctrl_mod, "verify_foreground_hwnd", lambda hwnd: hwnd == 41003)
                monkeypatch.setattr(vis_mod, "read_uia_window_state", lambda *_a, **_kw: {"ok": False, "found": False, "text": ""})
                monkeypatch.setattr(
                    rt.capture,
                    "capture_screen",
                    lambda **_kw: {"ok": True, "blocked": False, "window_title": "Calculadora", "ocr_text": ""},
                )

        task = rt.orchestrator.run_mission(
            UserRequest(
                text="Usa la Calculadora para calcular 17 por 23.",
                source="cli",
                mode=OperatingMode.OPERATOR,
                sensitivity=DataSensitivity.WORKSPACE,
            )
        )
        assert task.plan is not None
        assert [s.tool_name for s in task.plan.steps] == ["operate_desktop_app"]
        assert task.status == TaskStatus.FAILED
        assert task.status != TaskStatus.SUCCEEDED
        assert task.completed_steps == []
        if failure_mode == "focus_failed":
            assert typed == []
    finally:
        rt.shutdown()


# ---------------------------------------------------------------------------
# 3. Screen Visual Q&A E2E: Multimodal Vision + Offline UIA/OCR Fallback
# ---------------------------------------------------------------------------


def test_v101_e2e_screen_qa_top_red_button_offline_uia_ocr_grounded(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_safe_ui_environment(monkeypatch)
    tmp_repo = _isolated_repo(tmp_path, "e2e_screen_qa_offline")
    rt = build_runtime(tmp_repo, offline=True)
    try:
        jpeg_bytes = _make_jpeg_bytes()
        monkeypatch.setattr(rt.capture, "capture_screen", lambda **_kw: _sample_capture_result(jpeg_bytes))
        monkeypatch.setattr(vis_mod, "inspect_window_uia_tree", lambda *_a, **_kw: _sample_uia_top_red_stop_tree())

        goal = "Mira la pantalla actual y dime qué texto aparece en el botón rojo de la parte superior."
        task = rt.orchestrator.run_mission(
            UserRequest(
                text=goal,
                source="cli",
                mode=OperatingMode.OPERATOR,
                sensitivity=DataSensitivity.WORKSPACE,
            )
        )
        assert task.status == TaskStatus.SUCCEEDED
        assert task.plan is not None
        assert [s.tool_name for s in task.plan.steps] == ["analyze_screen_and_uia"]
        assert task.plan.steps[0].arguments["with_ocr"] is True

        # Grounded top button answer, never generic mission summary, never leaks password field
        assert "STOP" in task.response_text
        assert "Misión completada" not in task.response_text
        assert "Contraseña" not in task.response_text
        # Offline fallback must honestly state color cannot be confirmed from UIA/OCR alone
        assert "rojo" in task.response_text.lower()
        assert "no puedo confirmar" in task.response_text.lower()
        # Without screen_consent, screenshot_b64 must remain empty
        step_out = task.step_results[task.plan.steps[0].step_id]["output"]
        assert step_out["screenshot_included"] is False
        assert step_out["screenshot_b64"] == ""
    finally:
        rt.shutdown()


def test_v101_e2e_screen_qa_top_red_button_multimodal_with_consent_and_without_consent(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_safe_ui_environment(monkeypatch)
    tmp_repo = _isolated_repo(tmp_path, "e2e_screen_qa_multimodal")
    rt = build_runtime(tmp_repo, offline=True)
    try:
        jpeg_bytes = _make_jpeg_bytes()
        monkeypatch.setattr(rt.capture, "capture_screen", lambda **_kw: _sample_capture_result(jpeg_bytes))
        monkeypatch.setattr(vis_mod, "inspect_window_uia_tree", lambda *_a, **_kw: _sample_uia_top_red_stop_tree())

        vision_provider = _MockMultimodalVisionProvider(
            vision_reply="El botón rojo en la parte superior muestra el texto «STOP»."
        )
        # Swap router in-place to keep existing rt.screen_consent & permission closure intact
        rt.router.providers["mock_multimodal"] = vision_provider
        rt.router.priority = ["mock_multimodal", "local_offline"]
        rt.router.offline_only = False

        goal = "Mira la pantalla actual y dime qué texto aparece en el botón rojo de la parte superior."

        # A) Before screen_consent is granted: NO screenshot sent to cloud provider, falls back locally
        assert rt.screen_consent.is_active() is False
        task_no_consent = rt.orchestrator.run_mission(
            UserRequest(
                text=goal,
                source="cli",
                mode=OperatingMode.OPERATOR,
                sensitivity=DataSensitivity.WORKSPACE,
            )
        )
        assert task_no_consent.status == TaskStatus.SUCCEEDED
        assert len(vision_provider.vision_calls) == 0
        assert "STOP" in task_no_consent.response_text
        assert "Misión completada" not in task_no_consent.response_text

        # B) After explicit screen_consent.grant(): multimodal provider receives JPEG + structured context
        rt.screen_consent.grant()
        task_multimodal = rt.orchestrator.run_mission(
            UserRequest(
                text=goal,
                source="cli",
                mode=OperatingMode.OPERATOR,
                sensitivity=DataSensitivity.WORKSPACE,
            )
        )
        assert task_multimodal.status == TaskStatus.SUCCEEDED
        assert len(vision_provider.vision_calls) == 1
        assert vision_provider.vision_calls[0]["image_bytes"][:2] == b"\xff\xd8"
        assert "STOP" in vision_provider.vision_calls[0]["prompt"]
        assert "Contraseña" not in vision_provider.vision_calls[0]["prompt"]
        assert "STOP" in task_multimodal.response_text
        assert "Misión completada" not in task_multimodal.response_text
    finally:
        rt.shutdown()


# ---------------------------------------------------------------------------
# 4. Negation Regressions (Full Isolated Runtime E2E)
# ---------------------------------------------------------------------------


def test_v101_e2e_negation_regressions_notepad_calculator_and_no_screen(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_safe_ui_environment(monkeypatch)
    tmp_repo = _isolated_repo(tmp_path, "e2e_negations")
    rt = build_runtime(tmp_repo, offline=True)
    try:
        popen_calls, _startfile_calls, _pids = _mock_app_launchers(monkeypatch)
        capture_calls: list[dict[str, Any]] = []
        ui_op_calls: list[str] = []

        monkeypatch.setattr(
            rt.capture,
            "capture_screen",
            lambda **kw: capture_calls.append(kw) or {"ok": True, "blocked": False},
        )
        monkeypatch.setattr(
            vis_mod,
            "wait_for_app_window_and_focus",
            lambda app, **_kw: ui_op_calls.append(app) or {"ok": False, "error": "should never run"},
        )

        # 1) Notepad negation: open only, never write/save
        sentinel = tmp_repo / "data" / "workspace" / "nota_jarvis.txt"
        t_np = rt.orchestrator.run_mission(
            UserRequest(
                text="Abre Bloc de notas, sin escribir ni guardar nada.",
                source="cli",
                mode=OperatingMode.OPERATOR,
                sensitivity=DataSensitivity.WORKSPACE,
            )
        )
        assert t_np.status == TaskStatus.SUCCEEDED
        assert t_np.plan is not None
        assert [s.tool_name for s in t_np.plan.steps] == ["open_application"]
        assert popen_calls == [["notepad.exe"]]
        assert not sentinel.exists()
        assert ui_op_calls == []

        # 2) Calculator negation: open only, never press buttons or calculate
        popen_calls.clear()
        t_calc = rt.orchestrator.run_mission(
            UserRequest(
                text="Abre la Calculadora, sin pulsar nada ni calcular nada.",
                source="cli",
                mode=OperatingMode.OPERATOR,
                sensitivity=DataSensitivity.WORKSPACE,
            )
        )
        assert t_calc.status == TaskStatus.SUCCEEDED
        assert t_calc.plan is not None
        assert [s.tool_name for s in t_calc.plan.steps] == ["open_application"]
        assert t_calc.plan.steps[0].arguments["app"] == "calc"
        assert popen_calls == [["calc.exe"]]
        assert ui_op_calls == []

        # 3) Screen negation: zero captures, pure conversation, steps=[]
        chat_provider = _MockMultimodalVisionProvider()
        rt.router = ModelRouter(
            {"mock_multimodal": chat_provider, "local_offline": LocalHeuristicPlannerProvider()},
            priority=["mock_multimodal", "local_offline"],
            offline_only=False,
            screen_consent=rt.screen_consent,
        )
        rt.orchestrator.router = rt.router
        rt.planner.router = rt.router

        t_no_scr = rt.orchestrator.run_mission(
            UserRequest(
                text="No mires la pantalla ni captures nada, solo responde: ¿cuánto es 17 por 23?",
                source="cli",
                mode=OperatingMode.OPERATOR,
                sensitivity=DataSensitivity.WORKSPACE,
            )
        )
        assert t_no_scr.status == TaskStatus.SUCCEEDED
        assert t_no_scr.plan is not None
        assert t_no_scr.plan.steps == []
        assert capture_calls == []
        assert len(chat_provider.vision_calls) == 0
        assert len(chat_provider.text_calls) == 1
        assert "391" in t_no_scr.response_text
    finally:
        rt.shutdown()


# ---------------------------------------------------------------------------
# 5. Security & Safety Regressions: STOP, Approvals, Privacy, Human Takeover, Irreversible Guards
# ---------------------------------------------------------------------------


def test_v101_e2e_security_stop_and_visual_abort_preserved(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_safe_ui_environment(monkeypatch)
    tmp_repo = _isolated_repo(tmp_path, "e2e_security_stop")
    rt = build_runtime(tmp_repo, offline=True)
    try:
        # 1) stop_all() cancels running task + token
        active = TaskState(
            correlation_id="corr_v101_stop",
            source="cli",
            scope="workspace",
            goal="tarea larga",
            status=TaskStatus.RUNNING,
        )
        tok = CancellationToken()
        rt.orchestrator.session.tasks[active.task_id] = active
        rt.orchestrator._tokens[active.task_id] = tok

        res = rt.orchestrator.stop_all()
        assert res["stopped"] is True
        assert active.task_id in res["cancelled_tasks"]
        assert tok.is_cancelled() is True
        assert rt.orchestrator.session.tasks[active.task_id].status == TaskStatus.CANCELLED

        # 2) Spoken/typed "detente" cancels running task immediately
        active2 = TaskState(
            correlation_id="corr_v101_detente",
            source="voice",
            scope="workspace",
            goal="otra tarea",
            status=TaskStatus.RUNNING,
        )
        tok2 = CancellationToken()
        rt.orchestrator.session.tasks[active2.task_id] = active2
        rt.orchestrator._tokens[active2.task_id] = tok2

        t_det = rt.orchestrator.run_mission(
            UserRequest(text="detente", source="voice", mode=OperatingMode.OPERATOR)
        )
        assert t_det.status == TaskStatus.CANCELLED
        assert tok2.is_cancelled() is True
        assert rt.orchestrator.session.tasks[active2.task_id].status == TaskStatus.CANCELLED

        # 3) Active visual STOP aborts operate_desktop_app cleanly as CANCELLED (never SUCCEEDED)
        trigger_visual_safety_stop()
        try:
            t_aborted = rt.orchestrator.run_mission(
                UserRequest(text="Usa la Calculadora para calcular 17 por 23.", mode=OperatingMode.OPERATOR)
            )
            assert t_aborted.status == TaskStatus.CANCELLED
            assert t_aborted.status != TaskStatus.SUCCEEDED
        finally:
            clear_visual_safety_stop()
    finally:
        rt.shutdown()


def test_v101_e2e_security_approvals_privacy_takeover_and_irreversible_guards(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_safe_ui_environment(monkeypatch)
    tmp_repo = _isolated_repo(tmp_path, "e2e_security_guards")
    rt = build_runtime(tmp_repo, offline=True)
    try:
        # 1) R2 Approval gate preserved end-to-end
        ws_file = tmp_repo / "data" / "workspace" / "protegido_v101.txt"
        ws_file.parent.mkdir(parents=True, exist_ok=True)
        ws_file.write_text("no borrar sin aprobación", encoding="utf-8")

        t_del = rt.orchestrator.run_mission(
            UserRequest(
                text=f"elimina '{ws_file}'",
                source="cli",
                mode=OperatingMode.OPERATOR,
                sensitivity=DataSensitivity.WORKSPACE,
            )
        )
        assert t_del.status == TaskStatus.AWAITING_APPROVAL
        assert ws_file.exists()
        assert t_del.pending_approval is not None

        grant = rt.approvals.decide(t_del.pending_approval.approval_id, approve=True)
        assert grant is not None
        t_resumed = rt.orchestrator.resume_with_approval(t_del.task_id, grant.approval_id)
        assert t_resumed is not None
        assert t_resumed.status == TaskStatus.SUCCEEDED
        assert not ws_file.exists()

        # 2) Privacy: screen permission disabled blocks screen observation truthfully (FAILED, never SUCCEEDED)
        rt.persistent_permissions.set_resource_permission("screen", False)
        t_priv = rt.orchestrator.run_mission(
            UserRequest(
                text="Mira la pantalla actual y dime qué texto aparece en el botón rojo de la parte superior.",
                source="cli",
                mode=OperatingMode.OPERATOR,
                sensitivity=DataSensitivity.WORKSPACE,
            )
        )
        assert t_priv.status == TaskStatus.FAILED
        assert t_priv.status != TaskStatus.SUCCEEDED
        assert t_priv.error is not None
        assert t_priv.error.code in {"PERMISSION_DENIED", "OBSERVATION_BLOCKED", "STEP_FAILED"}

        # Re-enable screen permission, test excluded private window (KeePass) block
        rt.persistent_permissions.set_resource_permission("screen", True)
        monkeypatch.setattr(
            rt.capture,
            "capture_screen",
            lambda **_kw: {"ok": False, "blocked": True, "reason": "Ventana privada excluida: KeePass"},
        )
        t_keepass = rt.orchestrator.run_mission(
            UserRequest(
                text="Mira la pantalla actual y dime qué texto aparece en el botón rojo de la parte superior.",
                source="cli",
                mode=OperatingMode.OPERATOR,
                sensitivity=DataSensitivity.WORKSPACE,
            )
        )
        assert t_keepass.status == TaskStatus.FAILED
        assert "KeePass" in t_keepass.response_text

        # 3) Human takeover pauses UI control truthfully as INTERRUPTED (never SUCCEEDED)
        released: list[bool] = []
        monkeypatch.setattr(vis_mod, "_detect_physical_mouse_takeover", lambda *_a, **_kw: True)
        monkeypatch.setattr(vis_mod, "release_all_held_inputs", lambda: released.append(True) or {"ok": True})
        t_takeover = rt.orchestrator.run_mission(
            UserRequest(
                text="Usa la Calculadora para calcular 17 por 23.",
                source="cli",
                mode=OperatingMode.OPERATOR,
                sensitivity=DataSensitivity.WORKSPACE,
            )
        )
        assert t_takeover.status == TaskStatus.INTERRUPTED
        assert t_takeover.status != TaskStatus.SUCCEEDED
        assert released

        # 4) Irreversible UI action guard preserved (blocks clicking irreversible button without confirmation)
        guarded = _enforce_credential_and_captcha_guard(
            {
                "ok": True,
                "action": "click",
                "element_label": "Eliminar cuenta permanentemente",
                "thought": "Confirmar eliminación definitiva",
            },
            window_title="Configuración de cuenta",
        )
        assert guarded["status"] == "awaiting_user_input"
        assert guarded["blocker_type"] == "confirmation_required"
        assert guarded["action"] == "wait"
    finally:
        rt.shutdown()
