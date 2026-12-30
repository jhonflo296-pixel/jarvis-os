"""Windows session contract. No network, real keyboard/mouse, microphone or screen images."""
from __future__ import annotations

import asyncio
import base64
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication

from jarvis.app import build_runtime
from jarvis.core.contracts import OperatingMode, TaskStatus, ToolResult, UserRequest
from jarvis.core.desktop_turn import bind_turn
from jarvis.perception.uia_worker import WORKER
from jarvis.tools import visual_agent as v
from jarvis.tools import windows_control as wc
from jarvis.tools.local_text_edit import parse_window_pair
from jarvis.ui.desktop import JarvisMainWindow
from jarvis.voice.live_session import LiveVoiceBridge

GOAL = ('En la ventana «Notas Norte», escribe en el campo «Proyecto»: Marfil; '
        'en la ventana «Notas Sur», escribe en el campo «Proyecto»: Azul')


@pytest.fixture
def rt(tmp_path, monkeypatch):
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    shutil.copytree(Path(__file__).resolve().parents[2] / "configs", tmp_path / "configs")
    r = build_runtime(tmp_path, offline=True)
    r.capture.screen_enabled = True
    r.voice.set_muted(True)
    monkeypatch.setattr(r.capture, "capture_screen", lambda **kw: pytest.fail("no frames"))
    monkeypatch.setattr(r.capture, "capture_stream_jpeg", lambda **kw: pytest.fail("no stream"))
    monkeypatch.setattr(v._GlobalEscapeMonitor, "start", lambda self: None)
    monkeypatch.setattr(v, "_get_physical_cursor_pos", lambda: (100, 200))
    monkeypatch.setattr(v, "_detect_physical_keyboard_takeover", lambda **kw: False)
    monkeypatch.setattr(wc, "release_all_held_inputs", lambda: {})
    v.clear_visual_pause()
    v.clear_visual_safety_stop()
    try:
        yield r
    finally:
        r.shutdown()
        v.clear_visual_pause()
        v.clear_visual_safety_stop()


def test_compose_pause_stop_resume_and_draft(rt):
    app = QApplication.instance() or QApplication([])
    window = JarvisMainWindow(rt)
    try:
        window.switch_to_compact(force_skydive=True)
        b = window.skydive_bar
        b.focus_inline_input()
        app.processEvents()
        assert b.controls.isVisible() and not b.windowFlags() & Qt.WindowType.WindowDoesNotAcceptFocus
        b.controls.mode.click()
        assert b.action_mode == "guide"
        b.controls.screen.click()
        assert not rt.screen_consent.is_active() and b.controls.screen.text() == "Compartir"
        b.controls.mode.click()
        assert not b.controls._share_action and b.controls.screen.text() == "Solo local"
        b.controls.mode.click()
        b.controls.screen.click()
        b._toggle_pause_task_action()
        assert b.is_paused and not b.controls._share_action
        b._toggle_pause_task_action()
        b.controls.screen.click()
        assert not rt.screen_consent.is_active() and b.controls.screen.text() == "Compartir"
        b.controls.screen.click()
        assert not rt.screen_consent.is_active(), "offline must remain private"
        b.inline_input.setText("revisar borrador")
        b._toggle_pause_task_action()
        assert rt.perception.context_store.paused
        b.inline_input.returnPressed.emit()
        assert b.inline_input.text() == "revisar borrador" and b.is_paused
        assert not rt.session.tasks
        b._trigger_stop_action()
        b.process_pending_events()
        assert not rt.capture.screen_enabled and not rt.screen_consent.is_active()
        assert b.live_state == "stopped"
        rt.event_bus.publish("agent.skydive_bar", {"action": "text", "text": "respuesta obsoleta"})
        rt.event_bus.publish("agent.task_pill", {"phase": "done", "task_id": "old", "ok": True,
                                                "verified": True, "status": "succeeded"})
        b.process_pending_events()
        assert b.live_state == "stopped" and b.last_reply_text != "respuesta obsoleta"
        assert b.task_pill_verified is not True
        b._toggle_pause_task_action()
        assert not rt.capture.screen_enabled and not rt.screen_consent.is_active()
        b.collapse_to_cloud()
        assert b.is_collapsed and not b.controls.isVisible()
        b.focus_inline_input()
        assert b.inline_input.text() == "revisar borrador"
    finally:
        window._release_ui_resources()


def test_stop_requires_new_session_and_explicit_local_permission(rt, monkeypatch):
    app = QApplication.instance() or QApplication([])
    window = JarvisMainWindow(rt)
    try:
        window.summon_skydive_bar()
        bar = window.skydive_bar
        old = rt.desktop_turns.begin(True)
        bar._trigger_stop_action()
        app.processEvents()
        assert old.cancelled() and rt.cancel_token.is_cancelled() and not rt.capture.screen_enabled
        bar._toggle_pause_task_action()
        assert not rt.capture.screen_enabled
        bar.focus_inline_input()
        bar.controls.screen.click()
        assert not rt.capture.screen_enabled and bar.controls.screen.text() == "Activar local"
        bar.controls.screen.click()
        assert rt.capture.screen_enabled and not rt.screen_consent.is_active()
        assert rt.cancel_token.is_cancelled(), "emergency token for old workers must stay cancelled"
        ctx = {"anchor_hwnd": 100, "anchor_title": "Informe", "anchor_rect": None, "monitor_index": 1,
               "dpi_scale": 1.0, "monitor_bounds": {"left": 0, "top": 0, "width": 800, "height": 600}}
        monkeypatch.setattr(v, "get_foreground_window_title", lambda: "Informe")
        monkeypatch.setattr(v, "_resolve_guidance_window_context", lambda *a, **k: dict(ctx))
        monkeypatch.setattr(v, "_check_guidance_excluded_window", lambda *a, **k: "")
        monkeypatch.setattr(v, "_snapshot_foreground_uia_controls", lambda *a, **k: [
            {"name": "Guardar", "role": "Button", "rect": {"x": 200, "y": 300, "w": 93, "h": 40}}
        ])
        bar.inline_input.setText("Señala Guardar")
        bar.inline_input.returnPressed.emit()
        bar.process_pending_events()
        assert bar.task_pill_verified is True and not rt.screen_consent.is_active()
        with bind_turn(old):
            assert rt.desktop_turns.is_cancelled()
        assert rt.desktop_turns.is_cancelled(), "unbound late workers cannot resume"
    finally:
        window._release_ui_resources()


def test_pause_respects_manual_privacy_and_drops_old_resume(rt, monkeypatch):
    bridge = LiveVoiceBridge(rt, model="synthetic")
    store = rt.perception.context_store
    pending = []
    try:
        rt.voice.set_mic_muted(False)
        bridge.pause_session()
        assert store.paused
        monkeypatch.setattr(rt.voice, "stt", SimpleNamespace(transcribe_pcm16=lambda *a, **k: "reanuda"))
        with monkeypatch.context() as m:
            m.setattr(bridge, "_io_pool", SimpleNamespace(submit=pending.append))
            bridge._drain_paused_resume_check(b"x" * 16000, True, 1.0)
            bridge._drain_paused_resume_check(b"", False, 2.0)
            rt.voice.set_mic_muted(True)
            rt.voice.set_mic_muted(False)
            pending.pop()()
        assert bridge.voice_control_state == "paused"
        bridge.resume_session()
        assert not store.paused
        store.set_paused(True)
        bridge.pause_session()
        bridge.resume_session()
        assert store.paused
    finally:
        bridge.stop()


@pytest.mark.parametrize("event,expected", [
    ("keyboard", "yielded_to_user"),
    ("mouse", "yielded_to_user"),
    ("focus", "focus_lost"),
    ("stop", "stopped_by_user"),
    ("pause", "paused_by_user"),
    ("revoke", "unverified"),
])
def test_intervention_while_verifying_result(rt, monkeypatch, synthetic_verifier, event, expected):
    active = [45]
    cursor = [(30, 30)]
    keyboard = [False]
    checks = threading.Event()

    def input_probe(**kwargs):
        if keyboard[0]:
            checks.set()
        return keyboard[0]

    def observed(frame, prompt):
        assert frame == b"result" and "Informe" in prompt
        if event == "focus":
            active[0] = 46
        elif event == "mouse":
            cursor[0] = (200, 200)
        elif event == "keyboard":
            keyboard[0] = True
            assert checks.wait(1)
            keyboard[0] = False
        elif event == "stop":
            v.trigger_visual_safety_stop()
        elif event == "pause":
            v.trigger_visual_pause()
        elif event == "revoke":
            rt.screen_consent.revoke()
            rt.screen_consent.grant()
        return True  # Late positive response to the original frame.

    received = synthetic_verifier(rt, observed)
    monkeypatch.setattr(rt.capture, "capture_screen", lambda **kw: {
        "ok": True, "width": 800, "height": 600, "window_title": "Informe", "jpeg_bytes": b"result",
    })
    monkeypatch.setattr(v, "get_foreground_hwnd", lambda: active[0])
    monkeypatch.setattr(v, "get_foreground_window_title", lambda: "Informe")
    monkeypatch.setattr(v, "verify_foreground_hwnd", lambda hwnd: active[0] == hwnd)
    monkeypatch.setattr(v, "_snapshot_foreground_uia_controls", lambda *a, **kw: [])
    monkeypatch.setattr(v, "_get_physical_cursor_pos", lambda: cursor[0])
    monkeypatch.setattr(v, "_detect_physical_keyboard_takeover", input_probe)
    monkeypatch.setattr(v, "_focus_target_environment", lambda **kw: {"ok": True})
    monkeypatch.setattr(v, "release_all_held_inputs", lambda: {})
    monkeypatch.setattr(v, "perform_click_at", lambda *a, **kw: pytest.fail("read-only"))
    result, _, _ = rt.executor.execute_step(
        task_id="verify", step_id="s", correlation_id="c", tool_name="operate_screen_and_web",
        arguments={"goal": "Comprueba el título del informe", "override_steps": [
            {"status": "completed", "action": "done", "thought": "Informe visible."}
        ]}, mode=OperatingMode.OPERATOR,
    )
    assert received == [True] and result.output["status"] == expected
    assert not result.ok and not result.verified
    assert not result.output.get("visual_decision_verified")


def test_stop_rejects_implicit_resume_and_ordinary_input(rt):
    bridge = LiveVoiceBridge(rt, model="synthetic")
    try:
        bridge.stop_session()
        for command in ("Escribe: Uno", "pausa", "Activa el modo voz", "Señala Guardar"):
            response = bridge.submit_text_command(command)
            assert not response["ok"] and response["action"] == "ignored_while_stopped"
            assert bridge.voice_control_state == "stopped" and not rt.capture.screen_enabled
        assert not rt.session.tasks
        response = bridge.submit_text_command("Reanuda")
        assert response["ok"] and bridge.voice_control_state == "listening"
        assert not rt.screen_consent.is_active() and not rt.capture.screen_enabled
    finally:
        bridge.stop()


def test_mute_and_mode_retire_work(rt):
    t = rt.desktop_turns.begin()
    rt.voice.set_skydive_action_mode("guide")
    assert t.cancelled()
    t = rt.desktop_turns.begin(True)
    with bind_turn(t):
        result, _, _ = rt.executor.execute_step(
            task_id="1", step_id="s", correlation_id="c", tool_name="open_application",
            arguments={"app": "notepad"}, mode=OperatingMode.OPERATOR,
        )
        assert result.error.code == "GUIDE_ONLY"
        rt.screen_consent.revoke()
        rt.screen_consent.grant()
        assert t.cancelled()
        result, status, _ = rt.executor.execute_step(
            task_id="1", step_id="s", correlation_id="c", tool_name="guide_on_screen",
            arguments={"goal": "Guardar"}, mode=OperatingMode.OPERATOR,
        )
        assert not result.ok and status == TaskStatus.CANCELLED
    before = rt.voice.mic_revision
    rt.voice.set_muted(False)
    rt.voice.set_muted(True)
    assert rt.voice.mic_revision == before + 2


def test_stale_guide_cannot_paint(rt, monkeypatch):
    ctx = {"anchor_hwnd": 100, "anchor_title": "Informe", "anchor_rect": None, "monitor_index": 1,
           "dpi_scale": 1.0, "monitor_bounds": {"left": 0, "top": 0, "width": 800, "height": 600}}
    monkeypatch.setattr(v, "get_foreground_window_title", lambda: "Informe")
    monkeypatch.setattr(v, "_resolve_guidance_window_context", lambda *a, **k: dict(ctx))
    monkeypatch.setattr(v, "_check_guidance_excluded_window", lambda *a, **k: "")
    marked = []
    rt.event_bus.subscribe("agent.guidance", lambda _, ev: marked.append(ev))

    def moved(*a, **kw):
        ctx["anchor_hwnd"] = 101
        return [{"name": "Guardar", "role": "Button", "rect": {"x": 250, "y": 300, "w": 84, "h": 32}}]

    monkeypatch.setattr(v, "_snapshot_foreground_uia_controls", moved)
    with bind_turn(rt.desktop_turns.begin(True)):
        task = rt.orchestrator.run_mission(UserRequest(text="Señala Guardar", source="skydive_guide"))
    assert task.status != TaskStatus.SUCCEEDED and not any(e["action"] == "show" for e in marked)
    assert next(iter(task.step_results.values()))["output"]["status"] == "stale_target"


@pytest.mark.asyncio
async def test_batch_waits_for_evidence_and_stops_after_failure(rt, monkeypatch):
    bridge = LiveVoiceBridge(rt, model="synthetic")
    dispatched = []
    answers = []

    async def dispatch(name, args):
        dispatched.append(name)
        await asyncio.sleep(0)
        return {"ok": True, "verified": name == "step_1"}

    async def send(**kw):
        answers.extend(kw["function_responses"])

    monkeypatch.setattr(bridge, "_run_voice_tool_body", dispatch)
    try:
        calls = [SimpleNamespace(name=f"step_{i}", args={}, id=str(i)) for i in (1, 2, 3)]
        await bridge._handle_tool_batch(SimpleNamespace(send_tool_response=send), asyncio.Lock(), calls)
        assert dispatched == ["step_1", "step_2"]
        assert answers[2].response["result"]["status"] == "skipped"
        out = bridge._coerce_executor_result(ToolResult(
            request_id="x", tool_name="test", ok=False, verified=False, output={"ok": True, "verified": True},
        ))
        no_evidence = bridge._apply_truthful_verification_gate(
            "operate_screen_and_web", {"status": "completed", "ok": True, "steps_completed": 1},
        )
        assert no_evidence["ok"] is False and no_evidence["verified"] is False
        assert not out["ok"] and not out["verified"]
    finally:
        bridge.stop()


@pytest.mark.asyncio
async def test_separate_voice_packets_and_stale_session(rt, monkeypatch):
    bridge = LiveVoiceBridge(rt, model="synthetic")
    dispatched, answers = [], []
    wait_for_first = asyncio.Event()
    start = asyncio.Event()

    async def dispatch(name, args):
        dispatched.append(name)
        start.set()
        await wait_for_first.wait()
        return {"ok": True, "verified": False}

    async def send(**kw):
        answers.extend(kw["function_responses"])

    monkeypatch.setattr(bridge, "_run_voice_tool_body", dispatch)
    session = SimpleNamespace(send_tool_response=send)
    lock = asyncio.Lock()
    try:
        bridge._session = session

        def packet(name):
            calls = [SimpleNamespace(name=name, args={}, id=name)]
            return bridge._handle_tool_batch(session, lock, calls)

        one = asyncio.create_task(packet("first"))
        await asyncio.wait_for(start.wait(), 2)
        two = asyncio.create_task(packet("second"))
        await asyncio.sleep(0)
        wait_for_first.set()
        await asyncio.gather(one, two)
        assert dispatched == ["first"] and answers[-1].response["result"]["status"] == "skipped"
        late = packet("old")
        bridge._user_turn_seq += 1
        await late
        assert dispatched == ["first"] and len(answers) == 2
    finally:
        bridge._session = None
        bridge.stop()


@pytest.mark.asyncio
async def test_local_recovery_without_cloud_key(rt, monkeypatch):
    bridge = LiveVoiceBridge(rt, model="synthetic")
    rt.voice.set_mic_muted(False)
    calls = []
    monkeypatch.setattr(rt, "secrets", SimpleNamespace(get_secret=lambda k: ""))
    monkeypatch.setattr(bridge, "_can_start_local_fallback_mic", lambda: True)

    async def simulated_source():
        calls.append("local")
        bridge.running = False

    monkeypatch.setattr(bridge, "_stream_local_fallback_mic", simulated_source)
    bridge.running = True
    try:
        await asyncio.wait_for(bridge._live_forever(), 2)
        assert calls == ["local"] and bridge._session is None and bridge._voice_unavailable
    finally:
        bridge.stop()


def test_nova_agent_cloud_cycles_with_keyboard_draft_and_accessibility(rt):
    from PySide6.QtTest import QTest

    app = QApplication.instance() or QApplication([])
    window = JarvisMainWindow(rt)
    try:
        rt.voice.set_muted(True)
        bar = window.skydive_bar
        window.summon_skydive_bar()
        app.processEvents()
        bar.inline_input.setText("Borrador local")
        for _ in range(4):
            assert "Nova Agent" in bar.controls.accessibleName()
            assert "nube" in bar.controls.dock.accessibleName()
            assert "Nova Agent" in bar.inline_input.accessibleName()
            QTest.mouseClick(bar.controls.dock, Qt.MouseButton.LeftButton)
            app.processEvents()
            assert bar.isVisible() and bar.is_collapsed and not bar.controls.isVisible()
            assert "Nova Agent" in bar.windowTitle() and "Nube flotante" in bar.accessibleName()
            assert "Nova Agent" in bar.toolTip() and "abrir la barra" in bar.accessibleDescription()
            assert v.is_jarvis_own_window(bar.windowTitle())
            assert not bar._stop_btn_rect.isEmpty()
            QTest.mouseClick(bar, Qt.MouseButton.LeftButton, pos=bar._badge_rect.center().toPoint())
            app.processEvents()
            assert bar.is_bar_mode and not bar.is_collapsed and not bar.controls.isVisible()
            assert "Barra flotante" in bar.accessibleName()
            assert bar.inline_input.text() == "Borrador local"
            assert not rt.screen_consent.is_active() and rt.voice.gate.mic_muted
            bar.focus_inline_input()
            app.processEvents()
    finally:
        window._release_ui_resources()


def test_real_qt_shortcuts_rejection_and_enter_release(rt):
    from PySide6.QtTest import QTest

    app = QApplication.instance() or QApplication([])
    window = JarvisMainWindow(rt)
    submitted = []
    try:
        window.summon_skydive_bar()
        b = window.skydive_bar
        entry = b.inline_input
        app.processEvents()
        QTest.keyClick(entry, Qt.Key.Key_G, Qt.KeyboardModifier.ControlModifier)
        assert b.action_mode == "guide" and b.controls.isVisible()
        QTest.keyClick(entry, Qt.Key.Key_D, Qt.KeyboardModifier.ControlModifier)
        assert b._is_mic_muted()
        QTest.keyClick(entry, Qt.Key.Key_D, Qt.KeyboardModifier.ControlModifier)
        assert not b._is_mic_muted()

        def submit(text):
            submitted.append(text)
            return {"ok": len(submitted) > 1, "error": "visual_operation_busy"}

        b._on_submit_text = submit
        entry.setText("Mejor, indica Guardar")
        QTest.keyPress(entry, Qt.Key.Key_Return)
        assert not submitted
        QTest.keyRelease(entry, Qt.Key.Key_Return)
        assert submitted == [entry.text()] and entry.text()
        QTest.keyClick(entry, Qt.Key.Key_Return)
        assert len(submitted) == 2 and not entry.text() and not b.controls.isVisible()
        assert b.windowFlags() & Qt.WindowType.WindowDoesNotAcceptFocus
    finally:
        window._release_ui_resources()


def test_queued_output_cannot_reappear_after_revoke(rt):
    app = QApplication.instance() or QApplication([])
    window = JarvisMainWindow(rt)
    try:
        window.switch_to_compact(force_skydive=True)
        bar = window.skydive_bar
        with bind_turn(rt.desktop_turns.begin(True)):
            rt.event_bus.publish("agent.guidance", {
                "action": "show", "annotations": [{"kind": "circle", "x": 108, "y": 82, "r": 12}]
            })
            rt.event_bus.publish("agent.skydive_bar", {"action": "text", "text": "Antigua", "show_card": True})
        rt.screen_consent.revoke()
        app.processEvents()
        assert bar.last_reply_text != "Antigua" and not window.guidance_overlay.active_annotations_count
    finally:
        window._release_ui_resources()


@pytest.mark.asyncio
async def test_muting_closes_synthetic_device_and_drops_frame(rt, monkeypatch):
    from jarvis.voice import live_session as live

    opened, closed = asyncio.Event(), asyncio.Event()
    frames = []

    class Stream:
        def __init__(self, **kwargs):
            pass

        def __enter__(self):
            opened.set()
            return self

        def __exit__(self, *args):
            closed.set()

    async def send(**kwargs):
        frames.append(kwargs)

    monkeypatch.setattr(live, "sd", SimpleNamespace(RawInputStream=Stream))
    bridge = LiveVoiceBridge(rt, model="synthetic")
    bridge.running = True
    monkeypatch.setattr(bridge, "_schedule_loopback_sync", lambda: None)
    monkeypatch.setattr(bridge, "_meet_bridge", lambda: None)
    lock = asyncio.Lock()
    await lock.acquire()
    task = asyncio.create_task(bridge._stream_mic(SimpleNamespace(send_realtime_input=send), lock))
    try:
        await asyncio.sleep(0.1)
        assert not opened.is_set()
        rt.voice.set_mic_muted(False)
        await asyncio.wait_for(opened.wait(), 2)
        await bridge._audio_in_q.put(((bridge._control_epoch, rt.voice.mic_revision), bytes(640)))
        await asyncio.sleep(0.03)
        rt.voice.set_mic_muted(True)
        lock.release()
        await asyncio.wait_for(closed.wait(), 2)
        assert not frames
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        bridge.stop()


def test_redirect_retires_only_the_previous_operator(rt):
    bridge = LiveVoiceBridge(rt, model="synthetic")
    try:
        old = rt.desktop_turns.begin()
        bridge._visual_owner = old
        fresh = rt.desktop_turns.begin()
        bridge._trigger_visual_redirect(redirect_text="Revisar")
        with bind_turn(old):
            assert v.is_visual_safety_stop_set()
        with bind_turn(fresh):
            assert not v.is_visual_safety_stop_set()
        v.trigger_visual_safety_stop()
        bridge._trigger_visual_redirect(redirect_text="Revisar")
        assert v.is_visual_safety_stop_set()
    finally:
        bridge.stop()


def test_correction_while_local_order_pending(rt, monkeypatch):
    bridge = LiveVoiceBridge(rt, model="synthetic")
    started, release, finished = threading.Event(), threading.Event(), threading.Event()
    committed = []

    def handler(args):
        if "Norte" in args["goal"]:
            started.set()
            release.wait(4)
        from jarvis.core.desktop_turn import stale_turn
        if not stale_turn():
            committed.append(args["goal"])
            finished.set()
        return {"ok": True, "visual_decision_verified": True, "status": "completed"}

    monkeypatch.setattr(rt.registry.get("local_edit_text"), "handler", handler)
    try:
        assert bridge.submit_text_command("Escribe: Norte")["ok"]
        assert started.wait(4)
        assert bridge.submit_text_command("Mejor, escribe: Sur")["redirected"]
        release.set()
        assert finished.wait(5)
        assert committed == ["escribe: Sur"]
    finally:
        release.set()
        deadline = time.monotonic() + 4
        while bridge._local_text_inflight and time.monotonic() < deadline:
            time.sleep(0.01)
        bridge.stop()


# Two separate Windows processes, each with its own hidden EDIT. The process
# only reads/writes its own HWND. No ShowWindow, global input or clipboard.
_CHILD = r"""
import ctypes as c
from ctypes import wintypes as w
import sys, threading
u = c.windll.user32
u.CreateWindowExW.restype = c.c_void_p
parent = u.CreateWindowExW(0, "STATIC", "Ensayo", 0x80000000, 0, 0, 300, 80, None, None, None, None)
if not parent or u.IsWindowVisible(w.HWND(parent)):
    raise RuntimeError("Hidden parent unavailable")
h = u.CreateWindowExW(0, "EDIT", "", 0x50000080, 12, 12, 240, 40, w.HWND(parent), 101, None, None)
if not h or u.IsWindowVisible(w.HWND(h)):
    raise RuntimeError("Hidden EDIT unavailable")
print(h, flush=True)
h = c.c_void_p(h)
def read_requests():
    try:
        for line in sys.stdin:
            value = line.rstrip("\r\n")
            if value == "close": break
            if value.startswith("set "):
                assert u.SetWindowTextW(h, value[4:])
            buf = c.create_unicode_buffer(128)
            u.GetWindowTextW(h, buf, 128)
            print(buf.value, flush=True)
    finally:
        u.PostMessageW(h, 0x10, 0, 0)
threading.Thread(target=read_requests, daemon=True).start()
msg = w.MSG()
while u.IsWindow(h) and u.GetMessageW(c.byref(msg),None,0,0) > 0:
    u.TranslateMessage(c.byref(msg))
    u.DispatchMessageW(c.byref(msg))
u.DestroyWindow(w.HWND(parent))
"""


# The test provider may only inspect the two invisible editors owned by our
# newly created subprocesses. Never request focus, enumerate the desktop or
# relax the foreground checks in the production UI Automation worker.
_UIA_CLIENT = r"""
$ErrorActionPreference = "Stop"
Add-Type -AssemblyName UIAutomationClient
Add-Type -AssemblyName UIAutomationTypes
$owners = @{}
foreach ($item in ($env:NOVA_QA_EDITORS -split ",")) {
    $h,$p = $item.Split("/")
    $owners[$h] = [int]$p
}
[Console]::WriteLine("ready")
while ($line = [Console]::ReadLine()) {
    if ($line -eq "close") { break }
    $h,$op,$text = $line.Split("/")
    if (!$owners.ContainsKey($h)) { throw "Unrecognized editor" }
    $element = [System.Windows.Automation.AutomationElement]::FromHandle([IntPtr]::new([int64]$h))
    if ($element.Current.ProcessId -ne $owners[$h] -or $element.Current.ClassName -ne "Edit" -or
        $element.Current.IsPassword -or $element.Current.NativeWindowHandle -ne [int64]$h) {
        throw "Wrong editor"
    }
    [Console]::WriteLine("editor/" + ($element.GetRuntimeId() -join ":"))
}
"""


@pytest.fixture
def uia_editor_provider(editors, request):
    import ctypes
    import os
    from ctypes import wintypes

    if request.node.callspec.params["scenario"] != "native_uia":
        yield None
        return
    owners = ",".join(f"{p.hwnd}/{p.pid}" for p in editors.values())
    command64 = base64.b64encode(_UIA_CLIENT.encode("utf-16le")).decode()
    proc = subprocess.Popen(
        ["powershell", "-NoProfile", "-NonInteractive", "-EncodedCommand", command64],
        text=True, env={**os.environ, "NOVA_QA_EDITORS": owners}, stdin=subprocess.PIPE,
        stdout=subprocess.PIPE, creationflags=subprocess.CREATE_NO_WINDOW,
    )
    try:
        assert proc.stdout.readline().strip() == "ready"

        bindings = {p.hwnd: p for p in editors.values()}
        identities = {}
        u = ctypes.windll.user32

        def access(hwnd, action, expected):
            # Hidden classic EDITs can lack UIA ValuePattern. UIA verifies
            # identity. Only these two test HWNDs accept WM_GET/SETTEXT.
            target = bindings[hwnd]
            assert expected in ("Marfil", "Azul") and target.poll() is None
            proc.stdin.write(f"{hwnd}/{action}/{expected}\n")
            proc.stdin.flush()
            line = proc.stdout.readline().strip()
            assert line.startswith("editor/") and line[7:]
            assert identities.setdefault(hwnd, line) == line
            h = wintypes.HWND(hwnd)

            def send(msg, size, data):
                pid, result = wintypes.DWORD(), ctypes.c_size_t()
                u.GetWindowThreadProcessId(h, ctypes.byref(pid))
                assert pid.value == target.pid and target.poll() is None and not u.IsWindowVisible(h)
                assert u.SendMessageTimeoutW(h, msg, size, data, 2, 1000, ctypes.byref(result))
                return result.value

            buf = ctypes.create_unicode_buffer(128)
            send(13, len(buf), buf)
            if action == "commit":
                assert not buf.value and send(12, 0, ctypes.c_wchar_p(expected))
                send(13, len(buf), buf)
                assert buf.value == expected
            return buf.value

        yield access
    finally:
        if proc.poll() is None:
            proc.stdin.write("close\n")
            proc.stdin.flush()
            proc.wait(timeout=5)


@pytest.fixture
def editors():
    if sys.platform != "win32":
        pytest.skip("requires Win32")
    procs = {}
    try:
        for title in ("Notas Norte", "Notas Sur"):
            p = subprocess.Popen([sys.executable, "-B", "-S", "-u", "-c", _CHILD],
                                 stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                 text=True, creationflags=subprocess.CREATE_NO_WINDOW)
            procs[title] = p
            p.hwnd = int(p.stdout.readline().strip())
        yield procs
    finally:
        for proc in procs.values():
            if proc.poll() is None:
                proc.stdin.write("close\n")
                proc.stdin.flush()
                proc.wait(timeout=4)


def command(proc, value="get"):
    proc.stdin.write(value + "\n")
    proc.stdin.flush()
    return proc.stdout.readline().rstrip("\r\n")


@pytest.mark.parametrize("scenario", ["success", "bar", "user", "duplicate", "revoke", "verification", "stop", "native_uia"])
def test_windows_pair(rt, monkeypatch, editors, scenario, uia_editor_provider):
    """Real hidden editors. Simulated focus and input. native_uia also queries UIA from another process."""
    assert parse_window_pair(GOAL) and not parse_window_pair(GOAL.replace("Proyecto", "Clave"))
    titles = list(editors)
    windows = [{"title": title, "pid": p.pid, "hwnd": p.hwnd} for title, p in editors.items()]
    if scenario == "duplicate":
        windows.append({**windows[-1], "hwnd": 90})
    foreground = [editors[titles[0]].hwnd]
    takeover = [False]
    commits = []
    owners = {p.hwnd: p for p in editors.values()}
    monkeypatch.setattr(wc, "list_interactive_windows", lambda **kw: windows)
    monkeypatch.setattr(v, "_request_draft_focus", lambda h: foreground.__setitem__(0, h) is None)
    monkeypatch.setattr(v, "get_foreground_hwnd", lambda: foreground[0])
    monkeypatch.setattr(v, "verify_foreground_hwnd", lambda h: foreground[0] == h)
    monkeypatch.setattr(v, "get_foreground_window_title",
                        lambda: next(w["title"] for w in windows if w["hwnd"] == foreground[0]))
    monkeypatch.setattr(v, "_local_uia_geometry", lambda h: {
        "ok": True, "width": 800, "height": 600, "monitor_left": 0, "monitor_top": 0,
    })
    monkeypatch.setattr(v, "_detect_physical_mouse_takeover", lambda *a, **kw: takeover[0])

    def transport(hwnd, *args, edit=None, **kwargs):
        assert hwnd == foreground[0] and edit["label"] == "Proyecto"
        op, expected = edit["action"], edit["value"]
        p = owners[hwnd]
        state = uia_editor_provider(hwnd, "inspect", expected) if uia_editor_provider else command(p)
        if op == "commit":
            assert edit["identity"] == str(hwnd) and edit["revision"] == "empty" and not state
            commits.append(expected)
            state = uia_editor_provider(hwnd, op, expected) if uia_editor_provider else command(p, "set " + expected)
            if scenario == "user":
                takeover[0] = True
            if scenario == "revoke":
                rt.screen_consent.revoke()
            if scenario == "stop":
                v.trigger_visual_safety_stop()
        if scenario == "verification" and op == "verify":
            state = command(p, "set manual")
        return [{"ok": True, "attempted": op == "commit", "identity": str(hwnd),
                 "revision": state or "empty", "state": "equal" if state == expected else "other" if state else "empty"}]

    monkeypatch.setattr(WORKER, "query", transport)
    if scenario in ("bar", "native_uia"):
        app = QApplication.instance() or QApplication([])
        rt.voice.skydive_silent_mode = True
        rt.live_voice = LiveVoiceBridge(rt, model="synthetic")
        window = JarvisMainWindow(rt)
        try:
            window.summon_skydive_bar()
            bar = window.skydive_bar
            bar.inline_input.setText(GOAL)
            bar.inline_input.returnPressed.emit()
            deadline = time.monotonic() + (18 if uia_editor_provider else 6)
            while rt.live_voice._local_text_inflight and time.monotonic() < deadline:
                app.processEvents()
                time.sleep(0.01)
            assert not rt.live_voice._local_text_inflight and not bar.inline_input.text()
            bar.process_pending_events()
            assert bar.task_pill_verified is True and "2 borradores" in bar.task_pill_text
            task = next(t for t in rt.session.tasks.values() if t.goal == GOAL)
            assert task.source == "skydive_local"
        finally:
            window._release_ui_resources()
            rt.live_voice.stop()
            rt.live_voice = None
    else:
        with bind_turn(rt.desktop_turns.begin()):
            task = rt.orchestrator.run_mission(UserRequest(text=GOAL, source="skydive_local"))
    actual = [command(p) for p in editors.values()]
    if scenario in ("success", "bar", "native_uia"):
        assert task.status == TaskStatus.SUCCEEDED, task.response_text
        assert actual == commits == ["Marfil", "Azul"]
        assert task.evidence[-1]["verified"] is True
    else:
        assert task.status != TaskStatus.SUCCEEDED
        assert not actual[1] and len(commits) <= 1
        if scenario == "duplicate":
            assert not commits
    assert not list(rt.data_dir.rglob("*.jpg"))
