from __future__ import annotations

import asyncio
import json
import math
import shutil
import struct
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from PySide6.QtCore import QEvent, QPoint, QPointF, Qt
from PySide6.QtGui import QColor, QMouseEvent, QPainter, QPixmap
from PySide6.QtWidgets import QApplication

import jarvis.tools.visual_agent as vis_mod
import jarvis.tools.windows_control as wc_mod
import jarvis.ui.desktop as desktop_mod
import jarvis.voice.live_session as live_mod
from jarvis.app import build_runtime
from jarvis.core.contracts import (
    Plan,
    PlanStep,
    RiskLevel,
    TaskStatus,
    ToolSpec,
    UserRequest,
    VerificationResult,
)
from jarvis.ui.desktop import JarvisMainWindow, launch_desktop_ui
from jarvis.ui.guidance_overlay import ScreenGuidanceOverlayWidget
from jarvis.ui.skydive_bar import SkydiveFloatingBarWidget
from jarvis.voice.live_session import LiveVoiceBridge

REPO_ROOT = Path(__file__).resolve().parents[2]


def _isolated_repo(tmp_path: Path, name: str, *, with_authorized_perms: bool = True) -> Path:
    root = tmp_path / name
    root.mkdir(parents=True, exist_ok=True)
    shutil.copytree(REPO_ROOT / "configs", root / "configs")
    if with_authorized_perms:
        data_dir = root / "data"
        data_dir.mkdir(parents=True, exist_ok=True)
        (data_dir / "permissions_state.json").write_text(
            json.dumps(
                {
                    "resources": {
                        "screen": True,
                        "microphone": True,
                        "keyboard_mouse": True,
                        "camera": False,
                        "files_workspace": True,
                    }
                }
            ),
            encoding="utf-8",
        )
    return root


def _mouse_event(
    ev_type: QEvent.Type,
    local_pos: QPointF,
    global_pos: QPointF | None = None,
    *,
    button: Qt.MouseButton = Qt.MouseButton.LeftButton,
    buttons: Qt.MouseButton = Qt.MouseButton.LeftButton,
) -> QMouseEvent:
    gpos = local_pos if global_pos is None else global_pos
    return QMouseEvent(ev_type, local_pos, gpos, button, buttons, Qt.KeyboardModifier.NoModifier)


def _render_bar(bar: SkydiveFloatingBarWidget) -> QPixmap:
    pm = QPixmap(max(40, bar.width()), max(40, bar.height()))
    pm.fill(QColor(0, 0, 0, 0))
    painter = QPainter(pm)
    bar.render_bar(painter, float(bar.width()), float(bar.height()), phase=0.6)
    painter.end()
    return pm


def _render_pill(bar: SkydiveFloatingBarWidget) -> QPixmap:
    pill = bar.task_pill
    pm = QPixmap(max(40, pill.width()), max(20, pill.height()))
    pm.fill(QColor(0, 0, 0, 0))
    painter = QPainter(pm)
    pill.render_pill(painter, float(pill.width()), float(pill.height()), phase=0.8)
    painter.end()
    return pm


def _menu_action_map(menu: Any) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for act in menu.actions():
        txt = act.text()
        if not txt:
            continue
        out[txt] = act
        if act.menu() is not None:
            for sub in act.menu().actions():
                if sub.text():
                    out[f"{txt}/{sub.text()}"] = sub
    return out


def _wait_until(pred: Any, *, timeout_s: float = 3.0) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if pred():
            return True
        time.sleep(0.01)
    return bool(pred())


def _tone_pcm16(amp: int = 2400, n_samples: int = 320, freq_hz: float = 440.0, sr: int = 16000) -> bytes:
    samples = [int(max(-32767, min(32767, amp * math.sin(2.0 * math.pi * freq_hz * i / sr)))) for i in range(n_samples)]
    return struct.pack(f"<{len(samples)}h", *samples)


def _mk_server_msg(
    *,
    in_text: str | None = None,
    out_text: str | None = None,
    model_audio: bytes | None = None,
    tool_calls: list[Any] | None = None,
    turn_complete: bool = False,
) -> Any:
    parts: list[Any] = []
    if model_audio is not None:
        parts.append(SimpleNamespace(inline_data=SimpleNamespace(data=model_audio), text=None))
    sc = SimpleNamespace(
        interrupted=False,
        model_turn=SimpleNamespace(parts=parts) if parts else None,
        input_transcription=SimpleNamespace(text=in_text) if in_text is not None else None,
        output_transcription=SimpleNamespace(text=out_text) if out_text is not None else None,
        turn_complete=turn_complete,
        interaction_status=None,
    )
    tc = SimpleNamespace(function_calls=tool_calls) if tool_calls else None
    return SimpleNamespace(
        interaction_status=None,
        session_resumption_update=None,
        go_away=None,
        server_content=sc,
        tool_call=tc,
    )


def test_v105_e2e_compact_opening_drag_discreet_menu_and_mission_center_roundtrip(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """E2E with real JarvisRuntime + JarvisMainWindow + SkydiveFloatingBarWidget + LiveVoiceBridge:
    - Compact opening opens directly as horizontal capsule with inline text input, voice/STOP,
      Screen AI indicator & 1-click disable, discreet menu (⋯), NO Mission Center, NO trial/preview notice.
    - Dragging the horizontal capsule repositions it and keeps under-bar task pill aligned below.
    - Discreet menu opens full Mission Center (all 8 tabs + LLAMADAS: AUTO intact) and collapses back."""
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    app = QApplication.instance() or QApplication([])
    repo = _isolated_repo(tmp_path, "v105_e2e_compact_drag_menu", with_authorized_perms=True)
    perms_before = (repo / "data" / "permissions_state.json").read_text(encoding="utf-8")

    rt = build_runtime(repo, offline=True)
    rt.config.offline_only = False
    rt.router.offline_only = False
    rt.capture.screen_enabled = True
    rt.screen_consent.grant()
    rt.voice.set_skydive_silent_mode(False, source="e2e")

    bridge = LiveVoiceBridge(rt, model="synthetic-only")
    rt.live_voice = bridge

    created: list[JarvisMainWindow] = []
    boot_snap: dict[str, Any] = {}
    orig_win_cls = desktop_mod.JarvisMainWindow

    def _capture_win(runtime_arg: Any) -> JarvisMainWindow:
        w = orig_win_cls(runtime_arg)
        created.append(w)
        return w

    def _inspect_on_exec() -> int:
        w = created[0]
        bar = w.skydive_bar
        _render_bar(bar)
        boot_snap["main_visible"] = w.isVisible()
        boot_snap["orb_visible"] = w.compact_orb.isVisible()
        boot_snap["indicator_visible"] = bool(w.indicator is not None and w.indicator.isVisible())
        boot_snap["bar_visible"] = bar.isVisible()
        boot_snap["is_bar_mode"] = bar.is_bar_mode
        boot_snap["is_cloud_mode"] = bar.is_cloud_mode
        boot_snap["height"] = bar.height()
        boot_snap["inline_visible"] = bar.inline_input.isVisible()
        boot_snap["has_trial_notice"] = bar.has_trial_notice
        boot_snap["has_stop_btn"] = not bar._stop_btn_rect.isEmpty()
        boot_snap["has_pause_btn"] = not bar._pause_btn_rect.isEmpty()
        boot_snap["has_wave_btn"] = not bar._wave_rect.isEmpty()
        boot_snap["has_screen_ai_btn"] = not bar._screen_ai_btn_rect.isEmpty()
        boot_snap["has_menu_btn"] = not bar.menu_btn_rect.isEmpty()
        boot_snap["screen_ai_active"] = bar.screen_ai_active
        return 0

    monkeypatch.setattr(desktop_mod, "JarvisMainWindow", _capture_win)
    monkeypatch.setattr(app, "exec", _inspect_on_exec)
    rc = launch_desktop_ui(rt, compact=True)
    assert rc == 0
    assert boot_snap == {
        "main_visible": False,
        "orb_visible": False,
        "indicator_visible": False,
        "bar_visible": True,
        "is_bar_mode": True,
        "is_cloud_mode": False,
        "height": boot_snap["height"],
        "inline_visible": True,
        "has_trial_notice": False,
        "has_stop_btn": True,
        "has_pause_btn": True,
        "has_wave_btn": True,
        "has_screen_ai_btn": False,
        "has_menu_btn": True,
        "screen_ai_active": True,
    }
    assert 40 <= boot_snap["height"] <= 54

    # Re-open window for interactive drag + Screen AI 1-click disable + discreet menu roundtrip
    rt2 = build_runtime(_isolated_repo(tmp_path, "v105_e2e_drag_menu_2", with_authorized_perms=True), offline=True)
    rt2.config.offline_only = False
    rt2.router.offline_only = False
    rt2.capture.screen_enabled = True
    rt2.screen_consent.grant()
    bridge2 = LiveVoiceBridge(rt2, model="synthetic-only")
    rt2.live_voice = bridge2
    win = JarvisMainWindow(rt2)
    try:
        win.switch_to_compact(force_skydive=True)
        bar = win.skydive_bar
        assert win.isVisible() is False
        assert bar.is_bar_mode is True
        assert bar.has_trial_notice is False

        # 1-click Screen AI disable via discreet menu/helper -> propagates to consent, capture, and LiveVoiceBridge
        assert bar.screen_ai_active is True
        assert bridge2._screen_stream_permitted() is True
        assert bar._quick_toggle_screen_ai() is False
        assert bar.screen_ai_active is False
        assert bar.screen_ai_label == "Pantalla IA: OFF"
        assert rt2.screen_consent.is_active() is False
        assert rt2.capture.screen_enabled is False
        assert bridge2._screen_stream_permitted() is False

        # Show active task pill under bar, then drag capsule -> both bar and pill stay aligned
        rt2.event_bus.publish(
            "agent.task_pill",
            {
                "phase": "running",
                "task_id": "e2e-drag-task",
                "kind": "task",
                "label": "Calculando 17 × 23...",
                "status": "running",
                "verified": None,
            },
        )
        bar.process_pending_events(now=1.0)
        assert bar.task_pill_visible is True
        assert bar.task_pill.y() == bar.y() + bar.height() + bar.TASK_PILL_GAP

        drag_local = QPointF(bar._wave_rect.right() + 8.0, bar._pill_rect.center().y())
        assert bar._is_drag_zone(drag_local) is True
        assert bar._is_drag_zone(bar.inline_input_rect.center()) is False
        start_bar = QPoint(bar.pos())
        start_pill = QPoint(bar.task_pill.pos())
        start_g = QPointF(float(start_bar.x()) + drag_local.x(), float(start_bar.y()) + drag_local.y())
        end_g = QPointF(start_g.x() + 140.0, start_g.y() + 64.0)
        bar.mousePressEvent(_mouse_event(QEvent.Type.MouseButtonPress, drag_local, start_g))
        bar.mouseMoveEvent(_mouse_event(QEvent.Type.MouseMove, drag_local, end_g))
        bar.mouseReleaseEvent(
            _mouse_event(QEvent.Type.MouseButtonRelease, drag_local, end_g, buttons=Qt.MouseButton.NoButton)
        )
        assert bar.pos() != start_bar
        assert bar.task_pill.pos() != start_pill
        assert bar.task_pill.y() == bar.y() + bar.height() + bar.TASK_PILL_GAP
        assert abs((bar.x() + bar.width() // 2) - (bar.task_pill.x() + bar.task_pill.width() // 2)) <= 2

        # Discreet menu (⋯) opens full Mission Center (all 8 tabs + LLAMADAS: AUTO intact) & collapses back
        bar.mousePressEvent(_mouse_event(QEvent.Type.MouseButtonPress, bar.menu_btn_rect.center()))
        assert bar._last_menu is not None
        menu_items = _menu_action_map(bar._last_menu)
        assert "Abrir Centro de Misión" in menu_items
        assert not any(
            tok in txt.lower()
            for txt in menu_items
            for tok in ("trial", "preview", "beta", "experimental")
        )
        menu_items["Abrir Centro de Misión"].trigger()
        assert win.isVisible() is True
        assert win.tabs.count() == 8
        assert win.tabs.tabText(0) == "Centro de Misión"
        assert win.btn_call_audio.text() == "📞 LLAMADAS: AUTO"

        # Collapse back to compact horizontal capsule
        win.btn_compact.click()
        assert win.isVisible() is False
        assert bar.is_bar_mode is True
        assert bar.inline_input.isVisible() is True
        assert (repo / "data" / "permissions_state.json").read_text(encoding="utf-8") == perms_before
    finally:
        bridge2.stop()
        win.close()
        rt2.shutdown()


def test_v105_e2e_under_bar_and_under_cloud_task_pill_real_orchestrator_and_live_bridge(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """E2E with real JarvisRuntime + MissionOrchestrator + LiveVoiceBridge + SkydiveFloatingBarWidget:
    1) Pure consultation via inline capsule input shows running pill, completes truthfully, and clears cleanly.
    2) Collapsing to floating cloud/flower while working keeps under-cloud pill visible, STOP & Screen AI
       accessible, and returns to horizontal bar in 1 click.
    3) Verified tool mission shows running pill -> verified done -> clears cleanly.
    4) Unverified / failed / uncertain tasks NEVER claim success in the pill."""
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    _app = QApplication.instance() or QApplication([])
    repo = _isolated_repo(tmp_path, "v105_e2e_pill_real_orch", with_authorized_perms=True)
    rt = build_runtime(repo, offline=True)
    rt.config.offline_only = False
    rt.router.offline_only = False
    rt.capture.screen_enabled = True
    rt.screen_consent.grant()
    monkeypatch.setattr(vis_mod, "trigger_visual_safety_stop", lambda **_kw: None)
    monkeypatch.setattr(wc_mod, "release_all_held_inputs", lambda: {"ok": True}, raising=False)

    # Deterministic conversational reply with a synchronization gate so we can assert the live running pill
    query_started = threading.Event()
    release_query = threading.Event()

    def _stub_route_and_generate(prompt: str, **_kwargs: Any) -> dict[str, Any]:
        query_started.set()
        release_query.wait(timeout=2.0)
        return {"ok": True, "text": "La capital de Francia es París."}

    monkeypatch.setattr(rt.router, "route_and_generate", _stub_route_and_generate)

    bridge = LiveVoiceBridge(rt, model="synthetic-only")
    rt.live_voice = bridge

    win = JarvisMainWindow(rt)
    try:
        win.switch_to_compact(force_skydive=True)
        bar = win.skydive_bar
        assert bar.is_bar_mode is True
        assert bar.task_pill_visible is False

        # --- 1) Pure consultation through inline capsule input ---
        bar.inline_input.setText("Solo responde: ¿cuál es la capital de Francia?")
        bar.inline_input.returnPressed.emit()
        assert bar.inline_input.text() == ""
        assert query_started.wait(timeout=2.0) is True

        # While processing: under-bar pill MUST be visible and in running query state
        assert _wait_until(lambda: (bar.process_pending_events(now=10.0), bar.task_pill_visible)[1])
        assert bar.task_pill_kind == "query"
        assert bar.task_pill_state == "running"
        assert bar.task_pill_verified is None
        assert bar.task_pill.y() == bar.y() + bar.height() + bar.TASK_PILL_GAP

        # --- 2) Collapse to floating cloud/flower WHILE working ---
        bar.collapse_to_cloud()
        assert bar.is_cloud_mode is True
        assert bar.inline_input.isVisible() is False
        assert bar.task_pill_visible is True
        assert bar.task_pill.isVisible() is True
        assert bar.task_pill.y() == bar.y() + bar.height() + bar.TASK_PILL_GAP
        assert not bar._stop_btn_rect.isEmpty()
        assert not bar._badge_rect.isEmpty()
        assert bar.screen_ai_active is True
        _render_bar(bar)
        _render_pill(bar)

        # 1-click on cloud returns cleanly to horizontal bar with pill still anchored below
        bc = bar._badge_rect.center()
        gc = QPointF(float(bar.x()) + bc.x(), float(bar.y()) + bc.y())
        bar.mousePressEvent(_mouse_event(QEvent.Type.MouseButtonPress, bc, gc))
        bar.mouseReleaseEvent(
            _mouse_event(QEvent.Type.MouseButtonRelease, bc, gc, buttons=Qt.MouseButton.NoButton)
        )
        assert bar.is_bar_mode is True
        assert bar.inline_input.isVisible() is True
        assert bar.task_pill_visible is True
        assert bar.task_pill.y() == bar.y() + bar.height() + bar.TASK_PILL_GAP

        # Release consultation -> truthful done -> clears cleanly after auto-hide window
        release_query.set()
        assert _wait_until(
            lambda: (bar.process_pending_events(now=11.0), bar.task_pill_state == "succeeded")[1],
            timeout_s=3.0,
        )
        assert bar.task_pill_verified is True
        assert bar.task_pill_text == "Consulta respondida"
        assert bar.expire_task_pill_if_needed(now=14.0) is True
        assert bar.task_pill_visible is False
        assert bar.task_pill.isVisible() is False

        # --- 3) Verified tool task through real MissionOrchestrator ---
        tool_started = threading.Event()
        release_tool = threading.Event()

        def _verified_calc(_args: dict[str, Any]) -> dict[str, Any]:
            tool_started.set()
            release_tool.wait(timeout=2.0)
            return {
                "ok": True,
                "verified": True,
                "display_value": "391",
                "verified_result": "391",
            }

        rt.registry.register(
            ToolSpec(name="v105_verified_calc", description="Verified calc", risk_level=RiskLevel.R0, parameters_schema={}),
            _verified_calc,
            verifier=lambda _a, out: VerificationResult(verified=bool(out.get("verified")), strategy="uia_readback"),
        )
        orig_planner = rt.orchestrator.planner

        def _plan_for_tool(tool_name: str, title: str) -> None:
            step = PlanStep(step_id="s1", title=title, tool_name=tool_name, arguments={}, idempotent=True)

            class _FixedStepPlanner(type(orig_planner)):  # type: ignore[misc]
                def try_fast_build_plan(self, _tid: str, _g: str) -> Plan | None:
                    return None

                def build_plan(self, tid: str, goal: str, _ctx: dict[str, Any], **_kw: Any) -> Plan:
                    return Plan(task_id=tid, goal=goal, steps=[step.model_copy(deep=True)])

            rt.orchestrator.planner = _FixedStepPlanner(rt.router, rt.registry)

        _plan_for_tool("v105_verified_calc", "Calculando 17 × 23...")
        task_holder: list[Any] = []
        th = threading.Thread(
            target=lambda: task_holder.append(
                rt.orchestrator.run_mission(UserRequest(text="Ejecuta la herramienta verificada en pantalla", source="gui"))
            ),
            daemon=True,
        )
        th.start()
        assert tool_started.wait(timeout=2.0) is True
        assert _wait_until(lambda: (bar.process_pending_events(now=20.0), bar.task_pill_state == "running")[1])
        assert bar.task_pill_visible is True
        assert bar.task_pill_kind == "task"
        assert bar.task_pill_verified is None

        release_tool.set()
        th.join(timeout=3.0)
        assert task_holder and task_holder[0].status == TaskStatus.SUCCEEDED
        bar.process_pending_events(now=21.0)
        assert bar.task_pill_state == "succeeded"
        assert bar.task_pill_verified is True
        assert bar.expire_task_pill_if_needed(now=24.0) is True
        assert bar.task_pill_visible is False

        # --- 4) Unverified & failed & uncertain tasks NEVER claim success in the pill ---
        rt.registry.register(
            ToolSpec(name="v105_unverified_tool", description="Unverified", risk_level=RiskLevel.R0, parameters_schema={}),
            lambda _a: {"ok": True, "verified": False, "status": "verification_failed"},
            verifier=lambda _a, out: VerificationResult(verified=bool(out.get("verified")), strategy="check"),
        )
        _plan_for_tool("v105_unverified_tool", "Verificando resultado...")
        t_unv = rt.orchestrator.run_mission(UserRequest(text="Ejecuta tarea sin verificar", source="gui"))
        assert t_unv.status in (TaskStatus.SUCCEEDED, TaskStatus.FAILED)
        bar.process_pending_events(now=30.0)
        assert bar.task_pill_visible is True
        assert bar.task_pill_verified is False
        assert bar.task_pill_state in ("unverified", "failed")
        low_unv = bar.task_pill_text.lower()
        assert not low_unv.startswith("completado")
        assert "listo" not in low_unv
        assert "✓" not in low_unv

        rt.registry.register(
            ToolSpec(name="v105_failed_tool", description="Fail", risk_level=RiskLevel.R0, parameters_schema={}),
            lambda _a: {"ok": False, "error": "error simulado"},
            verifier=lambda _a, out: VerificationResult(verified=bool(out.get("ok")), strategy="check"),
        )
        _plan_for_tool("v105_failed_tool", "Ejecutando paso fallido...")
        t_fail = rt.orchestrator.run_mission(UserRequest(text="Ejecuta paso fallido", source="gui"))
        assert t_fail.status == TaskStatus.FAILED
        bar.process_pending_events(now=31.0)
        assert bar.task_pill_visible is True
        assert bar.task_pill_verified is False
        assert bar.task_pill_state == "failed"
        assert bar.task_pill_text == "No completado"

        # Uncertain guide_on_screen (0 marks) -> honest "Objetivo incierto", verified=False
        rt.registry.register(
            ToolSpec(name="guide_on_screen", description="Guide", risk_level=RiskLevel.R0, parameters_schema={}),
            lambda _a: {
                "ok": True,
                "mode": "guide",
                "found": False,
                "uncertain": True,
                "marks_drawn": 0,
                "annotations": [],
                "summary_es": "No encontré el elemento con certeza.",
            },
            verifier=lambda _a, out: VerificationResult(verified=bool(out.get("ok")), strategy="visual_guidance_overlay"),
        )
        _plan_for_tool("guide_on_screen", "Localizando «Guardar»...")
        t_unc = rt.orchestrator.run_mission(UserRequest(text="Señala Guardar", source="gui"))
        assert t_unc.status == TaskStatus.SUCCEEDED
        bar.process_pending_events(now=32.0)
        assert bar.task_pill_visible is True
        assert bar.task_pill_state == "uncertain"
        assert bar.task_pill_verified is False
        assert bar.task_pill_text == "Objetivo incierto"

        rt.orchestrator.planner = orig_planner
    finally:
        release_query.set()
        release_tool.set()
        bridge.stop()
        win.close()
        rt.shutdown()


@pytest.mark.asyncio
async def test_v105_e2e_protection_regressions_pause_stop_screen_ai_and_v104_whiteboard_marks(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """E2E full protection regressions on v105 horizontal capsule & cloud:
    1) Pause persists while user keeps talking & NEVER reactivates revoked Screen AI (even on resume).
    2) STOP cancels active tasks/ops + revokes Screen AI without self-reactivating.
    3) v104 whiteboard annotations + `✕ Marcas` (bar & cloud) + ignored NOVA HWNDs (including task_pill)
       + window-change auto-clear still work end-to-end."""
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    _app = QApplication.instance() or QApplication([])
    repo = _isolated_repo(tmp_path, "v105_e2e_protections", with_authorized_perms=True)
    rt = build_runtime(repo, offline=True)
    rt.config.offline_only = False
    rt.router.offline_only = False
    rt.capture.screen_enabled = True
    rt.screen_consent.grant()

    bridge = LiveVoiceBridge(rt, model="synthetic-only")
    bridge.running = True
    rt.live_voice = bridge

    class _FakeLoopback:
        def __init__(self) -> None:
            self.running = True

        def start(self) -> None:
            self.running = True

        def stop(self) -> None:
            self.running = False

        def clear(self) -> None:
            return None

        def pop_frame_nowait(self) -> bytes:
            return b""

    bridge._loopback = _FakeLoopback()  # type: ignore[assignment]
    monkeypatch.setattr(live_mod, "detect_active_pc_call", lambda **_kw: (False, ""))

    visual_stop_calls: list[dict[str, Any]] = []
    orch_stop_calls: list[str] = []
    tool_calls_executed: list[str] = []
    sent_audio_frames: list[bytes] = []

    monkeypatch.setattr(vis_mod, "trigger_visual_safety_stop", lambda **kw: visual_stop_calls.append(dict(kw)))
    monkeypatch.setattr(vis_mod, "trigger_visual_pause", lambda **_kw: None)
    monkeypatch.setattr(wc_mod, "release_all_held_inputs", lambda: {"ok": True}, raising=False)

    orig_stop_all = rt.orchestrator.stop_all

    def _spy_stop_all(reason: str = "") -> dict[str, Any]:
        orch_stop_calls.append(reason)
        return orig_stop_all(reason)

    monkeypatch.setattr(rt.orchestrator, "stop_all", _spy_stop_all)

    async def _spy_tool_body(name: str, _args: dict[str, Any]) -> dict[str, Any]:
        tool_calls_executed.append(name)
        return {"ok": True}

    monkeypatch.setattr(bridge, "_run_voice_tool_body", _spy_tool_body)

    sent_tool_responses: list[Any] = []

    class _ScriptedPausedSession:
        def __init__(self, messages: list[Any]) -> None:
            self._messages = messages

        async def send_tool_response(self, *, function_responses: list[Any]) -> None:
            sent_tool_responses.extend(function_responses)

        async def receive(self):
            for msg in self._messages:
                yield msg
            await asyncio.sleep(0.02)
            bridge.running = False

    probe_state: dict[str, Any] = {
        "foreground_hwnd": 7100,
        "foreground_title": "Documento - Bloc de notas",
        "anchor_exists": True,
        "anchor_minimized": False,
        "anchor_rect": {"x": 100, "y": 90, "w": 1000, "h": 700},
    }

    win = JarvisMainWindow(rt)
    win.guidance_overlay._window_probe = lambda _hwnd: dict(probe_state)
    win.guidance_overlay.set_ignored_hwnds({88001, 88002, 88003})
    try:
        win.switch_to_compact(force_skydive=True)
        bar = win.skydive_bar
        overlay: ScreenGuidanceOverlayWidget = win.guidance_overlay
        assert bar.is_bar_mode is True

        # --- 1) Revoke Screen AI via menu/helper, then Pause -> stays paused while talking & never reactivates Screen AI ---
        bar._quick_toggle_screen_ai()
        assert rt.screen_consent.is_active() is False
        assert rt.capture.screen_enabled is False
        assert bridge._screen_stream_permitted() is False

        bar.mousePressEvent(_mouse_event(QEvent.Type.MouseButtonPress, bar.voice_pause_btn_rect.center()))
        bar.process_pending_events(now=1.0)
        assert bar.is_paused is True
        assert bridge.voice_control_state == "paused"

        # Simulate continuous ambient speech + attempted model audio + attempted tool call while paused
        bridge.running = True
        await bridge._receive_loop(
            _ScriptedPausedSession(
                [
                    _mk_server_msg(in_text="hola sigues ahí", turn_complete=True),
                    _mk_server_msg(in_text="vamos a seguir hablando con calma", turn_complete=True),
                    _mk_server_msg(in_text="pausa o no sé", turn_complete=True),
                    _mk_server_msg(out_text="No debería hablar.", model_audio=_tone_pcm16()),
                    _mk_server_msg(
                        tool_calls=[SimpleNamespace(id="tc-1", name="guide_on_screen", args={"goal": "Guardar"})]
                    ),
                ]
            ),
            asyncio.Lock(),
        )
        bar.process_pending_events(now=1.5)
        assert bridge.voice_control_state == "paused"
        assert bar.is_paused is True
        assert tool_calls_executed == []
        assert sent_audio_frames == []
        assert len(sent_tool_responses) == 1
        assert sent_tool_responses[0].response["result"]["blocked"] is True
        assert rt.screen_consent.is_active() is False
        assert rt.capture.screen_enabled is False
        assert bridge._screen_stream_permitted() is False

        # Explicit resume via capsule -> lifts pause WITHOUT reactivating revoked Screen AI
        bar.mousePressEvent(_mouse_event(QEvent.Type.MouseButtonPress, bar.voice_pause_btn_rect.center()))
        bar.process_pending_events(now=2.0)
        assert bar.is_paused is False
        assert bridge.voice_control_state == "listening"
        assert rt.screen_consent.is_active() is False
        assert rt.capture.screen_enabled is False
        assert bridge._screen_stream_permitted() is False

        # --- 2) STOP cancels active tasks/ops + revokes Screen AI without self-reactivating ---
        # Register an active orchestrator operation so STOP cancels real work
        op_cancelled: list[bool] = []
        rt.orchestrator.register_active_operation(
            "v105_e2e_active_op",
            label="Operación activa v105",
            cancel_cb=lambda: op_cancelled.append(True),
        )

        # Re-enable Screen AI explicitly first, start a running pill, collapse to cloud, and hit STOP
        bar._quick_toggle_screen_ai()
        assert rt.screen_consent.is_active() is True
        assert rt.capture.screen_enabled is True
        assert bridge._screen_stream_permitted() is True

        rt.event_bus.publish(
            "agent.task_pill",
            {"phase": "running", "task_id": "t-stop-e2e", "kind": "task", "label": "Escribiendo texto...", "status": "running"},
        )
        bar.process_pending_events(now=3.0)
        bar.collapse_to_cloud()
        assert bar.is_cloud_mode is True
        assert bar.task_pill_visible is True

        bar.mousePressEvent(_mouse_event(QEvent.Type.MouseButtonPress, bar._stop_btn_rect.center()))
        bar.process_pending_events(now=3.1)
        assert bridge.voice_control_state == "stopped"
        assert bar.live_state == "stopped"
        assert rt.screen_consent.is_active() is False
        assert rt.capture.screen_enabled is False
        assert bridge._screen_stream_permitted() is False
        assert orch_stop_calls
        assert op_cancelled == [True]
        assert visual_stop_calls
        assert bar.task_pill_state == "cancelled"
        assert bar.task_pill_verified is False
        assert bar.task_pill_text == "Detenido"

        # Subsequent speech while stopped does NOT self-reactivate voice or Screen AI
        bridge.running = True
        await bridge._receive_loop(
            _ScriptedPausedSession(
                [
                    _mk_server_msg(in_text="reanuda nova", out_text="Reanudando", model_audio=_tone_pcm16()),
                ]
            ),
            asyncio.Lock(),
        )
        assert bridge.voice_control_state == "stopped"
        assert rt.screen_consent.is_active() is False
        assert rt.capture.screen_enabled is False

        # --- 3) v104 whiteboard annotations + "✕ Marcas" + window-change auto-clear ---
        bar.expand_to_bar()
        assert bar.is_bar_mode is True
        assert bar.task_pill is not None
        assert win._nova_window_hwnds()  # includes skydive_bar + task_pill + overlay

        def _show_mark(ts: float) -> None:
            probe_state.update(
                {
                    "foreground_hwnd": 7100,
                    "foreground_title": "Documento - Bloc de notas",
                    "anchor_exists": True,
                    "anchor_minimized": False,
                    "anchor_rect": {"x": 100, "y": 90, "w": 1000, "h": 700},
                }
            )
            rt.event_bus.publish(
                "agent.guidance",
                {
                    "action": "show",
                    "goal": "Guardar",
                    "annotations": [{"shape": "circle", "x": 380, "y": 240, "w": 110, "h": 42, "label": "Guardar"}],
                    "anchor_hwnd": 7100,
                    "anchor_title": "Documento - Bloc de notas",
                    "anchor_rect": {"x": 100, "y": 90, "w": 1000, "h": 700},
                    "monitor_bounds": {"left": 0, "top": 0, "width": 1920, "height": 1080},
                    "dpi_scale": 1.0,
                },
            )
            overlay.process_pending_events(now=ts)
            bar.process_pending_events(now=ts)
            assert overlay.has_active_annotations is True
            assert bar.has_active_annotations is True

        # A) Clear via ✕ Marcas chip on horizontal capsule
        _show_mark(10.0)
        assert not bar.clear_marks_btn_rect.isEmpty()
        bar.mousePressEvent(_mouse_event(QEvent.Type.MouseButtonPress, bar.clear_marks_btn_rect.center()))
        overlay.process_pending_events(now=10.2)
        bar.process_pending_events(now=10.2)
        assert overlay.has_active_annotations is False
        assert bar.has_active_annotations is False

        # B) Clicking NOVA's own ignored HWND does NOT clear marks; switching foreground window DOES auto-clear
        _show_mark(11.0)
        probe_state["foreground_hwnd"] = 88003
        probe_state["foreground_title"] = "NOVA — Estado de Tarea"
        assert overlay.check_anchor_validity() is None
        assert overlay.has_active_annotations is True

        probe_state["foreground_hwnd"] = 99999
        probe_state["foreground_title"] = "Calculadora"
        reason = overlay.check_anchor_validity()
        assert reason == "window_changed"
        overlay.process_pending_events(now=11.3)
        bar.process_pending_events(now=11.3)
        assert overlay.has_active_annotations is False
        assert bar.has_active_annotations is False
        assert bar.clear_marks_btn_rect.isEmpty() is True
    finally:
        bridge.stop()
        win.close()
        rt.shutdown()
