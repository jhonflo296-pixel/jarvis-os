from __future__ import annotations

import base64
import io
import json
import math
import struct
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

import jarvis.voice.live_session as live_mod
from jarvis.core.contracts import RiskLevel, ToolSpec
from jarvis.core.screen_consent import ScreenShareConsent
from jarvis.core.state import BoundedEventBus
from jarvis.tools.registry import InMemoryToolRegistry
from jarvis.voice.audio import FasterWhisperRecognizer, SpeechPauseTurnGate, VoiceSubsystem
from jarvis.voice.live_session import (
    LIVE_FAST_TOOLS,
    VOICE_LIVE_COMPACT_INSTRUCTION,
    VOICE_SYSTEM_INSTRUCTION,
    LiveVoiceBridge,
)
from jarvis.voice.stt_worker import (
    SPANISH_STT_INITIAL_PROMPT,
    _build_transcribe_kwargs,
    _filter_whisper_hallucination,
    _recommended_cpu_threads,
    resolve_best_cached_whisper_model,
)
from jarvis.voice.stt_worker import (
    main as stt_worker_main,
)


def _tone_pcm16(amp: int = 2400, n_samples: int = 320, freq_hz: float = 440.0, sr: int = 16000) -> bytes:
    samples = [
        int(max(-32767, min(32767, amp * math.sin(2.0 * math.pi * freq_hz * i / sr))))
        for i in range(n_samples)
    ]
    return struct.pack(f"<{len(samples)}h", *samples)


def _seed_cached_whisper_model(hub_root: Path, model_name: str, *, with_model_bin: bool = True) -> Path:
    snap = hub_root / f"models--Systran--faster-whisper-{model_name}" / "snapshots" / "rev1234"
    snap.mkdir(parents=True, exist_ok=True)
    (snap / "config.json").write_text('{"model_type": "whisper"}', encoding="utf-8")
    if with_model_bin:
        (snap / "model.bin").write_bytes(b"ct2-weights")
    return snap


def _wait_until(predicate: Any, timeout_s: float = 2.0) -> bool:
    deadline = time.perf_counter() + timeout_s
    while time.perf_counter() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return bool(predicate())


class _EventCollector:
    def __init__(self) -> None:
        self.events: list[dict[str, Any]] = []
        self._subs: dict[int, tuple[str, Any]] = {}
        self._seq = 0

    def publish(self, topic: str, payload: dict[str, Any] | None = None) -> bool:
        item = dict(payload or {})
        self.events.append({"topic": topic, **item})
        for prefix, cb in list(self._subs.values()):
            if topic.startswith(prefix) or prefix == "*":
                cb(topic, dict(item))
        return True

    def subscribe(self, topic: str, cb: Any) -> int:
        self._seq += 1
        self._subs[self._seq] = (topic, cb)
        return self._seq

    def unsubscribe(self, sub_id: Any) -> None:
        self._subs.pop(sub_id, None)

    def by_topic(self, topic: str) -> list[dict[str, Any]]:
        return [e for e in self.events if e["topic"] == topic]


def _make_stub_runtime(
    tmp_path: Path,
    *,
    silent_mode: bool = True,
    orchestrator: Any = None,
    registry: InMemoryToolRegistry | None = None,
    use_real_bus: bool = False,
) -> tuple[SimpleNamespace, Any]:
    bus: Any = BoundedEventBus() if use_real_bus else _EventCollector()
    voice = VoiceSubsystem(
        language="es",
        prefs_path=tmp_path / "voice_preferences.json",
        skydive_silent_mode=silent_mode,
    )
    consent = ScreenShareConsent()
    consent.grant()
    perc = SimpleNamespace(
        context_store=SimpleNamespace(paused=False, compact_voice_summary=lambda: ""),
        pause=lambda: setattr(perc.context_store, "paused", True),
        emergency_stop=lambda: setattr(perc.context_store, "paused", True),
        resume=lambda: setattr(perc.context_store, "paused", False),
    )
    capture = SimpleNamespace(screen_enabled=True, is_window_excluded=lambda _t: False)
    router = SimpleNamespace(
        offline_only=False,
        allow_cloud_for_private=True,
        screen_cloud_allowed=lambda gen=None: consent.is_active(gen) and capture.screen_enabled and not perc.context_store.paused,
        screen_share_generation=lambda: consent.generation,
        governor=None,
    )
    orch = orchestrator if orchestrator is not None else SimpleNamespace(stop_all=lambda _r="": None)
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
        registry=registry,
        store=None,
        logger=None,
        secrets=SimpleNamespace(get_secret=lambda _k: ""),
    )
    return rt, bus


# ---------------------------------------------------------------------------
# 1. Local Whisper Model Resolution (Zero Downloads, Cached Base Preferred)
# ---------------------------------------------------------------------------


def test_v109_resolve_best_cached_whisper_model_priority_env_and_offline_fallback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    monkeypatch.delenv("NOVA_WHISPER_MODEL", raising=False)

    # 1) Empty / nonexistent cache -> safe offline fallback to "tiny"
    empty_hub = tmp_path / "empty_hub"
    assert resolve_best_cached_whisper_model(cache_root=empty_hub) == "tiny"
    empty_hub.mkdir()
    assert resolve_best_cached_whisper_model(cache_root=empty_hub) == "tiny"

    # 2) Only tiny cached -> "tiny"
    hub_tiny = tmp_path / "hub_tiny"
    _seed_cached_whisper_model(hub_tiny, "tiny")
    assert resolve_best_cached_whisper_model(cache_root=hub_tiny) == "tiny"

    # 3) small + tiny cached (no base) -> prefers "small" over "tiny"
    hub_small = tmp_path / "hub_small"
    _seed_cached_whisper_model(hub_small, "tiny")
    _seed_cached_whisper_model(hub_small, "small")
    # Incomplete base download (no model.bin + .incomplete blob) MUST NOT be selected
    inc_snap = _seed_cached_whisper_model(hub_small, "base", with_model_bin=False)
    blobs = inc_snap.parents[1] / "blobs"
    blobs.mkdir(parents=True, exist_ok=True)
    (blobs / "partial.incomplete").write_bytes(b"half")
    assert resolve_best_cached_whisper_model(cache_root=hub_small) == "small"

    # 4) base + small + tiny cached -> prefers "base" (best speed + Spanish accuracy balance)
    hub_all = tmp_path / "hub_all"
    _seed_cached_whisper_model(hub_all, "tiny")
    _seed_cached_whisper_model(hub_all, "small")
    _seed_cached_whisper_model(hub_all, "base")
    assert resolve_best_cached_whisper_model(cache_root=hub_all) == "base"

    # 5) Uncached preferred model falls back to cached "base" (never triggers network download)
    assert resolve_best_cached_whisper_model(preferred="large-v3", cache_root=hub_all) == "base"
    # Cached explicit preferred model is honored
    assert resolve_best_cached_whisper_model(preferred="small", cache_root=hub_all) == "small"

    # 6) Explicit NOVA_WHISPER_MODEL env var ALWAYS wins
    monkeypatch.setenv("NOVA_WHISPER_MODEL", "small")
    assert resolve_best_cached_whisper_model(cache_root=hub_all) == "small"
    assert resolve_best_cached_whisper_model(cache_root=empty_hub) == "small"
    monkeypatch.delenv("NOVA_WHISPER_MODEL", raising=False)

    # 7) FasterWhisperRecognizer & VoiceSubsystem pick cached "base" via HF_HUB_CACHE
    monkeypatch.setenv("HF_HUB_CACHE", str(hub_all))
    rec = FasterWhisperRecognizer()
    assert rec.model_size == "base"
    voice = VoiceSubsystem(language="es", prefs_path=tmp_path / "vprefs.json")
    assert voice.stt.model_size == "base"

    monkeypatch.setenv("NOVA_WHISPER_MODEL", "tiny")
    assert FasterWhisperRecognizer().model_size == "tiny"


def test_v109_stt_worker_decoding_params_spanish_prompt_and_local_files_only(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Check helper kwargs
    es_short = _build_transcribe_kwargs(language="es", duration_s=2.5)
    assert es_short["language"] == "es"
    assert es_short["beam_size"] == 2
    assert es_short["condition_on_previous_text"] is False
    assert es_short["initial_prompt"] == SPANISH_STT_INITIAL_PROMPT
    for kw in ("NOVA", "Skydive", "Google Chrome", "escribe", "pantalla", "pausa", "detente", "reanuda"):
        assert kw in SPANISH_STT_INITIAL_PROMPT

    en_short = _build_transcribe_kwargs(language="en", duration_s=2.5)
    assert en_short["beam_size"] == 2
    assert en_short["condition_on_previous_text"] is False
    assert "initial_prompt" not in en_short

    threads = _recommended_cpu_threads()
    assert 2 <= threads <= 4

    # End-to-end in-process stt_worker.main() check with mocked WhisperModel (0 network, 0 real model load)
    hub = tmp_path / "hub"
    _seed_cached_whisper_model(hub, "base")
    monkeypatch.delenv("NOVA_WHISPER_MODEL", raising=False)
    monkeypatch.setenv("HF_HUB_CACHE", str(hub))

    init_calls: list[dict[str, Any]] = []
    transcribe_calls: list[dict[str, Any]] = []
    outputs = iter(["Gracias por ver...", "Abre Google Chrome"])

    class _FakeWhisperModel:
        def __init__(self, model_name: str, **kwargs: Any) -> None:
            init_calls.append({"model_name": model_name, **kwargs})

        def transcribe(self, audio: Any, **kwargs: Any) -> tuple[list[Any], Any]:
            transcribe_calls.append(dict(kwargs))
            return [SimpleNamespace(text=next(outputs, ""))], SimpleNamespace()

    fake_fw = SimpleNamespace(WhisperModel=_FakeWhisperModel)
    monkeypatch.setitem(sys.modules, "faster_whisper", fake_fw)
    monkeypatch.setattr(sys, "argv", ["stt_worker.py"])

    pcm_b64 = base64.b64encode(_tone_pcm16(amp=2200, n_samples=16000)).decode("ascii")
    stdin_lines = "\n".join(
        [
            json.dumps({"id": 1, "sample_rate": 16000, "language": "es", "pcm": pcm_b64}),
            json.dumps({"id": 2, "sample_rate": 16000, "language": "es", "pcm": pcm_b64}),
        ]
    ) + "\n"
    buf_out = io.StringIO()
    monkeypatch.setattr(sys, "stdin", io.StringIO(stdin_lines))
    monkeypatch.setattr(sys, "stdout", buf_out)

    rc = stt_worker_main()
    assert rc == 0
    lines = [json.loads(ln) for ln in buf_out.getvalue().splitlines() if ln.strip()]
    assert lines[0]["ready"] is True
    assert lines[0]["model"] == "base"
    assert lines[1] == {"id": 1, "text": ""}  # hallucination dropped!
    assert lines[2] == {"id": 2, "text": "Abre Google Chrome"}  # real command kept!
    assert len(init_calls) == 1
    assert init_calls[0]["model_name"] == "base"
    assert init_calls[0]["local_files_only"] is True
    assert init_calls[0]["compute_type"] == "int8"
    assert 2 <= init_calls[0]["cpu_threads"] <= 4
    assert len(transcribe_calls) == 2
    assert transcribe_calls[0]["beam_size"] == 2
    assert transcribe_calls[0]["condition_on_previous_text"] is False
    assert transcribe_calls[0]["initial_prompt"] == SPANISH_STT_INITIAL_PROMPT


# ---------------------------------------------------------------------------
# 2. Whisper Spanish Hallucination Filter
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "hallucination",
    [
        "",
        "   ",
        "...",
        "¡! ¿? , .",
        "[Música]",
        "(Silencio)",
        "<noise>",
        "Gracias por ver...",
        "¡Muchas gracias por ver este video!",
        "Subtítulos realizados por la comunidad de Amara.org",
        "Subtítulos por Amara.org",
        "Suscríbete",
        "Suscríbete al canal.",
        "No olvides suscribirte y darle like",
        "eh eh eh",
        "mmm mmm",
        "la la la la",
        "hola hola hola hola",
        SPANISH_STT_INITIAL_PROMPT,
    ],
)
def test_v109_whisper_hallucination_filter_drops_noise_and_outros(hallucination: str) -> None:
    assert _filter_whisper_hallucination(hallucination) == ""


@pytest.mark.parametrize(
    "command",
    [
        "Abre Google Chrome",
        "Escribe en la pantalla Hola",
        "Escribe en la pantalla «Listo para trabajar»",
        "¡Hola, NOVA!",
        "¿Me escuchas?",
        "Señala el botón Guardar",
        "Quita las marcas",
        "Pausa",
        "Detente",
        "Stop",
        "Reanuda",
        "NOVA reanuda",
        "Abre la...",
        "Gracias",
    ],
)
def test_v109_whisper_hallucination_filter_preserves_real_commands(command: str) -> None:
    assert _filter_whisper_hallucination(command) == command


# ---------------------------------------------------------------------------
# 3. Fast Local Fallback: Screen Writing Fast-Path, Live Stream Bubble & Safety Gates
# ---------------------------------------------------------------------------


def test_v109_fast_voice_fallback_screen_write_direct_fastpath_and_safety_gates(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")

    guide_calls: list[tuple[dict[str, Any], float]] = []
    orch_calls: list[str] = []

    def _fast_guide_handler(args: dict[str, Any]) -> dict[str, Any]:
        guide_calls.append((dict(args), time.perf_counter()))
        note = str(args.get("text") or args.get("goal") or "")
        return {
            "ok": True,
            "mode": "guide",
            "found": True,
            "uncertain": False,
            "marks_drawn": 1,
            "status": "shown",
            "localization_source": "direct_screen_note",
            "annotations": [{"shape": "note", "text": note}],
            "summary_es": f"Escribí en pantalla: «{note}».",
        }

    reg = InMemoryToolRegistry()
    reg.register(
        ToolSpec(
            name="guide_on_screen",
            description="Direct whiteboard note/guidance",
            risk_level=RiskLevel.R0,
            parameters_schema={"action": "string", "preferred_shape": "string", "text": "string", "goal": "string"},
        ),
        _fast_guide_handler,
    )

    class _SpyOrch:
        planner = None

        def stop_all(self, _r: str = "") -> None:
            return None

        def run_mission(self, req: Any) -> Any:
            orch_calls.append(str(req.text))
            return SimpleNamespace(
                task_id="should_not_run",
                status=SimpleNamespace(value="succeeded"),
                response_text="unused",
                step_results={},
            )

    rt, bus = _make_stub_runtime(tmp_path, silent_mode=True, orchestrator=_SpyOrch(), registry=reg)
    bridge = LiveVoiceBridge(rt, model="gemini-live-1")  # type: ignore[arg-type]
    bridge.running = True

    try:
        # 1) Hallucination dropped with 0 dispatch and 0 bar events
        hal = bridge.handle_local_fallback_transcript("Gracias por ver...")
        assert hal["dispatched"] is False
        assert hal["action"] == "ignored_empty_or_noise"
        assert guide_calls == []
        assert orch_calls == []

        # 2) Direct "Escribe en la pantalla Hola" routes on guide_on_screen fast-path (< 20 ms, 0 LLM / 0 orch!)
        t0 = time.perf_counter()
        res = bridge.handle_local_fallback_transcript("Escribe en la pantalla Hola")
        assert res["ok"] is True
        assert res["dispatched"] is True
        assert res["route"] == "guide_on_screen"
        assert res["preferred_shape"] == "note"
        assert res["note_text"] == "Hola"
        assert _wait_until(lambda: len(guide_calls) == 1, timeout_s=1.0) is True
        dispatch_ms = (guide_calls[0][1] - t0) * 1000.0
        assert dispatch_ms < 20.0, f"Expected direct guide_on_screen fast-path <20ms, got {dispatch_ms:.2f}ms"
        assert guide_calls[0][0]["preferred_shape"] == "note"
        assert guide_calls[0][0]["text"] == "Hola"
        assert orch_calls == []  # zero LLM / zero orchestrator overhead!

        # 3) Strictly blocked when paused -> 0 calls, 0 bar popups
        bridge.pause_session(source="ui")
        bus.events.clear()
        r_p1 = bridge.handle_local_fallback_transcript("Escribe en la pantalla Hola")
        r_p2 = bridge.submit_text_command("Escribe en la pantalla Hola")
        assert r_p1["dispatched"] is False and r_p1["action"] == "ignored_while_paused"
        assert r_p2["ok"] is False and r_p2["blocked"] is True and r_p2["action"] == "ignored_while_paused"
        assert len(guide_calls) == 1
        assert bus.by_topic("agent.skydive_bar") == []

        # 4) Strictly blocked when stopped -> 0 calls, 0 bar popups
        bridge.stop_session(reason="STOP test", source="ui")
        bridge.on_bar_dismissed(stopped=True)
        bus.events.clear()
        r_s1 = bridge.handle_local_fallback_transcript("Escribe en la pantalla Hola")
        r_s2 = bridge.submit_text_command("Escribe en la pantalla Hola")
        assert r_s1["dispatched"] is False and r_s1["action"] == "ignored_while_stopped"
        assert r_s2["ok"] is False and r_s2["blocked"] is True and r_s2["action"] == "ignored_while_stopped"
        assert len(guide_calls) == 1
        assert bus.by_topic("agent.skydive_bar") == []
    finally:
        bridge.stop()


def test_v109_conversational_fallback_live_stream_no_double_publish_and_safety_gates(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")

    # A) Non-streamed conversational fallback -> publishes live_stream=True, streaming=False when active
    non_stream_done = threading.Event()
    received_sources: list[str] = []

    class _NonStreamOrch:
        planner = None

        def stop_all(self, _r: str = "") -> None:
            return None

        def run_mission(self, req: Any) -> Any:
            received_sources.append(str(req.source))
            non_stream_done.set()
            return SimpleNamespace(
                task_id="conv_fb_1",
                status=SimpleNamespace(value="succeeded"),
                response_text="La fotosíntesis convierte luz solar en energía química.",
                step_results={},
            )

    rt, bus = _make_stub_runtime(tmp_path / "nonstream", silent_mode=False, orchestrator=_NonStreamOrch())
    bridge = LiveVoiceBridge(rt, model="gemini-live-1")  # type: ignore[arg-type]
    bridge.running = True
    try:
        res = bridge.handle_local_fallback_transcript("¿Qué es la fotosíntesis?")
        assert res["ok"] is True and res["dispatched"] is True
        assert non_stream_done.wait(timeout=1.5) is True
        assert _wait_until(
            lambda: any(
                e.get("action") == "text" and e.get("live_stream") is True
                for e in bus.by_topic("agent.skydive_bar")
            )
        )
        text_evts = [e for e in bus.by_topic("agent.skydive_bar") if e.get("action") == "text"]
        assert len(text_evts) == 1
        assert text_evts[0]["live_stream"] is True
        assert text_evts[0]["streaming"] is False
        assert "fotosíntesis" in text_evts[0]["text"].lower()
        assert received_sources == ["voice_local_fallback"]

        # Safety gates: mic_muted -> 0 dispatch, 0 popups
        bus.events.clear()
        rt.voice.set_mic_muted(True)
        r_m = bridge.handle_local_fallback_transcript("¿Qué hora es?")
        assert r_m["dispatched"] is False and r_m["action"] == "ignored_while_muted"
        assert bus.by_topic("agent.skydive_bar") == []
        rt.voice.set_mic_muted(False)

        # Safety gates: _bar_dismissed=True -> executes, emits ZERO agent.skydive_bar popups!
        bridge.on_bar_dismissed(stopped=False)
        bus.events.clear()
        non_stream_done.clear()
        r_d = bridge.handle_local_fallback_transcript("¿Qué es la gravedad?")
        assert r_d["dispatched"] is True
        assert non_stream_done.wait(timeout=1.5) is True
        time.sleep(0.05)
        assert bus.by_topic("agent.skydive_bar") == []

        # Safety gates: paused / stopped -> 0 dispatch, 0 popups
        bridge.on_bar_shown()
        bridge.pause_session(source="ui")
        bus.events.clear()
        assert bridge.handle_local_fallback_transcript("¿Qué es un átomo?")["action"] == "ignored_while_paused"
        assert bus.by_topic("agent.skydive_bar") == []

        bridge.stop_session(reason="STOP", source="ui")
        bus.events.clear()
        assert bridge.handle_local_fallback_transcript("¿Qué es un átomo?")["action"] == "ignored_while_stopped"
        assert bus.by_topic("agent.skydive_bar") == []
    finally:
        bridge.stop()

    # B) Streamed conversational orchestrator -> live chunks stream without double-publishing!
    stream_done = threading.Event()
    rt_s, bus_s = _make_stub_runtime(tmp_path / "streamed", silent_mode=True, use_real_bus=True)
    bar_stream_evts: list[dict[str, Any]] = []
    bus_s.subscribe("agent.skydive_bar", lambda _t, p: bar_stream_evts.append(dict(p)))

    class _StreamingOrch:
        planner = None

        def stop_all(self, _r: str = "") -> None:
            return None

        def run_mission(self, _req: Any) -> Any:
            bus_s.publish("agent.skydive_bar", {"action": "text", "text": "Hola", "streaming": True, "live_stream": True})
            bus_s.publish(
                "agent.skydive_bar",
                {"action": "text", "text": "Hola, estoy lista.", "streaming": False, "live_stream": True},
            )
            stream_done.set()
            return SimpleNamespace(
                task_id="conv_stream_1",
                status=SimpleNamespace(value="succeeded"),
                response_text="Hola, estoy lista.",
                step_results={},
            )

    rt_s.orchestrator = _StreamingOrch()
    bridge_s = LiveVoiceBridge(rt_s, model="gemini-live-1")  # type: ignore[arg-type]
    bridge_s.running = True
    try:
        res_s = bridge_s.handle_local_fallback_transcript("¡Hola, NOVA!")
        assert res_s["ok"] is True and res_s["dispatched"] is True
        assert stream_done.wait(timeout=1.5) is True
        time.sleep(0.08)
        txt_evts = [e for e in bar_stream_evts if e.get("action") == "text"]
        assert len(txt_evts) == 2  # exactly chunk + final, ZERO duplicate post-mission publish!
        assert txt_evts[0] == {"action": "text", "text": "Hola", "streaming": True, "live_stream": True}
        assert txt_evts[1] == {"action": "text", "text": "Hola, estoy lista.", "streaming": False, "live_stream": True}
    finally:
        bridge_s.stop()


# ---------------------------------------------------------------------------
# 4. Silence Tuning, Proactive Startup Warmup & SpeechPauseTurnGate Preservation
# ---------------------------------------------------------------------------


def test_v109_silence_tuning_proactive_warmup_speech_pause_gate_and_live_budgets(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")

    # 1) Silence flush constant tuned to ~0.45s without breaking SpeechPauseTurnGate mid-sentence buffering
    assert math.isclose(LiveVoiceBridge._LOCAL_FALLBACK_SILENCE_S, 0.45, abs_tol=0.05)

    dispatched: list[str] = []
    dispatched_ev = threading.Event()

    class _RecOrch:
        planner = None

        def stop_all(self, _r: str = "") -> None:
            return None

        def run_mission(self, req: Any) -> Any:
            dispatched.append(str(req.text))
            dispatched_ev.set()
            return SimpleNamespace(
                task_id="t_gate",
                status=SimpleNamespace(value="succeeded"),
                response_text="Hecho.",
                step_results={},
            )

    rt, _bus = _make_stub_runtime(tmp_path, silent_mode=True, orchestrator=_RecOrch())
    stt_calls: list[int] = []
    warmup_done = threading.Event()

    def _mock_stt(pcm: bytes, sample_rate: int = 16000, language: str = "es") -> str:
        stt_calls.append(len(pcm))
        if not any(pcm):
            warmup_done.set()
            return ""
        return "abre Google Chrome"

    rt.voice.stt = SimpleNamespace(is_available=lambda: True, transcribe_pcm16=_mock_stt)
    bridge = LiveVoiceBridge(rt, model="gemini-live-1")  # type: ignore[arg-type]

    try:
        # 2) Silence < 0.45s waits; silence >= 0.45s flushes snappily
        speech = _tone_pcm16(amp=2600, n_samples=16000 // 2)
        c1 = bridge.process_local_fallback_pcm(speech, speech_detected=True, now=100.0, sync=True)
        assert c1["action"] == "capturing"
        c2 = bridge.process_local_fallback_pcm(b"\x00" * 640, speech_detected=False, now=100.30, sync=True)
        assert c2["action"] == "waiting_silence"
        assert c2["dispatched"] is False
        c3 = bridge.process_local_fallback_pcm(b"\x00" * 640, speech_detected=False, now=100.46, sync=True)
        assert c3["ok"] is True and c3["dispatched"] is True
        assert c3["text"] == "abre Google Chrome"
        assert dispatched_ev.wait(timeout=1.5) is True
        assert dispatched == ["abre Google Chrome"]

        # 3) SpeechPauseTurnGate mid-sentence pause protection stays 100% intact
        dispatched.clear()
        dispatched_ev.clear()
        g1 = bridge.handle_local_fallback_transcript("abre la...", silence_ms=450.0, now=200.0)
        assert g1["dispatched"] is False and g1["decision"] == "buffering"
        assert dispatched == []
        g2 = bridge.handle_local_fallback_transcript("calculadora", silence_ms=450.0, now=200.6)
        assert g2["dispatched"] is True and g2["merged"] is True and g2["text"] == "abre la calculadora"
        assert dispatched_ev.wait(timeout=1.5) is True
        assert dispatched == ["abre la calculadora"]

        # Urgent control bypasses SpeechPauseTurnGate immediately
        gate = SpeechPauseTurnGate(turn_detector=rt.voice.turn_detector)
        assert gate.evaluate_fragment("quiero que", silence_ms=200.0, now=1.0)["decision"] == "buffering"
        assert gate.evaluate_fragment("detente", silence_ms=0.0, now=1.2)["decision"] == "immediate_control"

        # 4) Proactive background warmup in LiveVoiceBridge.start(): skipped in offscreen, runs non-blocking daemon otherwise
        monkeypatch.setattr(live_mod, "sd", SimpleNamespace())
        monkeypatch.setattr(bridge, "_speaker_worker", lambda: None)
        bridge.start()
        assert bridge._stt_warmup_triggered is False  # skipped in offscreen!
        bridge.stop()

        monkeypatch.setenv("QT_QPA_PLATFORM", "windows")
        monkeypatch.delenv("NOVA_DISABLE_STT_WARMUP", raising=False)
        warmup_done.clear()
        bridge.start()
        assert bridge._stt_warmup_triggered is True
        assert bridge._stt_warmup_thread is not None and bridge._stt_warmup_thread.daemon is True
        assert warmup_done.wait(timeout=2.0) is True
        bridge.stop()
        monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")

        # 5) LIVE_FAST_TOOLS & VOICE_LIVE_COMPACT_INSTRUCTION budgets strictly preserved
        assert len(LIVE_FAST_TOOLS) <= 8
        serialized_tools = json.dumps(
            [t.model_dump(exclude_none=True) if hasattr(t, "model_dump") else str(t) for t in LIVE_FAST_TOOLS],
            ensure_ascii=False,
        )
        assert len(serialized_tools) < 3940
        assert len(VOICE_LIVE_COMPACT_INSTRUCTION) <= 3920
        assert len(VOICE_LIVE_COMPACT_INSTRUCTION) < len(VOICE_SYSTEM_INSTRUCTION) / 3
    finally:
        monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
        bridge.stop()
