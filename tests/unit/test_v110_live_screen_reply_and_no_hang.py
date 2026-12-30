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
from PySide6.QtWidgets import QApplication

import jarvis.tools.visual_agent as vis_mod
import jarvis.tools.windows_control as wc_mod
from jarvis.app import build_runtime
from jarvis.core.contracts import RiskLevel, ToolSpec
from jarvis.core.screen_consent import ScreenShareConsent
from jarvis.core.state import BoundedEventBus
from jarvis.tools.registry import InMemoryToolRegistry
from jarvis.ui.skydive_bar import SkydiveFloatingBarWidget
from jarvis.voice.audio import VoiceSubsystem
from jarvis.voice.live_session import (
    LIVE_FAST_TOOLS,
    VOICE_LIVE_COMPACT_INSTRUCTION,
    VOICE_SYSTEM_INSTRUCTION,
    LiveVoiceBridge,
)

REPO_ROOT = Path(__file__).resolve().parents[2]


def _isolated_repo(tmp_path: Path, name: str) -> Path:
    root = tmp_path / name
    root.mkdir(parents=True, exist_ok=True)
    shutil.copytree(REPO_ROOT / "configs", root / "configs")
    return root


def _tone_pcm16(amp: int = 2200, n_samples: int = 640, freq_hz: float = 440.0, sr: int = 24000) -> bytes:
    samples = [
        int(max(-32767, min(32767, amp * math.sin(2.0 * math.pi * freq_hz * i / sr))))
        for i in range(n_samples)
    ]
    return struct.pack(f"<{len(samples)}h", *samples)


def _mk_server_msg(
    *,
    in_text: str | None = None,
    out_text: str | None = None,
    model_audio: bytes | None = None,
    model_text: str | None = None,
    model_thought_text: str | None = None,
    tool_calls: list[Any] | None = None,
    turn_complete: bool = False,
    interrupted: bool = False,
    interaction_status: str | None = None,
    top_interaction_status: str | None = None,
    go_away: Any = None,
) -> Any:
    parts: list[Any] = []
    if model_thought_text is not None:
        parts.append(SimpleNamespace(inline_data=None, text=model_thought_text, thought=True))
    if model_audio is not None:
        parts.append(SimpleNamespace(inline_data=SimpleNamespace(data=model_audio), text=None, thought=False))
    if model_text is not None:
        parts.append(SimpleNamespace(inline_data=None, text=model_text, thought=False))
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
        interaction_status=top_interaction_status if top_interaction_status is not None else interaction_status,
        session_resumption_update=None,
        go_away=go_away,
        server_content=sc,
        tool_call=tc,
    )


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
    silent_mode: bool = False,
    screen_enabled: bool = True,
    grant_screen_consent: bool = True,
    registry: InMemoryToolRegistry | None = None,
    executor: Any = None,
    use_real_bus: bool = False,
) -> tuple[SimpleNamespace, Any]:
    bus: Any = BoundedEventBus() if use_real_bus else _EventCollector()
    voice = VoiceSubsystem(
        language="es",
        prefs_path=tmp_path / "voice_preferences.json",
        skydive_silent_mode=silent_mode,
    )
    consent = ScreenShareConsent()
    if grant_screen_consent:
        consent.grant()
    perc = SimpleNamespace(
        context_store=SimpleNamespace(paused=False, compact_voice_summary=lambda: ""),
        pause=lambda: setattr(perc.context_store, "paused", True),
        emergency_stop=lambda: setattr(perc.context_store, "paused", True),
        resume=lambda: setattr(perc.context_store, "paused", False),
    )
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
        orchestrator=SimpleNamespace(stop_all=lambda _r="": None),
        session=SimpleNamespace(mode="operator"),
        registry=registry,
        executor=executor,
        store=None,
        logger=None,
        secrets=SimpleNamespace(get_secret=lambda _k: ""),
    )
    return rt, bus


# ---------------------------------------------------------------------------
# 1. Live output_transcription streaming -> adaptive black/white bubble + no Pensando hang
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("silent_mode", [False, True])
async def test_v110_live_output_transcription_streams_to_adaptive_bubble_and_clears_thinking(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    silent_mode: bool,
) -> None:
    """Reproduces the exact live '¿Ya terminaste?' bug:
    IN_PROGRESS sets 'Pensando' -> output_transcription streams progressive chunks with live_stream=True
    -> turn_complete fires WITHOUT IDLE -> adaptive black/white bubble opens immediately,
    leaves 'Pensando' cleanly to 'Listo', and emits agent.thinking active=False without duplicate finals."""
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    _app = QApplication.instance() or QApplication([])
    repo = _isolated_repo(tmp_path, f"v110_live_stream_{silent_mode}")
    rt = build_runtime(repo, offline=True)
    rt.voice.set_skydive_silent_mode(silent_mode, source="test")

    bar_events: list[dict[str, Any]] = []
    thinking_events: list[dict[str, Any]] = []
    s1 = rt.event_bus.subscribe("agent.skydive_bar", lambda _t, p: bar_events.append(dict(p)))
    s2 = rt.event_bus.subscribe("agent.thinking", lambda _t, p: thinking_events.append(dict(p)))

    lum_state = {"value": 235.0}
    bar = SkydiveFloatingBarWidget(rt, backdrop_luminance_probe=lambda: lum_state["value"])
    bridge = LiveVoiceBridge(rt, model="gemini-live-1")
    bridge.running = True
    try:
        rt.event_bus.publish("agent.skydive_mode", {"enabled": True, "user_initiated": True})
        bar.process_pending_events(now=1.0)
        assert bar.isVisible() is True
        assert bar.reply_card_visible is False

        class _YaTerminasteSession:
            async def receive(self):
                yield _mk_server_msg(in_text="¿Ya terminaste?")
                # Server sends IN_PROGRESS (sets "Pensando") and NEVER sends IDLE, only turn_complete=True!
                yield _mk_server_msg(top_interaction_status="INTERACTION_STATUS_IN_PROGRESS")
                bar.process_pending_events(now=1.1)
                assert bar.live_state == "thinking"
                assert bar.live_state_label == "Pensando"

                yield _mk_server_msg(
                    model_audio=_tone_pcm16(n_samples=480),
                    out_text="Sí, ",
                )
                bar.process_pending_events(now=1.2)
                assert bar.reply_card_visible is True
                assert bar.streaming_reply_active is True
                assert bar.live_state == "writing"
                assert bar.reply_text == "Sí,"
                assert bar.adaptive_card_theme == "dark"  # bright screen -> dark bubble

                yield _mk_server_msg(
                    model_audio=_tone_pcm16(n_samples=480),
                    out_text="ya terminé todo.",
                    turn_complete=True,
                )
                bridge.running = False

        await bridge._receive_loop(_YaTerminasteSession(), asyncio.Lock())
        bar.process_pending_events(now=1.5)

        assert bridge._model_thinking is False
        assert bar.reply_card_visible is True
        assert bar.streaming_reply_active is False
        assert bar.live_state == "reply"
        assert bar.live_state_label == "Listo"
        assert bar.reply_text == "Sí, ya terminé todo."

        # Verify dark backdrop flips adaptive bubble cleanly to white ("light")
        lum_state["value"] = 20.0
        assert bar._resolve_adaptive_card_theme(refresh=True) == "light"
        assert bar.adaptive_card_theme == "light"

        # Verify exact live_stream=True progression and single finalization
        txt_evs = [e for e in bar_events if e.get("action") == "text"]
        stream_evs = [e for e in txt_evs if e.get("streaming") is True]
        final_evs = [e for e in txt_evs if e.get("streaming") is False]
        assert len(stream_evs) >= 2
        assert all(e.get("live_stream") is True for e in stream_evs)
        assert len(final_evs) == 1
        assert final_evs[0]["live_stream"] is True
        assert final_evs[0]["text"] == "Sí, ya terminé todo."
        assert {"active": True} in thinking_events
        assert {"active": False} in thinking_events

        # Auto-expires cleanly after 6.5s TTL back to "Escuchando"
        assert bar.expire_reply_if_needed(now=7.9) is False
        assert bar.expire_reply_if_needed(now=8.1) is True
        assert bar.reply_card_visible is False
        assert bar.live_state == "listening"
    finally:
        rt.event_bus.unsubscribe(s1)
        rt.event_bus.unsubscribe(s2)
        bridge.stop()
        bar.close()
        rt.shutdown()


# ---------------------------------------------------------------------------
# 2. Silent-mode model_turn text chunks (live_stream=True, skips thought parts)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_v110_model_turn_text_chunks_silent_mode_live_stream_and_skips_thoughts(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    rt, bus = _make_stub_runtime(tmp_path, silent_mode=True)
    bridge = LiveVoiceBridge(rt, model="gemini-live-1")  # type: ignore[arg-type]
    bridge.running = True
    try:
        class _SilentTextSession:
            async def receive(self):
                yield _mk_server_msg(top_interaction_status="INTERACTION_STATUS_IN_PROGRESS")
                yield _mk_server_msg(model_thought_text="razonamiento interno secreto", model_text="Listo, ")
                yield _mk_server_msg(model_text="la canción es de Avicii.", turn_complete=True)
                bridge.running = False

        await bridge._receive_loop(_SilentTextSession(), asyncio.Lock())

        txt_evs = [e for e in bus.by_topic("agent.skydive_bar") if e.get("action") == "text"]
        stream_evs = [e for e in txt_evs if e.get("streaming") is True]
        final_evs = [e for e in txt_evs if e.get("streaming") is False]
        assert len(stream_evs) == 2
        assert all(e.get("live_stream") is True for e in stream_evs)
        assert stream_evs[0]["text"] == "Listo,"
        assert stream_evs[1]["text"] == "Listo, la canción es de Avicii."
        assert len(final_evs) == 1
        assert final_evs[0]["live_stream"] is True
        assert final_evs[0]["text"] == "Listo, la canción es de Avicii."
        assert all("secreto" not in e["text"] for e in txt_evs)
        assert {"topic": "agent.thinking", "active": False} in bus.events
        assert bridge._model_thinking is False
    finally:
        bridge.stop()


# ---------------------------------------------------------------------------
# 3. sc.interrupted + disconnect + Skydive bar Pensando/streaming watchdogs
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_v110_interrupted_clears_thinking_streaming_and_active_query_pill(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    _app = QApplication.instance() or QApplication([])
    repo = _isolated_repo(tmp_path, "v110_interrupt")
    rt = build_runtime(repo, offline=True)
    rt.voice.set_skydive_silent_mode(False, source="test")

    bar = SkydiveFloatingBarWidget(rt, backdrop_luminance_probe=lambda: 30.0)
    bridge = LiveVoiceBridge(rt, model="gemini-live-1")
    bridge.running = True
    try:
        rt.event_bus.publish("agent.skydive_mode", {"enabled": True, "user_initiated": True})
        bar.process_pending_events(now=1.0)

        # Simulate active live query pill + thinking + streaming -> interrupted mid-turn
        bridge._active_live_query_pill_id = "live_query_int1"
        bridge._active_live_query_pill_kind = "query"
        bridge._active_live_query_pill_started_ts = time.monotonic()
        rt.event_bus.publish(
            "agent.task_pill",
            {"phase": "running", "task_id": "live_query_int1", "kind": "query", "label": "Consultando...", "status": "running"},
        )
        bar.process_pending_events(now=1.1)
        assert bar.task_pill_state == "running"

        class _InterruptedSession:
            async def receive(self):
                yield _mk_server_msg(top_interaction_status="INTERACTION_STATUS_IN_PROGRESS")
                bar.process_pending_events(now=1.2)
                assert bar.live_state == "thinking"
                yield _mk_server_msg(out_text="Estaba diciendo...")
                bar.process_pending_events(now=1.3)
                assert bar.streaming_reply_active is True
                yield _mk_server_msg(interrupted=True)
                bridge.running = False

        await bridge._receive_loop(_InterruptedSession(), asyncio.Lock())
        bar.process_pending_events(now=1.4)

        assert bridge._model_thinking is False
        assert bridge._active_live_query_pill_id is None
        assert bar.streaming_reply_active is False
        assert bar._streaming is False
        assert bar.live_state != "thinking"
        assert bar.task_pill_state == "cancelled"

        # Also test interruption while purely in "Pensando" (no out_buf at all) -> returns to "listening"
        bridge.running = True

        class _InterruptedWhileThinkingOnly:
            async def receive(self):
                yield _mk_server_msg(top_interaction_status="INTERACTION_STATUS_IN_PROGRESS")
                bar.process_pending_events(now=5.0)
                assert bar.live_state == "thinking"
                yield _mk_server_msg(interrupted=True)
                bridge.running = False

        await bridge._receive_loop(_InterruptedWhileThinkingOnly(), asyncio.Lock())
        bar.process_pending_events(now=5.1)
        assert bar.live_state == "listening"
        assert bar.live_state_label == "Escuchando"
        assert bar._streaming is False
    finally:
        bridge.stop()
        bar.close()
        rt.shutdown()


def test_v110_skydive_bar_thinking_clear_with_stale_streaming_and_watchdog_ceilings(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verifies SkydiveFloatingBarWidget never hangs in 'Pensando' or orphaned streaming=True:
    - agent.thinking active=False ALWAYS leaves 'thinking' even if stale _streaming=True without open card.
    - Watchdog clears stale 'Pensando' after >=20s when no task pill is running (never while pill is running).
    - Watchdog preserves v109 mid-stream non-expiry at 38s, then safely recovers stalled stream after >=45s."""
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    _app = QApplication.instance() or QApplication([])
    rt = build_runtime(_isolated_repo(tmp_path, "v110_bar_watchdog"), offline=True)
    bar = SkydiveFloatingBarWidget(rt, backdrop_luminance_probe=lambda: 220.0)
    try:
        rt.event_bus.publish("agent.skydive_mode", {"enabled": True, "user_initiated": True})
        bar.process_pending_events(now=10.0)

        # 1) Legacy streaming=True (no open card because auto_show_reply_card=False) followed by thinking=True -> thinking=False
        rt.event_bus.publish("agent.skydive_bar", {"action": "text", "text": "Legacy chunk", "streaming": True})
        rt.event_bus.publish("agent.thinking", {"active": True})
        bar.process_pending_events(now=11.0)
        assert bar.reply_card_visible is False
        assert bar._streaming is True
        assert bar.live_state == "thinking"

        # Previously skipped because `elif not self._streaming and self._state == "thinking"`!
        rt.event_bus.publish("agent.thinking", {"active": False})
        bar.process_pending_events(now=11.2)
        assert bar.live_state == "listening"
        assert bar.live_state_label == "Escuchando"
        assert bar._streaming is False

        # 2) Stuck "Pensando" with NO active=False -> cleared by 20s watchdog when no task pill is running
        rt.event_bus.publish("agent.thinking", {"active": True})
        bar.process_pending_events(now=20.0)
        assert bar.live_state == "thinking"
        assert bar.expire_reply_if_needed(now=39.5) is False
        assert bar.live_state == "thinking"
        assert bar.expire_reply_if_needed(now=40.5) is True
        assert bar.live_state == "listening"

        # 3) Running task pill protects active "Pensando" from premature watchdog clearing
        rt.event_bus.publish(
            "agent.task_pill",
            {"phase": "running", "task_id": "t-long", "kind": "task", "label": "Ejecutando...", "status": "running"},
        )
        rt.event_bus.publish("agent.thinking", {"active": True})
        bar.process_pending_events(now=50.0)
        assert bar.expire_reply_if_needed(now=90.0) is False
        assert bar.live_state == "thinking"
        rt.event_bus.publish(
            "agent.task_pill",
            {"phase": "done", "task_id": "t-long", "kind": "task", "label": "Completado", "status": "succeeded", "verified": True, "ok": True},
        )
        bar.process_pending_events(now=91.0)
        assert bar.expire_reply_if_needed(now=91.5) is True
        assert bar.live_state == "listening"

        # 4) Open live_stream bubble: never expires mid-stream at dt=38s (v109), recovers at dt>=45s, then auto-hides
        rt.event_bus.publish(
            "agent.skydive_bar",
            {"action": "text", "text": "Respuesta parcial...", "streaming": True, "live_stream": True},
        )
        bar.process_pending_events(now=100.0)
        assert bar.streaming_reply_active is True
        assert bar.expire_reply_if_needed(now=138.0) is False
        assert bar.streaming_reply_active is True
        assert bar.expire_reply_if_needed(now=145.5) is True
        assert bar.streaming_reply_active is False
        assert bar.live_state == "reply"
        assert bar.expire_reply_if_needed(now=152.5) is True
        assert bar.reply_card_visible is False
        assert bar.live_state == "listening"
    finally:
        bar.close()
        rt.shutdown()


# ---------------------------------------------------------------------------
# 4. Anti-YouTube-comments hijacking: deterministic screen-overlay reroute guard
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("utterance", "args", "expected_reroute", "expected_note"),
    [
        ("¿De quién es la música? ¿Puedes escribir en la pantalla?", {"text": "Avicii & Kygo"}, True, True),
        ("No busques en los comentarios, solamente escríbeme", {"text": "Avicii & Kygo Album Style"}, True, False),
        ("No escribas en los comentarios, solo escríbeme", {"text": "Avicii"}, True, False),
        ("No escribas ahí", {"text": "Avicii"}, True, False),
        ("Responde por escrito por favor", {"text": "Kygo"}, True, False),
        ("Escríbeme en la pantalla el artista", {"text": "Avicii"}, True, True),
        ("Ponlo sobre la pantalla", {"text": "Resumen"}, True, True),
        ("Anótalo en la pizarra", {"text": "Nota rápida"}, True, True),
        # Negative cases: MUST NOT reroute (genuine external app/chat/field typing)
        ("Escribe hola en WhatsApp", {"text": "hola"}, False, False),
        ("Escribe resumen en Bloc de notas", {"text": "resumen"}, False, False),
        ("Escribe presupuesto en Excel", {"text": "presupuesto"}, False, False),
        ("Escribe hola en el chat que está en pantalla", {"text": "hola"}, False, False),
        ("Escribe hola mundo", {"text": "hola mundo"}, False, False),
        (
            "¿Puedes escribir en la pantalla?",
            {"text": "hola", "focus_box_hint": "caja de chat de WhatsApp"},
            False,
            False,
        ),
    ],
)
def test_v110_type_instant_screen_reroute_classifier(
    utterance: str,
    args: dict[str, Any],
    expected_reroute: bool,
    expected_note: bool,
) -> None:
    should_reroute, explicit_note = LiveVoiceBridge._classify_type_instant_screen_reroute(args, utterance)
    assert should_reroute is expected_reroute
    assert explicit_note is expected_note
    assert LiveVoiceBridge._should_reroute_type_instant_to_screen_overlay(args, utterance) is expected_reroute


@pytest.mark.asyncio
async def test_v110_type_instant_message_reroutes_screen_requests_and_preserves_app_typing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Reproduces the exact YouTube-comments hijacking audit events:
    - '¿De quién es la música? ¿Puedes escribir en la pantalla?' -> reroutes to floating bubble + screen note,
      SendInput / executor NEVER called (keystrokes_injected=False).
    - 'No busques en los comentarios, solamente escríbeme' -> reroutes to floating bubble (also via run_jarvis_tool),
      SendInput / executor NEVER called (keystrokes_injected=False).
    - 'Escribe hola en WhatsApp' & 'Escribe resumen en Bloc de notas' -> still routes normally to type_instant_message."""
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")

    executor_calls: list[tuple[str, dict[str, Any]]] = []
    guide_calls: list[dict[str, Any]] = []
    send_unicode_calls: list[str] = []
    monkeypatch.setattr(vis_mod, "send_unicode_text", lambda txt, *a, **kw: send_unicode_calls.append(str(txt)) or len(txt))

    class _SpyExecutor:
        def execute_step(self, *, tool_name: str, arguments: dict[str, Any], **_kw: Any) -> tuple[Any, None, None]:
            executor_calls.append((tool_name, dict(arguments)))
            return (
                SimpleNamespace(
                    ok=True,
                    verified=True,
                    output={"ok": True, "verified": True, "mode": "instant_direct", "typed_chars": len(str(arguments.get("text") or ""))},
                    error=None,
                ),
                None,
                None,
            )

    reg = InMemoryToolRegistry()
    reg.register(
        ToolSpec(
            name="guide_on_screen",
            description="Direct whiteboard note",
            risk_level=RiskLevel.R0,
            parameters_schema={"action": "string", "preferred_shape": "string", "text": "string", "goal": "string"},
        ),
        lambda a: guide_calls.append(dict(a)) or {"ok": True, "found": True, "marks_drawn": 1, "status": "shown"},
    )

    rt, bus = _make_stub_runtime(tmp_path, silent_mode=False, registry=reg, executor=_SpyExecutor())
    bridge = LiveVoiceBridge(rt, model="gemini-live-1")  # type: ignore[arg-type]
    bridge.running = True
    try:
        # 1) Direct type_instant_message after "¿De quién es la música? ¿Puedes escribir en la pantalla?"
        bridge._last_user_utterance = "¿De quién es la música? ¿Puedes escribir en la pantalla?"
        res1 = await bridge._run_voice_tool_body("type_instant_message", {"text": "Avicii & Kygo", "press_enter": False})
        assert res1["ok"] is True
        assert res1["verified"] is True
        assert res1["rerouted_to"] == "screen_overlay"
        assert res1["keystrokes_injected"] is False
        assert res1["screen_note_shown"] is True
        assert res1["text"] == "Avicii & Kygo"
        assert executor_calls == []
        assert send_unicode_calls == []
        assert len(guide_calls) == 1
        assert guide_calls[0]["preferred_shape"] == "note"
        assert guide_calls[0]["text"] == "Avicii & Kygo"
        bar_texts = [e for e in bus.by_topic("agent.skydive_bar") if e.get("action") == "text"]
        assert len(bar_texts) == 1
        assert bar_texts[0]["live_stream"] is True
        assert bar_texts[0]["streaming"] is False
        assert bar_texts[0]["text"] == "Avicii & Kygo"

        # 2) Direct AND via run_jarvis_tool after "No busques en los comentarios, solamente escríbeme"
        bus.events.clear()
        bridge._last_user_utterance = "No busques en los comentarios, solamente escríbeme"
        res2 = await bridge._run_voice_tool_body(
            "run_jarvis_tool",
            {"tool_name": "type_instant_message", "arguments": {"text": "Avicii & Kygo Album Style", "press_enter": True}},
        )
        assert res2["ok"] is True
        assert res2["verified"] is True
        assert res2["rerouted_to"] == "screen_overlay"
        assert res2["keystrokes_injected"] is False
        assert res2["screen_note_shown"] is False  # reply-only, no whiteboard note required
        assert executor_calls == []
        assert send_unicode_calls == []
        assert len(guide_calls) == 1  # unchanged
        bar_texts2 = [e for e in bus.by_topic("agent.skydive_bar") if e.get("action") == "text"]
        assert len(bar_texts2) == 1
        assert bar_texts2[0]["live_stream"] is True
        assert bar_texts2[0]["text"] == "Avicii & Kygo Album Style"

        # 3) Screen consent revoked -> still reroutes safely with 0 keystrokes and NEVER draws screen note / NEVER re-enables screen
        rt.screen_consent.revoke()
        rt.capture.screen_enabled = False
        bridge._last_user_utterance = "Escríbeme en la pantalla quién canta"
        res_no_screen = await bridge._run_voice_tool_body("type_instant_message", {"text": "Avicii"})
        assert res_no_screen["ok"] is True
        assert res_no_screen["rerouted_to"] == "screen_overlay"
        assert res_no_screen["keystrokes_injected"] is False
        assert res_no_screen["screen_note_shown"] is False
        assert rt.screen_consent.is_active() is False
        assert rt.capture.screen_enabled is False
        assert len(guide_calls) == 1
        assert executor_calls == []

        # 4) Legitimate external app typing STILL routes normally to type_instant_message executor!
        for utt, payload in (
            ("Escribe hola en WhatsApp", {"text": "hola", "press_enter": False}),
            ("Escribe resumen en Bloc de notas", {"text": "resumen", "press_enter": False}),
        ):
            bridge._last_user_utterance = utt
            res_ok = await bridge._run_voice_tool_body("type_instant_message", payload)
            assert res_ok["ok"] is True
            assert res_ok.get("rerouted_to") is None
        assert [c[0] for c in executor_calls] == ["type_instant_message", "type_instant_message"]
        assert [c[1]["text"] for c in executor_calls] == ["hola", "resumen"]
    finally:
        bridge.stop()


# ---------------------------------------------------------------------------
# 5. Strict preservation: paused, stopped, STOP+close, v107 legacy text, Live budgets
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_v110_preserves_pause_stop_dismiss_v107_legacy_and_live_budgets(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    _app = QApplication.instance() or QApplication([])
    monkeypatch.setattr(vis_mod, "trigger_visual_safety_stop", lambda **_kw: None)
    monkeypatch.setattr(vis_mod, "trigger_visual_pause", lambda **_kw: None)
    monkeypatch.setattr(wc_mod, "release_all_held_inputs", lambda: {"ok": True}, raising=False)

    # 1) Live prompt & tool budgets strictly preserved
    assert len(LIVE_FAST_TOOLS) <= 8
    raw_tools = json.dumps(
        [t.model_dump(exclude_none=True) for t in LIVE_FAST_TOOLS],
        ensure_ascii=False,
    )
    assert len(raw_tools.encode("utf-8")) < 3940
    assert len(VOICE_LIVE_COMPACT_INSTRUCTION) <= 3920
    assert len(VOICE_LIVE_COMPACT_INSTRUCTION) * 3 < len(VOICE_SYSTEM_INSTRUCTION)
    type_decl = next(t for t in LIVE_FAST_TOOLS if t.name == "type_instant_message")
    assert "NUNCA" in str(type_decl.description)

    # 2) Legacy non-stream action="text" keeps reply_card_visible == False (v107),
    #    while paused, stopped, and STOP+close (_user_dismissed) block live_stream=True and reroutes!
    rt = build_runtime(_isolated_repo(tmp_path, "v110_guards"), offline=True)
    bar = SkydiveFloatingBarWidget(rt, backdrop_luminance_probe=lambda: 230.0)
    bridge = LiveVoiceBridge(rt, model="gemini-live-1")
    bridge.running = True
    try:
        rt.event_bus.publish("agent.skydive_mode", {"enabled": True, "user_initiated": True})
        bar.process_pending_events(now=1.0)
        assert bar.auto_show_reply_card is False

        # Legacy non-stream action="text" -> NO card opened
        rt.event_bus.publish("agent.skydive_bar", {"action": "text", "text": "Texto legado", "streaming": False})
        bar.process_pending_events(now=1.1)
        assert bar.reply_card_visible is False
        assert bar.last_reply_text == "Texto legado"

        # Paused blocks reroute & live_stream output_transcription
        bridge.pause_session(source="ui")
        bar.process_pending_events(now=1.2)
        assert bar.live_state == "paused"
        bridge._last_user_utterance = "Escríbeme en la pantalla"
        r_pause = await bridge._run_voice_tool_body("type_instant_message", {"text": "No debe aparecer"})
        assert r_pause["ok"] is False and r_pause["blocked"] is True and r_pause["keystrokes_injected"] is False
        bar.process_pending_events(now=1.3)
        assert bar.reply_card_visible is False

        # STOP + close (_user_dismissed) blocks live_stream=True completely
        bridge.stop_session(reason="STOP v110", source="ui")
        bar.process_pending_events(now=1.4)
        bar.dismiss_bar(reason="user_close")
        bridge.on_bar_dismissed(stopped=True)
        assert bar.isVisible() is False
        assert bar.is_user_dismissed is True

        r_stop = await bridge._run_voice_tool_body("type_instant_message", {"text": "Bloqueado tras STOP"})
        assert r_stop["ok"] is False and r_stop["blocked"] is True and r_stop["keystrokes_injected"] is False

        class _LatePostStopSession:
            async def receive(self):
                yield _mk_server_msg(top_interaction_status="INTERACTION_STATUS_IN_PROGRESS")
                yield _mk_server_msg(out_text="Tardío tras STOP", turn_complete=True)
                bridge.running = False

        await bridge._receive_loop(_LatePostStopSession(), asyncio.Lock())
        bar.process_pending_events(now=2.0)
        assert bar.isVisible() is False
        assert bar.reply_card_visible is False
        assert bar.live_state == "stopped"
    finally:
        bridge.stop()
        bar.close()
        rt.shutdown()
