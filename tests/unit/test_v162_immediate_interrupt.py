"""Interruptions in real operator code, with synthetic observations and no system input."""

from __future__ import annotations

import asyncio
import ctypes
import json
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest

from jarvis.core.desktop_turn import bind_turn
from jarvis.core.state import BoundedEventBus, CancellationToken
from jarvis.tools import visual_agent as va
from jarvis.tools import windows_control as wc
from jarvis.tools.registry import InMemoryToolRegistry
from jarvis.voice.audio import VoiceSubsystem
from jarvis.voice.live_session import LiveVoiceBridge


@pytest.fixture
def desktop(tmp_path, monkeypatch):
    d = SimpleNamespace(
        pos=(100, 100),
        clicks=[],
        bus=BoundedEventBus(),
        token=CancellationToken(),
        reg=InMemoryToolRegistry(),
        data_dir=tmp_path,
    )
    d.frame = {"ok": True, "width": 800, "height": 600, "jpeg_bytes": b"synthetic", "window_title": "QA"}
    d.capture = SimpleNamespace(screen_enabled=True, capture_screen=lambda **kw: d.frame)
    d.step = va.parse_visual_operator_step(
        {"status": "continue", "action": "click", "x_norm": 500, "y_norm": 400, "element_label": "Abrir"},
        800,
        600,
    )
    monkeypatch.setattr(va, "_get_physical_cursor_pos", lambda: d.pos)
    monkeypatch.setattr(va, "_detect_physical_keyboard_takeover", lambda **kw: False)
    monkeypatch.setattr(va, "_resolve_key_state_fn", lambda: None)
    monkeypatch.setattr(va._GlobalEscapeMonitor, "start", lambda self: None)
    monkeypatch.setattr(va, "get_foreground_hwnd", lambda: 0)
    monkeypatch.setattr(va, "get_foreground_window_title", lambda: "QA")
    monkeypatch.setattr(va, "_get_foreground_process_name", lambda *a, **kw: "qa.exe")
    monkeypatch.setattr(va, "_snapshot_foreground_uia_controls", lambda *a, **kw: [])
    monkeypatch.setattr(va, "_focus_target_environment", lambda **kw: {"ok": True})
    monkeypatch.setattr(va, "_focus_any_browser_or_previous_window", lambda **kw: {"ok": True})
    monkeypatch.setattr(va, "decide_next_visual_step", lambda *a, **kw: d.step)
    monkeypatch.setattr(va, "perform_click_at", lambda x, y, **kw: d.clicks.append((x, y)) or (x, y))
    monkeypatch.setattr(wc, "release_all_held_inputs", lambda: {"ok": True})
    monkeypatch.setattr(va._VISION_HTTP, "post", lambda *a, **kw: pytest.fail("unexpected cloud request"))
    va.reset_visual_action_dedup()
    va.register_visual_agent_tools(
        d.reg,
        capture_service=d.capture,
        secrets=SimpleNamespace(get_secret=lambda key: "synthetic"),
        data_dir=tmp_path,
        event_bus=d.bus,
        cancel_token=d.token,
    )
    d.run = d.reg.get("operate_screen_and_web").handler
    d.args = {"goal": "Haz clic en Abrir", "speed": "turbo", "max_steps": 1}
    yield d
    va.reset_visual_action_dedup()


class BlockedRead:
    """The result becomes available only after the cancellation assertion."""

    def __init__(self, result):
        self.entered = threading.Event()
        self.release = threading.Event()
        self.finished = threading.Event()
        self.result = result

    def __call__(self, *args, **kwargs):
        self.entered.set()
        try:
            assert self.release.wait(5), "observation was never released"
            return self.result
        finally:
            self.finished.set()


def _assert_fast_interrupt(run, read, interrupt, expected, label):
    with ThreadPoolExecutor(max_workers=1) as worker:
        operation = worker.submit(run)
        try:
            assert read.entered.wait(3)
            started = time.perf_counter()
            interrupt()
            result = operation.result(timeout=0.5)
            elapsed = time.perf_counter() - started
            assert result["status"] in (expected if isinstance(expected, tuple) else (expected,))
            assert not result.get("verified")
            assert not read.finished.is_set() and elapsed < 0.5
            print(f"{label} -> {result['status']}: {elapsed * 1000:.2f} ms")
            # Re-enabling the UI must not grant the discarded response a new request.
            va.clear_visual_safety_stop()
            va.clear_visual_pause()
        finally:
            read.release.set()
        assert read.finished.wait(1)
    return result


@pytest.mark.parametrize("stage", ["capture", "uia", "vision", "roi", "locate", "ocr"])
def test_mouse_takes_control_while_read_is_still_blocked(desktop, monkeypatch, stage):
    d = desktop
    read = BlockedRead(d.step)
    run = lambda: d.run(d.args)  # noqa: E731
    if stage == "capture":
        read.result = d.frame
        d.capture.capture_screen = read
    elif stage == "uia":
        read.result = []
        monkeypatch.setattr(va, "_snapshot_foreground_uia_controls", read)
    elif stage == "vision":
        monkeypatch.setattr(va, "decide_next_visual_step", read)
    elif stage == "roi":
        monkeypatch.setattr(va, "crop_jpeg_region", lambda *a: {**d.frame, "jpeg_bytes": b"crop"})
        monkeypatch.setattr(
            va,
            "decide_next_visual_step",
            lambda jpg, *a, **kw: read() if jpg == b"crop" else {"ok": True, "action": "inspect_region"},
        )
    elif stage == "locate":
        read.result = {"ok": True, "found": True, "px": 400, "py": 240}
        monkeypatch.setattr(va, "locate_element_on_screen", read)
        run = lambda: d.reg.get("interact_with_screen").handler(d.args)  # noqa: E731
    else:
        read.result = {"ok": True, "lines": [{"text": "Abrir", "x": 380, "y": 229, "w": 40, "h": 22}]}
        monkeypatch.setattr(va, "recognize_ocr_boxes_windows", read)
        run = lambda: d.reg.get("find_on_screen").handler(  # noqa: E731
            {"query": "Abrir", "click_when_found": True, "max_scrolls": 0}
        )
    out = _assert_fast_interrupt(run, read, lambda: setattr(d, "pos", (119, 100)), "yielded_to_user", stage)
    assert d.clicks == [] and not out.get("steps_completed")
    if stage == "vision":
        assert out["can_resume"] is True


@pytest.mark.parametrize("signal", ["stop", "token", "stop_then_clear"])
def test_stop_permanently_retires_pending_vision(desktop, monkeypatch, signal):
    d = desktop
    read = BlockedRead(d.step)
    monkeypatch.setattr(va, "decide_next_visual_step", read)

    def interrupt():
        if signal == "token":
            d.token.cancel()
        else:
            va.trigger_visual_safety_stop()
            if signal == "stop_then_clear":
                va.clear_visual_safety_stop()

    _assert_fast_interrupt(lambda: d.run(d.args), read, interrupt, "stopped_by_user", signal)
    assert not d.clicks


def _voice_bridge(d):
    voice = VoiceSubsystem(language="es", prefs_path=d.data_dir / "prefs.json")
    rt = SimpleNamespace(
        data_dir=d.data_dir,
        config=SimpleNamespace(data_dir=d.data_dir),
        event_bus=d.bus,
        voice=voice,
        capture=d.capture,
        registry=None,
        orchestrator=None,
        store=None,
        logger=None,
        secrets=SimpleNamespace(get_secret=lambda key: ""),
    )
    bridge = LiveVoiceBridge(rt, model="synthetic")
    bridge.running = bridge._visual_op_inflight = True
    return bridge


@pytest.mark.parametrize("inflight", [True, False])
def test_live_para_beats_audio_cleanup_and_same_message_tool(desktop, monkeypatch, inflight):
    d = desktop
    read = BlockedRead(d.step)
    monkeypatch.setattr(va, "decide_next_visual_step", read)
    bridge = _voice_bridge(d)
    bridge._visual_op_inflight = inflight
    audio = []
    monkeypatch.setattr(bridge, "interrupt_audio", lambda **kw: audio.append(va.is_visual_safety_stop_set()))
    monkeypatch.setattr(bridge, "_get_effective_active_window_title", lambda: pytest.fail("late STOP"))
    monkeypatch.setattr(bridge, "_handle_tool_batch", lambda *a: pytest.fail("same-message tool ran"))

    async def receive():
        yield SimpleNamespace(
            server_content=SimpleNamespace(
                input_transcription=SimpleNamespace(text="¡Para!"), interrupted=True, turn_complete=False
            ),
            tool_call=SimpleNamespace(function_calls=[object()]),
        )
        bridge.running = False

    def interrupt():
        asyncio.run(bridge._receive_loop(SimpleNamespace(receive=receive), asyncio.Lock()))
        assert audio and all(audio)
        assert bridge.voice_control_state == "stopped"

    try:
        _assert_fast_interrupt(
            lambda: d.run(d.args), read, interrupt, ("stopped_by_user", "superseded"), "live transcript"
        )
        state = json.loads(bridge._visual_latest_session_path().read_text(encoding="utf-8"))
        assert state["status"] == "cancelled" and not state["can_resume"]
        assert not d.clicks
    finally:
        bridge.stop()


def test_bound_turn_stops_before_audio_cleanup_or_vision_finishes(desktop, monkeypatch):
    d = desktop
    bridge = _voice_bridge(d)
    turn = bridge._turns.begin()
    read = BlockedRead(d.step)
    cleanup = BlockedRead(None)
    monkeypatch.setattr(va, "decide_next_visual_step", read)
    monkeypatch.setattr(bridge, "interrupt_audio", cleanup)

    def run():
        with bind_turn(turn):
            return d.run(d.args)

    async def receive():
        yield SimpleNamespace(
            server_content=SimpleNamespace(
                input_transcription=SimpleNamespace(text="para"), interrupted=False, turn_complete=False
            )
        )
        bridge.running = False

    def stop():
        asyncio.run(bridge._receive_loop(SimpleNamespace(receive=receive), asyncio.Lock()))

    with ThreadPoolExecutor(max_workers=2) as workers:
        try:
            operation = workers.submit(run)
            assert read.entered.wait(2)
            t = time.perf_counter()
            stopped = workers.submit(stop)
            assert cleanup.entered.wait(0.5)
            result = operation.result(timeout=0.5)
            elapsed = time.perf_counter() - t
            assert elapsed < 0.5
            assert turn.cancelled() and result["status"] in {"stopped_by_user", "superseded"}
            assert not stopped.done() and not read.finished.is_set()
            assert not result.get("steps_completed") and not d.clicks
            print(f"retired bound turn with audio + vision blocked after {elapsed * 1000:.2f}ms")
        finally:
            cleanup.release.set()
            read.release.set()
        assert read.finished.wait(1)
        stopped.result(timeout=2)
        assert not d.clicks
        bridge.stop()
        va.clear_visual_safety_stop()


@pytest.mark.parametrize("batch", [False, True])
def test_mouse_after_decision_before_dispatch_blocks_first_click(desktop, monkeypatch, batch):
    d = desktop

    def intervene(*args):
        d.pos = (300, 250)
        return None

    monkeypatch.setattr(va, "_check_visual_action_duplicate", intervene)
    if batch:
        d.step = {
            "ok": True,
            "status": "continue",
            "action": "batch_actions",
            "blocker_type": "none",
            "actions": [d.step, d.step],
        }
    out = d.run(d.args)
    assert out["status"] == "yielded_to_user" and out["steps_completed"] == 0
    assert not d.clicks


@pytest.mark.parametrize("when", ["unreadable", "approach", "before_down", "pressed", "between", "none"])
def test_win32_click_boundary_and_mandatory_release(desktop, monkeypatch, when):
    d = desktop
    moves, pulses = [], []

    def get_pos(ptr):
        if when == "unreadable":
            return 0
        ptr._obj.x, ptr._obj.y = d.pos
        return 1

    def move(x, y):
        moves.append((x, y))
        d.pos = (x + 60, y) if when == "approach" else (x, y)
        return 1

    def send(count, ptr, size):
        pulses.append(ptr._obj.union.mi.dwFlags)
        if when == "pressed":
            va.trigger_visual_safety_stop()
        return count

    def wait(seconds):
        if when == "between" and seconds == 0.035:
            d.pos = (550, 250)

    def before_click(topic, payload):
        if when == "before_down" and payload["state"] == "double_click":
            d.pos = (700, 450)

    d.bus.subscribe("agent.cursor", before_click)
    fake = SimpleNamespace(GetCursorPos=get_pos, SetCursorPos=move, SendInput=send)
    monkeypatch.setattr(
        wc,
        "ctypes",
        SimpleNamespace(windll=SimpleNamespace(user32=fake), byref=wc.ctypes.byref, sizeof=wc.ctypes.sizeof),
    )
    monkeypatch.setattr(wc, "_ensure_dpi_awareness", lambda: None)
    monkeypatch.setattr(wc, "clamp_to_virtual_screen", lambda x, y: (x, y))
    monkeypatch.setattr(wc, "time", SimpleNamespace(sleep=wait))
    monkeypatch.setattr(wc, "os", SimpleNamespace(name="nt"))
    wc.perform_click_at(400, 240, action="double_click", event_bus=d.bus)
    count = {"none": 2, "pressed": 1, "between": 1}.get(when, 0)
    assert pulses == [wc.MOUSEEVENTF_LEFTDOWN, wc.MOUSEEVENTF_LEFTUP] * count
    if when == "approach":
        assert len(moves) == 1


@pytest.mark.parametrize("action", ["type_text", "clear_and_type", "select_dropdown"])
def test_takeover_prevents_typing_after_click(desktop, monkeypatch, action):
    d = desktop
    wc.register_advanced_windows_tools(d.reg, workspace_root=d.data_dir)
    handler = d.reg.get("keyboard_mouse_action").handler

    def no_typing(*a, **kw):
        pytest.fail("input after user takeover")

    def fake_click(x, y, **kw):
        d.pos = (600, 300)
        return x, y

    fake = SimpleNamespace(GetCursorPos=lambda ptr: 1)
    monkeypatch.setattr(
        wc, "ctypes", SimpleNamespace(windll=SimpleNamespace(user32=fake), byref=wc.ctypes.byref)
    )
    monkeypatch.setattr(wc, "os", SimpleNamespace(name="nt"))
    monkeypatch.setattr(wc, "_read_pointer_position", lambda: d.pos)
    monkeypatch.setattr(wc, "perform_click_at", fake_click)
    monkeypatch.setattr(wc, "_send_unicode_text", no_typing)
    monkeypatch.setattr(wc, "send_clear_and_type", no_typing)
    monkeypatch.setattr(wc, "select_dropdown_option", no_typing)
    out = handler({"action": action, "x": 200, "y": 220, "text": "QA"})
    assert out["status"] == "yielded_to_user" and not out["retry_safe"]


def test_stationary_press_during_capture_cancels_pending_click(desktop, monkeypatch):
    d = desktop
    read = BlockedRead(d.frame)
    d.capture.capture_screen = read
    down = threading.Event()
    monkeypatch.setattr(
        va, "_resolve_key_state_fn", lambda: lambda vk: 0x8000 if down.is_set() and vk == 1 else 0
    )
    _assert_fast_interrupt(
        lambda: d.reg.get("interact_with_screen").handler(d.args),
        read,
        down.set,
        "yielded_to_user",
        "stationary mouse",
    )
    assert not d.clicks


@pytest.mark.parametrize("takeover", [False, True])
def test_drag_owns_only_its_own_moves_and_always_releases(desktop, monkeypatch, takeover):
    d = desktop
    pulses = []
    moves = []

    def get_pos(ptr):
        ptr._obj.x, ptr._obj.y = d.pos
        return 1

    def move(x, y):
        moves.append((x, y))
        d.pos = (x + 80, y) if takeover and pulses else (x, y)
        return 1

    def send(count, ptr, size):
        pulses.append(ptr._obj.union.mi.dwFlags)
        return count

    fake = SimpleNamespace(GetCursorPos=get_pos, SetCursorPos=move, SendInput=send)
    monkeypatch.setattr(
        wc,
        "ctypes",
        SimpleNamespace(windll=SimpleNamespace(user32=fake), byref=wc.ctypes.byref, sizeof=wc.ctypes.sizeof),
    )
    monkeypatch.setattr(wc, "_ensure_dpi_awareness", lambda: None)
    monkeypatch.setattr(wc, "clamp_to_virtual_screen", lambda x, y: (x, y))
    monkeypatch.setattr(wc, "time", SimpleNamespace(sleep=lambda seconds: None))
    monkeypatch.setattr(wc, "os", SimpleNamespace(name="nt"))
    pointer = wc.PointerWatch(lambda: d.pos)
    with wc.visual_input_cancel_scope(lambda: False, pointer=pointer):
        wc.perform_drag_drop(110, 110, 450, 280, steps=4)
        assert wc.visual_input_cancelled() is takeover
    assert pulses == [wc.MOUSEEVENTF_LEFTDOWN, wc.MOUSEEVENTF_LEFTUP]
    assert (moves[-1] == (450, 280)) is not takeover


def test_retired_watcher_cannot_click_on_restart(desktop, monkeypatch):
    d = desktop
    read = BlockedRead({"lines": [{"text": "Saltar anuncio", "x": 10, "y": 20, "w": 80, "h": 20}]})
    monkeypatch.setattr(va, "get_foreground_window_title", lambda: "YouTube - Google Chrome")
    monkeypatch.setattr(va, "recognize_ocr_boxes_windows", read)
    watcher = va.VideoAdSkipWatcher()
    try:
        watcher.start(d.capture)
        assert read.entered.wait(2)
        old = watcher._thread
        watcher.stop()
        watcher.start(None)
        read.release.set()
        old.join(timeout=0.5)
        assert not old.is_alive() and read.finished.wait(1)
        assert not d.clicks and watcher.skipped_count == 0
    finally:
        watcher.stop()
        read.release.set()


@pytest.mark.parametrize("busy", [False, True])
def test_local_short_stop_during_visual_work_bypasses_normal_silence(desktop, monkeypatch, busy):
    bridge = _voice_bridge(desktop)
    recognized = []

    def transcribe(*args, **kwargs):
        recognized.append(True)
        return "¡Para!"

    monkeypatch.setattr(bridge.runtime.voice, "stt", SimpleNamespace(transcribe_pcm16=transcribe))
    try:
        # Synthetic 200 ms segment, simulated clock, no recording or actual decoder.
        segment = bytes(6400)
        bridge.process_local_fallback_pcm(segment, speech_detected=True, now=1.0, sync=True)
        assert (
            bridge.process_local_fallback_pcm(b"", speech_detected=False, now=1.1, sync=True)["action"]
            == "waiting_silence"
        )
        if busy:
            bridge._local_fallback_stt_inflight = True
            deferred = bridge.process_local_fallback_pcm(b"", speech_detected=False, now=1.17, sync=True)
            assert deferred["action"] == "stt_busy" and not recognized
            bridge._local_fallback_stt_inflight = False
        result = bridge.process_local_fallback_pcm(b"", speech_detected=False, now=1.18, sync=True)
        assert result["dispatched"] and result["state"] == "stopped"
        assert va.is_visual_safety_stop_set() and recognized == [True]
    finally:
        bridge.stop()


def test_nested_scope_cannot_mask_stop_or_revive_on_clear(desktop):
    with wc.visual_input_cancel_scope(lambda: False):
        va.trigger_visual_safety_stop()
        va.clear_visual_safety_stop()
        with wc.visual_input_cancel_scope(lambda: False):
            assert wc.visual_input_cancelled()
    assert not wc.visual_input_cancelled()


def test_takeover_during_scroll_verification_cancels_fallback_click(desktop, monkeypatch):
    d = desktop
    read = BlockedRead({**d.frame, "screen_changed": False})
    monkeypatch.setattr(va, "_wait_for_ui_settle", read)
    monkeypatch.setattr(va, "send_mouse_wheel", lambda *a, **kw: {"ok": True, "x": 100, "y": 100})
    monkeypatch.setattr(va, "send_vk_combo", lambda *a: pytest.fail("fallback sent after takeover"))
    d.step["action"] = "scroll_down"
    _assert_fast_interrupt(
        lambda: d.run(d.args),
        read,
        lambda: setattr(d, "pos", (400, 160)),
        "yielded_to_user",
        "scroll verification",
    )
    assert not d.clicks


@pytest.mark.skipif(sys.platform != "win32", reason="requires a Win32 message-only control")
def test_private_windows_button_never_receives_cancelled_click(desktop, monkeypatch):
    # A real Win32 checkbox owned by this thread, without a visible window, focus,
    # system cursor movement, global input injection or access to any other application.
    from ctypes import wintypes

    user32 = ctypes.WinDLL("user32", use_last_error=True)
    create = user32.CreateWindowExW
    create.restype = wintypes.HWND
    create.argtypes = [
        wintypes.DWORD,
        wintypes.LPCWSTR,
        wintypes.LPCWSTR,
        wintypes.DWORD,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        wintypes.HWND,
        wintypes.HMENU,
        wintypes.HINSTANCE,
        ctypes.c_void_p,
    ]
    send = user32.SendMessageW
    send.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
    send.restype = ctypes.c_ssize_t
    user32.DestroyWindow.argtypes = [wintypes.HWND]
    hwnd_message, bs_autocheckbox = -3, 3
    get_check, set_check, click = 0x00F0, 0x00F1, 0x00F5
    parent = create(0, "STATIC", "", 0, 0, 0, 80, 50, hwnd_message, None, None, None)
    assert parent
    d = desktop
    try:
        ws_child = 0x40000000
        hwnd = create(0, "BUTTON", "", ws_child | bs_autocheckbox, 0, 0, 40, 20, parent, None, None, None)
        assert hwnd

        def private_click(x, y, **kwargs):
            d.clicks.append((x, y))
            send(hwnd, click, 0, 0)
            return x, y

        monkeypatch.setattr(va, "perform_click_at", private_click)
        monkeypatch.setattr(va, "_wait_for_ui_settle", lambda *a, **kw: d.frame)
        d.run(d.args)
        assert len(d.clicks) == 1 and send(hwnd, get_check, 0, 0) == 1
        send(hwnd, set_check, 0, 0)
        va.reset_visual_action_dedup()

        def late_decision(*args, **kw):
            va.trigger_visual_safety_stop()
            va.clear_visual_safety_stop()
            return d.step

        monkeypatch.setattr(va, "decide_next_visual_step", late_decision)
        assert d.run(d.args)["status"] == "stopped_by_user"
        assert len(d.clicks) == 1 and send(hwnd, get_check, 0, 0) == 0
    finally:
        assert user32.DestroyWindow(parent)


def test_takeover_while_focusing_cancels_first_click(desktop, monkeypatch):
    d = desktop

    def focus(**kwargs):
        d.pos = (120, 100)
        return {"ok": True}

    monkeypatch.setattr(va, "_focus_target_environment", focus)
    monkeypatch.setattr(va, "_wait_for_ui_settle", lambda *a, **kw: d.frame)
    out = d.run({**d.args, "target_app": "QA"})
    assert not d.clicks and out["status"] == "yielded_to_user"


def test_yield_does_not_release_the_humans_mouse_button(monkeypatch):
    def key_state(vk):
        return 0x8000 if vk == wc.VK_LBUTTON else 0

    fake = SimpleNamespace(
        GetAsyncKeyState=key_state, SendInput=lambda *args: pytest.fail("synthetic mouse-up")
    )
    monkeypatch.setattr(wc, "ctypes", SimpleNamespace(windll=SimpleNamespace(user32=fake)))
    monkeypatch.setattr(wc, "os", SimpleNamespace(name="nt"))
    watch = wc.PointerWatch(lambda: (100, 100))
    with wc.visual_input_cancel_scope(lambda: False, pointer=watch):
        assert wc.visual_input_cancelled(button_state=key_state)
        assert wc.release_all_held_inputs()["sent_events"] == 0


def test_speech_yields_before_the_word_is_recognized(desktop, monkeypatch):
    d = desktop
    bridge = _voice_bridge(d)
    read = BlockedRead(d.step)
    monkeypatch.setattr(va, "decide_next_visual_step", read)
    monkeypatch.setattr(
        bridge.runtime.voice, "stt", SimpleNamespace(transcribe_pcm16=lambda *a, **kw: "Para.")
    )

    def speak():
        bridge.process_local_fallback_pcm(bytes(6400), speech_detected=True, now=1.0, sync=True)

    try:
        out = _assert_fast_interrupt(lambda: d.run(d.args), read, speak, "yielded_to_user", "voice activity")
        assert not d.clicks and "oírte" in out["summary_es"]
        assert bridge.voice_control_state == "listening"
        bridge._visual_op_inflight = False
        result = bridge.process_local_fallback_pcm(b"", speech_detected=False, now=1.18, sync=True)
        assert result["state"] == "stopped" and not result["can_resume"]
    finally:
        bridge.stop()


@pytest.mark.parametrize("word", ["¡Para!", "Pare.", "para la música", "abre el navegador", ""])
def test_secondary_local_channel_can_only_stop(desktop, monkeypatch, word):
    import array

    bridge = _voice_bridge(desktop)
    voice = bridge.runtime.voice
    calls = []
    monkeypatch.setattr(
        voice, "stt", SimpleNamespace(transcribe_pcm16=lambda pcm, **kw: calls.append(len(pcm)) or word)
    )
    monkeypatch.setattr(bridge, "submit_text_command", lambda *a, **kw: pytest.fail("unfiltered dispatch"))
    monkeypatch.setattr(voice.gate, "process_frame", lambda raw, **kw: (bytes(len(raw)), False, False))
    frame = array.array("h", [1100] * 5 + [-1100] * 5).tobytes() * 32
    watch = wc.PointerWatch(lambda: desktop.pos)
    try:
        for n in range(12):
            bridge.process_local_fallback_pcm(frame, now=1 + n * 0.02, sync=True)
        assert watch.check() and watch.speech_takeover
        result = bridge.process_local_fallback_pcm(b"", speech_detected=False, now=1.45, sync=True)
        assert len(calls) == 1
        if word in ("¡Para!", "Pare."):
            assert result["state"] == "stopped" and not result["can_resume"]
        else:
            assert not result["dispatched"] and bridge.voice_control_state == "listening"
        assert not bridge._local_stop_pcm
    finally:
        bridge.stop()


@pytest.mark.parametrize("condition", ["muted", "short", "original", "push_to_talk"])
def test_voice_brake_ignores_gated_or_original_audio(desktop, condition):
    bridge = _voice_bridge(desktop)
    voice = bridge.runtime.voice
    watch = wc.PointerWatch(lambda: desktop.pos)
    try:
        if condition == "muted":
            voice.gate.mic_muted = True
        elif condition == "push_to_talk":
            voice.listen_mode = "push_to_talk"
            voice.push_to_talk_active = False
        elif condition == "original":
            bridge._visual_op_inflight = False
            bridge.process_local_fallback_pcm(bytes(640), speech_detected=True, now=1.0, sync=True)
            bridge._visual_op_inflight = True
        n = 640 if condition == "short" else 6400
        bridge.process_local_fallback_pcm(bytes(n), speech_detected=True, now=1.02, sync=True)
        assert not watch.check() and not watch.speech_takeover
        assert not bridge._local_stop_pcm
    finally:
        bridge.stop()


@pytest.mark.parametrize("batch", [False, True])
@pytest.mark.parametrize("case", ["delayed", "capture_error", "wrong", "missing", "stop", "revoked", "unchanged", "denied"])
def test_step_verification_never_replays_input(desktop, monkeypatch, batch, case):
    d = desktop
    d.step["expected_result"] = "El panel de archivos está abierto"
    if batch:
        d.step = {
            "ok": True,
            "status": "continue",
            "action": "batch_actions",
            "blocker_type": "none",
            "actions": [
                d.step,
                {**d.step, "px": 620, "element_label": "Otro", "expected_result": "Segundo panel"},
            ],
        }

    def frame(image):
        return {**d.frame, "jpeg_bytes": image, "screen_changed": True}

    reads = []

    def settle(*a, **kw):
        if len(d.clicks) > 1:
            return frame(b"second")
        if case == "capture_error":
            raise TimeoutError
        if case == "missing":
            return {"ok": False}
        return frame(b"synthetic" if case == "unchanged" else b"unrelated")

    def check(image, goal, **kw):
        reads.append((image, goal))
        if case == "stop":
            va.trigger_visual_safety_stop()
        if case == "revoked":
            d.capture.screen_enabled = False
        return {
            "ok": True,
            "passed": image in (b"ready", b"second") or case in ("stop", "revoked"),
            "skipped": case == "denied",
        }

    monkeypatch.setattr(va, "_wait_for_ui_settle", settle)
    monkeypatch.setattr(va, "_verify_visual_goal_with_decision2", check)
    d.capture.capture_screen = lambda **kw: (
        frame(b"ready" if case in ("delayed", "capture_error") else b"synthetic" if case == "unchanged" else b"wrong")
        if d.clicks
        else d.frame
    )
    out = d.run(d.args)
    assert len(d.clicks) == (2 if batch and case in ("delayed", "capture_error") else 1)
    if case in ("delayed", "capture_error"):
        assert out["steps_log"][0]["step_verification"] == {"verified": True, "checks": 2, "recovered": True}
        assert "panel de archivos" in reads[0][1]
        if batch:
            assert out["steps_log"][1]["step_verification"]["checks"] == 1
            assert "Segundo panel" in reads[-1][1]
    elif case == "stop":
        assert out["status"] == "stopped_by_user"
    else:
        assert out["status"] == "unverified" and not out["verified"]
        assert not out["retry_safe"] and out["do_not_retry"] and not out["steps_completed"]
        if case == "unchanged":
            assert not reads


def test_verified_field_is_not_typed_again_in_batch(desktop, monkeypatch):
    d = desktop
    writes = []
    field = {
        **d.step,
        "action": "clear_and_type",
        "text": "example",
        "element_label": "Nombre",
        "expected_result": "Nombre completado",
    }
    d.step = {
        "ok": True,
        "action": "batch_actions",
        "status": "continue",
        "blocker_type": "none",
        "actions": [field, dict(field)],
    }
    monkeypatch.setattr(va, "_paste_or_type_text", lambda text, **kw: writes.append(text))
    monkeypatch.setattr(va, "_wait_for_ui_settle", lambda *a, **kw: {**d.frame, "jpeg_bytes": b"filled"})
    monkeypatch.setattr(
        va, "_verify_visual_goal_with_decision2", lambda *a, **kw: {"ok": True, "passed": True}
    )
    out = d.run(d.args)
    assert writes == ["example"] and len(d.clicks) == 1
    assert out["steps_completed"] == 1 and out["step_verification"]["reason"] == "duplicate_blocked"
    assert not out["retry_safe"]


@pytest.mark.parametrize("accepted", [True, False])
def test_direct_interaction_requires_independent_evidence(desktop, monkeypatch, accepted):
    d = desktop
    monkeypatch.setattr(
        va,
        "locate_element_on_screen",
        lambda *a, **kw: {"ok": True, "found": True, "px": 400, "py": 240, "element_label": "Abrir"},
    )
    d.capture.capture_screen = lambda **kw: (
        {**d.frame, "jpeg_bytes": b"changed", "screen_changed": True} if d.clicks else d.frame
    )
    monkeypatch.setattr(
        va, "_verify_visual_goal_with_decision2", lambda *a, **kw: {"ok": True, "passed": accepted}
    )
    tool = d.reg.get("interact_with_screen")
    out = tool.handler(d.args)
    assert len(d.clicks) == 1
    assert out["verified"] is accepted and tool.verifier(d.args, out).verified is accepted
    assert not out["retry_safe"]


@pytest.fixture
def manual_session(desktop, monkeypatch):
    d = desktop
    paused = d.run({**d.args, "target_app": "Origen"})
    assert paused["status"] == "in_progress"
    d.clicks.clear()
    d.resume = {"action": "resume", "session_id": paused["session_id"], "max_steps": 2, "speed": "turbo"}
    d.frame = {**d.frame, "window_title": "Destino", "jpeg_bytes": b"manual"}
    monkeypatch.setattr(va, "get_foreground_window_title", lambda: "Destino")
    monkeypatch.setattr(va, "_focus_target_environment", lambda **kw: pytest.fail("restored old window"))
    d.step = {**d.step, "element_label": "Panel", "expected_result": "Panel abierto"}
    d.done = va.parse_visual_operator_step({"status": "completed", "action": "done"}, 800, 600)
    return d


@pytest.mark.parametrize("batch", [True, False])
def test_resume_skips_manual_action_then_executes_only_pending(manual_session, monkeypatch, batch):
    d = manual_session
    seen = []
    pending = {**d.step, "element_label": "Carpeta", "expected_result": "Carpeta abierta", "px": 617}

    def plan(image, w, h, goal, **kw):
        assert image == b"manual" and not kw["target_app"]
        seen.append(kw["resume_note"])
        if len(seen) == 1:
            return {**d.step, "action": "batch_actions", "actions": [d.step, pending]} if batch else d.step
        assert kw["history"][-1]["action"] == "manual_progress"
        return pending

    def verify(image, question, **kw):
        return {"ok": True, "passed": image == b"after" or "Panel abierto" in question or "pendiente" in question}

    monkeypatch.setattr(va, "decide_next_visual_step", plan)
    monkeypatch.setattr(va, "_verify_visual_goal_with_decision2", verify)
    monkeypatch.setattr(va, "_wait_for_ui_settle", lambda *a, **kw: {**d.frame, "jpeg_bytes": b"after"})
    out = d.run(d.resume)
    assert out["session_id"] == d.resume["session_id"]
    assert len(seen) == 2 and "Destino" in seen[0] and "QA" in seen[0]
    assert len(d.clicks) == 1 and d.clicks[0][0] == 617
    assert out["steps_log"][-1]["step_verification"]["verified"]


@pytest.mark.parametrize("case", ["unknown", "missing", "completed", "cancelled", "denied"])
def test_resume_never_replays_when_uncertain_or_closed(manual_session, monkeypatch, case):
    d = manual_session
    if case == "missing":
        d.resume["session_id"] = "invalid"
    if case == "completed":
        d.step = d.done
        assert d.run(d.resume)["status"] == "completed"
    if case == "cancelled":
        d.run({"action": "cancel"})
        va.clear_visual_safety_stop()
    monkeypatch.setattr(va, "_verify_visual_goal_with_decision2",
                        lambda *a, **kw: {"ok": True, "passed": False, "skipped": case == "denied"})
    out = d.run(d.resume)
    assert out["status"] == ("awaiting_user_input" if case in ("unknown", "denied") else "no_active_session")
    assert not d.clicks


def test_verified_app_switch_discards_old_batch_coordinates(desktop, monkeypatch):
    d = desktop
    seen = []
    launch = {"action": "open_app", "app_name": "Destino", "expected_result": "Destino en primer plano"}

    def plan(image, w, h, goal, **kw):
        seen.append((image, kw["target_app"]))
        if len(seen) == 1:
            return {**d.step, "action": "batch_actions", "actions": [launch, d.step]}
        return va.parse_visual_operator_step({"status": "completed", "action": "done"}, w, h)

    def focus(**kw):
        if kw.get("target_app") == "Destino":
            d.frame = {**d.frame, "window_title": "Destino", "jpeg_bytes": b"destination"}
        return {"ok": True}

    monkeypatch.setattr(va, "_focus_target_environment", focus)
    monkeypatch.setattr(va, "decide_next_visual_step", plan)
    monkeypatch.setattr(va, "_wait_for_ui_settle", lambda *a, **kw: d.frame)
    monkeypatch.setattr(va, "_verify_visual_goal_with_decision2", lambda image, *a, **kw: {
        "ok": True, "passed": image == b"destination"})
    out = d.run({**d.args, "goal": "Abre Destino", "max_steps": 2, "target_app": "Origen"})
    assert seen == [(b"synthetic", "Origen"), (b"destination", "Destino")]
    assert not d.clicks and out["target_app"] == "Destino"


def test_unverified_resume_cannot_be_replayed_from_old_checkpoint(manual_session, monkeypatch):
    d = manual_session
    monkeypatch.setattr(va, "_verify_visual_goal_with_decision2", lambda image, question, **kw: {
        "ok": True, "passed": "pendiente" in question})
    monkeypatch.setattr(va, "_wait_for_ui_settle", lambda *a, **kw: d.frame)
    assert d.run(d.resume)["status"] == "unverified"
    assert d.run(d.resume)["status"] == "no_active_session"
    assert len(d.clicks) == 1


@pytest.mark.parametrize("contradiction", [True, False])
def test_resume_cannot_repeat_a_manual_step(manual_session, monkeypatch, contradiction):
    d = manual_session
    checks = []

    def verify(image, question, **kw):
        checks.append(question)
        return {"ok": True, "passed": len(checks) == 1 or not contradiction or "pendiente" in question}

    monkeypatch.setattr(va, "_verify_visual_goal_with_decision2", verify)
    result = d.run(d.resume)
    assert result["status"] == "awaiting_user_input"
    assert len(checks) == 2 and not d.clicks
    assert result["steps_completed"] == 1


@pytest.mark.parametrize("case", ["stable", "changed", "missing", "extra", "partial", "window", "similar"])
def test_recipient_checked_at_send(desktop, monkeypatch, case):
    d = desktop
    typed, keys = [], []
    monkeypatch.setattr(va, "get_foreground_hwnd", lambda: 32 if case == "window" and typed else 31)
    monkeypatch.setattr(va, "get_foreground_window_title", lambda: "WhatsApp - Google Chrome")
    monkeypatch.setattr(wc, "get_monitor_rect_for_hwnd", lambda h: {})
    monkeypatch.setattr(va, "send_unicode_text", lambda text: typed.append(text) or (1 if case == "partial" else 8))
    monkeypatch.setattr(va, "send_vk_combo", lambda key: keys.append(key) or True)

    def controls(*a, **kw):
        assert not kw["use_cache"]
        if case == "missing":
            return []
        name = "Anabel" if case == "similar" else "Bea" if typed and case == "changed" else "Ana"
        result = [{"name": "Para", "value": name}]
        if typed and case == "extra":
            result.append({"name": "CC", "value": "Bea"})
        return result

    monkeypatch.setattr(va, "_snapshot_foreground_uia_controls", controls)
    va.reset_outbound_send_history()
    try:
        result = d.reg.get("send_social_message").handler(
            {"message": "hola", "recipient": "Ana", "platform": "active", "send": True, "force_resend": True})
        if case == "stable":
            assert result["sent"] and keys == ["enter"]
        else:
            assert result["blocked"] and not result["sent"] and result["do_not_retry"] and not keys
            assert len(typed) == (0 if case in ("missing", "similar") else 1)
            assert "Bea" not in str(result)
    finally:
        va.reset_outbound_send_history()


@pytest.mark.parametrize("batch", [False, True])
@pytest.mark.parametrize("label", ["Eliminar archivo", "Move to trash", "Vaciar papelera", "Enviar mensaje"])
def test_live_target_changes_before_mouse_down(desktop, monkeypatch, batch, label):
    from jarvis.tools import dispatch_safety

    d = desktop
    if batch:
        d.step = {**d.step, "action": "batch_actions", "actions": [d.step, d.step]}
    monkeypatch.setattr(va, "get_foreground_hwnd", lambda: 42)
    monkeypatch.setattr(va, "verify_foreground_hwnd", lambda h: h == 42)
    monkeypatch.setattr(va, "_get_window_rect_for_hwnd", lambda h: None)
    monkeypatch.setattr(dispatch_safety, "probe", lambda hwnd, xy: {"ok": True, "labels": [label], "title": "QA"})
    monkeypatch.setattr(wc, "_send_mouse_click_pulse", lambda *a, **kw: d.clicks.append("pulse"))
    monkeypatch.setattr(va, "perform_click_at", lambda x, y, **kw: wc._dispatch_click(None, "click", (x, y)))
    result = d.run(d.args)
    assert result["blocked"] and result["do_not_retry"] and not d.clicks
    assert result["safety_reason"] == ("send_risk" if label.startswith("Enviar") else "deletion_risk")


@pytest.mark.parametrize("combo", ["delete", "shift+del", "ctrl+delete"])
def test_delete_shortcut_blocked_before_dispatch(desktop, monkeypatch, combo):
    monkeypatch.setattr(va, "send_vk_combo", lambda *a: pytest.fail("unexpected keyboard input"))
    out = desktop.reg.get("interact_with_screen").handler({"hotkey": combo, "goal": "Abrir carpeta"})
    assert out["blocked"] and not out["verified"]
