from __future__ import annotations

import asyncio
import json
import math
import struct
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

import jarvis.tools.visual_agent as vis_mod
import jarvis.voice.live_session as live_mod
from jarvis.voice.audio import VoiceSubsystem
from jarvis.voice.live_session import (
    _SKYDIVE_PAUSE_RE,
    _SKYDIVE_RESUME_RE,
    _SKYDIVE_SILENCE_TURN_RE,
    _SKYDIVE_STOP_WORD_RE,
    LIVE_FAST_TOOLS,
    VOICE_LIVE_COMPACT_INSTRUCTION,
    LiveVoiceBridge,
    detect_skydive_silent_voice_toggle,
)


def _tone_pcm16(amp: int = 1800, n_samples: int = 320, freq_hz: float = 420.0, sr: int = 16000) -> bytes:
    samples = [int(max(-32767, min(32767, amp * math.sin(2.0 * math.pi * freq_hz * i / sr)))) for i in range(n_samples)]
    return struct.pack(f"<{len(samples)}h", *samples)


class _EventCollector:
    def __init__(self) -> None:
        self.events: list[dict[str, Any]] = []

    def publish(self, topic: str, payload: dict[str, Any]) -> None:
        self.events.append({"topic": topic, **dict(payload)})

    def subscribe(self, _topic: str, _cb: Any) -> int:
        return 1

    def unsubscribe(self, _sub_id: int) -> None:
        return None


def _make_stub_runtime(tmp_path: Path, *, silent_mode: bool = False) -> tuple[SimpleNamespace, _EventCollector, list[str]]:
    bus = _EventCollector()
    orch_stops: list[str] = []
    voice = VoiceSubsystem(
        language="es",
        prefs_path=tmp_path / "voice_preferences.json",
        skydive_silent_mode=silent_mode,
    )
    rt = SimpleNamespace(
        data_dir=tmp_path,
        config=SimpleNamespace(data_dir=tmp_path),
        event_bus=bus,
        voice=voice,
        orchestrator=SimpleNamespace(stop_all=lambda reason="": orch_stops.append(str(reason))),
        capture=SimpleNamespace(screen_enabled=False, is_window_excluded=lambda _t: False),
        session=SimpleNamespace(mode="operator"),
        registry=None,
        store=None,
        logger=None,
        secrets=SimpleNamespace(get_secret=lambda _k: ""),
    )
    return rt, bus, orch_stops


def test_decoupled_mic_muted_vs_speaker_muted_and_skydive_prefs(tmp_path: Path) -> None:
    prefs = tmp_path / "voice_preferences.json"
    bus = _EventCollector()
    vs = VoiceSubsystem(language="es", prefs_path=prefs)

    # Default states
    assert vs.gate.mic_muted is False
    assert vs.gate.speaker_muted is False
    assert vs.gate.muted is False
    assert vs.skydive_hotkey == "ctrl+space"
    assert vs.skydive_custom_instructions == ""

    # Backward-compatible muted property maps strictly to mic_muted
    vs.set_muted(True)
    assert vs.gate.mic_muted is True
    assert vs.gate.muted is True
    assert vs.gate.speaker_muted is False

    rt = SimpleNamespace(
        data_dir=tmp_path,
        config=SimpleNamespace(data_dir=tmp_path),
        event_bus=bus,
        voice=vs,
        orchestrator=None,
        capture=SimpleNamespace(screen_enabled=False),
        session=SimpleNamespace(mode="operator"),
        registry=None,
        store=None,
        logger=None,
        secrets=SimpleNamespace(get_secret=lambda _k: ""),
    )
    bridge = LiveVoiceBridge(rt, model="gemini-3.8-live")  # type: ignore[arg-type]
    try:
        # 1) mic_muted=True, speaker_muted=False -> mic blocked, speaker STILL plays audio!
        vs.set_mic_muted(True)
        vs.set_speaker_muted(False)
        speech_frame = _tone_pcm16(amp=2000, n_samples=320)
        _filt, sp, bi = vs.gate.process_frame(speech_frame, now=10.0)
        assert sp is False and bi is False

        pcm_out = _tone_pcm16(amp=3000, n_samples=2000)  # 4000 bytes (> 2400 prebuffer)
        bridge.enqueue_pcm(pcm_out)
        played = bridge.pull_playback_frame(1920)
        assert played != (b"\x00" * 1920)

        # 2) mic_muted=False, speaker_muted=True -> speaker silenced, mic STILL detects speech!
        vs.set_mic_muted(False)
        vs.set_speaker_muted(True)
        assert vs.gate.mic_muted is False and vs.gate.muted is False
        assert vs.gate.speaker_muted is True
        bridge.enqueue_pcm(pcm_out)
        assert bridge.pull_playback_frame(1920) == (b"\x00" * 1920)
        assert vs.gate.is_speaking is False

        _filt2, sp2, _bi2 = vs.gate.process_frame(speech_frame, now=12.0)
        assert sp2 is True

        # 3) Skydive hotkey & custom instructions persistence + status() + system instruction injection
        assert vs.set_skydive_hotkey("alt+space", event_bus=bus) == "alt+space"
        assert any(e["topic"] == "agent.skydive_bar" and e.get("action") == "hotkey" and e.get("hotkey") == "alt+space" for e in bus.events)
        assert vs.set_skydive_hotkey("ctrl+shift+space") == "ctrl+shift+space"
        assert vs.set_skydive_hotkey("invalid+combo") == "ctrl+space"
        assert vs.set_skydive_hotkey("alt+space") == "alt+space"

        long_instr = "Usa siempre tono técnico conciso. " + ("X" * 700)
        saved_instr = vs.set_skydive_custom_instructions(long_instr, event_bus=bus)
        assert len(saved_instr) == 600
        assert saved_instr.startswith("Usa siempre tono técnico conciso.")

        sys_prompt = bridge._build_live_system_instruction("Richie")
        assert "INSTRUCCIONES PERSONALIZADAS DEL USUARIO:" in sys_prompt
        assert "Usa siempre tono técnico conciso." in sys_prompt

        # Reload from voice_preferences.json
        vs2 = VoiceSubsystem(language="es", prefs_path=prefs)
        assert vs2.skydive_hotkey == "alt+space"
        assert vs2.skydive_custom_instructions == saved_instr
        st = vs2.status()
        assert st["skydive_hotkey"] == "alt+space"
        assert st["skydive_custom_instructions"] == saved_instr
        assert "mic_muted" in st and "speaker_muted" in st
        tel = vs2.gate.telemetry()
        assert "mic_muted" in tel and "speaker_muted" in tel
    finally:
        bridge.stop()


def test_callar_stops_audio_only_without_cancelling_visual_or_toggling_silent_mode(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rt, bus, orch_stops = _make_stub_runtime(tmp_path, silent_mode=False)
    bridge = LiveVoiceBridge(rt, model="gemini-3.8-live")  # type: ignore[arg-type]
    visual_stops: list[Any] = []
    monkeypatch.setattr(vis_mod, "trigger_visual_safety_stop", lambda *_a, **_kw: visual_stops.append("stop"))
    try:
        # Simulate active visual task + active TTS playback
        with bridge._visual_op_lock:
            bridge._visual_op_inflight = True
            bridge._visual_op_raw_goal = "Llenar formulario de soporte"
        bridge.enqueue_pcm(_tone_pcm16(amp=2500, n_samples=2000))
        assert rt.voice.gate.is_speaking is True

        for phrase in ("cállate", "callate", "silencio", "shh", "deja de hablar", "basta de hablar"):
            assert _SKYDIVE_SILENCE_TURN_RE.search(phrase), phrase
            assert detect_skydive_silent_voice_toggle(phrase) is None, phrase

        res = bridge.submit_text_command("cállate")
        assert res["ok"] is True
        assert res["action"] == "silenced_turn"
        assert res["cancelled_tasks"] is False
        # Audio stopped
        assert rt.voice.gate.is_speaking is False
        assert bridge.pull_playback_frame(960) == (b"\x00" * 960)
        # Active visual task & orchestrator & permanent silent mode UNTOUCHED!
        assert bridge._visual_op_inflight is True
        assert visual_stops == []
        assert orch_stops == []
        assert rt.voice.skydive_silent_mode is False
        assert not any(e["topic"] == "agent.safety_stop" for e in bus.events)
    finally:
        bridge.stop()


def test_pausar_and_reanudar_four_state_separation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rt, bus, orch_stops = _make_stub_runtime(tmp_path, silent_mode=False)
    tool_calls: list[dict[str, Any]] = []
    rt.registry = SimpleNamespace(
        get_spec=lambda name: (
            SimpleNamespace(
                handler=lambda a: (
                    tool_calls.append(dict(a))
                    or {"ok": True, "status": "paused_by_user", "can_resume": True, "paused": True}
                )
            )
            if name == "operate_screen_and_web"
            else None
        )
    )
    bridge = LiveVoiceBridge(rt, model="gemini-3.8-live")  # type: ignore[arg-type]
    try:
        for p in ("pausa", "pausar", "espera", "un momento", "aguanta"):
            assert _SKYDIVE_PAUSE_RE.search(p), p
            assert not _SKYDIVE_STOP_WORD_RE.search(p), p
        for r in ("continúa", "continua", "reanuda", "reanudar", "sigue adelante", "sigue"):
            assert _SKYDIVE_RESUME_RE.search(r), r

        with bridge._visual_op_lock:
            bridge._visual_op_inflight = True

        pause_res = bridge.submit_text_command("espera")
        assert pause_res["ok"] is True
        assert pause_res["status"] == "paused_by_user"
        assert pause_res["can_resume"] is True
        assert bridge._visual_paused is True
        assert rt.voice.cognitive_state.paused is True
        assert tool_calls == [{"action": "pause"}]
        assert orch_stops == []
        assert any(e["topic"] == "agent.paused" and e.get("paused") is True for e in bus.events)
        assert any(e["topic"] == "agent.skydive_bar" and e.get("status") == "Pausado" for e in bus.events)
        assert not any(e["topic"] == "agent.safety_stop" for e in bus.events)
        assert not any("Detenido" in str(e.get("status") or "") for e in bus.events)

        # Resume clears pause cleanly
        resume_res = bridge.submit_text_command("continúa")
        assert resume_res["ok"] is True
        assert resume_res["paused"] is False
        assert bridge._visual_paused is False
        assert rt.voice.cognitive_state.paused is False
        assert any(e["topic"] == "agent.paused" and e.get("paused") is False for e in bus.events)
    finally:
        bridge.stop()


def test_cancelar_matches_standalone_and_suffix_and_stops_all_work(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rt, bus, orch_stops = _make_stub_runtime(tmp_path, silent_mode=False)
    bridge = LiveVoiceBridge(rt, model="gemini-3.8-live")  # type: ignore[arg-type]
    visual_stops: list[Any] = []
    held_released: list[str] = []
    monkeypatch.setattr(vis_mod, "trigger_visual_safety_stop", lambda event_bus=None: visual_stops.append(event_bus))
    monkeypatch.setattr(LiveVoiceBridge, "_release_held_inputs_safe", staticmethod(lambda: held_released.append("released")))
    try:
        # Standalone & suffix match; Spanish preposition "para" in mid-sentence & "más alto" must NOT match!
        for stop_txt in ("detente", "para", "stop", "cancela", "aborta", "frena", "alto", "abre youtube, detente", "oye nova cancela todo"):
            assert _SKYDIVE_STOP_WORD_RE.search(stop_txt), stop_txt
        for non_stop in ("abre youtube para escuchar música", "sube el volumen más alto", "espera un momento", "cállate"):
            assert not _SKYDIVE_STOP_WORD_RE.search(non_stop), non_stop

        bridge._visual_paused = True
        rt.voice.cognitive_state.update(paused=True)
        bridge.enqueue_pcm(_tone_pcm16(amp=2500, n_samples=2000))
        assert rt.voice.gate.is_speaking is True

        res = bridge.submit_text_command("oye, cancela todo")
        assert res["ok"] is True
        assert res["action"] == "stopped"
        assert res["status"] == "cancelled"
        assert res["can_resume"] is False
        assert bridge._visual_paused is False
        assert rt.voice.cognitive_state.paused is False
        assert rt.voice.gate.is_speaking is False
        assert len(visual_stops) == 1
        assert len(orch_stops) == 1
        assert held_released == ["released"]
        assert any(e["topic"] == "agent.safety_stop" and e.get("can_resume") is False for e in bus.events)

        saved_sess = json.loads((tmp_path / "workspace" / "visual_sessions" / "latest_session.json").read_text(encoding="utf-8"))
        assert saved_sess["status"] == "cancelled"
        assert saved_sess["can_resume"] is False
    finally:
        bridge.stop()


@pytest.mark.asyncio
async def test_redirect_emits_agent_redirecting_not_safety_stop_and_two_corrections_in_1s_succeed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rt, bus, _orch_stops = _make_stub_runtime(tmp_path, silent_mode=True)
    bridge = LiveVoiceBridge(rt, model="gemini-3.8-live")  # type: ignore[arg-type]
    # Seed latest_session.json with partial steps_log to verify capture into redirect context
    sess_file = tmp_path / "workspace" / "visual_sessions" / "latest_session.json"
    sess_file.parent.mkdir(parents=True, exist_ok=True)
    sess_file.write_text(
        json.dumps(
            {
                "status": "in_progress",
                "steps_log": [
                    {"step": 1, "action": "open_url", "url": "https://www.youtube.com"},
                    {"step": 2, "action": "click", "element_label": "Buscar"},
                ],
                "filled_fields": ["Buscar"],
            }
        ),
        encoding="utf-8",
    )

    clock = {"now": 100.0}
    dispatched: list[dict[str, Any]] = []
    run_events: dict[int, asyncio.Event] = {0: asyncio.Event(), 1: asyncio.Event(), 2: asyncio.Event()}
    started_events: dict[int, asyncio.Event] = {0: asyncio.Event(), 1: asyncio.Event(), 2: asyncio.Event()}
    safety_bus_args: list[Any] = []

    monkeypatch.setattr(live_mod.time, "monotonic", lambda: clock["now"])
    monkeypatch.setattr(live_mod, "get_foreground_window_title", lambda: "YouTube - Google Chrome")

    def _fake_stop(event_bus: Any = None) -> None:
        safety_bus_args.append(event_bus)
        if event_bus is not None:
            event_bus.publish("agent.safety_stop", {"source": "visual_safety_stop"})
        # Release any waiting mock run cleanly
        for ev in run_events.values():
            ev.set()

    monkeypatch.setattr(vis_mod, "trigger_visual_safety_stop", _fake_stop)

    async def _fake_dispatch(_name: str, args: dict[str, Any]) -> dict[str, Any]:
        idx = len(dispatched)
        dispatched.append(dict(args))
        if idx in started_events:
            started_events[idx].set()
        if idx == 0:
            await run_events[0].wait()
            return {"ok": False, "status": "stopped_by_user", "steps_completed": 2}
        return {"ok": True, "status": "completed", "steps_completed": 1, "visual_decision_verified": True}

    monkeypatch.setattr(bridge, "_dispatch_delegated_tool", _fake_dispatch)

    try:
        # Start Run 0 on YouTube at user turn 1
        with bridge._visual_op_lock:
            bridge._user_turn_seq = 1
        t0 = asyncio.create_task(
            bridge._run_voice_tool_body(
                "operate_screen_and_web",
                {"action": "run", "goal": "Pon rock en YouTube", "start_url": "https://www.youtube.com"},
            )
        )
        await asyncio.wait_for(started_events[0].wait(), timeout=2.0)

        # Correction 1 via submit_text_command 1.0s later on SAME media/URL -> emits agent.redirecting (NEVER agent.safety_stop)
        clock["now"] = 101.0
        bridge.submit_text_command("mejor pon Coldplay en YouTube")
        assert bridge._user_turn_seq == 2
        assert any(e["topic"] == "agent.redirecting" and e.get("status") == "Redirigiendo…" for e in bus.events)
        assert not any(e["topic"] == "agent.safety_stop" for e in bus.events)
        bar_statuses = [e.get("status") for e in bus.events if e["topic"] == "agent.skydive_bar" and e.get("action") == "status"]
        assert bar_statuses and bar_statuses[-1] == "Redirigiendo…"
        # Partial steps_log captured in interrupted context
        assert bridge._last_interrupted_visual_context is not None
        assert bridge._last_interrupted_visual_context["steps_completed"] == 2
        assert any("open_url" in s for s in bridge._last_interrupted_visual_context["steps_log_summary"])

        await asyncio.wait_for(t0, timeout=2.0)

        # Run Correction 1 on YouTube -> NOT blocked as already_running, receives steps summary in resume_note!
        res1 = await bridge._run_voice_tool_body(
            "operate_screen_and_web",
            {"action": "run", "goal": "Pon Coldplay en YouTube", "start_url": "https://www.youtube.com"},
        )
        assert res1["ok"] is True
        assert res1.get("deduplicated") is not True
        assert "Pasos previos completados" in str(dispatched[1].get("resume_note") or "")

        # Correction 2 just 1.0s later on SAME YouTube URL in NEW user turn -> NOT blocked by post-done dedup!
        clock["now"] = 102.0
        bridge.submit_text_command("ahora pon Radiohead en YouTube")
        assert bridge._user_turn_seq == 3
        res2 = await bridge._run_voice_tool_body(
            "operate_screen_and_web",
            {"action": "run", "goal": "Pon Radiohead en YouTube", "start_url": "https://www.youtube.com"},
        )
        assert res2["ok"] is True
        assert res2.get("deduplicated") is not True
        assert len(dispatched) == 3
        assert not any(e["topic"] == "agent.safety_stop" for e in bus.events)
    finally:
        bridge.stop()


def test_tightened_mid_task_redirection_ignores_casual_remarks() -> None:
    # Casual / polite 3+ word remarks must NOT falsely interrupt active tasks
    for casual in (
        "qué bien va esto",
        "qué bien va",
        "gracias por ayudar",
        "perfecto muchas gracias",
        "excelente trabajo nova",
        "me gusta mucho cómo funciona",
        "ok perfecto",
        "pausa",
        "cállate",
        "detente",
        "continúa",
    ):
        assert LiveVoiceBridge._is_mid_task_spoken_redirection(casual) is False, casual

    # Genuine corrections / actionable instructions MUST trigger redirection
    for redirect in (
        "mejor pon Coldplay en YouTube",
        "no, usa el nombre Carlos",
        "espera, selecciona Daño",
        "cambia el nombre a Carlos",
        "abre Gmail en lugar de eso",
        "busca otro video de rock",
        "baja más la página",
    ):
        assert LiveVoiceBridge._is_mid_task_spoken_redirection(redirect) is True, redirect


@pytest.mark.asyncio
async def test_receive_loop_clears_in_buf_on_tool_call_and_enforces_four_states(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rt, bus, orch_stops = _make_stub_runtime(tmp_path, silent_mode=False)
    bridge = LiveVoiceBridge(rt, model="gemini-3.8-live")  # type: ignore[arg-type]
    bridge.running = True
    visual_stops: list[Any] = []
    monkeypatch.setattr(vis_mod, "trigger_visual_safety_stop", lambda event_bus=None: visual_stops.append(event_bus))

    tool_started = asyncio.Event()
    tool_release = asyncio.Event()

    async def _fake_tool_batch(_sess: Any, _lock: Any, _calls: list[Any]) -> None:
        with bridge._visual_op_lock:
            bridge._visual_op_inflight = True
            bridge._visual_op_started_ts = 0.1
            bridge._visual_op_raw_goal = "Abrir YouTube"
        tool_started.set()
        await tool_release.wait()

    monkeypatch.setattr(bridge, "_handle_tool_batch", _fake_tool_batch)

    def _mk_msg(in_text: str | None = None, tool_calls: list[Any] | None = None) -> Any:
        sc = None
        if in_text is not None:
            sc = SimpleNamespace(
                interrupted=False,
                model_turn=None,
                input_transcription=SimpleNamespace(text=in_text),
                output_transcription=None,
                turn_complete=False,
            )
        tc = SimpleNamespace(function_calls=tool_calls) if tool_calls else None
        return SimpleNamespace(
            interaction_status=None,
            session_resumption_update=None,
            go_away=None,
            server_content=sc,
            tool_call=tc,
        )

    class _ScriptedSession:
        async def receive(self):
            # 1) User asks to open YouTube -> model dispatches tool_call (must clear in_buf!)
            yield _mk_msg(in_text="Abre YouTube y reproduce música")
            yield _mk_msg(tool_calls=[SimpleNamespace(id="c1", name="operate_screen_and_web", args={"goal": "YouTube"})])
            await asyncio.wait_for(tool_started.wait(), timeout=2.0)
            # 2) While tool runs, user says casual remark -> MUST NOT interrupt!
            yield _mk_msg(in_text="qué bien va esto")
            assert visual_stops == []
            # 3) Next chunk: user says "cállate" -> ONLY audio interrupted, visual task NOT stopped!
            bridge.enqueue_pcm(_tone_pcm16(amp=2500, n_samples=2000))
            assert rt.voice.gate.is_speaking is True
            yield _mk_msg(in_text=" cállate")
            assert rt.voice.gate.is_speaking is False
            assert visual_stops == []
            assert rt.voice.skydive_silent_mode is False
            # 4) User says "detente" -> stops all active work cleanly!
            yield _mk_msg(in_text=" detente")
            tool_release.set()
            bridge.running = False

    try:
        await bridge._receive_loop(_ScriptedSession(), asyncio.Lock())
        assert len(visual_stops) == 1
        assert len(orch_stops) == 1
        # Verify the first user utterance was persisted on tool_call (proving in_buf was flushed & cleared)
        user_transcripts = [e["text"] for e in bus.events if e["topic"] == "voice.transcript" and e.get("speaker") == "Tú"]
        assert any(t == "Abre YouTube y reproduce música" for t in user_transcripts)
    finally:
        bridge.stop()


@pytest.mark.asyncio
async def test_research_context_forwarding_audio_priority_and_strict_budgets(tmp_path: Path) -> None:
    # 1) Strict Live budgets (exact assertions matching v67/v92/v94/v95/v97)
    assert len(LIVE_FAST_TOOLS) <= 8
    raw_compact = json.dumps([t.model_dump(exclude_none=True) for t in LIVE_FAST_TOOLS], ensure_ascii=False)
    assert len(raw_compact) < 3940, f"LIVE_FAST_TOOLS JSON grew too large: {len(raw_compact)} bytes"
    assert len(VOICE_LIVE_COMPACT_INSTRUCTION) <= 3920, (
        f"VOICE_LIVE_COMPACT_INSTRUCTION exceeded 3920 chars: {len(VOICE_LIVE_COMPACT_INSTRUCTION)}"
    )

    op_decl = next(t for t in LIVE_FAST_TOOLS if t.name == "operate_screen_and_web")
    props = op_decl.parameters.properties
    assert "research_context" in props
    assert "pause" in props["action"].enum

    # 2) _extract_run_jarvis_tool_args forwards research_context cleanly
    extracted = LiveVoiceBridge._extract_run_jarvis_tool_args(
        "operate_screen_and_web",
        {
            "tool_name": "operate_screen_and_web",
            "query": "Configura DNS en Cloudflare",
            "research_context": "Paso 1: abrir DNS -> Añadir registro CNAME.",
            "action": "run",
        },
    )
    assert extracted["goal"] == "Configura DNS en Cloudflare"
    assert extracted["research_context"] == "Paso 1: abrir DNS -> Añadir registro CNAME."

    # 3) Audio priority: _stream_screen / _push_fresh_screen_frame_now defers JPEG send when audio_in_q.qsize() >= 6
    rt, _bus, _stops = _make_stub_runtime(tmp_path)
    sent_videos: list[bytes] = []
    rt.router = SimpleNamespace(offline_only=False, allow_cloud_for_private=True)  # mock session only
    rt.capture = SimpleNamespace(
        screen_enabled=True,
        is_window_excluded=lambda _t: False,
        capture_stream_jpeg=lambda *_a, **_kw: {
            "ok": True,
            "window_title": "Test",
            "jpeg_bytes": b"\xff\xd8" + (b"\x01" * 600),
            "screen_changed": True,
        },
    )

    class _FakeSess:
        async def send_realtime_input(self, **kwargs: Any) -> None:
            if "video" in kwargs:
                sent_videos.append(kwargs["video"].data)

    bridge = LiveVoiceBridge(rt, model="gemini-3.8-live")  # type: ignore[arg-type]
    try:
        q: asyncio.Queue[bytes] = asyncio.Queue(maxsize=40)
        bridge._audio_in_q = q
        for _ in range(6):
            q.put_nowait(b"\x00" * 640)
        assert bridge._should_defer_screen_for_audio() is True
        pushed_when_busy = await bridge._push_fresh_screen_frame_now(_FakeSess(), asyncio.Lock())
        assert pushed_when_busy is False
        assert sent_videos == []

        # Drain queue below threshold -> JPEG frame sends normally
        while q.qsize() >= 6:
            q.get_nowait()
        assert bridge._should_defer_screen_for_audio() is False
        pushed_when_free = await bridge._push_fresh_screen_frame_now(_FakeSess(), asyncio.Lock())
        assert pushed_when_free is True
        assert len(sent_videos) == 1
    finally:
        bridge.stop()
