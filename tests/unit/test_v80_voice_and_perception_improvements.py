from __future__ import annotations

import array
import asyncio
import ctypes
import json
import math
import random
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import numpy as np
import pytest

import jarvis.voice.audio as audio_mod
import jarvis.voice.live_session as live_mod
import jarvis.voice.loopback as loopback_mod
from jarvis.perception.android_adapter import AndroidAdapter
from jarvis.perception.browser_adapter import BrowserAdapter, list_edge_profiles
from jarvis.perception.context_store import ContextStore
from jarvis.perception.desktop_controller import _open_clipboard_with_retry
from jarvis.perception.supervisor import HealthMonitor, PerceptionSupervisor
from jarvis.perception.system_inventory import SystemTelemetryService
from jarvis.perception.vision_service import ContinuousVisionService
from jarvis.perception.window_tracker import WindowTracker
from jarvis.voice.audio import (
    EdgeTTSSynthesizer,
    FasterWhisperRecognizer,
    VoiceSubsystem,
    probe_audio_devices,
)
from jarvis.voice.live_session import (
    LIVE_FAST_TOOLS,
    VOICE_LIVE_COMPACT_INSTRUCTION,
    VOICE_SYSTEM_INSTRUCTION,
    LiveVoiceBridge,
)
from jarvis.voice.loopback import (
    WindowsWasapiLoopbackCapture,
    _vtable_fn,
    convert_and_resample_to_pcm16_16k,
    detect_active_pc_call,
    mix_pcm16_frames,
)
from jarvis.voice.speech_engine import (
    AsyncRuntimeProfiler,
    PronunciationDictionary,
    SemanticTurnDetector,
    VoiceLatencyTelemetry,
    _atomic_write_json,
)
from jarvis.voice.vad import AdaptiveVoiceGate, rms_int16


def _make_stub_runtime(tmp_path: Path) -> Any:
    logs: list[str] = []
    vs = VoiceSubsystem(language="es", prefs_path=tmp_path / "voice_prefs.json")
    return SimpleNamespace(
        data_dir=tmp_path,
        voice=vs,
        config=SimpleNamespace(data_dir=tmp_path),
        secrets=SimpleNamespace(get_secret=lambda _k: "fake_test_key"),
        store=SimpleNamespace(
            query_memory=lambda *_a, **_kw: [],
            format_recent_dialogue_context=lambda **_kw: "",
            append_conversation_turn=lambda **_kw: None,
        ),
        learning=SimpleNamespace(recall_for_prompt=lambda **_kw: []),
        hermes=SimpleNamespace(
            progressive_disclosure_index=lambda **_kw: [],
            profile=SimpleNamespace(compact_summary=lambda **_kw: []),
        ),
        capture=SimpleNamespace(screen_enabled=False, is_window_excluded=lambda _t: False, last_window_title=""),
        event_bus=SimpleNamespace(
            subscribe=lambda *_a, **_kw: "sub_v80",
            unsubscribe=lambda *_a: None,
            publish=lambda *_a: None,
        ),
        logger=SimpleNamespace(
            info=lambda m, **_kw: logs.append(str(m)),
            warning=lambda m, **_kw: logs.append(str(m)),
            logs=logs,
        ),
        router=SimpleNamespace(offline_only=False),
        audit=SimpleNamespace(record=lambda *_a, **_kw: None),
        session=SimpleNamespace(mode=live_mod.OperatingMode.OPERATOR),
    )


def test_v80_live_budgets_and_required_phrases_preserved() -> None:
    assert len(LIVE_FAST_TOOLS) <= 8
    raw_compact = json.dumps([t.model_dump(exclude_none=True) for t in LIVE_FAST_TOOLS], ensure_ascii=False)
    assert len(raw_compact) < 4000
    assert len(VOICE_LIVE_COMPACT_INSTRUCTION) < 4000
    assert len(VOICE_LIVE_COMPACT_INSTRUCTION) * 3 < len(VOICE_SYSTEM_INSTRUCTION)
    for phrase in (
        "EJECUCIÓN SILENCIOSA",
        "CONFIRMACIÓN ÚNICA AL FINAL",
        "VERIFICACIÓN WEB PRIMERO",
        "NAVEGACIÓN DIRECTA EN UNA SOLA VENTANA",
        "supervised_self_improve",
    ):
        assert phrase in VOICE_LIVE_COMPACT_INSTRUCTION


def test_v80_error_classification_and_jittered_backoff() -> None:
    cls = LiveVoiceBridge._classify_live_error
    assert cls("APIError: 1011 None. This model is currently experiencing high demand. Spikes in demand are usually temporary.") == "high_demand"
    assert cls("ConnectionClosedError: received 1011 (internal error) This model is currently experiencing high demand.") == "high_demand"
    assert cls("APIError: 1011 None. You exceeded your current quota, please check your plan and billing details.") == "quota_exceeded"
    assert cls("APIError: 1008 None. BidiGenerateContent session not found or expired") == "stale_resume"
    assert cls("APIError: 1008 None. BidiGenerateContent session is already connected to an existing client") == "already_connected"
    assert cls("APIError: 1011 None. Internal error encountered.") == "internal_error"
    assert cls("APIError: 1006 None. abnormal closure [internal]") == "abnormal_closure"
    assert cls("RuntimeError: network reset") == "generic"

    rng = random.Random(42)
    assert LiveVoiceBridge._compute_reconnect_backoff("stale_resume", 0, rng=rng) == 0.05

    hd_seq = [LiveVoiceBridge._compute_reconnect_backoff("high_demand", i, rng=random.Random(7)) for i in range(5)]
    assert hd_seq[0] >= 1.5
    assert hd_seq[1] > hd_seq[0]
    assert hd_seq[2] > hd_seq[1]
    assert all(d <= 30.0 for d in hd_seq)

    # Different RNG seeds produce real jitter spread
    hd_a = LiveVoiceBridge._compute_reconnect_backoff("high_demand", 2, rng=random.Random(1))
    hd_b = LiveVoiceBridge._compute_reconnect_backoff("high_demand", 2, rng=random.Random(99))
    assert hd_a != hd_b

    q_seq = [LiveVoiceBridge._compute_reconnect_backoff("quota_exceeded", i, rng=random.Random(3)) for i in range(4)]
    assert q_seq[0] >= 6.0 and q_seq[-1] <= 65.0

    ac_delay = LiveVoiceBridge._compute_reconnect_backoff("already_connected", 0, rng=random.Random(5))
    assert 0.50 <= ac_delay <= 1.0


@pytest.mark.asyncio
async def test_v80_live_forever_backoff_on_1011_high_demand_and_1008_already_connected(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rt = _make_stub_runtime(tmp_path)
    bridge = LiveVoiceBridge(rt, model="gemini-3.8-live")  # type: ignore[arg-type]
    bridge._resume_handle = "hdl_existing_client"
    bridge._save_persisted_resume_handle("hdl_existing_client")
    bridge.running = True

    seen_handles: list[str | None] = []
    sleep_delays: list[float] = []

    class _SessHighDemand:
        async def send_realtime_input(self, **_kw: Any) -> None:
            return None

        async def receive(self):
            if False:
                yield None
            raise RuntimeError(
                "APIError: 1011 None. This model is currently experiencing high demand. "
                "Spikes in demand are usually temporary. Please try again later."
            )

    class _SessHealthy:
        async def send_realtime_input(self, **_kw: Any) -> None:
            return None

        async def receive(self):
            yield SimpleNamespace(
                interaction_status=None,
                session_resumption_update=SimpleNamespace(resumable=True, new_handle="hdl_recovered_ok"),
                go_away=None,
                tool_call=None,
                server_content=SimpleNamespace(
                    interrupted=False,
                    model_turn=SimpleNamespace(
                        parts=[SimpleNamespace(inline_data=SimpleNamespace(data=b"\x02\x01" * 1600))]
                    ),
                    input_transcription=None,
                    output_transcription=SimpleNamespace(text="Hola, ya estoy lista."),
                    turn_complete=True,
                ),
            )
            bridge.running = False

    attempt = {"n": 0}

    class _Ctx:
        def __init__(self, cfg: Any) -> None:
            seen_handles.append(getattr(cfg.session_resumption, "handle", None))
            attempt["n"] += 1
            self._i = attempt["n"]

        async def __aenter__(self):
            if self._i == 1:
                raise RuntimeError("APIError: 1008 None. BidiGenerateContent session is already connected to an existing client")
            if self._i == 2:
                return _SessHighDemand()
            return _SessHealthy()

        async def __aexit__(self, *_a: Any) -> bool:
            return False

    async def _noop_task(self: Any, _s: Any, _l: Any) -> None:
        while self.running:
            await asyncio.sleep(0.5)

    real_sleep = asyncio.sleep

    async def _tracked_sleep(delay: float) -> None:
        sleep_delays.append(float(delay))
        await real_sleep(0.002)

    monkeypatch.setattr(
        live_mod.genai,
        "Client",
        lambda **_kw: SimpleNamespace(aio=SimpleNamespace(live=SimpleNamespace(connect=lambda model, config: _Ctx(config)))),
    )
    monkeypatch.setattr(LiveVoiceBridge, "_stream_mic", _noop_task)
    monkeypatch.setattr(LiveVoiceBridge, "_stream_meet_audio", _noop_task)
    monkeypatch.setattr(LiveVoiceBridge, "_stream_screen", _noop_task)
    monkeypatch.setattr(live_mod.asyncio, "sleep", _tracked_sleep)

    try:
        await asyncio.wait_for(bridge._live_forever(), timeout=4.0)
        # Attempt 1: 1008 already connected -> clears stale handle & waits jittered pause (>= 0.50s)
        # Attempt 2: connected, then 1011 high demand -> clears handle & backs off (>= 3.0s since failures==1!)
        # Attempt 3: connects fresh and succeeds
        assert seen_handles == ["hdl_existing_client", None, None]
        assert bridge._reconnect_counts.get("already_connected", 0) == 1
        assert bridge._reconnect_counts.get("high_demand", 0) == 1
        assert any(d >= 0.50 for d in sleep_delays)
        assert any(d >= 3.0 for d in sleep_delays)
        assert bridge._resume_handle == "hdl_recovered_ok"
    finally:
        bridge.stop()


@pytest.mark.asyncio
async def test_v80_watchdog_no_false_trigger_during_active_tools_pauses_mute_or_wakeword(
    tmp_path: Path,
) -> None:
    rt = _make_stub_runtime(tmp_path)
    bridge = LiveVoiceBridge(rt, model="gemini-3.8-live")  # type: ignore[arg-type]
    bridge.running = True
    bridge._stall_timeout_s = 0.08
    bridge._hard_stall_timeout_s = 0.10
    try:
        # 1. Active tool call longer than _hard_stall_timeout_s must NOT falsely trip watchdog
        bridge._active_tool_calls = 1
        bridge._first_unanswered_speech_ts = time.monotonic() - 0.04
        bridge._pending_user_speech_since = time.monotonic() - 0.04
        bridge._stop_evt = asyncio.Event()

        async def _finish_tool_later() -> None:
            await asyncio.sleep(0.16)
            assert bridge._stall_detected is False
            bridge._active_tool_calls = 0
            bridge._stop_evt.set()  # type: ignore[union-attr]

        await asyncio.wait_for(
            asyncio.gather(bridge._stall_watchdog(None, asyncio.Lock()), _finish_tool_later()),
            timeout=1.5,
        )
        assert bridge._stall_detected is False

        # 2. _handle_tool_batch clears _first_unanswered_speech_ts and sets _last_tool_finished_ts on completion
        async def _slow_tool(_name: str, _args: dict[str, Any]) -> dict[str, Any]:
            await asyncio.sleep(0.14)
            return {"ok": True}

        bridge._run_voice_tool_body = _slow_tool  # type: ignore[method-assign]
        sent_tool_resps: list[Any] = []

        class _FakeToolSess:
            async def send_tool_response(self, *, function_responses: list[Any]) -> None:
                sent_tool_resps.extend(function_responses)

        bridge._first_unanswered_speech_ts = time.monotonic() - 5.0
        await bridge._handle_tool_batch(
            _FakeToolSess(),
            asyncio.Lock(),
            [SimpleNamespace(id="t1", name="list_directory", args={})],
        )
        assert len(sent_tool_resps) == 1
        assert bridge._first_unanswered_speech_ts is None
        assert bridge._last_tool_finished_ts > 0.0
        assert bridge._active_tool_calls == 0

        # 3. Muted or cognitively paused voice clears stale unanswered turn without recycling
        rt.voice.gate.muted = True
        bridge._first_unanswered_speech_ts = time.monotonic() - 5.0
        bridge._pending_user_speech_since = time.monotonic() - 5.0
        bridge._stop_evt = asyncio.Event()

        async def _stop_muted() -> None:
            await asyncio.sleep(0.14)
            bridge._stop_evt.set()  # type: ignore[union-attr]

        await asyncio.gather(bridge._stall_watchdog(None, asyncio.Lock()), _stop_muted())
        assert bridge._stall_detected is False
        assert bridge._first_unanswered_speech_ts is None
        rt.voice.gate.muted = False

        rt.voice.cognitive_state.update(paused=True)
        bridge._first_unanswered_speech_ts = time.monotonic() - 5.0
        bridge._stop_evt = asyncio.Event()
        await asyncio.gather(bridge._stall_watchdog(None, asyncio.Lock()), _stop_muted())
        assert bridge._stall_detected is False
        assert bridge._first_unanswered_speech_ts is None
        rt.voice.cognitive_state.update(paused=False)

        # 4. Wakeword mode ambient speech without wakeword & noise tokens must NOT arm stall timer
        rt.voice.set_listen_mode("wakeword")

        class _AmbientSess:
            async def receive(self):
                yield SimpleNamespace(
                    interaction_status=None,
                    session_resumption_update=None,
                    go_away=None,
                    tool_call=None,
                    server_content=SimpleNamespace(
                        interrupted=False,
                        model_turn=None,
                        input_transcription=SimpleNamespace(text="hablando con otra persona en el cuarto"),
                        output_transcription=None,
                        turn_complete=False,
                    ),
                )
                yield SimpleNamespace(
                    interaction_status=None,
                    session_resumption_update=None,
                    go_away=None,
                    tool_call=None,
                    server_content=SimpleNamespace(
                        interrupted=False,
                        model_turn=None,
                        input_transcription=SimpleNamespace(text="<noise> ..."),
                        output_transcription=None,
                        turn_complete=False,
                    ),
                )
                bridge.running = False

        bridge._first_unanswered_speech_ts = None
        bridge._pending_user_speech_since = None
        await bridge._receive_loop(_AmbientSess(), asyncio.Lock())
        assert bridge._first_unanswered_speech_ts is None
        assert bridge._pending_user_speech_since is None
    finally:
        bridge.stop()


@pytest.mark.asyncio
async def test_v80_refactored_voice_tool_dispatch_helpers(tmp_path: Path) -> None:
    rt = _make_stub_runtime(tmp_path)
    executed: list[tuple[str, dict[str, Any]]] = []

    def _exec_step(**kw: Any):
        tname = str(kw["tool_name"])
        targs = dict(kw["arguments"])
        executed.append((tname, targs))
        return SimpleNamespace(ok=True, output={"ok": True, "tool": tname, "app": targs.get("app_name", "")}, error=None, verified=True), "succeeded", None

    rt.executor = SimpleNamespace(execute_step=_exec_step)
    rt.registry = SimpleNamespace(get_spec=lambda n: SimpleNamespace(name=n) if n == "custom_registered_tool" else None)

    mission_calls = {"n": 0}

    def _run_mission(req: Any):
        mission_calls["n"] += 1
        return SimpleNamespace(
            task_id=f"task_{mission_calls['n']}",
            status=SimpleNamespace(value="succeeded"),
            response_text=f"Listo: {req.text}",
            evidence=[{"tool_name": "open_browser_url", "ok": True}],
            pending_approval=None,
        )

    rt.orchestrator = SimpleNamespace(run_mission=_run_mission)
    bridge = LiveVoiceBridge(rt, model="gemini-3.8-live")  # type: ignore[arg-type]
    try:
        # Argument extraction helper merges arguments dict, arguments_json, flat kwargs & web_search fallback
        ext = bridge._extract_run_jarvis_tool_args(
            "web_search",
            {
                "tool_name": "web_search",
                "arguments": {"lang": "es"},
                "arguments_json": json.dumps({"max_results": 5, "lang": "en"}),
                "topic": "Gemini Live 1011 backoff",
            },
        )
        assert ext["query"] == "Gemini Live 1011 backoff"
        assert ext["lang"] == "es"
        assert ext["max_results"] == 5

        # run_jarvis_tool falls back cleanly to registry for extra tools
        reg_out = await bridge._run_voice_tool_body(
            "run_jarvis_tool",
            {"tool_name": "custom_registered_tool", "arguments": {"k": 1}},
        )
        assert reg_out["ok"] is True and reg_out["tool"] == "custom_registered_tool"

        # execute_jarvis_mission deduplicates rapid repeat and prunes stale cache entries
        bridge._recent_mission_execs["stale_key"] = (time.monotonic() - 30.0, {"ok": True})
        m1 = await bridge._run_voice_tool_body("execute_jarvis_mission", {"instruction": "Abre https://example.com"})
        m2 = await bridge._run_voice_tool_body("execute_jarvis_mission", {"instruction": "  abre   https://example.com  "})
        assert m1["ok"] is True and mission_calls["n"] == 1
        assert m2.get("deduplicated") is True and mission_calls["n"] == 1
        assert "stale_key" not in bridge._recent_mission_execs

        # control_laptop_system maps cleanly
        c_eval = await bridge._run_voice_tool_body("control_laptop_system", {"action": "evaluate_laptop"})
        c_bg = await bridge._run_voice_tool_body("control_laptop_system", {"action": "list_background", "target": "foo"})
        assert c_eval["tool"] == "evaluate_laptop_health"
        assert c_bg["tool"] == "manage_background_apps"

        # open_or_focus_app updates command ledger and reports previous completed target
        r_app1 = await bridge._run_voice_tool_body("open_or_focus_app", {"app_name": "Descargas"})
        r_app2 = await bridge._run_voice_tool_body("open_or_focus_app", {"app_name": "Documentos"})
        assert r_app1["ok"] is True and r_app2["ok"] is True
        assert r_app2.get("previous_target_already_opened") == "Descargas"

        # Unknown tool preserves exact error prefix expected by run_jarvis_tool fallback
        r_unk = await bridge._run_voice_tool_body("nonexistent_tool_xyz", {})
        assert str(r_unk.get("error", "")).startswith("Herramienta no reconocida:")

        # Idempotent double stop never raises
        bridge.stop()
        bridge.stop()
    finally:
        bridge.stop()


def test_v80_audio_loopback_vad_and_speech_engine_edge_cases(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 1. audio.py: null/malformed devices, corrupt JSON prefs, None listen_mode, odd-byte STT
    monkeypatch.setattr(
        audio_mod,
        "sd",
        SimpleNamespace(query_devices=lambda: [None, {"name": ""}, {"name": "Mic USB", "max_input_channels": 1}, {"name": "Speaker", "max_output_channels": 2}]),
    )
    devs = probe_audio_devices()
    assert devs["available"] is True
    assert devs["input_devices"] == ["Mic USB"]
    assert devs["output_devices"] == ["Speaker"]

    monkeypatch.setattr(audio_mod, "sd", SimpleNamespace(query_devices=lambda: None))
    assert probe_audio_devices()["available"] is False

    corrupt_prefs = tmp_path / "bad_prefs.json"
    corrupt_prefs.write_text('["not", "a", "dict"]', encoding="utf-8")
    vs = VoiceSubsystem(language="es", prefs_path=corrupt_prefs)
    assert vs.voice_name == "Kore"
    assert vs.set_listen_mode(None) == "continuous"  # type: ignore[arg-type]
    assert vs.refresh_audio_devices()["available"] is False

    stt = FasterWhisperRecognizer()
    assert stt.transcribe_pcm16(b"\x01", sample_rate=16000) == ""
    assert stt.transcribe_pcm16(b"\x01\x02\x03\x04", sample_rate=0) == ""
    tts = EdgeTTSSynthesizer()
    assert tts.synthesize(None) == b""  # type: ignore[arg-type]

    # 2. loopback.py: truncated bytes, NaN/Inf float32, null COM pointer, thread fault containment
    assert convert_and_resample_to_pcm16_16k(b"\x00\x01\x02", channels=1, sample_rate=16000, bits_per_sample=32, is_float=True) == b""
    bad_floats = np.array([float("nan"), float("inf"), float("-inf"), 0.5], dtype=np.float32).tobytes()
    out_pcm = convert_and_resample_to_pcm16_16k(bad_floats, channels=1, sample_rate=16000, bits_per_sample=32, is_float=True)
    vals = np.frombuffer(out_pcm, dtype=np.int16)
    assert list(vals) == [0, 32767, -32767, 16383]

    valid_frame = b"\x10\x00" * 320
    assert mix_pcm16_frames(b"\x01", valid_frame) == valid_frame
    assert mix_pcm16_frames(valid_frame, b"\x01") == valid_frame
    assert mix_pcm16_frames(b"\x01", b"\x02") == b""
    assert detect_active_pc_call([None, "Zoom Meeting"]) == (True, "Zoom")  # type: ignore[list-item]

    with pytest.raises(ValueError, match="Null COM"):
        _vtable_fn(ctypes.c_void_p(0), 0, ctypes.c_long)

    # Simulate OleDLL failure inside loopback background thread -> must NOT leak uncaught exception
    monkeypatch.setattr(loopback_mod.ctypes, "OleDLL", lambda _name: (_ for _ in ()).throw(OSError("mock com fail")))
    cap = WindowsWasapiLoopbackCapture()
    cap.running = True
    cap._capture_loop()
    assert cap.running is False
    assert "OSError" in cap.last_error

    # 3. vad.py: empty/1-byte/odd-byte frames, NaN filter state recovery, reset()
    assert rms_int16(b"") == 0.0
    assert rms_int16(b"\x05") == 0.0
    assert rms_int16(None) == 0.0  # type: ignore[arg-type]

    gate = AdaptiveVoiceGate(base_floor=40.0, min_speech_rms=50.0)
    assert gate.process_frame(b"\x01", now=1.0) == (b"\x00", False, False)
    gate._hp_x = float("nan")
    gate._hp_y = float("inf")
    odd_tone = array.array("h", [1200 if i % 2 == 0 else -1200 for i in range(320)]).tobytes() + b"\x7f"
    filt_odd, sp_odd, _ = gate.process_frame(odd_tone, now=2.0)
    assert sp_odd is True and len(filt_odd) == 640
    assert math.isfinite(gate._hp_x) and math.isfinite(gate._hp_y)
    gate.reset()
    assert gate.telemetry()["preroll_frames_buffered"] == 0

    # 4. speech_engine.py: NaN/Inf telemetry guards, compiled PronunciationDictionary, concurrent atomic JSON
    tel = VoiceLatencyTelemetry()
    tel.record("first_audio_ms", float("nan"))
    tel.record("first_audio_ms", float("inf"))
    tel.record("first_audio_ms", 120.0)
    assert tel.summary()["stages"]["first_audio_ms"]["count"] == 1
    assert tel.summary()["stages"]["first_audio_ms"]["p50"] == 120.0

    prof = AsyncRuntimeProfiler(latency_telemetry=tel)
    prof.record_loop_lag(float("nan"))
    prof.record_loop_lag(8.5)
    assert prof.snapshot()["loop_lag_ms"]["count"] == 1

    pdict = PronunciationDictionary(prefs_path=tmp_path / "pron.json")
    pdict.set_entry("NOVA", "Nóva")
    assert pdict.apply("Hola NOVA API") == "Hola Nóva A-P-I"
    assert pdict.apply(None) == ""  # type: ignore[arg-type]
    assert pdict.remove_entry("NOVA") is True
    assert pdict.apply("Hola NOVA") == "Hola NOVA"

    det = SemanticTurnDetector()
    res_nan = det.evaluate(None, float("nan"))  # type: ignore[arg-type]
    assert res_nan["decision"] == "incomplete"

    atomic_target = tmp_path / "concurrent.json"
    errs: list[Exception] = []

    def _writer(idx: int) -> None:
        try:
            for j in range(10):
                _atomic_write_json(atomic_target, {"worker": idx, "iter": j})
        except Exception as exc:
            errs.append(exc)

    threads = [threading.Thread(target=_writer, args=(i,)) for i in range(4)]
    for th in threads:
        th.start()
    for th in threads:
        th.join(timeout=5.0)
    assert errs == []
    assert isinstance(json.loads(atomic_target.read_text(encoding="utf-8")), dict)


def test_v80_perception_null_guards_thread_recovery_and_sanitization(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 1. ContextStore null guards & concurrent snapshot thread-safety
    cs = ContextStore()
    cs.update_window_state(active_window=None)
    cs.update_browser_state(None)
    cs.update_screen_observation(None)
    cs.update_android_state(None)
    cs.update_telemetry({"temperatures": None, "gpu": None, "ram": None, "cpu": None})
    snap = cs.snapshot()
    assert snap["direct_observations"]["open_windows_count"] == 0
    assert "Estado percepción" in cs.compact_voice_summary()

    # 2. ContinuousVisionService with capture_service=None and raising backend + thread restart
    vis_null = ContinuousVisionService(capture_service=None, context_store=cs)  # type: ignore[arg-type]
    obs_null = vis_null.capture_once()
    assert obs_null["ok"] is False and "no inicializado" in obs_null["block_reason"].lower()

    class _ExplodingCap:
        screen_enabled = True

        def list_monitors(self) -> list[dict[str, Any]]:
            raise RuntimeError("monitor enum error")

        def capture_stream_jpeg(self, *_a: Any, **_kw: Any) -> dict[str, Any]:
            raise RuntimeError("gdi screenshot failed")

    vis_err = ContinuousVisionService(capture_service=_ExplodingCap(), context_store=cs)  # type: ignore[arg-type]
    obs_err = vis_err.capture_once()
    assert obs_err["ok"] is False and "RuntimeError" in obs_err["block_reason"]

    # Dead thread with _running=True MUST be restarted cleanly by start()
    vis_err._running = True
    vis_err._thread = None
    vis_err.start()
    assert vis_err._thread is not None and vis_err._thread.is_alive()
    vis_err.stop()

    # 3. SystemTelemetryService with failing/partial hardware telemetry + thread restart
    monkeypatch.setattr(
        "jarvis.perception.system_inventory.collect_real_hardware_telemetry",
        lambda: {"cpu": {"usage_percent": 12.0}},  # missing temperatures/ram/gpu
    )
    monkeypatch.setattr("jarvis.perception.system_inventory._read_gpu_cim_details", lambda: [])
    monkeypatch.setattr("jarvis.perception.system_inventory._read_installed_software_winreg", lambda **_kw: [])
    tel_svc = SystemTelemetryService(context_store=cs, capture_service=None)
    sample = tel_svc.sample_live_telemetry()
    assert sample["temperatures"]["available"] is False
    assert "reason" in sample["temperatures"]
    inv = tel_svc.collect_full_inventory(include_software=False)
    assert inv["ok"] is True and inv["cpu"]["usage_percent"] == 12.0

    tel_svc._running = True
    tel_svc._thread = None
    tel_svc.start()
    assert tel_svc._thread is not None and tel_svc._thread.is_alive()
    tel_svc.stop()

    # 4. WindowTracker null hwnd guards, callback exception containment, bounded pid cache
    exploding_bus = SimpleNamespace(publish=lambda *_a, **_kw: (_ for _ in ()).throw(RuntimeError("bus down")))
    wt = WindowTracker(context_store=cs, event_bus=exploding_bus)  # type: ignore[arg-type]
    assert wt.inspect_hwnd(None) is None
    assert wt.inspect_hwnd(0) is None
    assert wt.inspect_hwnd(-5) is None
    wt._running = True
    monkeypatch.setattr(
        wt,
        "inspect_hwnd",
        lambda _h: {"hwnd": 77, "title": "Test Win", "process_name": "test.exe", "pid": 1, "display_mode": "windowed", "category": "desktop_app"},
    )
    # _on_win_event must swallow bus failure cleanly without leaking into Win32 ctypes callback
    wt._on_win_event(0, 0x0003, 77, 0, 0, 0, 0)
    wt._running = False

    # 5. BrowserAdapter defensive guards & Edge empty LOCALAPPDATA
    monkeypatch.delenv("LOCALAPPDATA", raising=False)
    assert list_edge_profiles() == {}
    monkeypatch.setattr("jarvis.perception.browser_adapter.get_foreground_window_title", lambda: (_ for _ in ()).throw(RuntimeError("fg fail")))
    monkeypatch.setattr("jarvis.perception.browser_adapter.list_open_browser_windows", lambda: [None, {"raw_title": "Docs - Google Chrome", "tab_name": "Docs", "app": "Google Chrome"}])
    br = BrowserAdapter(context_store=cs)
    br_ctx = br.inspect_context(include_tab_strip=False)
    assert br_ctx["ok"] is True and br_ctx["active_tab"] == "Docs"
    assert br.open_profile(url="")["ok"] is False

    # 6. AndroidAdapter validation & shell metacharacter sanitization
    adb_cmds: list[list[str]] = []
    andr = AndroidAdapter(context_store=cs)
    monkeypatch.setattr(andr, "list_devices", lambda: {"ok": True, "adb_available": True, "devices": [{"serial": "emu-5554", "state": "device"}]})
    monkeypatch.setattr(andr, "_run_adb", lambda cmd, **_kw: (adb_cmds.append(list(cmd)), {"ok": True, "cmd": cmd})[1])
    assert andr.interact(action="tap", x="bad", y=10)["ok"] is False  # type: ignore[arg-type]
    assert andr.interact(action="tap", x=-1, y=10)["ok"] is False
    r_txt = andr.interact(action="text", text="hola; rm -rf /")
    assert r_txt["ok"] is True and ";" not in r_txt["cmd"][-1]
    r_key = andr.interact(action="keyevent", keyevent="KEYCODE_BACK;reboot")
    assert r_key["ok"] is True and r_key["cmd"][-1] == "KEYCODE_BACKreboot"

    # 7. Clipboard retry helper succeeds on transient contention
    clip_attempts = {"n": 0}

    class _FlakyClip:
        def OpenClipboard(self) -> None:
            clip_attempts["n"] += 1
            if clip_attempts["n"] < 3:
                raise RuntimeError("Access is denied")

    _open_clipboard_with_retry(_FlakyClip(), attempts=3, delay_s=0.001)
    assert clip_attempts["n"] == 3

    # 8. PerceptionSupervisor stop isolation & HealthMonitor null tolerance
    hm = HealthMonitor()
    hm_dict = hm.to_dict(running=False, paused=False, window_tracker=None, vision_service=None, telemetry_service=None)
    assert hm_dict["threads"]["vision_loop_alive"] is False

    sup = PerceptionSupervisor(capture_service=None)  # type: ignore[arg-type]
    stopped_flags = {"tel": False, "win": False}
    monkeypatch.setattr(sup.vision_service, "stop", lambda: (_ for _ in ()).throw(RuntimeError("vision stop fail")))
    monkeypatch.setattr(sup.telemetry_service, "stop", lambda: stopped_flags.__setitem__("tel", True))
    monkeypatch.setattr(sup.window_tracker, "stop", lambda: stopped_flags.__setitem__("win", True))
    sup.stop()
    assert stopped_flags == {"tel": True, "win": True}
    assert "RuntimeError" in sup.health.last_error
