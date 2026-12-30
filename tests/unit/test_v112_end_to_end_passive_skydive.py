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
from PySide6.QtCore import QEvent, QPointF, Qt
from PySide6.QtGui import QMouseEvent
from PySide6.QtWidgets import QApplication

import jarvis.tools.visual_agent as vis_mod
import jarvis.tools.windows_control as wc_mod
from jarvis.app import build_runtime
from jarvis.core.contracts import RiskLevel, ToolSpec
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


def _mouse_press(pos: QPointF) -> QMouseEvent:
    return QMouseEvent(
        QEvent.Type.MouseButtonPress,
        pos,
        pos,
        Qt.MouseButton.LeftButton,
        Qt.MouseButton.LeftButton,
        Qt.KeyboardModifier.NoModifier,
    )


def _menu_map(menu: Any) -> dict[str, Any]:
    return {a.text(): a for a in menu.actions() if a.text()}


class _SpyOrchestrator:
    def __init__(self) -> None:
        self.planner = None
        self.calls: list[tuple[str, str]] = []
        self.done_event = threading.Event()

    def stop_all(self, _reason: str = "") -> None:
        return None

    def shutdown(self) -> None:
        return None

    def run_mission(self, req: Any) -> Any:
        self.calls.append((str(req.text), str(req.source)))
        self.done_event.set()
        return SimpleNamespace(
            task_id="t_v112_e2e",
            status=SimpleNamespace(value="succeeded"),
            response_text=f"Respondido: {req.text}",
            step_results={},
        )


# ---------------------------------------------------------------------------
# Test 1: Skydive passive listening E2E (LiveVoiceBridge -> EventBus -> SkydiveFloatingBarWidget)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_v112_e2e_passive_listening_suppresses_casual_speech_in_live_and_offline_fallback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """User speaks casual commentary/wrap-ups ('si está todo correcto ahí nomás ya',
    'wow, esto está muy interesante, vamos a explorar') -> LiveVoiceBridge suppresses
    Gemini Live audio & reply pill (0 PCM frames, _reply_card_open == False, bar stays
    calmly in listening, no stall trigger) AND offline fallback returns
    ignored_passive_listening with 0 orchestrator calls."""
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    _app = QApplication.instance() or QApplication([])

    rt = build_runtime(_isolated_repo(tmp_path, "v112_e2e_t1"), offline=True)
    rt.voice.set_skydive_silent_mode(False, event_bus=None, source="test")
    assert rt.voice.passive_listening is True

    spy_orch = _SpyOrchestrator()
    rt.orchestrator = spy_orch

    bar_events: list[dict[str, Any]] = []
    thinking_events: list[dict[str, Any]] = []
    sub_bar = rt.event_bus.subscribe("agent.skydive_bar", lambda _t, p: bar_events.append(dict(p)))
    sub_think = rt.event_bus.subscribe("agent.thinking", lambda _t, p: thinking_events.append(dict(p)))

    bar = SkydiveFloatingBarWidget(rt, backdrop_luminance_probe=lambda: 235.0)
    bridge = LiveVoiceBridge(rt, model="gemini-live-1")
    rt.live_voice = bridge
    bridge.running = True
    pcm_enqueued: list[int] = []
    orig_enqueue = bridge.enqueue_pcm
    monkeypatch.setattr(bridge, "enqueue_pcm", lambda data: pcm_enqueued.append(len(data)) or orig_enqueue(data))

    casual_phrases = (
        "si está todo correcto ahí nomás ya",
        "wow, esto está muy interesante, vamos a explorar",
    )
    try:
        rt.event_bus.publish("agent.skydive_mode", {"enabled": True, "user_initiated": True})
        bar.process_pending_events(now=1.0)
        assert bar.isVisible() is True
        assert bar.live_state == "listening"
        assert bar._reply_card_open is False
        assert bar.passive_listening_enabled is True
        bar_events.clear()
        thinking_events.clear()

        class _PassiveLiveSession:
            async def receive(self):
                for phrase in casual_phrases:
                    yield _mk_server_msg(in_text=phrase)
                    assert bridge._pending_user_speech_since is None, phrase
                    assert bridge._first_unanswered_speech_ts is None, phrase
                    yield _mk_server_msg(top_interaction_status="INTERACTION_STATUS_IN_PROGRESS")
                    yield _mk_server_msg(
                        model_audio=_tone_pcm16(n_samples=480),
                        out_text="¡Perfecto! Aquí sigo atenta por si necesitas algo más.",
                        turn_complete=True,
                    )
                bridge.running = False

        await bridge._receive_loop(_PassiveLiveSession(), asyncio.Lock())
        bar.process_pending_events(now=2.0)

        assert pcm_enqueued == []
        assert len(bridge._audio_buf) == 0
        assert [e for e in bar_events if e.get("action") == "text"] == []
        assert {"active": True} not in thinking_events
        assert bar._reply_card_open is False
        assert bar.reply_card_visible is False
        assert bar.live_state == "listening"
        assert bridge.voice_control_state == "listening"
        assert bridge._pending_user_speech_since is None
        assert bridge._first_unanswered_speech_ts is None

        # Local offline fallback also stays strictly silent with 0 orchestrator calls
        bridge.running = True
        for idx, phrase in enumerate(casual_phrases):
            bar_events.clear()
            res = bridge.handle_local_fallback_transcript(phrase, silence_ms=600.0, now=10.0 + idx * 5.0)
            bar.process_pending_events(now=11.0 + idx * 5.0)
            assert res["ok"] is True, phrase
            assert res["dispatched"] is False, phrase
            assert res["action"] == "ignored_passive_listening", f"{phrase!r} -> {res}"
            assert res["state"] == "listening"
            assert bar._reply_card_open is False
            assert bar.live_state == "listening"
            assert [e for e in bar_events if e.get("action") == "text"] == []

        assert spy_orch.calls == []
    finally:
        rt.event_bus.unsubscribe(sub_bar)
        rt.event_bus.unsubscribe(sub_think)
        bridge.stop()
        bar.close()
        rt.shutdown()


# ---------------------------------------------------------------------------
# Test 2: Immediate response on questions, commands, compounds, handoffs & typed composer
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_v112_e2e_responds_immediately_to_questions_compounds_handoffs_and_typed_composer(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Direct questions ('¿Entiendes español?', '¿Ya terminaste?') stream into the
    Skydive pill with the solid ● cursor dot and close cleanly; compound utterances
    ('Gracias por estas opciones. Cierra todas estas ventanas.'), active handoffs
    ('Confirmar' / 'Listo' / 'Cancelar'), and typed 'Talk or type' composer input
    (source='skydive_composer') are NEVER suppressed."""
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    _app = QApplication.instance() or QApplication([])

    rt = build_runtime(_isolated_repo(tmp_path, "v112_e2e_t2"), offline=True)
    rt.voice.set_skydive_silent_mode(False, event_bus=None, source="test")
    assert rt.voice.passive_listening is True

    spy_orch = _SpyOrchestrator()
    rt.orchestrator = spy_orch

    bar = SkydiveFloatingBarWidget(rt, backdrop_luminance_probe=lambda: 238.0)
    bridge = LiveVoiceBridge(rt, model="gemini-live-1")
    rt.live_voice = bridge
    pcm_enqueued: list[int] = []
    monkeypatch.setattr(bridge, "enqueue_pcm", lambda data: pcm_enqueued.append(len(data)))

    try:
        rt.event_bus.publish("agent.skydive_mode", {"enabled": True, "user_initiated": True})
        bar.process_pending_events(now=1.0)

        # 1) Direct question: "¿Entiendes español?" -> streams "Sí, entiendo español." with ● dot and closes cleanly
        stream_snaps: list[dict[str, Any]] = []
        bridge.running = True

        class _SpanishQuestionSession:
            async def receive(self):
                yield _mk_server_msg(in_text="¿Entiendes español?")
                assert bridge._pending_user_speech_since is not None
                yield _mk_server_msg(model_audio=_tone_pcm16(), out_text="Sí, ")
                bar.process_pending_events(now=1.2)
                stream_snaps.append(
                    {
                        "open": bar._reply_card_open,
                        "streaming": bar.streaming_reply_active,
                        "dot": bar.streaming_cursor_dot_visible,
                        "display": bar.live_stream_pill_text_with_cursor(),
                    }
                )
                yield _mk_server_msg(model_audio=_tone_pcm16(), out_text="entiendo español.")
                bar.process_pending_events(now=1.3)
                stream_snaps.append(
                    {
                        "open": bar._reply_card_open,
                        "streaming": bar.streaming_reply_active,
                        "dot": bar.streaming_cursor_dot_visible,
                        "display": bar.live_stream_pill_text_with_cursor(),
                    }
                )
                yield _mk_server_msg(turn_complete=True)
                bridge.running = False

        await bridge._receive_loop(_SpanishQuestionSession(), asyncio.Lock())
        bar.process_pending_events(now=1.4)

        assert len(pcm_enqueued) == 2
        assert stream_snaps[0] == {"open": True, "streaming": True, "dot": True, "display": "Sí, ●"}
        assert stream_snaps[1] == {
            "open": True,
            "streaming": True,
            "dot": True,
            "display": "Sí, entiendo español. ●",
        }
        assert bar._reply_card_open is True
        assert bar.streaming_reply_active is False
        assert bar.streaming_cursor_dot_visible is False
        assert bar.reply_text == "Sí, entiendo español."
        assert bar.live_stream_pill_text_with_cursor() == "Sí, entiendo español."

        # Pill auto-closes cleanly once its TTL expires
        assert bar.expire_reply_if_needed(now=1.4 + bar.STREAMING_RESPONSE_TTL_S + 1.0) is True
        assert bar._reply_card_open is False
        assert bar.reply_card_visible is False
        assert bar.live_state == "listening"

        # 2) Direct question without punctuation & with punctuation ("¿Ya terminaste?") -> NOT suppressed
        pcm_enqueued.clear()
        bridge.running = True

        class _DoneQuestionSession:
            async def receive(self):
                yield _mk_server_msg(in_text="¿Ya terminaste?")
                yield _mk_server_msg(model_audio=_tone_pcm16(), out_text="Sí, ya terminé.", turn_complete=True)
                bridge.running = False

        await bridge._receive_loop(_DoneQuestionSession(), asyncio.Lock())
        bar.process_pending_events(now=25.0)
        assert len(pcm_enqueued) == 1
        assert bar._reply_card_open is True
        assert bar.reply_text == "Sí, ya terminé."
        bar.hide_reply_card()

        # 3) Compound utterance ("Gracias por estas opciones. Cierra todas estas ventanas.") -> NOT suppressed
        pcm_enqueued.clear()
        bridge.running = True

        class _CompoundSession:
            async def receive(self):
                yield _mk_server_msg(in_text="Gracias por estas opciones.")
                yield _mk_server_msg(in_text=" Cierra todas estas ventanas.")
                assert bridge._pending_user_speech_since is not None
                yield _mk_server_msg(
                    model_audio=_tone_pcm16(),
                    out_text="Cerrando esas ventanas ahora.",
                    turn_complete=True,
                )
                bridge.running = False

        await bridge._receive_loop(_CompoundSession(), asyncio.Lock())
        bar.process_pending_events(now=26.0)
        assert len(pcm_enqueued) == 1
        assert bar._reply_card_open is True
        assert bar.reply_text == "Cerrando esas ventanas ahora."
        bar.hide_reply_card()

        # Also verified through local offline fallback
        bridge.running = True
        spy_orch.done_event.clear()
        res_comp = bridge.handle_local_fallback_transcript(
            "Gracias por estas opciones. Cierra todas estas ventanas.",
            silence_ms=600.0,
            now=30.0,
        )
        assert res_comp["ok"] is True and res_comp["dispatched"] is True
        assert spy_orch.done_event.wait(timeout=1.5) is True
        assert spy_orch.calls[-1][0] == "Gracias por estas opciones. Cierra todas estas ventanas."

        # 4) Pending handoff ("Confirmar" / "Listo" / "Cancelar") -> NOT suppressed in Live OR local fallback
        pcm_enqueued.clear()
        bridge.running = True
        bridge._pending_user_handoff = {
            "blocker_type": "confirmation_required",
            "goal": "Vaciar el basurero",
            "prompt": "¿Confirmas vaciar el basurero?",
            "task_id": "t_live_confirm",
            "created_ts": time.monotonic(),
        }

        class _HandoffConfirmLiveSession:
            async def receive(self):
                yield _mk_server_msg(in_text="Confirmar")
                yield _mk_server_msg(
                    model_audio=_tone_pcm16(),
                    out_text="Confirmado, vaciando el basurero.",
                    turn_complete=True,
                )
                bridge.running = False

        await bridge._receive_loop(_HandoffConfirmLiveSession(), asyncio.Lock())
        bar.process_pending_events(now=32.0)
        assert bridge._pending_user_handoff is None
        assert len(pcm_enqueued) == 1
        assert bar.reply_text == "Confirmado, vaciando el basurero."
        bar.hide_reply_card()

        bridge.running = True
        for idx, (phrase, blocker_type, expected_decision) in enumerate(
            (
                ("Confirmar", "confirmation_required", "resume"),
                ("Listo", "captcha_required", "resume"),
                ("Cancelar", "confirmation_required", "cancel"),
            )
        ):
            bridge._pending_user_handoff = {
                "blocker_type": blocker_type,
                "goal": f"Handoff {phrase}",
                "prompt": "¿Confirmas?" if blocker_type == "confirmation_required" else "Marca la casilla",
                "task_id": f"t_{phrase.lower()}",
                "created_ts": time.monotonic(),
            }
            r_ho = bridge.handle_local_fallback_transcript(phrase, silence_ms=600.0, now=40.0 + idx * 5.0)
            assert r_ho["ok"] is True and r_ho["dispatched"] is True, f"{phrase} -> {r_ho}"
            assert r_ho["handoff_decision"] == expected_decision
            assert bridge._pending_user_handoff is None

        # 5) Typed text in "Talk or type" composer (source="skydive_composer") -> NEVER suppressed
        for casual_typed in ("si está todo correcto ahí nomás ya", "gracias", "ok, está bueno"):
            spy_orch.done_event.clear()
            r_typed = bridge.submit_text_command(casual_typed, source="skydive_composer")
            assert r_typed["ok"] is True, f"{casual_typed!r} -> {r_typed}"
            assert r_typed.get("action") != "ignored_passive_listening"
            assert spy_orch.done_event.wait(timeout=1.5) is True
            assert spy_orch.calls[-1][0] == casual_typed

        # Also exercise the actual SkydiveFloatingBarWidget inline composer submission path
        submitted_from_bar: list[tuple[str, str]] = []
        bar._on_submit_text = lambda txt: submitted_from_bar.append(
            (txt, str(bridge.submit_text_command(txt, source="skydive_composer").get("ok")))
        )
        spy_orch.done_event.clear()
        bar.inline_input.setText("wow, esto está muy interesante")
        bar._handle_inline_submit()
        assert submitted_from_bar == [("wow, esto está muy interesante", "True")]
        assert spy_orch.done_event.wait(timeout=1.5) is True
        assert spy_orch.calls[-1][0] == "wow, esto está muy interesante"
    finally:
        bridge.stop()
        bar.close()
        rt.shutdown()


# ---------------------------------------------------------------------------
# Test 3: Quiet post-action execution vs honest findings & errors
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_v112_e2e_quiet_post_action_suppresses_boilerplate_but_always_shows_findings_and_errors(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """After silent-ok manage_window / control_chrome_tabs / send_media_key, trivial
    'Listo.' / '¡De nada!' boilerplate is suppressed in passive mode (0 PCM, no reply
    pill), whereas honest findings ('No veo opciones de café en el menú de brunch')
    and ok=False errors ALWAYS appear on screen."""
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    _app = QApplication.instance() or QApplication([])

    rt = build_runtime(_isolated_repo(tmp_path, "v112_e2e_t3"), offline=True)
    rt.voice.set_skydive_silent_mode(False, event_bus=None, source="test")
    assert rt.voice.passive_listening is True

    tool_outcomes: dict[str, dict[str, Any]] = {
        "manage_window": {"ok": True, "verified": True, "action": "minimize", "window": "ChatGPT"},
        "control_chrome_tabs": {"ok": True, "verified": True, "action": "close", "closed": True, "tab": "Maps"},
        "control_laptop_system": {"ok": True, "verified": True, "action": "media_play_pause"},
    }

    reg = InMemoryToolRegistry()
    for tname in ("manage_window", "control_chrome_tabs", "control_laptop_system"):
        reg.register(
            ToolSpec(name=tname, description=f"Stub {tname}", risk_level=RiskLevel.R0, parameters_schema={}),
            lambda _args, _n=tname: dict(tool_outcomes[_n]),
        )

    class _StubExecutor:
        def execute_step(self, *, tool_name: str, arguments: dict[str, Any], **_kw: Any) -> tuple[Any, None, None]:
            out = dict(tool_outcomes.get(tool_name, {"ok": True, "verified": True}))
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

    rt.registry = reg
    rt.executor = _StubExecutor()

    media_vk_calls: list[str] = []
    monkeypatch.setattr(
        wc_mod,
        "send_media_key",
        lambda action, dry_run=False: (
            media_vk_calls.append(str(action))
            or {"ok": True, "verified": True, "action": str(action), "summary_es": "Música pausada."}
        ),
    )

    bar = SkydiveFloatingBarWidget(rt, backdrop_luminance_probe=lambda: 238.0)
    bridge = LiveVoiceBridge(rt, model="gemini-live-1")
    rt.live_voice = bridge
    pcm_enqueued: list[int] = []
    monkeypatch.setattr(bridge, "enqueue_pcm", lambda data: pcm_enqueued.append(len(data)))
    monkeypatch.setattr(bridge, "_push_fresh_screen_frame_now", lambda *_a, **_kw: asyncio.sleep(0))

    async def _run_tool_turn(user_cmd: str, fc: Any, reply_chunks: list[str], *, ts_now: float) -> list[Any]:
        pcm_enqueued.clear()
        sent_resps: list[Any] = []
        done_ev = asyncio.Event()
        bridge.running = True

        class _ToolTurnSession:
            async def send_tool_response(self, *, function_responses: list[Any]) -> None:
                sent_resps.extend(function_responses)
                done_ev.set()

            async def receive(self):
                yield _mk_server_msg(in_text=user_cmd)
                yield _mk_server_msg(tool_calls=[fc])
                await asyncio.wait_for(done_ev.wait(), timeout=2.0)
                for idx, chunk in enumerate(reply_chunks):
                    yield _mk_server_msg(
                        model_audio=_tone_pcm16(n_samples=320),
                        out_text=chunk,
                        turn_complete=(idx == len(reply_chunks) - 1),
                    )
                bridge.running = False

        await bridge._receive_loop(_ToolTurnSession(), asyncio.Lock())
        bar.process_pending_events(now=ts_now)
        return sent_resps

    try:
        rt.event_bus.publish("agent.skydive_mode", {"enabled": True, "user_initiated": True})
        bar.process_pending_events(now=1.0)

        # 1) Silent-ok manage_window + "Listo." -> completely quiet (0 PCM, no reply pill)
        resps_win = await _run_tool_turn(
            "Minimiza ChatGPT",
            SimpleNamespace(id="mw1", name="manage_window", args={"action": "minimize", "title_hint": "ChatGPT"}),
            ["Listo", "."],
            ts_now=2.0,
        )
        assert resps_win
        assert pcm_enqueued == []
        assert bar._reply_card_open is False
        assert bar.live_state == "listening"

        # 2) Silent-ok control_chrome_tabs + "¡De nada!" -> completely quiet (0 PCM, no reply pill)
        resps_tab = await _run_tool_turn(
            "Cierra la pestaña de Maps",
            SimpleNamespace(
                id="ct1",
                name="run_jarvis_tool",
                args={"tool_name": "control_chrome_tabs", "arguments": {"action": "close", "tab_hint": "Maps"}},
            ),
            ["¡De ", "nada!"],
            ts_now=3.0,
        )
        assert resps_tab
        assert pcm_enqueued == []
        assert bar._reply_card_open is False
        assert bar.live_state == "listening"

        # 3) Silent-ok send_media_key (both via control_laptop_system tool AND instant voice command) -> quiet!
        resps_med = await _run_tool_turn(
            "Pausa el reproductor",
            SimpleNamespace(id="med1", name="control_laptop_system", args={"action": "media_play_pause"}),
            ["Listo."],
            ts_now=4.0,
        )
        assert resps_med
        assert "play_pause" in media_vk_calls
        assert pcm_enqueued == []
        assert bar._reply_card_open is False

        bridge.running = True
        r_media = bridge.handle_local_fallback_transcript("Para la canción", silence_ms=600.0, now=5.0)
        bar.process_pending_events(now=5.1)
        assert r_media["ok"] is True and r_media["media_action"] == "play_pause"
        assert bar._reply_card_open is False

        # 4) Honest finding after tool -> ALWAYS appears on screen and plays audio!
        resps_find = await _run_tool_turn(
            "Busca café en el menú de brunch",
            SimpleNamespace(id="mw2", name="manage_window", args={"action": "focus", "title_hint": "Chrome"}),
            ["No veo opciones de café ", "en el menú de brunch."],
            ts_now=6.0,
        )
        assert resps_find
        assert len(pcm_enqueued) == 2
        assert bar._reply_card_open is True
        assert bar.reply_text == "No veo opciones de café en el menú de brunch."
        bar.hide_reply_card()

        # 5) Tool failure (ok=False) -> ALWAYS appears on screen and plays audio!
        tool_outcomes["control_chrome_tabs"] = {
            "ok": False,
            "verified": False,
            "closed": False,
            "error": "tab_not_found",
        }
        resps_err = await _run_tool_turn(
            "Cierra la pestaña de Maps",
            SimpleNamespace(
                id="ct_err",
                name="run_jarvis_tool",
                args={"tool_name": "control_chrome_tabs", "arguments": {"action": "close", "tab_hint": "Maps"}},
            ),
            ["No encontré la pestaña de Maps para cerrarla."],
            ts_now=7.0,
        )
        assert resps_err
        assert len(pcm_enqueued) == 1
        assert bar._reply_card_open is True
        assert "Maps" in bar.reply_text
    finally:
        bridge.stop()
        bar.close()
        rt.shutdown()


# ---------------------------------------------------------------------------
# Test 4: Voice & UI menu toggle + persistence + STOP/Pause/STOP+close invariants + budgets
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_v112_e2e_voice_and_menu_toggle_persistence_stop_pause_invariants_and_budgets(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Toggle passive listening OFF ('modo conversacional') -> casual remark 'qué interesante'
    now receives a reply; toggle back ON ('modo escucha pasiva') and via SkydiveFloatingBarWidget
    ⋯ menu -> persisted to voice_settings.json & passive suppression active again;
    agent.passive_listening NEVER wakes a dismissed/stopped/paused bar; budgets & 0 screenshots."""
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    _app = QApplication.instance() or QApplication([])
    monkeypatch.setattr(vis_mod, "trigger_visual_safety_stop", lambda **_kw: None)
    monkeypatch.setattr(vis_mod, "trigger_visual_pause", lambda **_kw: None)
    monkeypatch.setattr(wc_mod, "release_all_held_inputs", lambda: {"ok": True}, raising=False)

    repo = _isolated_repo(tmp_path, "v112_e2e_t4")
    rt = build_runtime(repo, offline=True)
    rt.config.offline_only = False
    rt.router.offline_only = False
    rt.capture.screen_enabled = True
    rt.screen_consent.grant()
    rt.voice.set_skydive_silent_mode(False, event_bus=None, source="test")

    spy_orch = _SpyOrchestrator()
    rt.orchestrator = spy_orch

    bar = SkydiveFloatingBarWidget(rt, backdrop_luminance_probe=lambda: 238.0)
    bridge = LiveVoiceBridge(rt, model="gemini-live-1")
    rt.live_voice = bridge
    pcm_enqueued: list[int] = []
    monkeypatch.setattr(bridge, "enqueue_pcm", lambda data: pcm_enqueued.append(len(data)))

    settings_path = rt.voice._prefs_path
    assert settings_path is not None

    async def _speak_casual_remark_live(ts_now: float) -> None:
        pcm_enqueued.clear()
        bridge.running = True

        class _CasualSession:
            async def receive(self):
                yield _mk_server_msg(in_text="qué interesante")
                yield _mk_server_msg(
                    model_audio=_tone_pcm16(n_samples=480),
                    out_text="¡Sí, está bastante interesante!",
                    turn_complete=True,
                )
                bridge.running = False

        await bridge._receive_loop(_CasualSession(), asyncio.Lock())
        bar.process_pending_events(now=ts_now)

    try:
        rt.event_bus.publish("agent.skydive_mode", {"enabled": True, "user_initiated": True})
        bar.process_pending_events(now=1.0)
        assert bar.passive_listening_enabled is True
        assert rt.voice.passive_listening is True

        # Initial ⋯ menu preserves v108 zero-submenu contract + 344x44 compact bar
        assert (bar.width(), bar.height()) == (344, 44)
        init_menu = bar.build_context_menu()
        assert all(a.menu() is None for a in init_menu.actions())
        assert "Desactivar escucha pasiva" in _menu_map(init_menu)

        # 1) Voice toggle OFF ("modo conversacional") via local fallback -> persisted & synced to bar
        bridge.running = True
        r_off = bridge.handle_local_fallback_transcript("modo conversacional", silence_ms=600.0, now=2.0)
        bar.process_pending_events(now=2.1)
        assert r_off["ok"] is True and r_off["passive_listening"] is False
        assert rt.voice.passive_listening is False
        assert bar.passive_listening_enabled is False
        assert "Activar escucha pasiva" in _menu_map(bar.build_context_menu())
        assert json.loads(settings_path.read_text(encoding="utf-8"))["passive_listening"] is False

        # Reloading VoiceSubsystem from isolated tmp_path preserves False
        reloaded_off = VoiceSubsystem(language="es", prefs_path=settings_path)
        assert reloaded_off.passive_listening is False

        # With passive OFF, casual remark "qué interesante" receives a reply in BOTH Live & offline fallback!
        await _speak_casual_remark_live(ts_now=3.0)
        assert len(pcm_enqueued) == 1
        assert bar._reply_card_open is True
        assert bar.reply_text == "¡Sí, está bastante interesante!"
        bar.hide_reply_card()

        bridge.running = True
        spy_orch.done_event.clear()
        fb_reply_published = threading.Event()

        def _on_bar_ev(_t: str, payload: dict[str, Any]) -> None:
            if payload.get("action") == "text" and "qué interesante" in str(payload.get("text") or ""):
                fb_reply_published.set()

        sub_fb = rt.event_bus.subscribe("agent.skydive_bar", _on_bar_ev)
        try:
            r_fb_on = bridge.handle_local_fallback_transcript("qué interesante", silence_ms=600.0, now=4.0)
            assert r_fb_on["ok"] is True and r_fb_on["dispatched"] is True
            assert spy_orch.done_event.wait(timeout=1.5) is True
            assert spy_orch.calls[-1][0] == "qué interesante"
            fb_reply_published.wait(timeout=1.0)
        finally:
            rt.event_bus.unsubscribe(sub_fb)
        bar.process_pending_events(now=5.0)
        bar.hide_reply_card()

        # 2) Voice toggle back ON ("modo escucha pasiva") -> persisted & suppresses "qué interesante" again
        r_on = bridge.handle_local_fallback_transcript("modo escucha pasiva", silence_ms=600.0, now=8.0)
        bar.process_pending_events(now=8.1)
        assert r_on["ok"] is True and r_on["passive_listening"] is True
        assert rt.voice.passive_listening is True
        assert bar.passive_listening_enabled is True
        assert "Desactivar escucha pasiva" in _menu_map(bar.build_context_menu())
        assert json.loads(settings_path.read_text(encoding="utf-8"))["passive_listening"] is True

        await _speak_casual_remark_live(ts_now=9.0)
        assert pcm_enqueued == []
        assert bar._reply_card_open is False

        # 3) Toggle OFF and back ON via SkydiveFloatingBarWidget ⋯ menu
        _menu_map(bar.build_context_menu())["Desactivar escucha pasiva"].trigger()
        bar.process_pending_events(now=10.0)
        assert bar.passive_listening_enabled is False
        assert rt.voice.passive_listening is False
        assert json.loads(settings_path.read_text(encoding="utf-8"))["passive_listening"] is False

        await _speak_casual_remark_live(ts_now=11.0)
        assert len(pcm_enqueued) == 1
        assert bar._reply_card_open is True
        bar.hide_reply_card()

        _menu_map(bar.build_context_menu())["Activar escucha pasiva"].trigger()
        bar.process_pending_events(now=12.0)
        assert bar.passive_listening_enabled is True
        assert rt.voice.passive_listening is True
        assert json.loads(settings_path.read_text(encoding="utf-8"))["passive_listening"] is True

        await _speak_casual_remark_live(ts_now=13.0)
        assert pcm_enqueued == []
        assert bar._reply_card_open is False

        # Reloading VoiceSubsystem from isolated tmp_path preserves True
        reloaded_on = VoiceSubsystem(language="es", prefs_path=settings_path)
        assert reloaded_on.passive_listening is True

        # 4) agent.passive_listening NEVER wakes a paused, stopped, dismissed, or STOP+close bar
        bar._toggle_pause_task_action()
        assert bar.live_state == "paused"
        assert bridge.voice_control_state == "paused"
        bridge.set_passive_listening(False, source="voice")
        bar.process_pending_events(now=14.0)
        assert bar.passive_listening_enabled is False
        assert bar.live_state == "paused"
        assert bridge.voice_control_state == "paused"
        assert bar._reply_card_open is False

        # STOP -> agent.passive_listening keeps bar strictly stopped & Screen AI revoked
        bar.mousePressEvent(_mouse_press(bar._stop_btn_rect.center()))
        assert bar.live_state == "stopped"
        assert bridge.voice_control_state == "stopped"
        assert rt.screen_consent.is_active() is False
        assert rt.capture.screen_enabled is False
        bridge.set_passive_listening(True, source="voice")
        bar.process_pending_events(now=15.0)
        assert bar.passive_listening_enabled is True
        assert bar.live_state == "stopped"
        assert bridge.voice_control_state == "stopped"
        assert rt.screen_consent.is_active() is False
        assert rt.capture.screen_enabled is False
        assert bar._reply_card_open is False

        # STOP + close -> agent.passive_listening NEVER reopens dismissed stopped bar
        bar.mousePressEvent(_mouse_press(bar._close_btn_rect.center()))
        assert bar.isVisible() is False
        assert bar.is_user_dismissed is True
        assert bar.is_stopped_dismissed is True
        rt.event_bus.publish(
            "agent.passive_listening",
            {"enabled": False, "source": "voice", "user_initiated": True, "force_show": True},
        )
        bar.process_pending_events(now=16.0)
        assert bar.passive_listening_enabled is False
        assert bar.isVisible() is False
        assert bar.is_user_dismissed is True
        assert bar.is_stopped_dismissed is True
        assert bar.live_state == "stopped"
        assert bar._reply_card_open is False
        assert rt.screen_consent.is_active() is False
        assert rt.capture.screen_enabled is False

        # 5) Live budgets & zero screenshots saved in isolated tmp_path
        assert len(VOICE_LIVE_COMPACT_INSTRUCTION) <= 3920
        assert len(VOICE_LIVE_COMPACT_INSTRUCTION) * 3 < len(VOICE_SYSTEM_INSTRUCTION)
        assert len(LIVE_FAST_TOOLS) <= 8
        raw_tools = json.dumps(
            [t.model_dump(exclude_none=True) for t in LIVE_FAST_TOOLS],
            ensure_ascii=False,
        )
        assert len(raw_tools.encode("utf-8")) < 3940
        assert list(tmp_path.rglob("*.png")) + list(tmp_path.rglob("*.jpg")) == []
    finally:
        vis_mod.clear_visual_safety_stop()
        vis_mod.clear_visual_pause()
        bridge.stop()
        bar.close()
        rt.shutdown()
