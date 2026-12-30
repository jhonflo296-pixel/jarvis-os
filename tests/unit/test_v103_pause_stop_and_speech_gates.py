from __future__ import annotations

import asyncio
import math
import os
import shutil
import struct
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

import jarvis.voice.live_session as live_mod
from jarvis.app import build_runtime
from jarvis.core.screen_consent import ScreenShareConsent
from jarvis.voice.audio import SpeechPauseTurnGate, VoiceSubsystem
from jarvis.voice.live_session import LiveVoiceBridge

REPO_ROOT = Path(__file__).resolve().parents[2]


def _isolated_repo(tmp_path: Path, name: str) -> Path:
    root = tmp_path / name
    (root / "configs").mkdir(parents=True, exist_ok=True)
    for fname in ("defaults.json", "permissions.json", "providers.json"):
        shutil.copy2(REPO_ROOT / "configs" / fname, root / "configs" / fname)
    return root


def _tone_pcm16(amp: int = 2200, n_samples: int = 320, freq_hz: float = 440.0, sr: int = 16000) -> bytes:
    samples = [int(max(-32767, min(32767, amp * math.sin(2.0 * math.pi * freq_hz * i / sr)))) for i in range(n_samples)]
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


def _make_stub_runtime(
    tmp_path: Path,
    *,
    screen_enabled: bool = True,
    grant_screen_consent: bool = True,
    silent_mode: bool = False,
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
            self.context_store = SimpleNamespace(paused=False)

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
        orchestrator=SimpleNamespace(stop_all=lambda reason="": orch_stops.append(str(reason))),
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
) -> Any:
    parts: list[Any] = []
    if model_audio is not None:
        parts.append(SimpleNamespace(inline_data=SimpleNamespace(data=model_audio), text=None))
    if model_text is not None:
        parts.append(SimpleNamespace(inline_data=None, text=model_text))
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


def test_v103_strict_four_state_transitions_and_screen_ai_isolation(tmp_path: Path) -> None:
    os.environ["QT_QPA_PLATFORM"] = "offscreen"
    rt, bus, orch_stops, perc_state = _make_stub_runtime(tmp_path, screen_enabled=True, grant_screen_consent=True)
    bridge = LiveVoiceBridge(rt, model="synthetic-only")  # type: ignore[arg-type]
    try:
        # 1) Initial state: listening
        assert bridge.voice_control_state == "listening"
        assert rt.voice.voice_control_state == "listening"
        assert rt.screen_consent.is_active() is True
        assert rt.capture.screen_enabled is True

        # 2) Pause -> paused
        p_res = bridge.pause_session(source="ui")
        assert p_res["ok"] is True
        assert p_res["state"] == "paused"
        assert bridge.voice_control_state == "paused"
        assert rt.voice.voice_control_state == "paused"
        assert rt.voice.cognitive_state.paused is True
        assert bridge._screen_stream_permitted() is False
        assert any(e["topic"] == "agent.paused" and e.get("paused") is True and e.get("state") == "paused" for e in bus.events)
        assert any(e["topic"] == "agent.voice_state" and e.get("state") == "paused" for e in bus.events)

        # Simulate Screen AI being explicitly revoked while paused (e.g., user disabled Screen AI)
        rt.screen_consent.revoke()
        rt.capture.screen_enabled = False
        assert rt.screen_consent.is_active() is False
        assert rt.capture.screen_enabled is False

        # 3) Explicit resume (default reactivate_screen=False) -> listening ('resumed' transition)
        #    MUST NEVER reactivate revoked Screen AI!
        r_res = bridge.resume_session(source="ui")
        assert r_res["ok"] is True
        assert r_res["state"] == "listening"
        assert r_res["transition"] == "resumed"
        assert r_res["screen_reactivated"] is False
        assert bridge.voice_control_state == "listening"
        assert bridge.last_control_transition == "resumed"
        assert rt.voice.voice_control_state == "listening"
        assert rt.voice.last_control_transition == "resumed"
        assert rt.voice.cognitive_state.paused is False
        assert rt.screen_consent.is_active() is False
        assert rt.capture.screen_enabled is False
        assert bridge._screen_stream_permitted() is False

        # 4) STOP -> stopped + cancels active work + revokes Screen AI + pauses perception
        rt.screen_consent.grant()
        rt.capture.screen_enabled = True
        assert rt.screen_consent.is_active() is True
        s_res = bridge.stop_session(reason="STOP test", source="ui")
        assert s_res["ok"] is True
        assert s_res["state"] == "stopped"
        assert s_res["screen_revoked"] is True
        assert bridge.voice_control_state == "stopped"
        assert rt.voice.voice_control_state == "stopped"
        assert rt.screen_consent.is_active() is False
        assert rt.capture.screen_enabled is False
        assert perc_state["emergency_stops"] == 1
        assert len(orch_stops) == 1
        assert any(e["topic"] == "agent.safety_stop" and e.get("state") == "stopped" for e in bus.events)

        # Voice resume NEVER lifts STOP
        denied = bridge.resume_session(source="voice_instant")
        assert denied["ok"] is False
        assert denied["action"] == "ignored_while_stopped"
        assert bridge.voice_control_state == "stopped"
        assert rt.screen_consent.is_active() is False
        assert rt.capture.screen_enabled is False
    finally:
        bridge.stop()


@pytest.mark.asyncio
async def test_v103_paused_blocks_ambient_speech_incidental_words_replies_and_tools(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    os.environ["QT_QPA_PLATFORM"] = "offscreen"
    rt, bus, _orch_stops, _perc = _make_stub_runtime(tmp_path, screen_enabled=False, grant_screen_consent=False)
    bridge = LiveVoiceBridge(rt, model="synthetic-only")  # type: ignore[arg-type]
    bridge.running = True
    tool_body_calls: list[str] = []
    sent_tool_responses: list[Any] = []

    async def _spy_tool_body(name: str, args: dict[str, Any]) -> dict[str, Any]:
        tool_body_calls.append(name)
        return {"ok": True}

    monkeypatch.setattr(bridge, "_run_voice_tool_body", _spy_tool_body)

    # Pause NOVA via pause_session()
    bridge.pause_session(source="ui")
    assert bridge.voice_control_state == "paused"

    class _ScriptedPausedSession:
        async def send_tool_response(self, *, function_responses: list[Any]) -> None:
            sent_tool_responses.extend(function_responses)

        async def receive(self):
            # 1) User continues talking normally & ambient speech arrives
            yield _mk_server_msg(in_text="Oye, estaba hablando con Juan sobre el presupuesto de mañana")
            # 2) Incidental resume/pause-like words inside normal sentences MUST NOT lift pause!
            yield _mk_server_msg(in_text="sigue hablando con él y luego continuamos el proyecto", turn_complete=True)
            yield _mk_server_msg(in_text="estoy pausando el video y después reanudamos la reunión", turn_complete=True)
            yield _mk_server_msg(in_text="mejor continuamos mañana por la tarde", turn_complete=True)
            # 3) Late/spurious model audio/text and tool calls while paused MUST be dropped/blocked
            yield _mk_server_msg(
                model_audio=_tone_pcm16(amp=2500, n_samples=2000),
                out_text="Claro, puedo ayudarte con eso.",
            )
            yield _mk_server_msg(
                tool_calls=[SimpleNamespace(id="tc_blocked_1", name="open_or_focus_app", args={"app": "calc"})]
            )
            await asyncio.sleep(0.05)
            # Verify still paused after all ambient speech, incidental words, and blocked outputs/tools
            assert bridge.voice_control_state == "paused"
            assert rt.voice.gate.is_speaking is False
            assert tool_body_calls == []
            # 4) Explicit standalone resume order -> lifts pause to listening WITHOUT reactivating Screen AI!
            yield _mk_server_msg(in_text="NOVA reanuda", turn_complete=True)
            assert bridge.voice_control_state == "listening"
            assert bridge.last_control_transition == "resumed"
            assert rt.screen_consent.is_active() is False
            assert rt.capture.screen_enabled is False
            bridge.running = False

    try:
        await bridge._receive_loop(_ScriptedPausedSession(), asyncio.Lock())
        assert bridge.voice_control_state == "listening"
        assert tool_body_calls == []
        assert len(sent_tool_responses) == 1
        assert sent_tool_responses[0].response["result"]["blocked"] is True
        assert sent_tool_responses[0].response["result"]["state"] == "paused"
        # Zero NOVA spoken replies were published while paused
        nova_replies = [e for e in bus.events if e["topic"] == "voice.transcript" and e.get("speaker") == "NOVA"]
        assert nova_replies == []
    finally:
        bridge.stop()


@pytest.mark.asyncio
async def test_v103_stream_mic_never_sends_live_audio_when_paused_or_stopped_and_local_stt_resumes_explicitly(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    os.environ["QT_QPA_PLATFORM"] = "offscreen"
    rt, _bus, _orch_stops, _perc = _make_stub_runtime(tmp_path, screen_enabled=False, grant_screen_consent=False)
    stt_calls: list[str] = []
    stt_script = iter([
        "sigue hablando con él y luego continuamos el proyecto",  # incidental -> stays paused
        "Vuelve a escuchar",  # explicit standalone resume -> lifts pause!
    ])

    rt.voice.stt = SimpleNamespace(
        is_available=lambda: True,
        transcribe_pcm16=lambda pcm, sample_rate=16000, language="es": (
            stt_calls.append(f"len={len(pcm)}") or next(stt_script, "")
        ),
    )

    bridge = LiveVoiceBridge(rt, model="synthetic-only")  # type: ignore[arg-type]
    bridge.running = True
    sent_audio_frames: list[bytes] = []

    class _FakeSession:
        async def send_realtime_input(self, **kwargs: Any) -> None:
            if "audio" in kwargs:
                sent_audio_frames.append(kwargs["audio"].data)

    captured_cb: dict[str, Any] = {}

    class _FakeInputStream:
        def __init__(self, *args: Any, callback: Any = None, **kwargs: Any) -> None:
            captured_cb["fn"] = callback

        def __enter__(self) -> "_FakeInputStream":
            return self

        def __exit__(self, *_a: Any) -> None:
            return None

    monkeypatch.setattr(live_mod, "sd", SimpleNamespace(RawInputStream=_FakeInputStream))

    # Start paused -> feed real speech frames via mic_cb -> ZERO frames sent to Gemini Live!
    bridge.pause_session(source="ui")
    assert bridge.voice_control_state == "paused"

    stream_task = asyncio.create_task(bridge._stream_mic(_FakeSession(), asyncio.Lock()))
    try:
        for _ in range(50):
            if "fn" in captured_cb:
                break
            await asyncio.sleep(0.01)
        assert "fn" in captured_cb
        mic_cb = captured_cb["fn"]

        speech_pcm = _tone_pcm16(amp=2600, n_samples=320)
        quiet_pcm = b"\x00" * 640

        # 1) Feed 20 speech frames (400 ms) while paused, then silence frames to flush spectral OLA tail -> triggers offline STT #1 (incidental)
        for _ in range(20):
            mic_cb(speech_pcm, 320, None, None)
        # Flush 3 quiet frames so OLA tail decays, then advance past hangover & 0.45s pause window
        for _ in range(3):
            mic_cb(quiet_pcm, 320, None, None)
        rt.voice.gate.last_user_ts = time.monotonic() - 1.0
        bridge._paused_audio_last_speech_ts = time.monotonic() - 0.55
        mic_cb(quiet_pcm, 320, None, None)
        await asyncio.sleep(0.15)
        assert len(stt_calls) == 1
        assert bridge.voice_control_state == "paused"
        assert sent_audio_frames == []

        # 2) Feed 20 speech frames while paused -> offline STT #2 ("Vuelve a escuchar") -> lifts pause!
        for _ in range(20):
            mic_cb(speech_pcm, 320, None, None)
        for _ in range(3):
            mic_cb(quiet_pcm, 320, None, None)
        rt.voice.gate.last_user_ts = time.monotonic() - 1.0
        bridge._paused_audio_last_speech_ts = time.monotonic() - 0.55
        mic_cb(quiet_pcm, 320, None, None)
        await asyncio.sleep(0.15)
        assert len(stt_calls) == 2
        assert bridge.voice_control_state == "listening"
        assert rt.screen_consent.is_active() is False
        assert rt.capture.screen_enabled is False
        # Still 0 audio frames leaked while paused
        assert sent_audio_frames == []

        # 3) Now STOP -> feed speech frames -> stays strictly stopped, 0 STT calls, 0 frames sent
        bridge.stop_session(reason="test stop", source="ui")
        assert bridge.voice_control_state == "stopped"
        for _ in range(20):
            mic_cb(speech_pcm, 320, None, None)
        await asyncio.sleep(0.08)
        assert len(stt_calls) == 2
        assert bridge.voice_control_state == "stopped"
        assert sent_audio_frames == []
    finally:
        bridge.running = False
        stream_task.cancel()
        await asyncio.gather(stream_task, return_exceptions=True)
        bridge.stop()


@pytest.mark.asyncio
async def test_v103_stop_persists_despite_continued_speech_and_keeps_screen_revoked(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    os.environ["QT_QPA_PLATFORM"] = "offscreen"
    rt, bus, orch_stops, perc_state = _make_stub_runtime(tmp_path, screen_enabled=True, grant_screen_consent=True)
    bridge = LiveVoiceBridge(rt, model="synthetic-only")  # type: ignore[arg-type]
    bridge.running = True
    tool_calls_ran: list[str] = []

    async def _spy_tool_body(name: str, _args: dict[str, Any]) -> dict[str, Any]:
        tool_calls_ran.append(name)
        return {"ok": True}

    monkeypatch.setattr(bridge, "_run_voice_tool_body", _spy_tool_body)

    # Trigger STOP via voice/button -> cancels work + revokes screen capture
    res_stop = bridge.stop_session(reason="STOP usuario", source="ui")
    assert res_stop["ok"] is True
    assert bridge.voice_control_state == "stopped"
    assert rt.screen_consent.is_active() is False
    assert rt.capture.screen_enabled is False
    assert perc_state["paused"] is True
    assert len(orch_stops) == 1

    class _ScriptedStoppedSession:
        async def send_tool_response(self, *, function_responses: list[Any]) -> None:
            return None

        async def receive(self):
            # User keeps talking AND even says explicit resume words via voice after STOP -> MUST stay stopped!
            yield _mk_server_msg(in_text="hola nova sigues ahí", turn_complete=True)
            yield _mk_server_msg(in_text="NOVA reanuda", turn_complete=True)
            yield _mk_server_msg(in_text="Continúa", turn_complete=True)
            yield _mk_server_msg(in_text="Abre la calculadora", turn_complete=True)
            yield _mk_server_msg(
                model_audio=_tone_pcm16(amp=2500, n_samples=2000),
                out_text="Abriendo calculadora.",
            )
            yield _mk_server_msg(
                tool_calls=[SimpleNamespace(id="tc_stop_1", name="open_or_focus_app", args={"app": "calc"})]
            )
            await asyncio.sleep(0.05)
            bridge.running = False

    try:
        await bridge._receive_loop(_ScriptedStoppedSession(), asyncio.Lock())
        assert bridge.voice_control_state == "stopped"
        assert rt.screen_consent.is_active() is False
        assert rt.capture.screen_enabled is False
        assert bridge._screen_stream_permitted() is False
        assert rt.voice.gate.is_speaking is False
        assert tool_calls_ran == []
        nova_replies = [e for e in bus.events if e["topic"] == "voice.transcript" and e.get("speaker") == "NOVA"]
        assert nova_replies == []
    finally:
        bridge.stop()


def test_v103_pause_explicit_resume_phrase_discrimination_and_submit_text_gate(tmp_path: Path) -> None:
    os.environ["QT_QPA_PLATFORM"] = "offscreen"
    rt, _bus, _orch_stops, _perc = _make_stub_runtime(tmp_path, screen_enabled=False, grant_screen_consent=False)
    bridge = LiveVoiceBridge(rt, model="synthetic-only")  # type: ignore[arg-type]
    try:
        # Explicit standalone resume orders -> True
        for ok_resume in (
            "NOVA reanuda",
            "Reanuda",
            "Continúa",
            "Retoma",
            "Vuelve a escuchar",
            "oye nova, retoma la escucha",
            "sigue adelante",
            "puedes continuar",
        ):
            assert bridge._is_explicit_standalone_resume(ok_resume) is True, ok_resume

        # Incidental resume-like words inside normal sentences -> False
        for incidental in (
            "sigue hablando con él y luego continuamos el proyecto",
            "estoy pausando el video porque llegó alguien",
            "luego reanudamos la reunión con el equipo",
            "me gusta cómo continúa la serie",
            "dile que siga adelante con el informe",
            "quiero que retomes el archivo de ayer y lo edites",
        ):
            assert bridge._is_explicit_standalone_resume(incidental) is False, incidental

        # Incidental pause words inside normal sentences -> NOT standalone pause
        for non_pause in (
            "estoy pausando el video",
            "haz una pausa en la película de Netflix",
            "espera a que llegue el correo del cliente",
        ):
            assert bridge._is_explicit_standalone_pause(non_pause) is False, non_pause

        # While paused, non-resume text via submit_text_command stays paused; explicit resume lifts pause without screen AI
        bridge.pause_session(source="ui")
        ignored = bridge.submit_text_command("sigue hablando con él y luego continuamos el proyecto")
        assert ignored["ok"] is False
        assert ignored["action"] == "ignored_while_paused"
        assert bridge.voice_control_state == "paused"

        resumed = bridge.submit_text_command("Vuelve a escuchar")
        assert resumed["ok"] is True
        assert resumed["state"] == "listening"
        assert resumed["screen_reactivated"] is False
        assert bridge.voice_control_state == "listening"
        assert rt.screen_consent.is_active() is False
        assert rt.capture.screen_enabled is False
    finally:
        bridge.stop()


def test_v103_brief_mid_sentence_pause_buffered_and_merged_while_urgent_controls_immediate(
    tmp_path: Path,
) -> None:
    os.environ["QT_QPA_PLATFORM"] = "offscreen"
    rt, _bus, _orch_stops, _perc = _make_stub_runtime(tmp_path)
    bridge = LiveVoiceBridge(rt, model="synthetic-only")  # type: ignore[arg-type]
    gate = SpeechPauseTurnGate(turn_detector=rt.voice.turn_detector, incomplete_hold_ms=1400.0)
    try:
        # 1) "abre la..." + brief 450 ms pause -> buffered (NOT fired prematurely!)
        r1 = gate.evaluate_fragment("abre la...", silence_ms=450.0, now=10.0)
        assert r1["ready"] is False
        assert r1["decision"] == "buffering"
        assert r1["buffered_text"] == "abre la..."

        # Continuation arrives 0.6s later -> cleanly merged into complete command!
        r2 = gate.evaluate_fragment("calculadora", silence_ms=600.0, now=10.6)
        assert r2["ready"] is True
        assert r2["decision"] == "complete"
        assert r2["merged"] is True
        assert r2["text"] == "abre la calculadora"

        # 2) Other dangling incomplete clauses buffered across brief natural pauses
        for frag, cont, expected in (
            ("busca en", "Google clima de Lima", "busca en Google clima de Lima"),
            ("quiero que", "abras el bloc de notas", "quiero que abras el bloc de notas"),
            ("abre el", "navegador por favor", "abre el navegador por favor"),
        ):
            g1 = bridge.evaluate_speech_pause_turn(frag, silence_ms=350.0, now=20.0)
            assert g1["ready"] is False and g1["decision"] == "buffering", frag
            g2 = bridge.evaluate_speech_pause_turn(cont, silence_ms=500.0, now=20.7)
            assert g2["ready"] is True and g2["merged"] is True and g2["text"] == expected

        # 3) Explicit short control commands MUST be immediate (never held/merged!)
        for urgent in ("detente", "para", "pausa", "reanuda", "calla", "cállate", "stop", "NOVA reanuda"):
            u = gate.evaluate_fragment(urgent, silence_ms=0.0, now=30.0)
            assert u["ready"] is True, urgent
            assert u["decision"] == "immediate_control", urgent
            assert u["text"] == urgent

        # 4) Gemini Live wire config keeps >= 550 ms silence_duration_ms and LOW end sensitivity
        #    so brief natural mid-sentence pauses don't prematurely close turns on the server.
        cfg = bridge._build_live_connect_config("Instrucción de prueba")
        aad = cfg.realtime_input_config.automatic_activity_detection
        assert aad.silence_duration_ms >= 550
        assert str(aad.end_of_speech_sensitivity).endswith("END_SENSITIVITY_LOW")
    finally:
        bridge.stop()


def test_v103_call_audio_mode_auto_strictly_wasapi_loopback_listening_only(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    os.environ["QT_QPA_PLATFORM"] = "offscreen"
    rt = build_runtime(_isolated_repo(tmp_path, "call_audio_auto"), offline=True)
    bridge = LiveVoiceBridge(rt, model="synthetic-only")
    loopback_events: list[str] = []

    class _FakeLoopback:
        def __init__(self) -> None:
            self.running = False

        def start(self) -> None:
            self.running = True
            loopback_events.append("start")

        def stop(self) -> None:
            self.running = False
            loopback_events.append("stop")

        def clear(self) -> None:
            loopback_events.append("clear")

        def pop_frame_nowait(self) -> bytes:
            return b""

    bridge._loopback = _FakeLoopback()  # type: ignore[assignment]
    try:
        assert rt.voice.call_audio_mode == "auto"

        # 1) No active PC call detected -> WASAPI loopback stays OFF (no dialing, answering, or messaging)
        monkeypatch.setattr(live_mod, "detect_active_pc_call", lambda **_kw: (False, ""))
        assert bridge._sync_loopback_state(force=True) is False
        assert bridge._loopback.running is False

        # 2) Active PC call detected in auto mode -> starts passive WASAPI loopback listening ONLY
        monkeypatch.setattr(live_mod, "detect_active_pc_call", lambda **_kw: (True, "Google Meet"))
        assert bridge._sync_loopback_state(force=True) is True
        assert bridge._loopback.running is True
        assert bridge._active_call_app == "Google Meet"

        # 3) While paused or stopped -> loopback is stopped immediately (cannot wake/leak audio)
        bridge.pause_session(source="ui")
        assert bridge._loopback.running is False
        assert bridge._sync_loopback_state(force=True) is False
        assert bridge._loopback.running is False

        # 4) Mode 'off' keeps loopback off even if call app is open
        bridge.resume_session(reactivate_screen=False, source="ui")
        rt.voice.set_call_audio_mode("off")
        assert bridge._sync_loopback_state(force=True) is False
        assert bridge._loopback.running is False
    finally:
        bridge.stop()
        rt.shutdown()
