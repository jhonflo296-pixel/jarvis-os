from __future__ import annotations

import asyncio
import json
import math
import os
import struct
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

import jarvis.voice.live_session as live_mod
from jarvis.core.screen_consent import ScreenShareConsent
from jarvis.voice.audio import SpeechPauseTurnGate, VoiceSubsystem
from jarvis.voice.live_session import (
    LIVE_FAST_TOOLS,
    VOICE_LIVE_COMPACT_INSTRUCTION,
    VOICE_SYSTEM_INSTRUCTION,
    LiveVoiceBridge,
)


def _tone_pcm16(amp: int = 2400, n_samples: int = 320, freq_hz: float = 440.0, sr: int = 16000) -> bytes:
    samples = [
        int(max(-32767, min(32767, amp * math.sin(2.0 * math.pi * freq_hz * i / sr))))
        for i in range(n_samples)
    ]
    return struct.pack(f"<{len(samples)}h", *samples)


class _EventCollector:
    def __init__(self) -> None:
        self.events: list[dict[str, Any]] = []

    def publish(self, topic: str, payload: dict[str, Any] | None = None) -> None:
        self.events.append({"topic": topic, **(payload or {})})

    def subscribe(self, _topic: str, _cb: Any) -> int:
        return 1

    def unsubscribe(self, _sub_id: int) -> None:
        return None

    def by_topic(self, topic: str) -> list[dict[str, Any]]:
        return [e for e in self.events if e["topic"] == topic]


def _make_stub_runtime(
    tmp_path: Path,
    *,
    screen_enabled: bool = True,
    grant_screen_consent: bool = True,
    silent_mode: bool = True,
    orchestrator: Any = None,
) -> tuple[SimpleNamespace, _EventCollector, list[str], dict[str, int]]:
    bus = _EventCollector()
    orch_stops: list[str] = []
    perc_state = {"paused": False, "emergency_stops": 0, "resumes": 0}
    voice = VoiceSubsystem(
        language="es",
        prefs_path=tmp_path / "voice_preferences.json",
        skydive_silent_mode=silent_mode,
    )
    consent = ScreenShareConsent()
    if grant_screen_consent:
        consent.grant()

    class _FakePerception:
        def __init__(self) -> None:
            self.context_store = SimpleNamespace(paused=False, compact_voice_summary=lambda: "")

        def pause(self) -> None:
            self.context_store.paused = True
            perc_state["paused"] = True

        def emergency_stop(self) -> None:
            self.context_store.paused = True
            perc_state["paused"] = True
            perc_state["emergency_stops"] += 1

        def resume(self) -> None:
            self.context_store.paused = False
            perc_state["paused"] = False
            perc_state["resumes"] += 1

    perc = _FakePerception()
    capture = SimpleNamespace(screen_enabled=screen_enabled, is_window_excluded=lambda _t: False)
    router = SimpleNamespace(
        offline_only=False,
        allow_cloud_for_private=True,
        screen_cloud_allowed=lambda gen=None: consent.is_active(gen) and capture.screen_enabled and not perc.context_store.paused,
        screen_share_generation=lambda: consent.generation,
        governor=None,
    )
    orch = orchestrator if orchestrator is not None else SimpleNamespace(stop_all=lambda reason="": orch_stops.append(str(reason)))
    rt = SimpleNamespace(
        data_dir=tmp_path,
        config=SimpleNamespace(data_dir=tmp_path),
        event_bus=bus,
        voice=voice,
        screen_consent=consent,
        perception=perc,
        capture=capture,
        router=router,
        persistent_permissions=SimpleNamespace(is_resource_enabled=lambda _r: True),
        orchestrator=orch,
        session=SimpleNamespace(mode="operator"),
        registry=None,
        store=None,
        logger=None,
        secrets=SimpleNamespace(get_secret=lambda _k: ""),
    )
    return rt, bus, orch_stops, perc_state


def _mk_server_msg(
    *,
    in_text: str | None = None,
    out_text: str | None = None,
    model_audio: bytes | None = None,
    model_text: str | None = None,
    tool_calls: list[Any] | None = None,
    turn_complete: bool = False,
    interrupted: bool = False,
    interaction_status: str | None = None,
    go_away: Any = None,
) -> Any:
    parts: list[Any] = []
    if model_audio is not None:
        parts.append(SimpleNamespace(inline_data=SimpleNamespace(data=model_audio), text=None))
    if model_text is not None:
        parts.append(SimpleNamespace(inline_data=None, text=model_text))
    sc = SimpleNamespace(
        interrupted=interrupted,
        model_turn=SimpleNamespace(parts=parts) if parts else None,
        input_transcription=SimpleNamespace(text=in_text) if in_text is not None else None,
        output_transcription=SimpleNamespace(text=out_text) if out_text is not None else None,
        turn_complete=turn_complete,
        interaction_status=interaction_status,
    )
    tc = SimpleNamespace(function_calls=tool_calls) if tool_calls else None
    return SimpleNamespace(
        interaction_status=interaction_status,
        session_resumption_update=None,
        go_away=go_away,
        server_content=sc,
        tool_call=tc,
    )


@pytest.mark.asyncio
async def test_v107_stop_close_talking_sequence_zero_bar_reopen_replies_tools_and_screen_revoked(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Reproduces the exact reported live sequence:
    Active session -> STOP -> bar dismissed/closed -> user keeps talking, ambient noise,
    late server transcripts/turns/status/tools, even saying 'NOVA reanuda' ->
    0 agent.skydive_bar show/text/user/status/sources events, state stays stopped,
    0 replies, 0 tool calls, screen capture stays revoked.
    """
    os.environ["QT_QPA_PLATFORM"] = "offscreen"
    rt, bus, orch_stops, perc_state = _make_stub_runtime(
        tmp_path,
        screen_enabled=True,
        grant_screen_consent=True,
        silent_mode=True,
    )
    stt_calls: list[int] = []
    rt.voice.stt = SimpleNamespace(
        is_available=lambda: True,
        transcribe_pcm16=lambda pcm, sample_rate=16000, language="es": (
            stt_calls.append(len(pcm)) or "NOVA reanuda"
        ),
    )
    bridge = LiveVoiceBridge(rt, model="synthetic-only")  # type: ignore[arg-type]
    bridge.running = True
    tool_calls_ran: list[str] = []
    sent_audio: list[bytes] = []

    async def _spy_tool_body(name: str, _args: dict[str, Any]) -> dict[str, Any]:
        tool_calls_ran.append(name)
        return {"ok": True}

    monkeypatch.setattr(bridge, "_run_voice_tool_body", _spy_tool_body)

    # Capture a callback from the active synthetic session before STOP.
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
                sent_audio.append(kwargs["audio"].data)

    monkeypatch.setattr(live_mod, "sd", SimpleNamespace(RawInputStream=_FakeInputStream))
    mic_task = asyncio.create_task(bridge._stream_mic(_FakeAudioSession(), asyncio.Lock()))
    for _ in range(40):
        if "fn" in captured_cb:
            break
        await asyncio.sleep(0.01)
    assert "fn" in captured_cb

    # 1) Active session -> hit STOP -> dismiss/close the bar
    stop_res = bridge.stop_session(reason="STOP usuario", source="ui")
    assert stop_res["ok"] is True
    assert stop_res["state"] == "stopped"
    assert stop_res["screen_revoked"] is True
    assert bridge.voice_control_state == "stopped"
    assert rt.screen_consent.is_active() is False
    assert rt.capture.screen_enabled is False
    assert perc_state["emergency_stops"] == 1
    assert len(orch_stops) == 1

    dismiss_res = bridge.on_bar_dismissed(stopped=True)
    assert dismiss_res["bar_dismissed"] is True
    assert dismiss_res["stopped_dismissed"] is True
    assert bridge.is_bar_dismissed is True
    assert bridge.is_stopped_dismissed is True

    # Clear transition events before simulating post-STOP+close talking & late server events
    bus.events.clear()

    # 2) Simulate mic capture frames while stopped+dismissed
    # Inject a delayed callback from the old stream without reopening the device.
    speech_pcm = _tone_pcm16(amp=2800, n_samples=320)
    for _ in range(25):
        captured_cb["fn"](speech_pcm, 320, None, None)
    await asyncio.sleep(0.14)
    assert not bridge._mic_stream_open and not sent_audio
    mic_task.cancel()
    await asyncio.gather(mic_task, return_exceptions=True)

    # 3) Simulate late server transcripts, ambient noise, mode toggles, 'NOVA reanuda', model replies,
    #    interaction_status, interrupted, go_away, and tool calls after STOP + bar close.
    class _ScriptedPostStopSession:
        async def send_tool_response(self, *, function_responses: list[Any]) -> None:
            return None

        async def receive(self):
            yield _mk_server_msg(interaction_status="INTERACTION_STATUS_IN_PROGRESS")
            yield _mk_server_msg(in_text="Estoy hablando con un amigo aquí en la oficina", turn_complete=True)
            yield _mk_server_msg(in_text="<noise> eh... bueno", turn_complete=True)
            yield _mk_server_msg(in_text="Activa modo Skydive", turn_complete=True)
            yield _mk_server_msg(in_text="NOVA reanuda", turn_complete=True)
            yield _mk_server_msg(in_text="Continúa", turn_complete=True)
            yield _mk_server_msg(in_text="Vuelve a escuchar", turn_complete=True)
            yield _mk_server_msg(
                model_audio=_tone_pcm16(amp=2600, n_samples=1600),
                model_text="Respuesta tardía que NO debe abrir la barra",
                out_text="Respuesta tardía que NO debe abrir la barra",
                turn_complete=True,
            )
            yield _mk_server_msg(interrupted=True)
            yield _mk_server_msg(interaction_status="INTERACTION_STATUS_IDLE")
            yield _mk_server_msg(
                tool_calls=[
                    SimpleNamespace(id="tc_s1", name="open_or_focus_app", args={"app": "calc"}),
                    SimpleNamespace(id="tc_s2", name="guide_on_screen", args={"action": "show", "goal": "Guardar"}),
                ]
            )
            await asyncio.sleep(0.05)
            yield _mk_server_msg(go_away=SimpleNamespace(time_left="1s"))

    try:
        await bridge._receive_loop(_ScriptedPostStopSession(), asyncio.Lock())

        # Direct helper calls after STOP + close must ALSO remain silent
        bridge.say_text("Hola tardío")
        bridge.speak_local_fallback("Fallback tardío")
        bridge._publish_skydive_bar_text("Texto tardío", streaming=False)
        bridge.set_skydive_silent_mode(True, source="voice")
        bridge._emit_speculative_action_readiness("operate_screen_and_web", {"goal": "click"})
        bridge._publish_task_pill(
            phase="running",
            task_id="late_task",
            kind="task",
            label="Tardía",
            status="running",
            verified=None,
            ok=None,
        )
        bridge.enqueue_pcm(_tone_pcm16(amp=2600, n_samples=1600))
        frame = bridge.pull_playback_frame(640)
        assert frame == b"\x00" * 640

        # Strict assertions: ZERO bar re-open / show / text / user / status / sources events!
        assert bus.by_topic("agent.skydive_bar") == []
        assert bus.by_topic("agent.thinking") == []
        assert bus.by_topic("agent.cursor") == []
        assert [e for e in bus.by_topic("agent.task_pill") if e.get("phase") == "running"] == []
        assert [e for e in bus.by_topic("agent.skydive_mode") if e.get("enabled") is True] == []
        assert [e for e in bus.by_topic("voice.transcript") if e.get("speaker") == "NOVA"] == []
        assert bridge.voice_control_state == "stopped"
        assert rt.voice.voice_control_state == "stopped"
        assert rt.screen_consent.is_active() is False
        assert rt.capture.screen_enabled is False
        assert rt.voice.gate.is_speaking is False
        assert sent_audio == []
        assert stt_calls == []
        assert tool_calls_ran == []
    finally:
        bridge.stop()


@pytest.mark.asyncio
async def test_v107_stop_tears_down_live_session_loop_and_blocks_reconnect_until_explicit_ui_resume(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """STOP disconnects the Live WebSocket and keeps _live_session_loop parked with 0 reconnects/greetings
    until an explicit non-voice UI resume occurs, while keeping revoked Screen AI OFF."""
    os.environ["QT_QPA_PLATFORM"] = "offscreen"
    rt, bus, _orch_stops, _perc = _make_stub_runtime(
        tmp_path,
        screen_enabled=True,
        grant_screen_consent=True,
        silent_mode=False,
    )
    bridge = LiveVoiceBridge(rt, model="synthetic-only")  # type: ignore[arg-type]
    bridge.running = True
    # Disable real sounddevice inside _stream_mic
    monkeypatch.setattr(live_mod, "sd", None)

    connect_count = 0
    connected_evts: list[asyncio.Event] = [asyncio.Event(), asyncio.Event()]
    session_closed = asyncio.Event()
    sent_texts: list[str] = []

    class _FakeLiveSession:
        def __init__(self, idx: int) -> None:
            self.idx = idx

        async def send_realtime_input(self, **kwargs: Any) -> None:
            if "text" in kwargs:
                sent_texts.append(str(kwargs["text"]))

        async def receive(self):
            while bridge.running:
                await asyncio.sleep(0.05)
                if False:
                    yield None  # pragma: no cover

    class _ConnectCM:
        def __init__(self, idx: int) -> None:
            self.idx = idx

        async def __aenter__(self) -> _FakeLiveSession:
            nonlocal connect_count
            connect_count += 1
            if self.idx < len(connected_evts):
                connected_evts[self.idx].set()
            return _FakeLiveSession(self.idx)

        async def __aexit__(self, *_a: Any) -> None:
            if self.idx == 0:
                session_closed.set()

    next_idx = {"v": 0}

    class _FakeClient:
        def __init__(self) -> None:
            self.aio = SimpleNamespace(
                live=SimpleNamespace(connect=lambda **_kw: self._connect())
            )

        def _connect(self) -> _ConnectCM:
            idx = next_idx["v"]
            next_idx["v"] += 1
            return _ConnectCM(idx)

    loop_task = asyncio.create_task(bridge._live_session_loop(_FakeClient()))
    try:
        # 1) First connection establishes cleanly
        await asyncio.wait_for(connected_evts[0].wait(), timeout=2.0)
        assert connect_count == 1

        # 2) Trigger STOP + close bar -> Live WS tears down immediately & stays disconnected!
        bridge.stop_session(reason="STOP test", source="ui")
        bridge.on_bar_dismissed(stopped=True)
        await asyncio.wait_for(session_closed.wait(), timeout=2.0)
        bus.events.clear()
        sent_before_wait = len(sent_texts)

        # Wait across multiple reconnect ticks -> MUST NOT reconnect or emit any bar/greeting events
        await asyncio.sleep(0.25)
        assert connect_count == 1
        assert bridge._session is None
        assert bridge.voice_control_state == "stopped"
        assert len(sent_texts) == sent_before_wait
        assert bus.by_topic("agent.skydive_bar") == []
        assert rt.screen_consent.is_active() is False
        assert rt.capture.screen_enabled is False

        # Voice resume MUST be rejected while stopped (still 0 reconnects!)
        denied = bridge.resume_session(source="voice_instant", reactivate_screen=False)
        assert denied["ok"] is False
        assert denied["action"] == "ignored_while_stopped"
        await asyncio.sleep(0.15)
        assert connect_count == 1
        assert bridge.voice_control_state == "stopped"

        # Explicit UI re-summon of bar alone clears bar_dismissed WITHOUT lifting STOP or Screen AI
        shown_res = bridge.on_bar_shown()
        assert shown_res["bar_dismissed"] is False
        assert bridge.is_bar_dismissed is False
        assert bridge.voice_control_state == "stopped"
        await asyncio.sleep(0.12)
        assert connect_count == 1
        assert rt.screen_consent.is_active() is False

        # 3) Explicit UI resume lifts STOP -> reconnects cleanly WITHOUT reactivating revoked Screen AI!
        resumed = bridge.resume_session(source="ui", reactivate_screen=False)
        assert resumed["ok"] is True
        assert resumed["state"] == "listening"
        assert resumed["screen_reactivated"] is False
        await asyncio.wait_for(connected_evts[1].wait(), timeout=2.0)
        assert connect_count == 2
        assert bridge.voice_control_state == "listening"
        assert rt.screen_consent.is_active() is False
        assert rt.capture.screen_enabled is False
        assert bridge._screen_stream_permitted() is False
    finally:
        bridge.running = False
        bridge._signal_stop_event()
        loop_task.cancel()
        await asyncio.gather(loop_task, return_exceptions=True)
        bridge.stop()


@pytest.mark.asyncio
async def test_v107_stop_suppresses_late_bg_research_deferred_tts_and_fallback_threads(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """In-flight background research, deferred say_text, and orchestrator fallback threads
    MUST emit 0 late agent.skydive_bar/voice.transcript/send_realtime_input events after STOP."""
    os.environ["QT_QPA_PLATFORM"] = "offscreen"
    release_orch = threading.Event()
    orch_started = threading.Event()
    orch_done = threading.Event()

    class _SlowOrch:
        def __init__(self) -> None:
            self.planner = None

        def stop_all(self, _reason: str = "") -> None:
            return None

        def run_mission(self, _req: Any) -> Any:
            orch_started.set()
            release_orch.wait(timeout=2.0)
            orch_done.set()
            return SimpleNamespace(
                task_id="late_t1",
                status=SimpleNamespace(value="succeeded"),
                response_text="Respuesta tardía del hilo fallback",
                step_results={},
            )

    rt, bus, _orch_stops, _perc = _make_stub_runtime(
        tmp_path,
        screen_enabled=False,
        grant_screen_consent=False,
        silent_mode=True,
        orchestrator=_SlowOrch(),
    )
    bridge = LiveVoiceBridge(rt, model="synthetic-only")  # type: ignore[arg-type]
    bridge.running = True
    sent_live_texts: list[str] = []

    class _FakeSession:
        async def send_realtime_input(self, **kwargs: Any) -> None:
            if "text" in kwargs:
                sent_live_texts.append(str(kwargs["text"]))

    fake_sess = _FakeSession()
    bridge._session = fake_sess
    bridge._loop = asyncio.get_running_loop()
    bridge._send_lock = asyncio.Lock()

    bg_started = asyncio.Event()
    bg_release = asyncio.Event()

    async def _slow_tool_body(_name: str, _args: dict[str, Any]) -> dict[str, Any]:
        bg_started.set()
        await bg_release.wait()
        return {"ok": True, "learned_summary_es": "Hallazgo tardío"}

    monkeypatch.setattr(bridge, "_run_voice_tool_body", _slow_tool_body)

    try:
        # Launch slow orchestrator fallback thread + slow background research coroutine
        bridge._session = None  # force orchestrator fallback route for submit_text_command
        sub_res = bridge.submit_text_command("explica la fotosíntesis")
        assert sub_res["ok"] is True
        assert orch_started.wait(timeout=1.5)

        bridge._session = fake_sess
        bg_call = SimpleNamespace(id="bg1", name="autonomous_web_self_learn", args={"topic_hint": "cuántica"})
        bg_task = asyncio.create_task(
            bridge._run_background_voice_research(fake_sess, bridge._send_lock, bg_call, "cuántica")
        )
        bridge._bg_research_tasks.add(bg_task)
        bg_task.add_done_callback(bridge._bg_research_tasks.discard)
        await asyncio.wait_for(bg_started.wait(), timeout=1.5)

        # Now user hits STOP and dismisses bar while both are in flight!
        bridge.stop_session(reason="STOP mid-flight", source="ui")
        bridge.on_bar_dismissed(stopped=True)
        bus.events.clear()

        # Unblock both workers and allow cleanup
        bg_release.set()
        release_orch.set()
        assert orch_done.wait(timeout=2.0)
        await asyncio.gather(bg_task, return_exceptions=True)
        await asyncio.sleep(0.08)

        # ZERO late bar popups, ZERO late transcripts, ZERO late live WS prompts!
        assert bus.by_topic("agent.skydive_bar") == []
        assert bus.by_topic("voice.transcript") == []
        assert [e for e in bus.by_topic("agent.task_pill") if e.get("phase") == "running"] == []
        assert sent_live_texts == []
    finally:
        bridge.stop()


@pytest.mark.asyncio
async def test_v107_pause_persists_while_talking_zero_popups_and_explicit_resume_keeps_screen_revoked(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Pause persists through continued normal talking & ambient speech with 0 bar popups/replies/tools;
    mic mute silences paused-STT too; explicit standalone resume lifts pause WITHOUT reactivating revoked Screen AI."""
    os.environ["QT_QPA_PLATFORM"] = "offscreen"
    rt, bus, _orch_stops, _perc = _make_stub_runtime(
        tmp_path,
        screen_enabled=False,
        grant_screen_consent=False,
        silent_mode=True,
    )
    stt_calls: list[int] = []
    stt_answers = iter(["sigue hablando con él y luego continuamos el proyecto", "NOVA reanuda"])
    rt.voice.stt = SimpleNamespace(
        is_available=lambda: True,
        transcribe_pcm16=lambda pcm, sample_rate=16000, language="es": (
            stt_calls.append(len(pcm)) or next(stt_answers, "")
        ),
    )
    bridge = LiveVoiceBridge(rt, model="synthetic-only")  # type: ignore[arg-type]
    bridge.running = True
    tool_calls_ran: list[str] = []

    async def _spy_tool_body(name: str, _args: dict[str, Any]) -> dict[str, Any]:
        tool_calls_ran.append(name)
        return {"ok": True}

    monkeypatch.setattr(bridge, "_run_voice_tool_body", _spy_tool_body)

    # Pause while Screen AI is revoked
    bridge.pause_session(source="ui")
    assert bridge.voice_control_state == "paused"
    assert rt.screen_consent.is_active() is False
    assert rt.capture.screen_enabled is False
    bus.events.clear()

    # 1) While paused, mic_muted=True must suppress even paused-STT buffering
    rt.voice.set_mic_muted(True)
    speech_pcm = _tone_pcm16(amp=2500, n_samples=320)
    bridge._drain_paused_resume_check(speech_pcm, True, time.monotonic())
    assert len(bridge._paused_audio_buf) == 0
    rt.voice.set_mic_muted(False)

    # 2) Continued normal talking, ambient speech, incidental words, late server replies/status/tools -> 0 popups!
    class _ScriptedPausedSession:
        async def send_tool_response(self, *, function_responses: list[Any]) -> None:
            return None

        async def receive(self):
            yield _mk_server_msg(interaction_status="INTERACTION_STATUS_IN_PROGRESS")
            yield _mk_server_msg(in_text="Oye, pásame el cuaderno que estamos revisando", turn_complete=True)
            yield _mk_server_msg(in_text="sigue hablando con él y luego continuamos mañana", turn_complete=True)
            yield _mk_server_msg(in_text="estoy pausando el video porque sonó el teléfono", turn_complete=True)
            yield _mk_server_msg(
                model_audio=_tone_pcm16(amp=2400, n_samples=1600),
                model_text="No debería aparecer",
                out_text="No debería aparecer",
                turn_complete=True,
            )
            yield _mk_server_msg(
                tool_calls=[SimpleNamespace(id="tc_p1", name="guide_on_screen", args={"action": "show", "goal": "Menu"})]
            )
            await asyncio.sleep(0.05)
            # Verify still strictly paused with ZERO bar popups before explicit resume
            assert bridge.voice_control_state == "paused"
            assert bus.by_topic("agent.skydive_bar") == []
            assert bus.by_topic("agent.thinking") == []
            assert [e for e in bus.by_topic("voice.transcript") if e.get("speaker") == "NOVA"] == []
            assert tool_calls_ran == []

            # 3) Explicit standalone resume -> lifts pause WITHOUT reactivating revoked Screen AI!
            yield _mk_server_msg(in_text="NOVA reanuda", turn_complete=True)
            bridge.running = False

    try:
        await bridge._receive_loop(_ScriptedPausedSession(), asyncio.Lock())
        assert bridge.voice_control_state == "listening"
        assert bridge.last_control_transition == "resumed"
        assert rt.screen_consent.is_active() is False
        assert rt.capture.screen_enabled is False
        assert bridge._screen_stream_permitted() is False
        assert tool_calls_ran == []
        # No show/text/user/sources popups ever emitted
        popup_bar_events = [
            e
            for e in bus.by_topic("agent.skydive_bar")
            if e.get("action") in ("show", "text", "user", "sources")
        ]
        assert popup_bar_events == []
    finally:
        bridge.stop()


def test_v107_voice_subsystem_audio_guards_and_preserved_budgets(tmp_path: Path) -> None:
    """Verifies VoiceSubsystem (audio.py) silence guards, call_audio_mode='auto' passive-only,
    and preserved LIVE_FAST_TOOLS / VOICE_LIVE_COMPACT_INSTRUCTION / SpeechPauseTurnGate invariants."""
    os.environ["QT_QPA_PLATFORM"] = "offscreen"
    bus = _EventCollector()
    voice = VoiceSubsystem(
        language="es",
        prefs_path=tmp_path / "voice_prefs.json",
        skydive_silent_mode=False,
    )

    # Defaults preserved
    assert voice.call_audio_mode == "auto"
    assert voice.voice_control_state == "listening"
    assert voice.is_mic_forwarding_allowed() is True

    # Mic mute blocks forwarding immediately
    voice.set_mic_muted(True)
    assert voice.is_mic_forwarding_allowed() is False
    voice.set_mic_muted(False)
    assert voice.is_mic_forwarding_allowed() is True

    # Pause / STOP silence gate, clear speech_turn_gate, and suppress skydive bar show popups
    voice.gate.is_speaking = True
    voice.gate.level = 0.75
    voice.gate.output_level = 0.6
    voice.speech_turn_gate.evaluate_fragment("abre la...", silence_ms=200.0, now=1.0)
    assert voice.speech_turn_gate.pending_text != ""

    voice.set_voice_control_state("paused", transition="paused")
    assert voice.is_mic_forwarding_allowed() is False
    assert voice.gate.is_speaking is False
    assert voice.gate.level == 0.0
    assert voice.gate.output_level == 0.0
    assert voice.speech_turn_gate.pending_text == ""
    voice.set_skydive_silent_mode(True, event_bus=bus, source="voice")
    assert bus.by_topic("agent.skydive_bar") == []
    assert bus.by_topic("agent.skydive_mode") == []

    voice.set_voice_control_state("stopped", transition="stopped")
    assert voice.is_mic_forwarding_allowed() is False
    voice.set_skydive_silent_mode(True, event_bus=bus, source="voice")
    assert bus.by_topic("agent.skydive_bar") == []
    assert bus.by_topic("agent.skydive_mode") == []

    # Explicit UI summon is allowed to show the bar, preserving stopped status label (never "Escuchando")
    voice.set_skydive_silent_mode(True, event_bus=bus, source="ui_summon")
    bar_evts = bus.by_topic("agent.skydive_bar")
    assert len(bar_evts) == 1
    assert bar_evts[0]["action"] == "show"
    assert bar_evts[0]["user_initiated"] is True
    assert bar_evts[0]["status"] == "Detenido"

    # Preserved budgets & SpeechPauseTurnGate contract
    assert len(LIVE_FAST_TOOLS) <= 8
    serialized_tools = json.dumps(
        [t.model_dump(exclude_none=True) if hasattr(t, "model_dump") else str(t) for t in LIVE_FAST_TOOLS],
        ensure_ascii=False,
    )
    assert len(serialized_tools) < 4000
    assert len(VOICE_LIVE_COMPACT_INSTRUCTION) < 4000
    assert len(VOICE_LIVE_COMPACT_INSTRUCTION) < len(VOICE_SYSTEM_INSTRUCTION) / 3
    gate = SpeechPauseTurnGate(turn_detector=voice.turn_detector)
    assert gate.evaluate_fragment("stop", silence_ms=0.0, now=10.0)["decision"] == "immediate_control"
