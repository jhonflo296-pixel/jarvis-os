from __future__ import annotations

import asyncio
import json
import math
import shutil
import struct
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from PySide6.QtCore import QEvent, QPointF, Qt
from PySide6.QtGui import QColor, QMouseEvent, QPainter, QPixmap
from PySide6.QtWidgets import QApplication

import jarvis.tools.visual_agent as vis_mod
import jarvis.tools.windows_control as wc_mod
import jarvis.ui.desktop as desktop_mod
import jarvis.voice.live_session as live_mod
from jarvis.app import JarvisRuntime, build_runtime
from jarvis.ui.desktop import JarvisMainWindow, launch_desktop_ui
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
    pos: QPointF,
    *,
    button: Qt.MouseButton = Qt.MouseButton.LeftButton,
    buttons: Qt.MouseButton = Qt.MouseButton.LeftButton,
) -> QMouseEvent:
    return QMouseEvent(ev_type, pos, pos, button, buttons, Qt.KeyboardModifier.NoModifier)


def _render_bar(bar: SkydiveFloatingBarWidget) -> QPixmap:
    pm = QPixmap(max(40, bar.width()), max(40, bar.height()))
    pm.fill(QColor(0, 0, 0, 0))
    painter = QPainter(pm)
    bar.render_bar(painter, float(bar.width()), float(bar.height()), phase=0.5)
    painter.end()
    return pm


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


def test_v103_e2e_compact_startup_cloud_only_and_preauthorized_screen_share(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """E2E: `--compact` shows floating cloud only, hides Mission Center, and activates pre-authorized
    permissions + Gemini screen share on startup without manual steps or modifying permissions_state.json."""
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    app = QApplication.instance() or QApplication([])
    repo = _isolated_repo(tmp_path, "e2e_compact_startup", with_authorized_perms=True)
    perms_file = repo / "data" / "permissions_state.json"
    perms_before = perms_file.read_text(encoding="utf-8")

    rt = build_runtime(repo, offline=True)
    rt.voice.set_skydive_silent_mode(False, source="e2e")
    rt.config.offline_only = False
    rt.router.offline_only = False
    # Simulate online non-offscreen startup consent activation (isolated, no GUI/audio launched)
    monkeypatch.setenv("QT_QPA_PLATFORM", "windows")
    assert JarvisRuntime.activate_screen_sharing_on_startup(rt) is True
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")

    assert rt.persistent_permissions.is_resource_enabled("screen") is True
    assert rt.persistent_permissions.is_resource_enabled("microphone") is True
    assert rt.persistent_permissions.is_resource_enabled("keyboard_mouse") is True
    assert rt.capture.screen_enabled is True
    assert rt.screen_consent.is_active() is True
    assert rt.router.screen_cloud_allowed() is True
    assert perms_file.read_text(encoding="utf-8") == perms_before

    created: list[JarvisMainWindow] = []
    snap: dict[str, Any] = {}
    orig_win_cls = desktop_mod.JarvisMainWindow

    def _capture_win(runtime_arg: Any) -> JarvisMainWindow:
        w = orig_win_cls(runtime_arg)
        created.append(w)
        return w

    def _inspect_on_exec() -> int:
        w = created[0]
        snap["mission_center_visible"] = w.isVisible()
        snap["compact_orb_visible"] = w.compact_orb.isVisible()
        snap["cloud_active"] = bool(w.skydive_bar.is_active)
        snap["cloud_visible"] = bool(w.skydive_bar.isVisible())
        snap["cloud_always_on_top"] = bool(w.skydive_bar.windowFlags() & Qt.WindowType.WindowStaysOnTopHint)
        snap["cloud_screen_ai_active"] = bool(w.skydive_bar.screen_ai_active)
        snap["cloud_screen_ai_label"] = w.skydive_bar.screen_ai_label
        snap["cloud_live_state_label"] = w.skydive_bar.live_state_label
        return 0

    monkeypatch.setattr(desktop_mod, "JarvisMainWindow", _capture_win)
    monkeypatch.setattr(app, "exec", _inspect_on_exec)
    rc = launch_desktop_ui(rt, compact=True)

    assert rc == 0
    assert snap == {
        "mission_center_visible": False,
        "compact_orb_visible": False,
        "cloud_active": True,
        "cloud_visible": True,
        "cloud_always_on_top": True,
        "cloud_screen_ai_active": True,
        "cloud_screen_ai_label": "Pantalla IA: ON",
        "cloud_live_state_label": "Escuchando",
    }
    assert perms_file.read_text(encoding="utf-8") == perms_before


def test_v103_e2e_floating_cloud_screen_ai_text_voice_and_mission_center_roundtrip(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """E2E with real LiveVoiceBridge + SkydiveFloatingBarWidget + JarvisMainWindow:
    live state indicator, 1-click Screen AI disable/re-enable, text & voice access,
    Expand to Mission Center (all 8 tabs + LLAMADAS: AUTO intact), and collapse back."""
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    _app = QApplication.instance() or QApplication([])
    repo = _isolated_repo(tmp_path, "e2e_cloud_ui_roundtrip")
    rt = build_runtime(repo, offline=True)
    rt.config.offline_only = False
    rt.router.offline_only = False
    rt.capture.screen_enabled = True
    rt.screen_consent.grant()

    bridge = LiveVoiceBridge(rt, model="synthetic-only")
    rt.live_voice = bridge

    class _FakeLoopback:
        def __init__(self) -> None:
            self.running = False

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
    submitted_payloads: list[str] = []
    monkeypatch.setattr(
        bridge,
        "submit_text_command",
        lambda text: submitted_payloads.append(text) or {"ok": True, "route": "e2e_stub"},
    )

    win = JarvisMainWindow(rt)
    try:
        win.switch_to_compact(force_skydive=True)
        assert win.isVisible() is False
        assert win.skydive_bar.is_active is True
        assert win.skydive_bar.live_state_label == "Escuchando"
        assert win.skydive_bar.screen_ai_active is True
        assert win.skydive_bar.screen_ai_label == "Pantalla IA: ON"
        assert bridge._screen_stream_permitted() is True

        # Expand floating pill to access clean v107 controls & menu
        win.skydive_bar.expand_bar(now=1.0)
        _render_bar(win.skydive_bar)
        assert not win.skydive_bar._wave_rect.isEmpty()
        assert not win.skydive_bar._inline_input_rect.isEmpty()
        assert not win.skydive_bar._stop_btn_rect.isEmpty()
        assert not win.skydive_bar._menu_btn_rect.isEmpty()

        # 1-click Screen AI disable via floating bar helper/menu -> propagates all the way to LiveVoiceBridge
        win.skydive_bar._quick_toggle_screen_ai()
        assert rt.screen_consent.is_active() is False
        assert rt.capture.screen_enabled is False
        assert bridge._screen_stream_permitted() is False
        assert win.skydive_bar.screen_ai_active is False
        assert win.skydive_bar.screen_ai_label == "Pantalla IA: OFF"
        assert win.btn_cloud_screen.text() == "PANTALLA IA: OFF"

        # Direct text access via inline input MUST NOT reactivate revoked Screen AI
        win.skydive_bar.inline_input.setText("Resumen de mi día")
        win.skydive_bar.inline_input.returnPressed.emit()
        assert submitted_payloads == ["Resumen de mi día"]
        assert rt.screen_consent.is_active() is False
        assert rt.capture.screen_enabled is False
        assert bridge._screen_stream_permitted() is False

        # Direct voice mute toggle via menu/helper works and updates indicator
        win.skydive_bar._toggle_mic_mute()
        assert rt.voice.gate.mic_muted is True
        win.skydive_bar._toggle_mic_mute()
        assert rt.voice.gate.mic_muted is False

        # 1-click explicit re-enable of Screen AI via floating bar helper/menu
        win.skydive_bar._quick_toggle_screen_ai()
        assert rt.screen_consent.is_active() is True
        assert rt.capture.screen_enabled is True
        assert bridge._screen_stream_permitted() is True
        assert win.skydive_bar.screen_ai_label == "Pantalla IA: ON"

        # Expand to full Mission Center -> all 8 tabs + LLAMADAS: AUTO intact (passive loopback only)
        assert win.skydive_bar.open_mission_center() is True
        assert win.isVisible() is True
        assert win.tabs.count() == 8
        assert win.tabs.tabText(0) == "Centro de Misión"
        assert win.btn_call_audio.text() == "📞 LLAMADAS: AUTO"
        assert rt.voice.call_audio_mode == "auto"
        assert bridge._sync_loopback_state(force=True) is False
        assert bridge._loopback.running is False

        # Active call app detected -> passive WASAPI loopback starts; zero dialing/answering/messaging
        monkeypatch.setattr(live_mod, "detect_active_pc_call", lambda **_kw: (True, "Zoom"))
        assert bridge._sync_loopback_state(force=True) is True
        assert bridge._loopback.running is True

        # Collapse back to floating cloud cleanly
        assert win.btn_compact.text() == "☁ MODO NUBE"
        win.btn_compact.click()
        assert win.isVisible() is False
        assert win.skydive_bar.is_active is True
        assert win.compact_orb.isVisible() is False
    finally:
        bridge.stop()
        win.close()
        rt.shutdown()


@pytest.mark.asyncio
async def test_v103_e2e_pause_and_stop_persistence_across_ui_voice_and_screen_ai(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """E2E with real SkydiveFloatingBarWidget + JarvisMainWindow + LiveVoiceBridge:
    - UI Pause & Voice Pause stay paused while user keeps talking / ambient speech / incidental words.
    - Zero live audio frames, zero replies, zero tool calls leak while paused.
    - Explicit resume lifts pause WITHOUT reactivating revoked Screen AI.
    - UI STOP cancels active orchestrator tasks/ops + revokes Screen AI + persists despite speech & voice resume."""
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    _app = QApplication.instance() or QApplication([])
    repo = _isolated_repo(tmp_path, "e2e_pause_stop_persistence")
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
    tool_calls_executed: list[str] = []
    sent_audio_frames: list[bytes] = []
    orch_stop_calls: list[str] = []
    visual_stop_calls: list[dict[str, Any]] = []

    async def _spy_tool_body(name: str, _args: dict[str, Any]) -> dict[str, Any]:
        tool_calls_executed.append(name)
        return {"ok": True}

    orig_stop_all = rt.orchestrator.stop_all
    orch_stop_results: list[dict[str, Any]] = []

    def _spy_stop_all(reason: str = "") -> dict[str, Any]:
        orch_stop_calls.append(reason)
        res = orig_stop_all(reason)
        if isinstance(res, dict):
            orch_stop_results.append(res)
        return res

    monkeypatch.setattr(bridge, "_run_voice_tool_body", _spy_tool_body)
    monkeypatch.setattr(rt.orchestrator, "stop_all", _spy_stop_all)
    monkeypatch.setattr(vis_mod, "trigger_visual_safety_stop", lambda **kw: visual_stop_calls.append(kw))
    monkeypatch.setattr(wc_mod, "release_all_held_inputs", lambda: {"ok": True}, raising=False)

    # Register an active operation in orchestrator so STOP has real work to cancel
    op_cancelled: list[bool] = []
    rt.orchestrator.register_active_operation(
        "v103_e2e_active_op",
        label="Operación activa de prueba v103",
        cancel_cb=lambda: op_cancelled.append(True),
    )
    assert any(op["op_id"] == "v103_e2e_active_op" for op in rt.orchestrator.list_active_operations())

    win = JarvisMainWindow(rt)
    try:
        win.switch_to_compact(force_skydive=True)
        win.skydive_bar.expand_bar(now=1.0)
        _render_bar(win.skydive_bar)

        # Step 1: Revoke Screen AI via floating bar menu/helper, then press left Voice/Pause button
        win.skydive_bar._quick_toggle_screen_ai()
        assert rt.screen_consent.is_active() is False
        assert rt.capture.screen_enabled is False

        win.skydive_bar.mousePressEvent(
            _mouse_event(QEvent.Type.MouseButtonPress, win.skydive_bar.voice_pause_btn_rect.center())
        )
        win.skydive_bar.process_pending_events(now=1.2)
        assert bridge.voice_control_state == "paused"
        assert rt.voice.voice_control_state == "paused"
        assert bridge._loopback.running is False
        assert win.skydive_bar.live_state == "paused"
        assert win.skydive_bar.live_state_label == "Pausado"
        assert win.skydive_bar.screen_ai_label == "Pantalla IA: OFF"

        # Step 2: While paused, feed mic PCM frames (mocked sounddevice) -> ZERO frames sent to Gemini Live
        captured_cb: dict[str, Any] = {}

        class _FakeInputStream:
            def __init__(self, *args: Any, callback: Any = None, **kwargs: Any) -> None:
                captured_cb["fn"] = callback

            def __enter__(self) -> "_FakeInputStream":
                return self

            def __exit__(self, *_a: Any) -> None:
                return None

        class _FakeAudioSession:
            async def send_realtime_input(self, **kwargs: Any) -> None:
                if "audio" in kwargs:
                    sent_audio_frames.append(kwargs["audio"].data)

        monkeypatch.setattr(live_mod, "sd", SimpleNamespace(RawInputStream=_FakeInputStream))
        rt.voice.stt = SimpleNamespace(is_available=lambda: False)
        stream_task = asyncio.create_task(bridge._stream_mic(_FakeAudioSession(), asyncio.Lock()))
        try:
            for _ in range(40):
                if "fn" in captured_cb:
                    break
                await asyncio.sleep(0.01)
            assert "fn" in captured_cb
            speech_pcm = _tone_pcm16(amp=2500, n_samples=320)
            for _ in range(15):
                captured_cb["fn"](speech_pcm, 320, None, None)
            await asyncio.sleep(0.05)
            assert sent_audio_frames == []
            assert bridge.voice_control_state == "paused"
        finally:
            stream_task.cancel()
            await asyncio.gather(stream_task, return_exceptions=True)

        # Step 3: Receive ambient speech, incidental words, late replies & tool calls while paused -> ALL blocked!
        #         Then explicit standalone voice resume lifts pause WITHOUT reactivating revoked Screen AI!
        sent_tool_responses: list[Any] = []

        class _ScriptedPausedThenResumedSession:
            async def send_tool_response(self, *, function_responses: list[Any]) -> None:
                sent_tool_responses.extend(function_responses)

            async def receive(self):
                yield _mk_server_msg(in_text="Estoy comentando esto con un amigo al lado", turn_complete=True)
                yield _mk_server_msg(
                    in_text="sigue hablando con él y luego continuamos el proyecto",
                    turn_complete=True,
                )
                yield _mk_server_msg(in_text="estoy pausando el video ahora mismo", turn_complete=True)
                yield _mk_server_msg(
                    model_audio=_tone_pcm16(amp=2000, n_samples=1600),
                    out_text="No debería hablar en pausa.",
                )
                yield _mk_server_msg(
                    tool_calls=[SimpleNamespace(id="tc_e2e_1", name="open_or_focus_app", args={"app": "calc"})]
                )
                await asyncio.sleep(0.03)
                assert bridge.voice_control_state == "paused"
                assert tool_calls_executed == []
                # Explicit voice resume -> lifts pause -> listening, Screen AI MUST stay OFF!
                yield _mk_server_msg(in_text="NOVA reanuda", turn_complete=True)
                assert bridge.voice_control_state == "listening"
                assert bridge.last_control_transition == "resumed"
                # Voice pause while listening -> pauses again!
                yield _mk_server_msg(in_text="pausa", turn_complete=True)
                assert bridge.voice_control_state == "paused"
                bridge.running = False

        await bridge._receive_loop(_ScriptedPausedThenResumedSession(), asyncio.Lock())
        win.skydive_bar.process_pending_events(now=2.0)
        assert tool_calls_executed == []
        assert len(sent_tool_responses) == 1
        assert sent_tool_responses[0].response["result"]["blocked"] is True
        assert rt.screen_consent.is_active() is False
        assert rt.capture.screen_enabled is False
        assert bridge.voice_control_state == "paused"
        assert win.skydive_bar.live_state == "paused"
        assert win.skydive_bar.screen_ai_label == "Pantalla IA: OFF"

        # Step 4: Explicitly re-enable Screen AI, resume via UI button, then hit prominent STOP on floating bar
        win.skydive_bar.mousePressEvent(
            _mouse_event(QEvent.Type.MouseButtonPress, win.skydive_bar.voice_pause_btn_rect.center())
        )
        win.skydive_bar.process_pending_events(now=2.2)
        assert bridge.voice_control_state == "listening"
        # UI resume MUST NOT reactivate revoked Screen AI!
        assert rt.screen_consent.is_active() is False
        assert rt.capture.screen_enabled is False

        # Explicitly re-enable Screen AI via menu/helper so STOP must revoke it
        win.skydive_bar._quick_toggle_screen_ai()
        assert rt.screen_consent.is_active() is True
        assert win.skydive_bar.screen_ai_label == "Pantalla IA: ON"

        # Hit STOP on floating cloud -> cancels tasks/ops, revokes screen capture, persists in Detenido (STOP)
        win.skydive_bar.mousePressEvent(
            _mouse_event(QEvent.Type.MouseButtonPress, win.skydive_bar._stop_btn_rect.center())
        )
        win.skydive_bar.process_pending_events(now=2.5)
        assert len(orch_stop_calls) >= 1
        assert op_cancelled == [True]
        assert any("v103_e2e_active_op" in (r.get("cancelled_operations") or []) for r in orch_stop_results)
        assert len(visual_stop_calls) >= 1
        assert bridge.voice_control_state == "stopped"
        assert rt.voice.voice_control_state == "stopped"
        assert rt.screen_consent.is_active() is False
        assert rt.capture.screen_enabled is False
        assert rt.perception.context_store.paused is True
        assert bridge._screen_stream_permitted() is False
        assert win.skydive_bar.live_state == "stopped"
        assert win.skydive_bar.live_state_label == "Detenido (STOP)"
        assert win.skydive_bar.screen_ai_label == "Pantalla IA: OFF"

        # Step 5: Continued speech & even explicit voice resume AFTER STOP MUST NEVER reactivate NOVA!
        bridge.running = True

        class _ScriptedStoppedSession:
            async def send_tool_response(self, *, function_responses: list[Any]) -> None:
                return None

            async def receive(self):
                yield _mk_server_msg(in_text="Oye NOVA ¿estás ahí?", turn_complete=True)
                yield _mk_server_msg(in_text="NOVA reanuda", turn_complete=True)
                yield _mk_server_msg(in_text="Vuelve a escuchar", turn_complete=True)
                yield _mk_server_msg(
                    model_audio=_tone_pcm16(amp=2200, n_samples=1600),
                    out_text="No debe sonar.",
                )
                yield _mk_server_msg(
                    tool_calls=[SimpleNamespace(id="tc_e2e_stop", name="open_or_focus_app", args={"app": "notepad"})]
                )
                await asyncio.sleep(0.03)
                bridge.running = False

        await bridge._receive_loop(_ScriptedStoppedSession(), asyncio.Lock())
        win.skydive_bar.process_pending_events(now=3.0)
        assert bridge.voice_control_state == "stopped"
        assert rt.screen_consent.is_active() is False
        assert rt.capture.screen_enabled is False
        assert tool_calls_executed == []
        assert win.skydive_bar.live_state == "stopped"
        assert win.skydive_bar.live_state_label == "Detenido (STOP)"
        assert win.skydive_bar.screen_ai_label == "Pantalla IA: OFF"
    finally:
        bridge.running = False
        bridge.stop()
        win.close()
        rt.shutdown()


def test_v103_e2e_mid_sentence_speech_pause_vs_complete_order_and_urgent_controls(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """E2E: brief mid-sentence pauses buffer and merge cleanly instead of firing premature half-commands,
    while urgent short controls fire immediately and wire AAD keeps >=550ms + END_SENSITIVITY_LOW."""
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    repo = _isolated_repo(tmp_path, "e2e_speech_pause_gate")
    rt = build_runtime(repo, offline=True)
    bridge = LiveVoiceBridge(rt, model="synthetic-only")
    try:
        t0 = time.monotonic()
        # Mid-sentence pause does NOT fire premature half-command
        first = bridge.evaluate_speech_pause_turn("abre la...", silence_ms=420.0, now=t0)
        assert first["ready"] is False
        assert first["decision"] == "buffering"
        assert first["text"] == ""

        # Continuation completes and merges cleanly
        second = bridge.evaluate_speech_pause_turn("calculadora", silence_ms=520.0, now=t0 + 0.55)
        assert second["ready"] is True
        assert second["decision"] == "complete"
        assert second["merged"] is True
        assert second["text"] == "abre la calculadora"

        # Another dangling clause -> buffered, then completed
        b1 = bridge.evaluate_speech_pause_turn("busca en", silence_ms=350.0, now=t0 + 5.0)
        assert b1["ready"] is False
        b2 = bridge.evaluate_speech_pause_turn("Wikipedia historia del Perú", silence_ms=600.0, now=t0 + 5.6)
        assert b2["ready"] is True
        assert b2["text"] == "busca en Wikipedia historia del Perú"

        # Urgent short controls ALWAYS bypass buffering immediately (even if a fragment was buffered)
        _ = bridge.evaluate_speech_pause_turn("quiero que...", silence_ms=300.0, now=t0 + 10.0)
        for urgent in ("detente", "para", "pausa", "reanuda", "calla", "stop"):
            u = bridge.evaluate_speech_pause_turn(urgent, silence_ms=0.0, now=t0 + 10.2)
            assert u["ready"] is True, urgent
            assert u["decision"] == "immediate_control", urgent
            assert u["text"] == urgent

        # Gemini Live wire AAD settings protect against premature turn cuts on brief natural pauses
        cfg = bridge._build_live_connect_config("Instrucción E2E")
        aad = cfg.realtime_input_config.automatic_activity_detection
        assert aad.silence_duration_ms >= 550
        assert str(aad.end_of_speech_sensitivity).endswith("END_SENSITIVITY_LOW")
    finally:
        bridge.stop()
        rt.shutdown()
