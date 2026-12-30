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

import jarvis.tools.windows as win_mod
import jarvis.voice.live_session as live_mod
from jarvis.core.screen_consent import ScreenShareConsent
from jarvis.tools.registry import InMemoryToolRegistry
from jarvis.voice.audio import VoiceSubsystem
from jarvis.voice.live_session import (
    LIVE_FAST_TOOLS,
    VOICE_LIVE_COMPACT_INSTRUCTION,
    VOICE_SYSTEM_INSTRUCTION,
    LiveVoiceBridge,
)
from jarvis.voice.stt_worker import should_warmup_local_stt, warmup_stt_async


def _tone_pcm16(amp: int = 2600, n_samples: int = 320, freq_hz: float = 440.0, sr: int = 16000) -> bytes:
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
    registry: Any = None,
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
    if orchestrator is None:
        orchestrator = SimpleNamespace(stop_all=lambda reason="": orch_stops.append(str(reason)))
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
        orchestrator=orchestrator,
        session=SimpleNamespace(mode="operator"),
        registry=registry,
        store=None,
        logger=None,
        secrets=SimpleNamespace(get_secret=lambda _k: ""),
    )
    return rt, bus, orch_stops, perc_state


@pytest.mark.asyncio
async def test_v108_live_quota_exceeded_backoff_activates_local_stt_fallback_and_dispatches_fast(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When `gemini-live-1` hits `1011 quota_exceeded` and enters multi-second backoff,
    NOVA automatically captures speech locally via offline STT and dispatches commands immediately
    without waiting for Live WebSocket reconnection; STOP tears down the backoff listener immediately."""
    os.environ["QT_QPA_PLATFORM"] = "offscreen"
    dispatched_requests: list[tuple[str, str, float]] = []
    mission_done = threading.Event()

    class _FastStubOrchestrator:
        def __init__(self) -> None:
            self.planner = None

        def stop_all(self, _reason: str = "") -> None:
            return None

        def run_mission(self, req: Any) -> Any:
            dispatched_requests.append((str(req.text), str(req.source), time.perf_counter()))
            mission_done.set()
            return SimpleNamespace(
                task_id="fb_t1",
                status=SimpleNamespace(value="succeeded"),
                response_text=f"Listo: {req.text}",
                step_results={"s1": {"ok": True, "verified": True}},
            )

    rt, bus, _stops, _perc = _make_stub_runtime(
        tmp_path,
        screen_enabled=True,
        grant_screen_consent=True,
        silent_mode=True,
        orchestrator=_FastStubOrchestrator(),
    )
    stt_calls: list[int] = []
    stt_script = iter([
        "abre la calculadora",
        "señala el botón Guardar",
        "calcula 12 por 8 en calculadora",
        "¿qué es la fotosíntesis?",
    ])
    rt.voice.stt = SimpleNamespace(
        is_available=lambda: True,
        transcribe_pcm16=lambda pcm, sample_rate=16000, language="es": (
            stt_calls.append(len(pcm)) or next(stt_script, "")
        ),
    )

    bridge = LiveVoiceBridge(rt, model="gemini-live-1")  # type: ignore[arg-type]
    bridge.running = True

    mic_opened = asyncio.Event()
    mic_closed = asyncio.Event()
    captured_cb: dict[str, Any] = {}

    class _FakeInputStream:
        def __init__(self, *args: Any, callback: Any = None, **kwargs: Any) -> None:
            captured_cb["fn"] = callback

        def __enter__(self) -> "_FakeInputStream":
            mic_opened.set()
            return self

        def __exit__(self, *_a: Any) -> None:
            mic_closed.set()

    monkeypatch.setattr(live_mod, "sd", SimpleNamespace(RawInputStream=_FakeInputStream))

    class _QuotaFailingCM:
        async def __aenter__(self) -> Any:
            raise RuntimeError(
                "APIError: 1011 None. You exceeded your current quota, please check your plan and billing details."
            )

        async def __aexit__(self, *_a: Any) -> None:
            return None

    fake_client = SimpleNamespace(
        aio=SimpleNamespace(live=SimpleNamespace(connect=lambda **_kw: _QuotaFailingCM()))
    )

    loop_task = asyncio.create_task(bridge._live_session_loop(fake_client))
    try:
        # 1) Live connect fails with 1011 quota_exceeded (~6.7s+ backoff) -> local fallback mic opens immediately!
        await asyncio.wait_for(mic_opened.wait(), timeout=2.0)
        assert bridge._live_connected is False
        assert bridge.local_voice_fallback_active is True
        assert bridge._reconnect_counts.get("quota_exceeded", 0) == 1
        assert bridge._last_backoff_s >= 6.0
        assert "fn" in captured_cb

        # 2) User speaks "abre la calculadora" during the 6.7s+ quota backoff -> dispatched immediately!
        t_speak = time.perf_counter()
        speech_frame = _tone_pcm16(amp=2800, n_samples=320)
        quiet_frame = b"\x00" * 640
        for _ in range(20):
            captured_cb["fn"](speech_frame, 320, None, None)
        for _ in range(3):
            captured_cb["fn"](quiet_frame, 320, None, None)
        rt.voice.gate.last_user_ts = time.monotonic() - 1.0
        bridge._local_fallback_last_speech_ts = time.monotonic() - 0.60
        captured_cb["fn"](quiet_frame, 320, None, None)

        assert await asyncio.to_thread(mission_done.wait, 2.0) is True
        dispatch_latency_s = dispatched_requests[0][2] - t_speak
        assert dispatched_requests[0][0] == "abre la calculadora"
        # Dispatched far faster than the 6.7s quota backoff!
        assert dispatch_latency_s < 1.5
        assert len(stt_calls) == 1
        assert bridge._local_fallback_dispatched_count == 1

        # 3) Direct synchronous hook also routes guide_on_screen, operate_desktop_app, and REST query fast!
        for expected_text in (
            "señala el botón Guardar",
            "calcula 12 por 8 en calculadora",
            "¿qué es la fotosíntesis?",
        ):
            mission_done.clear()
            whole_pcm = _tone_pcm16(amp=2600, n_samples=16000 // 2)
            res = bridge.process_local_fallback_pcm(
                whole_pcm,
                speech_detected=True,
                now=time.monotonic(),
                force_flush=True,
                sync=True,
            )
            assert res["ok"] is True
            assert res["dispatched"] is True
            assert res["text"] == expected_text
            assert await asyncio.to_thread(mission_done.wait, 2.0) is True
            assert dispatched_requests[-1][0] == expected_text

        # 4) Hitting STOP during long quota_exceeded backoff IMMEDIATELY closes the fallback mic (no 6s hang!)
        t_stop = time.perf_counter()
        bridge.stop_session(reason="STOP durante backoff", source="ui")
        await asyncio.wait_for(mic_closed.wait(), timeout=1.0)
        assert (time.perf_counter() - t_stop) < 0.8
        assert bridge.voice_control_state == "stopped"
        assert bridge.local_voice_fallback_active is False

        # 5) Once Live WS is marked connected, local fallback stays inactive and does not double-dispatch
        bridge.resume_session(reactivate_screen=False, source="ui")
        bridge._live_connected = True
        assert bridge.local_voice_fallback_active is False
        blocked_live = bridge.handle_local_fallback_transcript("abre el bloc de notas")
        assert blocked_live["dispatched"] is False
        assert blocked_live["action"] == "live_connected"
    finally:
        bridge.running = False
        bridge._signal_stop_event()
        loop_task.cancel()
        await asyncio.gather(loop_task, return_exceptions=True)
        bridge.stop()


@pytest.mark.asyncio
async def test_v108_local_fallback_strict_safety_gates_stopped_paused_muted_stale_epoch_and_dismissed_bar(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Strictly verifies v103/v107 safety gates for local fallback:
    - stopped / paused / mic_muted / stale _control_epoch -> ZERO dispatch, ZERO replies, ZERO screen capture, ZERO bar popups.
    - paused in _stream_local_fallback_mic -> ONLY standalone explicit resume lifts pause (keeping revoked Screen AI OFF).
    - _bar_dismissed=True -> ZERO agent.skydive_bar popups."""
    os.environ["QT_QPA_PLATFORM"] = "offscreen"
    dispatched: list[str] = []
    screen_captures: list[str] = []

    class _SpyOrch:
        planner = None

        def stop_all(self, _reason: str = "") -> None:
            return None

        def run_mission(self, req: Any) -> Any:
            dispatched.append(str(req.text))
            return SimpleNamespace(
                task_id="spy_t",
                status=SimpleNamespace(value="succeeded"),
                response_text="Respuesta espía",
                step_results={"s1": {"ok": True, "verified": True}},
            )

    reg = InMemoryToolRegistry()
    rt, bus, _stops, _perc = _make_stub_runtime(
        tmp_path,
        screen_enabled=True,
        grant_screen_consent=True,
        silent_mode=True,
        orchestrator=_SpyOrch(),
        registry=reg,
    )
    rt.capture.capture_screen = lambda *_a, **_kw: screen_captures.append("cap")  # type: ignore[attr-defined]

    stt_calls: list[int] = []
    stt_started = threading.Event()
    stt_release = threading.Event()
    stt_mode = {"slow": False, "text": "abre la calculadora"}

    def _fake_transcribe(pcm: bytes, sample_rate: int = 16000, language: str = "es") -> str:
        stt_calls.append(len(pcm))
        if stt_mode["slow"]:
            stt_started.set()
            stt_release.wait(timeout=2.0)
        return str(stt_mode["text"])

    rt.voice.stt = SimpleNamespace(is_available=lambda: True, transcribe_pcm16=_fake_transcribe)
    bridge = LiveVoiceBridge(rt, model="gemini-live-1")  # type: ignore[arg-type]
    bridge.running = True
    speech_blob = _tone_pcm16(amp=2600, n_samples=16000 // 2)

    try:
        # 1) STOP state -> ZERO listening, ZERO STT, ZERO dispatch, ZERO replies, ZERO screen capture, ZERO bar popups
        bridge.stop_session(reason="STOP test", source="ui")
        bridge.on_bar_dismissed(stopped=True)
        bus.events.clear()
        assert bridge.local_voice_fallback_active is False

        r_stop_pcm = bridge.process_local_fallback_pcm(speech_blob, speech_detected=True, force_flush=True, sync=True)
        r_stop_txt1 = bridge.handle_local_fallback_transcript("abre la calculadora")
        r_stop_txt2 = bridge.handle_local_fallback_transcript("NOVA reanuda")
        assert r_stop_pcm["dispatched"] is False and r_stop_pcm["action"] == "ignored_while_stopped"
        assert r_stop_txt1["dispatched"] is False and r_stop_txt1["action"] == "ignored_while_stopped"
        assert r_stop_txt2["dispatched"] is False and r_stop_txt2["action"] == "ignored_while_stopped"
        assert stt_calls == []
        assert dispatched == []
        assert screen_captures == []
        assert bus.by_topic("agent.skydive_bar") == []
        assert bus.by_topic("voice.transcript") == []
        assert bridge.voice_control_state == "stopped"
        assert rt.screen_consent.is_active() is False
        assert rt.capture.screen_enabled is False

        # 2) PAUSED state -> ZERO command dispatch, ZERO replies, ZERO screen capture, ZERO bar popups;
        #    revoked Screen AI remains OFF.
        bridge.on_bar_shown()
        bridge.resume_session(reactivate_screen=False, source="ui")
        bridge.pause_session(source="ui")
        bus.events.clear()
        assert bridge.local_voice_fallback_active is False
        assert rt.screen_consent.is_active() is False

        r_pause_pcm = bridge.process_local_fallback_pcm(speech_blob, speech_detected=True, force_flush=True, sync=True)
        r_pause_txt = bridge.handle_local_fallback_transcript("abre la calculadora")
        assert r_pause_pcm["dispatched"] is False and r_pause_pcm["action"] == "ignored_while_paused"
        assert r_pause_txt["dispatched"] is False and r_pause_txt["action"] == "ignored_while_paused"
        assert stt_calls == []
        assert dispatched == []
        assert screen_captures == []
        assert bus.by_topic("agent.skydive_bar") == []
        assert bus.by_topic("voice.transcript") == []

        # 2b) While paused inside _stream_local_fallback_mic: incidental speech stays paused;
        #     ONLY explicit standalone resume lifts pause (NEVER reactivating revoked Screen AI!)
        captured_cb: dict[str, Any] = {}

        class _FakeInputStream:
            def __init__(self, *args: Any, callback: Any = None, **kwargs: Any) -> None:
                captured_cb["fn"] = callback

            def __enter__(self) -> "_FakeInputStream":
                return self

            def __exit__(self, *_a: Any) -> None:
                return None

        monkeypatch.setattr(live_mod, "sd", SimpleNamespace(RawInputStream=_FakeInputStream))
        fb_task = asyncio.create_task(bridge._stream_local_fallback_mic())
        for _ in range(40):
            if "fn" in captured_cb:
                break
            await asyncio.sleep(0.01)
        assert "fn" in captured_cb
        speech_20ms = _tone_pcm16(amp=2600, n_samples=320)
        quiet_20ms = b"\x00" * 640

        stt_mode["text"] = "sigue hablando con él y luego continuamos"
        for _ in range(20):
            captured_cb["fn"](speech_20ms, 320, None, None)
        for _ in range(3):
            captured_cb["fn"](quiet_20ms, 320, None, None)
        rt.voice.gate.last_user_ts = time.monotonic() - 1.0
        bridge._paused_audio_last_speech_ts = time.monotonic() - 0.55
        captured_cb["fn"](quiet_20ms, 320, None, None)
        await asyncio.sleep(0.12)
        assert bridge.voice_control_state == "paused"
        assert dispatched == []

        stt_mode["text"] = "NOVA reanuda"
        for _ in range(20):
            captured_cb["fn"](speech_20ms, 320, None, None)
        for _ in range(3):
            captured_cb["fn"](quiet_20ms, 320, None, None)
        rt.voice.gate.last_user_ts = time.monotonic() - 1.0
        bridge._paused_audio_last_speech_ts = time.monotonic() - 0.55
        captured_cb["fn"](quiet_20ms, 320, None, None)
        await asyncio.sleep(0.12)
        assert bridge.voice_control_state == "listening"
        assert rt.screen_consent.is_active() is False
        assert rt.capture.screen_enabled is False
        assert dispatched == []

        fb_task.cancel()
        await asyncio.gather(fb_task, return_exceptions=True)

        # 3) mic_muted -> ZERO capture, ZERO STT, ZERO dispatch
        stt_calls.clear()
        bus.events.clear()
        rt.voice.set_mic_muted(True)
        assert bridge.local_voice_fallback_active is False
        r_mute_pcm = bridge.process_local_fallback_pcm(speech_blob, speech_detected=True, force_flush=True, sync=True)
        r_mute_txt = bridge.handle_local_fallback_transcript("abre la calculadora")
        assert r_mute_pcm["dispatched"] is False and r_mute_pcm["action"] == "ignored_while_muted"
        assert r_mute_txt["dispatched"] is False and r_mute_txt["action"] == "ignored_while_muted"
        assert stt_calls == []
        assert dispatched == []
        rt.voice.set_mic_muted(False)

        # 4) Stale _control_epoch during in-flight async STT -> dropped immediately on STOP or Pause!
        for transition in ("stop", "pause"):
            if bridge.voice_control_state != "listening":
                bridge.resume_session(reactivate_screen=False, source="ui")
            dispatched.clear()
            bus.events.clear()
            stt_started.clear()
            stt_release.clear()
            stt_mode["slow"] = True
            stt_mode["text"] = "abre la calculadora"

            queued = bridge.process_local_fallback_pcm(speech_blob, speech_detected=True, force_flush=True, sync=False)
            assert queued["action"] == "stt_queued"
            assert await asyncio.to_thread(stt_started.wait, 1.5) is True

            # Trigger STOP or Pause while STT is in flight!
            if transition == "stop":
                bridge.stop_session(reason="STOP mid-stt", source="ui")
                bridge.on_bar_dismissed(stopped=True)
            else:
                bridge.pause_session(source="ui")
            bus.events.clear()

            # Let in-flight STT finish -> stale epoch MUST drop transcription completely!
            stt_release.set()
            await asyncio.sleep(0.15)
            assert dispatched == []
            assert screen_captures == []
            assert bus.by_topic("agent.skydive_bar") == []
            assert bus.by_topic("voice.transcript") == []
            stt_mode["slow"] = False
            bridge.on_bar_shown()

        # Direct stale epoch check
        bridge.resume_session(reactivate_screen=False, source="ui")
        stale_epoch = bridge._control_epoch - 1
        r_stale = bridge.handle_local_fallback_transcript("abre la calculadora", epoch=stale_epoch)
        assert r_stale["dispatched"] is False and r_stale["action"] == "stale_epoch"
        assert dispatched == []

        # 5) _bar_dismissed=True while listening -> command executes with ZERO agent.skydive_bar popups!
        bridge.on_bar_dismissed(stopped=False)
        bus.events.clear()
        done_ev = threading.Event()
        orig_run = rt.orchestrator.run_mission

        def _track_run(req: Any) -> Any:
            out = orig_run(req)
            done_ev.set()
            return out

        rt.orchestrator.run_mission = _track_run
        r_dism = bridge.handle_local_fallback_transcript("abre la calculadora")
        assert r_dism["dispatched"] is True
        assert await asyncio.to_thread(done_ev.wait, 1.5) is True
        await asyncio.sleep(0.05)
        assert dispatched == ["abre la calculadora"]
        assert bus.by_topic("agent.skydive_bar") == []
    finally:
        bridge.stop()


def test_v108_local_fallback_speech_pause_turn_gate_buffering_vs_urgent_controls(
    tmp_path: Path,
) -> None:
    """Verifies SpeechPauseTurnGate on local fallback:
    - Mid-sentence pauses ('abre la...' + 'calculadora') buffer cleanly and merge before dispatch.
    - Urgent controls ('detente', 'pausa') bypass buffering and fire immediately."""
    os.environ["QT_QPA_PLATFORM"] = "offscreen"
    dispatched: list[str] = []
    dispatched_ev = threading.Event()

    class _RecordingOrch:
        planner = None

        def stop_all(self, _reason: str = "") -> None:
            return None

        def run_mission(self, req: Any) -> Any:
            dispatched.append(str(req.text))
            dispatched_ev.set()
            return SimpleNamespace(
                task_id="gate_t",
                status=SimpleNamespace(value="succeeded"),
                response_text="Hecho",
                step_results={"s1": {"ok": True, "verified": True}},
            )

    rt, _bus, _stops, _perc = _make_stub_runtime(
        tmp_path,
        screen_enabled=True,
        grant_screen_consent=True,
        silent_mode=True,
        orchestrator=_RecordingOrch(),
    )
    bridge = LiveVoiceBridge(rt, model="gemini-live-1")  # type: ignore[arg-type]
    try:
        # 1) Mid-sentence pause buffers without dispatching a half-command
        r1 = bridge.handle_local_fallback_transcript("abre la...", silence_ms=400.0, now=10.0)
        assert r1["ok"] is True
        assert r1["dispatched"] is False
        assert r1["decision"] == "buffering"
        assert r1["buffered_text"] == "abre la..."
        assert dispatched == []

        # Continuation merges cleanly and dispatches full command
        r2 = bridge.handle_local_fallback_transcript("calculadora", silence_ms=550.0, now=10.6)
        assert r2["ok"] is True
        assert r2["dispatched"] is True
        assert r2["decision"] == "complete"
        assert r2["merged"] is True
        assert r2["text"] == "abre la calculadora"
        assert dispatched_ev.wait(timeout=1.5) is True
        assert dispatched == ["abre la calculadora"]

        # 2) Urgent "detente" bypasses buffered fragment and stops immediately (revoking Screen AI!)
        dispatched.clear()
        r3 = bridge.handle_local_fallback_transcript("busca en", silence_ms=350.0, now=20.0)
        assert r3["decision"] == "buffering" and r3["dispatched"] is False

        r_stop = bridge.handle_local_fallback_transcript("detente", silence_ms=0.0, now=20.2)
        assert r_stop["ok"] is True
        assert r_stop["dispatched"] is True
        assert r_stop["decision"] == "immediate_control"
        assert r_stop["state"] == "stopped"
        assert bridge.voice_control_state == "stopped"
        assert rt.screen_consent.is_active() is False
        assert rt.capture.screen_enabled is False
        assert bridge._speech_turn_gate.pending_text == ""
        assert dispatched == []

        # 3) Urgent "pausa" bypasses buffered fragment and pauses immediately
        bridge.resume_session(reactivate_screen=False, source="ui")
        r4 = bridge.handle_local_fallback_transcript("quiero que", silence_ms=350.0, now=30.0)
        assert r4["decision"] == "buffering" and r4["dispatched"] is False

        r_pause = bridge.handle_local_fallback_transcript("pausa", silence_ms=0.0, now=30.2)
        assert r_pause["ok"] is True
        assert r_pause["dispatched"] is True
        assert r_pause["decision"] == "immediate_control"
        assert r_pause["state"] == "paused"
        assert bridge.voice_control_state == "paused"
        assert bridge._speech_turn_gate.pending_text == ""
        assert dispatched == []

        # 4) Expired buffered fragment flushes cleanly via flush_local_fallback_turn
        bridge.resume_session(reactivate_screen=False, source="ui")
        dispatched_ev.clear()
        r5 = bridge.handle_local_fallback_transcript("abre la...", silence_ms=350.0, now=40.0)
        assert r5["decision"] == "buffering"
        assert bridge.flush_local_fallback_turn(now=40.5) is None
        flushed = bridge.flush_local_fallback_turn(now=42.0)
        assert flushed is not None and flushed["dispatched"] is True
        assert dispatched_ev.wait(timeout=1.5) is True
        assert dispatched == ["abre la..."]
    finally:
        bridge.stop()


def test_v108_stt_worker_async_warmup_guards_and_offscreen_skip(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verifies optional non-blocking local STT warm-up helper:
    skipped when QT_QPA_PLATFORM=offscreen, NOVA_DISABLE_STT_WARMUP=1, or faster_whisper missing;
    runs asynchronously with 200ms silent PCM16 when enabled and available."""
    calls: list[tuple[int, int, str]] = []
    done_flags: list[bool] = []
    done_evt = threading.Event()

    fake_stt = SimpleNamespace(
        is_available=lambda: True,
        transcribe_pcm16=lambda pcm, sample_rate=16000, language="es": (
            calls.append((len(pcm), sample_rate, language)) or ""
        ),
    )

    # 1) Skipped under QT_QPA_PLATFORM=offscreen
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    monkeypatch.delenv("NOVA_DISABLE_STT_WARMUP", raising=False)
    assert should_warmup_local_stt(stt=fake_stt) is False
    assert warmup_stt_async(fake_stt) is None
    assert calls == []

    # 2) Skipped when stt.is_available() is False (e.g. faster_whisper missing)
    monkeypatch.setenv("QT_QPA_PLATFORM", "windows")
    unavail_stt = SimpleNamespace(is_available=lambda: False, transcribe_pcm16=lambda *_a, **_kw: "")
    assert should_warmup_local_stt(stt=unavail_stt) is False
    assert warmup_stt_async(unavail_stt) is None

    # 3) Skipped when explicitly disabled via env
    monkeypatch.setenv("NOVA_DISABLE_STT_WARMUP", "1")
    assert should_warmup_local_stt(stt=fake_stt) is False
    assert warmup_stt_async(fake_stt) is None
    monkeypatch.delenv("NOVA_DISABLE_STT_WARMUP", raising=False)

    # 4) Runs asynchronously in background daemon thread when permitted & available
    assert should_warmup_local_stt(stt=fake_stt) is True
    worker = warmup_stt_async(
        fake_stt,
        language="es",
        sample_rate=16000,
        on_done=lambda ok: (done_flags.append(ok), done_evt.set()),
    )
    assert worker is not None
    assert worker.daemon is True
    assert done_evt.wait(timeout=2.0) is True
    assert done_flags == [True]
    assert calls == [(6400, 16000, "es")]

    # Restore offscreen env for subsequent tests
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")


def test_v108_open_application_fast_poll_benchmark_crash_detection_and_preserved_budgets(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Benchmarks `open_application` fast bounded poll (replacing unconditional 0.25s sleep floor)
    while verifying immediate & short-lived crash exit-code detection and preserved live budgets."""
    os.environ["QT_QPA_PLATFORM"] = "offscreen"
    reg = InMemoryToolRegistry()
    win_mod.register_windows_tools(
        reg,
        allowed_applications=["notepad.exe", "calc.exe", "taskmgr.exe"],
        protected_processes={"lsass.exe"},
    )
    open_app = reg.get("open_application")
    assert open_app is not None and open_app.verifier is not None

    # 1) Warm healthy launch benchmark: returns well under 100ms (vs previous 250ms floor!)
    class _AliveProc:
        def __init__(self, pid: int = 44123) -> None:
            self.pid = pid

        def poll(self) -> int | None:
            return None

    monkeypatch.setattr(win_mod.subprocess, "Popen", lambda *_a, **_kw: _AliveProc(44123))
    monkeypatch.setattr(win_mod.psutil, "pid_exists", lambda pid: int(pid) == 44123)

    latencies_ms: list[float] = []
    for _ in range(5):
        t0 = time.perf_counter()
        out = open_app.handler({"app": "notepad"})
        latencies_ms.append((time.perf_counter() - t0) * 1000.0)
        assert out == {"app": "notepad", "executable": "notepad.exe", "pid": 44123, "pid_alive": True}
        assert open_app.verifier({"app": "notepad"}, out).verified is True

    avg_ms = sum(latencies_ms) / len(latencies_ms)
    # Must be dramatically faster than the old 250ms unconditional sleep floor
    assert avg_ms < 100.0, f"Expected fast warm launch (<100ms), got avg={avg_ms:.1f}ms ({latencies_ms})"

    # 2) Immediate crash at t=0 (non-zero exit code 1) -> caught immediately and rejected by verifier
    #    even if another unrelated notepad.exe exists in psutil.process_iter!
    class _ImmediateCrashProc:
        pid = 55101

        def poll(self) -> int | None:
            return 1

    monkeypatch.setattr(win_mod.subprocess, "Popen", lambda *_a, **_kw: _ImmediateCrashProc())
    monkeypatch.setattr(win_mod.psutil, "pid_exists", lambda _pid: False)
    monkeypatch.setattr(
        win_mod.psutil,
        "process_iter",
        lambda _attrs: [SimpleNamespace(info={"pid": 9999, "name": "notepad.exe"})],
    )

    t_c0 = time.perf_counter()
    crash_out = open_app.handler({"app": "notepad"})
    crash_ms = (time.perf_counter() - t_c0) * 1000.0
    assert crash_ms < 80.0
    assert crash_out["pid_alive"] is False
    assert crash_out["exit_code"] == 1
    assert crash_out["ok"] is False
    assert "error" in crash_out
    v_crash = open_app.verifier({"app": "notepad"}, crash_out)
    assert v_crash.verified is False
    assert v_crash.strategy == "process_exit_code"

    # 3) Short-lived delayed crash (poll returns None at t=0, then exit code 2 after 20ms settle) -> STILL caught!
    class _DelayedCrashProc:
        pid = 55102

        def __init__(self) -> None:
            self.calls = 0

        def poll(self) -> int | None:
            self.calls += 1
            return None if self.calls == 1 else 2

    monkeypatch.setattr(win_mod.subprocess, "Popen", lambda *_a, **_kw: _DelayedCrashProc())
    monkeypatch.setattr(win_mod.psutil, "pid_exists", lambda pid: int(pid) == 55102)
    dcrash_out = open_app.handler({"app": "notepad"})
    assert dcrash_out["pid_alive"] is False
    assert dcrash_out["exit_code"] == 2
    assert dcrash_out["ok"] is False
    assert open_app.verifier({"app": "notepad"}, dcrash_out).verified is False

    # 4) Slow-starting process (PID appears after 2 checks) -> still confirmed alive faster than 250ms
    pid_checks = {"n": 0}

    def _delayed_pid_exists(pid: int) -> bool:
        pid_checks["n"] += 1
        return int(pid) == 55103 and pid_checks["n"] >= 2

    monkeypatch.setattr(win_mod.subprocess, "Popen", lambda *_a, **_kw: _AliveProc(55103))
    monkeypatch.setattr(win_mod.psutil, "pid_exists", _delayed_pid_exists)
    t_s0 = time.perf_counter()
    slow_out = open_app.handler({"app": "notepad"})
    slow_ms = (time.perf_counter() - t_s0) * 1000.0
    assert slow_out["pid_alive"] is True
    assert slow_ms < 180.0

    # 5) ShellExecute WinError 740 path uses bounded poll (fast when process appears immediately)
    def _raise_elev(_cmd: list[str], **_kw: Any) -> Any:
        err = OSError("Elevation required")
        err.winerror = 740  # type: ignore[attr-defined]
        raise err

    started_shell: list[str] = []
    monkeypatch.setattr(win_mod.os, "name", "nt")
    monkeypatch.setattr(win_mod.subprocess, "Popen", _raise_elev)
    monkeypatch.setattr(win_mod.os, "startfile", lambda p: started_shell.append(p), raising=False)
    monkeypatch.setattr(
        win_mod.psutil,
        "process_iter",
        lambda _attrs: [SimpleNamespace(info={"pid": 77100, "name": "taskmgr.exe"})],
    )
    t_sh0 = time.perf_counter()
    sh_out = open_app.handler({"app": "taskmgr"})
    sh_ms = (time.perf_counter() - t_sh0) * 1000.0
    assert started_shell == ["taskmgr.exe"]
    assert sh_out["pid"] == 77100 and sh_out["pid_alive"] is True and sh_out["launched_via_shell"] is True
    assert sh_ms < 100.0

    # 6) Preserved LIVE_FAST_TOOLS & VOICE_LIVE_COMPACT_INSTRUCTION budgets
    assert len(LIVE_FAST_TOOLS) <= 8
    serialized = json.dumps(
        [t.model_dump(exclude_none=True) if hasattr(t, "model_dump") else str(t) for t in LIVE_FAST_TOOLS],
        ensure_ascii=False,
    )
    assert len(serialized) < 4000
    assert len(VOICE_LIVE_COMPACT_INSTRUCTION) < 4000
    assert len(VOICE_LIVE_COMPACT_INSTRUCTION) < len(VOICE_SYSTEM_INSTRUCTION) / 3
