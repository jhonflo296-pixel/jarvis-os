from __future__ import annotations

import asyncio
import json
import math
import shutil
import struct
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from PySide6.QtWidgets import QApplication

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
    classify_passive_utterance,
    detect_passive_listening_voice_toggle,
    detect_skydive_silent_voice_toggle,
    is_trivial_chatty_boilerplate,
)

REPO_ROOT = Path(__file__).resolve().parents[2]


def _isolated_repo(tmp_path: Path, name: str) -> Path:
    root = tmp_path / name
    root.mkdir(parents=True, exist_ok=True)
    shutil.copytree(REPO_ROOT / "configs", root / "configs")
    return root


def _tone_pcm16(amp: int = 2200, n_samples: int = 480, freq_hz: float = 440.0, sr: int = 24000) -> bytes:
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
    tool_calls: list[Any] | None = None,
    turn_complete: bool = False,
    interrupted: bool = False,
    interaction_status: str | None = None,
    top_interaction_status: str | None = None,
) -> Any:
    parts: list[Any] = []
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
        go_away=None,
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
    passive_listening: bool = True,
    orchestrator: Any = None,
    registry: InMemoryToolRegistry | None = None,
    executor: Any = None,
    use_real_bus: bool = False,
) -> tuple[SimpleNamespace, Any]:
    bus: Any = BoundedEventBus() if use_real_bus else _EventCollector()
    voice = VoiceSubsystem(
        language="es",
        prefs_path=tmp_path / "voice_settings.json",
        skydive_silent_mode=silent_mode,
        passive_listening=passive_listening,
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
    orch = orchestrator if orchestrator is not None else SimpleNamespace(planner=None, stop_all=lambda _r="": None)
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
        executor=executor,
        store=None,
        logger=None,
        secrets=SimpleNamespace(get_secret=lambda _k: ""),
    )
    return rt, bus


# ---------------------------------------------------------------------------
# 1. Classifier & Boilerplate Unit Matrix
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "utterance",
    [
        "si está todo correcto ahí nomás ya",
        "ahí nomás ya",
        "ahí nomás",
        "ya está todo correcto",
        "está todo correcto",
        "todo correcto",
        "ya",
        "ya está",
        "ok",
        "okay",
        "perfecto",
        "listo",
        "genial",
        "excelente",
        "está bueno",
        "ok, está bueno",
        "está bien",
        "bien",
        "de acuerdo",
        "entendido",
        "vale",
        "claro",
        "sí",
        "gracias",
        "muchas gracias",
        "gracias por estas opciones",
        "nada más",
        "eso es todo",
        "así está bien",
        "así nomás",
        "ok nova, ahí nomás",
        "gracias nova, ya está todo correcto",
        "wow qué interesante",
        "wow, esto está muy interesante",
        "vamos a ver",
        "vamos a ir explorando",
        "vamos a ir un poco explorando",
        "no estoy usando mis manos",
        "me imagino que para mi mamá esto sería súper útil",
        "qué bueno",
        "a ver qué tal",
        "qué bien va esto",
    ],
)
def test_v112_classify_passive_utterance_suppresses_casual_acks_and_commentary(utterance: str) -> None:
    res = classify_passive_utterance(utterance, pending_handoff=False, op_active=False, passive_mode=True)
    assert res["should_respond"] is False, f"{utterance!r} -> {res}"
    assert res["kind"] in ("acknowledgment", "commentary")
    # With passive_mode=False, EVERYTHING responds normally
    res_active = classify_passive_utterance(utterance, pending_handoff=False, op_active=False, passive_mode=False)
    assert res_active["should_respond"] is True
    assert res_active["kind"] == "active_mode"


@pytest.mark.parametrize(
    "utterance",
    [
        # Compound utterances (acknowledgment + real command)
        "Gracias por estas opciones. Cierra todas estas ventanas.",
        "Ya está, ahora abre Chrome",
        "Ok, busca el café más cercano",
        # Direct questions (with and without punctuation, ES & EN)
        "¿Entiendes español?",
        "Entiendes español",
        "¿Ya terminaste?",
        "Ya terminaste",
        "¿De quién es la música?",
        "De quién es la música",
        "¿Dónde está Grupos?",
        "Dónde está Grupos",
        "Dime qué hora es",
        "Explícame cómo funciona esto",
        "Resúmeme la pantalla",
        "¿Qué ves en la pantalla?",
        "Can you understand Spanish",
        "Where is the settings button",
        "How does this work",
        # Actionable commands
        "Abre Chrome",
        "Minimiza ChatGPT",
        "Cierra la de Maps",
        "Busca el café más cercano",
        "Vaciar el basurero",
        "Abre el basurero y tira todo lo que está ahí",
        "Señala el botón Guardar",
        "Escribe en la pantalla Hola",
        # Urgent / media controls & voice toggles
        "Stop",
        "Detente",
        "Para",
        "Pausa",
        "Reanuda",
        "Calla",
        "Para la canción",
        "Pausa la música",
        "Siguiente canción",
        "Modo conversacional",
        "Activa modo escucha pasiva",
        # Direct address with non-dismissal content
        "¡Hola, NOVA!",
        "NOVA",
        "Oye NOVA, tengo una duda",
    ],
)
def test_v112_classify_passive_utterance_responds_to_questions_commands_compounds_and_controls(
    utterance: str,
) -> None:
    res = classify_passive_utterance(utterance, pending_handoff=False, op_active=False, passive_mode=True)
    assert res["should_respond"] is True, f"{utterance!r} -> {res}"


def test_v112_classify_pending_handoff_and_mid_task_redirection() -> None:
    # Pending handoff cues MUST respond when pending_handoff=True
    for phrase in ("Confirmar", "Sí, confirmo", "Listo", "Ya está", "Cancelar", "No", "Continúa"):
        res = classify_passive_utterance(phrase, pending_handoff=True, op_active=False, passive_mode=True)
        assert res["should_respond"] is True, f"{phrase!r} -> {res}"

    # Ambient chatter during pending handoff stays quiet
    res_ambient = classify_passive_utterance(
        "qué molesto este captcha", pending_handoff=True, op_active=False, passive_mode=True
    )
    assert res_ambient["should_respond"] is False

    # Mid-task redirection when op_active=True MUST respond; casual praise stays quiet
    res_redir = classify_passive_utterance(
        "no, pon otro correo", pending_handoff=False, op_active=True, passive_mode=True
    )
    assert res_redir["should_respond"] is True
    res_praise = classify_passive_utterance(
        "qué bien va esto", pending_handoff=False, op_active=True, passive_mode=True
    )
    assert res_praise["should_respond"] is False


def test_v112_trivial_chatty_boilerplate_classifier() -> None:
    for filler in (
        "Listo.",
        "Hecho.",
        "¡De nada!",
        "De nada.",
        "Con gusto.",
        "Perfecto.",
        "Entendido.",
        "Aquí sigo atenta.",
        "¿En qué más te puedo ayudar?",
        "¡De nada! ¿En qué más te puedo ayudar?",
        "Listo, ya quedó.",
    ):
        assert is_trivial_chatty_boilerplate(filler) is True, filler

    for substantive in (
        "Sí, entiendo español.",
        "391",
        "Sí, ya terminé todo.",
        "No veo opciones de café en el menú de brunch.",
        "Listo, la canción es de Avicii.",
        "No encontré la pestaña de Maps.",
        "¿Confirmas vaciar el basurero?",
        "Error al abrir Chrome.",
        "Hola, estoy lista.",
    ):
        assert is_trivial_chatty_boilerplate(substantive) is False, substantive


# ---------------------------------------------------------------------------
# 2. Live _receive_loop: Passive Suppression, Compounds, Questions & Pill E2E
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_v112_live_receive_loop_stays_completely_silent_on_passive_phrases_and_no_stall(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    _app = QApplication.instance() or QApplication([])
    rt = build_runtime(_isolated_repo(tmp_path, "v112_live_passive"), offline=True)
    rt.voice.set_skydive_silent_mode(False, event_bus=None, source="test")
    assert rt.voice.passive_listening is True

    bar_events: list[dict[str, Any]] = []
    thinking_events: list[dict[str, Any]] = []
    s1 = rt.event_bus.subscribe("agent.skydive_bar", lambda _t, p: bar_events.append(dict(p)))
    s2 = rt.event_bus.subscribe("agent.thinking", lambda _t, p: thinking_events.append(dict(p)))

    bar = SkydiveFloatingBarWidget(rt, backdrop_luminance_probe=lambda: 235.0)
    bridge = LiveVoiceBridge(rt, model="gemini-live-1")
    bridge.running = True
    pcm_enqueued: list[int] = []
    orig_enqueue = bridge.enqueue_pcm
    monkeypatch.setattr(bridge, "enqueue_pcm", lambda data: pcm_enqueued.append(len(data)) or orig_enqueue(data))

    passive_phrases = [
        "si está todo correcto ahí nomás ya",
        "ahí nomás ya",
        "ya está todo correcto",
        "ok, está bueno",
        "wow, esto está muy interesante",
        "vamos a ir explorando",
        "gracias",
    ]
    try:
        rt.event_bus.publish("agent.skydive_mode", {"enabled": True, "user_initiated": True})
        bar.process_pending_events(now=1.0)
        bar_events.clear()
        thinking_events.clear()

        class _PassiveTurnsSession:
            async def receive(self):
                for phrase in passive_phrases:
                    yield _mk_server_msg(in_text=phrase)
                    # Stall watchdog MUST NOT be armed on ignored passive speech!
                    assert bridge._pending_user_speech_since is None, phrase
                    assert bridge._first_unanswered_speech_ts is None, phrase
                    yield _mk_server_msg(top_interaction_status="INTERACTION_STATUS_IN_PROGRESS")
                    yield _mk_server_msg(
                        model_audio=_tone_pcm16(n_samples=480),
                        out_text="¡De nada! Aquí sigo atenta.",
                        turn_complete=True,
                    )
                bridge.running = False

        await bridge._receive_loop(_PassiveTurnsSession(), asyncio.Lock())
        bar.process_pending_events(now=2.0)

        assert pcm_enqueued == []
        assert len(bridge._audio_buf) == 0
        assert [e for e in bar_events if e.get("action") == "text"] == []
        assert {"active": True} not in thinking_events
        assert bar.reply_card_visible is False
        assert bar.live_state == "listening"
        assert bridge.voice_control_state == "listening"
        assert bridge._pending_user_speech_since is None
        assert bridge._first_unanswered_speech_ts is None
    finally:
        rt.event_bus.unsubscribe(s1)
        rt.event_bus.unsubscribe(s2)
        bridge.stop()
        bar.close()
        rt.shutdown()


@pytest.mark.asyncio
async def test_v112_live_receive_loop_responds_immediately_to_questions_compounds_and_proactive_turns(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    _app = QApplication.instance() or QApplication([])
    rt = build_runtime(_isolated_repo(tmp_path, "v112_live_active_replies"), offline=True)
    rt.voice.set_skydive_silent_mode(False, event_bus=None, source="test")

    bar = SkydiveFloatingBarWidget(rt, backdrop_luminance_probe=lambda: 235.0)
    bridge = LiveVoiceBridge(rt, model="gemini-live-1")
    bridge.running = True
    pcm_enqueued: list[int] = []
    monkeypatch.setattr(bridge, "enqueue_pcm", lambda data: pcm_enqueued.append(len(data)))
    try:
        rt.event_bus.publish("agent.skydive_mode", {"enabled": True, "user_initiated": True})
        bar.process_pending_events(now=1.0)

        # 1) Direct question -> streams into adaptive pill and plays audio!
        class _QuestionSession:
            async def receive(self):
                yield _mk_server_msg(in_text="¿Entiendes español?")
                assert bridge._pending_user_speech_since is not None
                yield _mk_server_msg(model_audio=_tone_pcm16(), out_text="Sí, ")
                bar.process_pending_events(now=1.2)
                assert bar.reply_card_visible is True
                assert bar.streaming_reply_active is True
                yield _mk_server_msg(model_audio=_tone_pcm16(), out_text="entiendo español.", turn_complete=True)
                bridge.running = False

        await bridge._receive_loop(_QuestionSession(), asyncio.Lock())
        bar.process_pending_events(now=1.5)
        assert len(pcm_enqueued) == 2
        assert bar.reply_card_visible is True
        assert bar.streaming_reply_active is False
        assert bar.reply_text == "Sí, entiendo español."

        # 2) Chunked compound utterance: passive chunk 1 + command chunk 2 -> resets suppression and responds!
        pcm_enqueued.clear()
        bridge.running = True

        class _CompoundChunkSession:
            async def receive(self):
                yield _mk_server_msg(in_text="Gracias por estas opciones.")
                assert bridge._pending_user_speech_since is None
                yield _mk_server_msg(in_text=" Cierra todas estas ventanas.")
                assert bridge._pending_user_speech_since is not None
                yield _mk_server_msg(
                    model_audio=_tone_pcm16(),
                    out_text="Cerrando las ventanas ahora.",
                    turn_complete=True,
                )
                bridge.running = False

        await bridge._receive_loop(_CompoundChunkSession(), asyncio.Lock())
        bar.process_pending_events(now=2.0)
        assert len(pcm_enqueued) == 1
        assert bar.reply_text == "Cerrando las ventanas ahora."

        # 3) Backward-compat: output_transcription WITHOUT input_transcription (greeting/proactive) NEVER suppressed!
        pcm_enqueued.clear()
        bridge.running = True

        class _ProactiveSession:
            async def receive(self):
                yield _mk_server_msg(model_audio=_tone_pcm16(), out_text="Hola, aquí lista.", turn_complete=True)
                bridge.running = False

        await bridge._receive_loop(_ProactiveSession(), asyncio.Lock())
        bar.process_pending_events(now=2.5)
        assert len(pcm_enqueued) == 1
        assert bar.reply_text == "Hola, aquí lista."
    finally:
        bridge.stop()
        bar.close()
        rt.shutdown()


# ---------------------------------------------------------------------------
# 3. Quiet Post-Action Execution vs Real Findings & Tool Failures
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_v112_quiet_post_action_suppresses_boilerplate_but_always_shows_findings_and_errors(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    tool_behavior: dict[str, dict[str, Any]] = {
        "open_or_focus_app": {"ok": True, "verified": True, "app": "Chrome"},
        "control_chrome_tabs": {"ok": False, "verified": False, "closed": False, "error": "tab_not_found"},
        "operate_screen_and_web": {"ok": True, "verified": True, "summary_es": "Sin café en brunch"},
    }
    sent_tool_responses: list[Any] = []

    reg = InMemoryToolRegistry()
    for tname in ("open_or_focus_app", "control_chrome_tabs", "operate_screen_and_web"):
        reg.register(
            ToolSpec(
                name=tname,
                description=f"Stub {tname}",
                risk_level=RiskLevel.R0,
                parameters_schema={},
            ),
            lambda _args, _n=tname: dict(tool_behavior[_n]),
        )

    class _StubExecutor:
        def execute_step(self, *, tool_name: str, arguments: dict[str, Any], **_kw: Any) -> tuple[Any, None, None]:
            out = dict(tool_behavior.get(tool_name, {"ok": True, "verified": True}))
            return (
                SimpleNamespace(
                    ok=bool(out.get("ok", True)),
                    verified=bool(out.get("verified", True)),
                    output=out,
                    error=out.get("error"),
                ),
                None,
                None,
            )

    rt, bus = _make_stub_runtime(
        tmp_path,
        silent_mode=False,
        passive_listening=True,
        registry=reg,
        executor=_StubExecutor(),
    )
    bridge = LiveVoiceBridge(rt, model="gemini-live-1")  # type: ignore[arg-type]
    bridge.running = True
    pcm_enqueued: list[int] = []
    monkeypatch.setattr(bridge, "enqueue_pcm", lambda data: pcm_enqueued.append(len(data)))
    monkeypatch.setattr(bridge, "_push_fresh_screen_frame_now", lambda *_a, **_kw: asyncio.sleep(0))

    async def _run_scenario(
        user_cmd: str,
        fc: Any,
        reply_chunks: list[str],
    ) -> list[dict[str, Any]]:
        bus.events.clear()
        pcm_enqueued.clear()
        sent_tool_responses.clear()
        tool_done_ev = asyncio.Event()
        bridge.running = True

        class _ToolSession:
            async def send_tool_response(self, *, function_responses: list[Any]) -> None:
                sent_tool_responses.extend(function_responses)
                tool_done_ev.set()

            async def receive(self):
                yield _mk_server_msg(in_text=user_cmd)
                yield _mk_server_msg(tool_calls=[fc])
                await asyncio.wait_for(tool_done_ev.wait(), timeout=2.0)
                for idx, chunk in enumerate(reply_chunks):
                    yield _mk_server_msg(
                        model_audio=_tone_pcm16(n_samples=320),
                        out_text=chunk,
                        turn_complete=(idx == len(reply_chunks) - 1),
                    )
                bridge.running = False

        await bridge._receive_loop(_ToolSession(), asyncio.Lock())
        return [e for e in bus.by_topic("agent.skydive_bar") if e.get("action") == "text"]

    try:
        # 1) Silent-exec tool (open_or_focus_app, ok=True, verified=True) + boilerplate "Listo." -> QUIET (0 PCM, 0 pill!)
        bar_texts_1 = await _run_scenario(
            "Abre Chrome",
            SimpleNamespace(id="c1", name="run_jarvis_tool", args={"tool_name": "open_or_focus_app", "query": "Chrome"}),
            ["Listo", "."],
        )
        assert sent_tool_responses
        assert pcm_enqueued == []
        assert bar_texts_1 == []
        assert bridge._pending_user_speech_since is None

        # 2) Same silent-exec tool + "¡De nada!" -> ALSO QUIET!
        bar_texts_2 = await _run_scenario(
            "Abre Chrome",
            SimpleNamespace(id="c2", name="run_jarvis_tool", args={"tool_name": "open_or_focus_app", "query": "Chrome"}),
            ["¡De ", "nada!"],
        )
        assert pcm_enqueued == []
        assert bar_texts_2 == []

        # 3) Failed silent-exec tool (control_chrome_tabs ok=False) -> ALWAYS displays error reply!
        bar_texts_3 = await _run_scenario(
            "Cierra la de Maps",
            SimpleNamespace(
                id="c3",
                name="run_jarvis_tool",
                args={"tool_name": "control_chrome_tabs", "arguments": {"action": "close", "tab_hint": "Maps"}},
            ),
            ["No encontré la pestaña de Maps."],
        )
        assert len(pcm_enqueued) == 1
        assert any("Maps" in e["text"] for e in bar_texts_3)

        # 4) Substantive finding after tool ("No veo opciones de café en el menú de brunch") -> ALWAYS displays!
        bar_texts_4 = await _run_scenario(
            "Busca café en el menú",
            SimpleNamespace(id="c4", name="run_jarvis_tool", args={"tool_name": "open_or_focus_app", "query": "Chrome"}),
            ["No veo opciones de café ", "en el menú de brunch."],
        )
        assert len(pcm_enqueued) == 2
        assert any("brunch" in e["text"] for e in bar_texts_4)
    finally:
        bridge.stop()


# ---------------------------------------------------------------------------
# 4. Offline Fallback, Typed Composer Immunity & Pending Handoff
# ---------------------------------------------------------------------------


def test_v112_offline_fallback_ignores_passive_utterances_but_runs_compounds_questions_handoffs_and_composer(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    monkeypatch.setattr(wc_mod, "_dispatch_media_vk", lambda _vk: True)

    orch_calls: list[tuple[str, str]] = []
    orch_done = threading.Event()

    class _SpyOrch:
        planner = None

        def stop_all(self, _r: str = "") -> None:
            return None

        def run_mission(self, req: Any) -> Any:
            orch_calls.append((str(req.text), str(req.source)))
            orch_done.set()
            return SimpleNamespace(
                task_id="t_v112",
                status=SimpleNamespace(value="succeeded"),
                response_text=f"OK:{req.text}",
                step_results={},
            )

    rt, bus = _make_stub_runtime(
        tmp_path,
        silent_mode=True,
        passive_listening=True,
        orchestrator=_SpyOrch(),
    )
    bridge = LiveVoiceBridge(rt, model="gemini-live-1")  # type: ignore[arg-type]
    bridge.running = True
    try:
        # 1) All casual/acknowledgment/commentary phrases ignored cleanly in local fallback
        for phrase in (
            "si está todo correcto ahí nomás ya",
            "ahí nomás ya",
            "ya está todo correcto",
            "ok, está bueno",
            "wow, esto está muy interesante",
            "vamos a ir explorando",
            "vamos a ver",
            "gracias",
            "gracias por estas opciones",
            "eso es todo",
        ):
            bus.events.clear()
            res = bridge.handle_local_fallback_transcript(phrase, silence_ms=600.0, now=10.0)
            assert res["ok"] is True, phrase
            assert res["dispatched"] is False, phrase
            assert res["action"] == "ignored_passive_listening", f"{phrase!r} -> {res}"
            assert res["passive_kind"] in ("acknowledgment", "commentary"), phrase
            assert res["state"] == "listening"
            assert [e for e in bus.by_topic("agent.skydive_bar") if e.get("action") == "text"] == [], phrase
        assert orch_calls == []

        # 2) Compound utterance ("Gracias por estas opciones. Cierra todas estas ventanas.") DISPATCHES!
        orch_done.clear()
        res_comp = bridge.handle_local_fallback_transcript(
            "Gracias por estas opciones. Cierra todas estas ventanas.",
            silence_ms=600.0,
            now=20.0,
        )
        assert res_comp["ok"] is True and res_comp["dispatched"] is True
        assert orch_done.wait(timeout=1.5) is True
        assert orch_calls[-1][0] == "Gracias por estas opciones. Cierra todas estas ventanas."

        # 3) Direct questions & real commands DISPATCH!
        for active_utt in (
            "¿Entiendes español?",
            "¿Ya terminaste?",
            "¿De quién es la música?",
            "¿Dónde está Grupos?",
            "Abre Chrome",
            "Minimiza ChatGPT",
            "Vaciar el basurero",
        ):
            orch_done.clear()
            r_act = bridge.handle_local_fallback_transcript(active_utt, silence_ms=600.0, now=30.0)
            assert r_act["ok"] is True and r_act["dispatched"] is True, f"{active_utt!r} -> {r_act}"
            assert orch_done.wait(timeout=1.5) is True, active_utt

        # Instant media command works quietly in passive mode (no chatty "Música pausada." pill!)
        bus.events.clear()
        r_media = bridge.handle_local_fallback_transcript("Para la canción", silence_ms=600.0, now=40.0)
        assert r_media["ok"] is True and r_media["dispatched"] is True
        assert r_media["media_action"] == "play_pause"
        assert [e for e in bus.by_topic("agent.skydive_bar") if e.get("action") == "text"] == []

        # 4) Pending handoff ("Listo", "Confirmar", "Cancelar") processed normally!
        bridge._pending_user_handoff = {
            "blocker_type": "captcha_required",
            "goal": "Amazon",
            "prompt": "Marca la casilla",
            "task_id": "t_cap",
            "created_ts": time.monotonic(),
        }
        r_listo = bridge.handle_local_fallback_transcript("Listo", silence_ms=600.0, now=50.0)
        assert r_listo["ok"] is True and r_listo["dispatched"] is True
        assert r_listo["handoff_decision"] == "resume"
        assert bridge._pending_user_handoff is None

        bridge._pending_user_handoff = {
            "blocker_type": "confirmation_required",
            "goal": "Vaciar el basurero",
            "prompt": "¿Confirmas?",
            "task_id": "t_del",
            "created_ts": time.monotonic(),
        }
        r_conf = bridge.handle_local_fallback_transcript("Confirmar", silence_ms=600.0, now=60.0)
        assert r_conf["ok"] is True and r_conf["dispatched"] is True
        assert r_conf["handoff_decision"] == "resume"
        assert bridge._pending_user_handoff is None

        bridge._pending_user_handoff = {
            "blocker_type": "confirmation_required",
            "goal": "Vaciar el basurero",
            "prompt": "¿Confirmas?",
            "task_id": "t_del2",
            "created_ts": time.monotonic(),
        }
        r_canc = bridge.handle_local_fallback_transcript("Cancelar", silence_ms=600.0, now=70.0)
        assert r_canc["ok"] is True and r_canc["dispatched"] is True
        assert r_canc["handoff_decision"] == "cancel"
        assert bridge._pending_user_handoff is None

        # 5) Typed composer input (`skydive_composer` / `ui`) is NEVER suppressed by passive voice mode!
        for typed_src, typed_txt in (
            ("skydive_composer", "gracias"),
            ("ui", "si está todo correcto ahí nomás ya"),
            ("skydive_composer", "ok, está bueno"),
        ):
            orch_done.clear()
            r_typed = bridge.submit_text_command(typed_txt, source=typed_src)
            assert r_typed["ok"] is True, f"{typed_src}:{typed_txt} -> {r_typed}"
            assert r_typed.get("action") != "ignored_passive_listening"
            assert orch_done.wait(timeout=1.5) is True
            assert orch_calls[-1][0] == typed_txt
    finally:
        bridge.stop()


# ---------------------------------------------------------------------------
# 5. Voice Toggles, Persistence in voice_settings.json, System Directive & Budgets
# ---------------------------------------------------------------------------


def test_v112_voice_toggles_persistence_system_directive_and_strict_live_budgets(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")

    # 1) Voice toggle detection (ON & OFF) without colliding with Skydive silent toggle
    for on_phrase in (
        "activa modo escucha pasiva",
        "modo escucha pasiva",
        "escucha pasiva",
        "solo escucha y no respondas",
        "no respondas a todo",
    ):
        assert detect_passive_listening_voice_toggle(on_phrase) is True, on_phrase

    for off_phrase in (
        "desactiva escucha pasiva",
        "modo conversacional",
        "respóndeme normal",
        "habla normal conmigo",
    ):
        assert detect_passive_listening_voice_toggle(off_phrase) is False, off_phrase

    # "habla normal conmigo" targets passive listening without tripping Skydive silent OFF,
    # whereas standalone "habla normal" still disables Skydive silent mode cleanly.
    assert detect_skydive_silent_voice_toggle("habla normal conmigo") is None
    assert detect_skydive_silent_voice_toggle("habla normal") is False

    # 2) Backwards-compatible load when passive_listening is absent in legacy voice_settings.json
    settings_file = tmp_path / "voice_settings.json"
    settings_file.write_text(json.dumps({"voice_name": "Kore", "skydive_silent_mode": True}), encoding="utf-8")
    vs_legacy = VoiceSubsystem(language="es", prefs_path=settings_file)
    assert vs_legacy.passive_listening is True
    assert vs_legacy.status()["passive_listening"] is True

    # 3) set_passive_listening persists to voice_settings.json & publishes agent.passive_listening
    bus = _EventCollector()
    assert vs_legacy.set_passive_listening(False, event_bus=bus, source="voice") is False
    assert vs_legacy.passive_listening is False
    assert vs_legacy.status()["passive_listening"] is False
    saved = json.loads(settings_file.read_text(encoding="utf-8"))
    assert saved["passive_listening"] is False
    assert bus.by_topic("agent.passive_listening") == [
        {"topic": "agent.passive_listening", "enabled": False, "source": "voice"}
    ]

    # Reload from disk preserves False
    vs_reloaded = VoiceSubsystem(language="es", prefs_path=settings_file)
    assert vs_reloaded.passive_listening is False

    # 4) Runtime voice toggle ON/OFF via local fallback + system instruction directive
    orch_calls: list[str] = []
    orch_done = threading.Event()

    class _ToggleOrch:
        planner = None

        def stop_all(self, _r: str = "") -> None:
            return None

        def run_mission(self, req: Any) -> Any:
            orch_calls.append(str(req.text))
            orch_done.set()
            return SimpleNamespace(
                task_id="t_tog",
                status=SimpleNamespace(value="succeeded"),
                response_text="Respondido.",
                step_results={},
            )

    rt, rt_bus = _make_stub_runtime(tmp_path / "toggle_rt", passive_listening=True, orchestrator=_ToggleOrch())
    bridge = LiveVoiceBridge(rt, model="gemini-live-1")  # type: ignore[arg-type]
    bridge.running = True
    try:
        sys_on = bridge._build_live_system_instruction("Richie")
        assert "[MODO ESCUCHA PASIVA ESTILO SKYDIVE]" in sys_on

        # Voice toggle OFF -> "modo conversacional"
        r_off = bridge.handle_local_fallback_transcript("modo conversacional", silence_ms=600.0, now=1.0)
        assert r_off["ok"] is True and r_off["dispatched"] is True
        assert r_off["passive_listening"] is False
        assert rt.voice.passive_listening is False
        assert any(e.get("enabled") is False for e in rt_bus.by_topic("agent.passive_listening"))

        sys_off = bridge._build_live_system_instruction("Richie")
        assert "[MODO ESCUCHA PASIVA ESTILO SKYDIVE]" not in sys_off

        # While OFF, casual utterance dispatches normally!
        orch_done.clear()
        r_casual_on = bridge.handle_local_fallback_transcript("ok, está bueno", silence_ms=600.0, now=5.0)
        assert r_casual_on["ok"] is True and r_casual_on["dispatched"] is True
        assert orch_done.wait(timeout=1.5) is True
        assert orch_calls == ["ok, está bueno"]

        # Voice toggle back ON -> "modo escucha pasiva"
        r_on = bridge.handle_local_fallback_transcript("modo escucha pasiva", silence_ms=600.0, now=10.0)
        assert r_on["ok"] is True and r_on["dispatched"] is True
        assert r_on["passive_listening"] is True
        assert rt.voice.passive_listening is True

        # Now casual utterance is quietly suppressed again!
        r_casual_off = bridge.handle_local_fallback_transcript("ok, está bueno", silence_ms=600.0, now=15.0)
        assert r_casual_off["ok"] is True and r_casual_off["dispatched"] is False
        assert r_casual_off["action"] == "ignored_passive_listening"
    finally:
        bridge.stop()

    # 5) Strict Live instruction & tool budgets preserved + 0 screenshots saved
    assert len(VOICE_LIVE_COMPACT_INSTRUCTION) <= 3920
    assert len(VOICE_LIVE_COMPACT_INSTRUCTION) * 3 < len(VOICE_SYSTEM_INSTRUCTION)
    assert len(LIVE_FAST_TOOLS) <= 8
    raw_tools = json.dumps(
        [t.model_dump(exclude_none=True) for t in LIVE_FAST_TOOLS],
        ensure_ascii=False,
    )
    assert len(raw_tools.encode("utf-8")) < 3940
    assert list(tmp_path.rglob("*.png")) + list(tmp_path.rglob("*.jpg")) == []
