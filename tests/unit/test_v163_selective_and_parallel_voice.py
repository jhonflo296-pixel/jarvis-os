"""Unit tests for v163: selective turn claiming, illustrative-example guard & speculative search consumption."""

from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace
from typing import Any

import pytest

from jarvis.core.state import BoundedEventBus
from jarvis.tools import visual_agent as va
from jarvis.voice.audio import VoiceSubsystem
from jarvis.voice.live_session import (
    LiveVoiceBridge,
    _classify_speculative_mid_speech_action,
    classify_passive_utterance,
    is_illustrative_example_utterance,
)


def _mk_msg(
    *,
    in_text: str | None = None,
    turn_complete: bool = False,
    interrupted: bool = False,
) -> Any:
    sc = SimpleNamespace(
        interrupted=interrupted,
        model_turn=None,
        input_transcription=SimpleNamespace(text=in_text) if in_text is not None else None,
        output_transcription=None,
        turn_complete=turn_complete,
        interaction_status=None,
    )
    return SimpleNamespace(
        interaction_status=None,
        session_resumption_update=None,
        go_away=None,
        server_content=sc,
        tool_call=None,
    )


def _make_bridge(tmp_path, *, passive_listening: bool = True) -> LiveVoiceBridge:
    voice = VoiceSubsystem(
        language="es",
        prefs_path=tmp_path / "voice_settings.json",
        skydive_silent_mode=False,
        passive_listening=passive_listening,
    )
    rt = SimpleNamespace(
        data_dir=tmp_path,
        config=SimpleNamespace(data_dir=tmp_path),
        event_bus=BoundedEventBus(),
        voice=voice,
        capture=SimpleNamespace(screen_enabled=True, is_window_excluded=lambda _t: False),
        registry=None,
        orchestrator=SimpleNamespace(planner=None, stop_all=lambda _r="": None),
        store=None,
        logger=None,
        secrets=SimpleNamespace(get_secret=lambda _k: ""),
    )
    bridge = LiveVoiceBridge(rt, model="synthetic")
    bridge.running = True
    return bridge


async def _feed(bridge: LiveVoiceBridge, messages: list[Any]) -> None:
    async def _recv():
        for m in messages:
            yield m
        bridge.running = False

    bridge.running = True
    await bridge._receive_loop(SimpleNamespace(receive=_recv), asyncio.Lock())


@pytest.mark.parametrize(
    "phrase",
    [
        "por ejemplo, abre Gmail",
        "Por ejemplo abre Paint",
        "supongamos que borras todo",
        "suponiendo que abras Chrome",
        "si yo dijera abre Paint",
        "si alguien dijera abre Gmail",
        "si te dijera que abras el navegador",
        "ejemplo: abre Chrome",
        "imaginemos que eliminas este archivo",
        "hipotéticamente, borra todo",
        "solo estoy dando un ejemplo, abre Gmail",
        "no te estoy pidiendo que abras Chrome",
        "for example, open Gmail",
        "for instance, delete everything",
        "suppose you open Paint",
        "let's say open Chrome",
        "if I said open Paint",
        "e.g. open Drive",
    ],
)
def test_v163_illustrative_example_guard_blocks_examples(phrase: str) -> None:
    assert is_illustrative_example_utterance(phrase) is True
    cls_passive = classify_passive_utterance(phrase, op_active=True, passive_mode=True)
    assert cls_passive["should_respond"] is False
    assert cls_passive["kind"] == "example"
    # Active mode keeps its v112 contract (active_mode)
    cls_active = classify_passive_utterance(phrase, op_active=False, passive_mode=False)
    assert cls_active["kind"] == "active_mode"
    # Speculative mid-speech action must NEVER trigger on examples
    assert _classify_speculative_mid_speech_action(phrase) is None


@pytest.mark.parametrize(
    "phrase",
    [
        "abre Gmail",
        "abre Paint y dibuja un reloj",
        "abre Chrome y busca ejemplos de Python",
        "dame un ejemplo de contrato",
        "explícame con un ejemplo cómo funciona esto",
        "no, mejor abre Paint",
        "Para",
        "investiga sobre energías renovables en",
    ],
)
def test_v163_illustrative_example_guard_allows_real_commands_and_requests(phrase: str) -> None:
    assert is_illustrative_example_utterance(phrase) is False
    if phrase != "dame un ejemplo de contrato":
        assert classify_passive_utterance(phrase, op_active=False, passive_mode=True)["should_respond"] is True


@pytest.mark.asyncio
async def test_v163_passive_example_side_question_and_silence_do_not_cancel_active_turn(
    tmp_path,
    monkeypatch,
) -> None:
    bridge = _make_bridge(tmp_path, passive_listening=True)
    speculative_calls: list[dict[str, Any]] = []
    monkeypatch.setattr(
        bridge,
        "_launch_speculative_mid_speech_action",
        lambda spec, **_kw: speculative_calls.append(dict(spec)) or True,
    )
    monkeypatch.setattr(bridge, "_handle_silence_turn", lambda **_kw: None)
    try:
        active_turn = bridge._turns.begin(False)
        bridge._visual_op_inflight = True
        bridge._visual_op_started_ts = time.monotonic() - 1.0
        bridge._visual_owner = active_turn
        seq_before = bridge._user_turn_seq

        for benign in (
            "ahí nomás",
            "ok, está bueno",
            "qué bien va esto",
            "por ejemplo, abre Gmail",
            "supongamos que borras todo",
            "si yo dijera abre Paint",
            "for example, open Notepad",
            "por ejemplo, señala Guardar",
            "¿qué hora es?",
            "calla",
        ):
            await _feed(bridge, [_mk_msg(in_text=benign, turn_complete=True)])
            assert not active_turn.cancelled(), f"{benign!r} cancelled active desktop turn"
            assert active_turn.guide is False, f"{benign!r} mutated active turn guide flag"
            assert bridge._user_turn_seq == seq_before, f"{benign!r} bumped _user_turn_seq"

        assert speculative_calls == []
    finally:
        bridge.stop()


@pytest.mark.asyncio
async def test_v163_structured_edit_not_aborted_by_chatter_or_example(tmp_path, monkeypatch) -> None:
    bridge = _make_bridge(tmp_path, passive_listening=True)
    gen_claims = 0

    def _spy_claim():
        nonlocal gen_claims
        gen_claims += 1
        return gen_claims

    monkeypatch.setattr(va, "_claim_visual_op_generation", _spy_claim)
    try:
        active_turn = bridge._turns.begin(False)
        bridge._structured_edit_active = True
        seq_before = bridge._user_turn_seq
        await _feed(
            bridge,
            [
                _mk_msg(in_text="mm, qué interesante", turn_complete=True),
                _mk_msg(in_text="por ejemplo, abre Gmail", turn_complete=True),
            ],
        )
        assert gen_claims == 0
        assert not active_turn.cancelled()
        assert bridge._user_turn_seq == seq_before

        # An actual command still takes priority and claims the turn
        await _feed(bridge, [_mk_msg(in_text="Abre Chrome", turn_complete=True)])
        assert gen_claims == 1
        assert active_turn.cancelled()
        assert bridge._user_turn_seq == seq_before + 1
    finally:
        bridge.stop()


@pytest.mark.asyncio
async def test_v163_actionable_command_redirect_stop_and_compound_turns(tmp_path, monkeypatch) -> None:
    bridge = _make_bridge(tmp_path, passive_listening=True)
    redirects: list[str] = []
    monkeypatch.setattr(
        bridge,
        "_trigger_visual_redirect",
        lambda *, redirect_text, source="voice": redirects.append(redirect_text),
    )
    try:
        # 1) Compound chunked utterance: chunk 1 passive keeps turn alive, chunk 2 command claims
        t1 = bridge._turns.begin(False)
        bridge._visual_op_inflight = True
        bridge._visual_owner = t1
        seq1 = bridge._user_turn_seq
        await _feed(bridge, [_mk_msg(in_text="Gracias por estas opciones.")])
        assert not t1.cancelled()
        assert bridge._user_turn_seq == seq1
        await _feed(bridge, [_mk_msg(in_text=" Cierra todas estas ventanas.", turn_complete=True)])
        assert t1.cancelled()
        assert bridge._user_turn_seq == seq1 + 1

        # 2) Mid-task redirection claims turn and invokes _trigger_visual_redirect
        redirects.clear()
        t2 = bridge._turns.begin(False)
        bridge._visual_op_inflight = True
        bridge._visual_op_started_ts = time.monotonic() - 1.0
        bridge._visual_owner = t2
        seq2 = bridge._user_turn_seq
        await _feed(bridge, [_mk_msg(in_text="no, pon otro correo", turn_complete=True)])
        assert t2.cancelled()
        assert bridge._user_turn_seq == seq2 + 1
        assert redirects == ["no, pon otro correo"]

        # 3) Urgent STOP immediately stops the active turn
        t3 = bridge._turns.begin(False)
        bridge._visual_op_inflight = True
        bridge._visual_owner = t3
        await _feed(bridge, [_mk_msg(in_text="¡Para!", turn_complete=True)])
        assert t3.cancelled()
        assert bridge.voice_control_state == "stopped"
    finally:
        va.clear_visual_safety_stop()
        bridge.stop()


@pytest.mark.asyncio
async def test_v163_consecutive_questions_when_idle_and_active_mode_example_guard(
    tmp_path,
    monkeypatch,
) -> None:
    # Consecutive questions with NO active desktop op should each claim a turn
    bridge = _make_bridge(tmp_path, passive_listening=True)
    try:
        seq0 = bridge._user_turn_seq
        await _feed(bridge, [_mk_msg(in_text="¿Entiendes español?", turn_complete=True)])
        assert bridge._user_turn_seq == seq0 + 1
        await _feed(bridge, [_mk_msg(in_text="¿Qué hora es?", turn_complete=True)])
        assert bridge._user_turn_seq == seq0 + 2
    finally:
        bridge.stop()

    # In active mode (passive_listening=False), illustrative examples STILL neither cancel nor speculate
    bridge_act = _make_bridge(tmp_path, passive_listening=False)
    spec_calls: list[dict[str, Any]] = []
    monkeypatch.setattr(
        bridge_act,
        "_launch_speculative_mid_speech_action",
        lambda spec, **_kw: spec_calls.append(dict(spec)) or True,
    )
    try:
        t_act = bridge_act._turns.begin(False)
        bridge_act._visual_op_inflight = True
        bridge_act._visual_owner = t_act
        seq_act = bridge_act._user_turn_seq
        await _feed(bridge_act, [_mk_msg(in_text="por ejemplo, abre Gmail", turn_complete=True)])
        assert not t_act.cancelled()
        assert bridge_act._user_turn_seq == seq_act
        assert spec_calls == []
    finally:
        bridge_act.stop()


@pytest.mark.asyncio
async def test_v163_consume_speculative_search_freshness_matching_and_delegation(
    tmp_path,
    monkeypatch,
) -> None:
    bridge = _make_bridge(tmp_path)
    try:
        now = time.monotonic()
        bridge._last_speculative_search = {
            "query": "energias renovables",
            "result": {"ok": True, "results": [{"title": "Solar"}], "summary": "ok"},
            "ts": now,
        }

        # Mismatching query leaves fresh cache intact
        assert bridge.consume_speculative_search("receta de ceviche") is None
        assert bridge._last_speculative_search is not None

        # Extended matching query consumes result once and marks cache hit
        hit = bridge.consume_speculative_search("energías renovables en perú", max_age_s=15.0)
        assert hit is not None
        assert hit["speculative_cache_hit"] is True
        assert hit["results"] == [{"title": "Solar"}]
        assert bridge._last_speculative_search is None
        assert bridge.consume_speculative_search("energías renovables en perú") is None

        # Stale entry is rejected and cleared
        bridge._last_speculative_search = {
            "query": "clima lima",
            "result": {"ok": True, "results": [{"title": "Viejo"}]},
            "ts": time.monotonic() - 30.0,
        }
        assert bridge.consume_speculative_search("clima lima", max_age_s=15.0) is None
        assert bridge._last_speculative_search is None

        # Error entry is rejected and cleared
        bridge._last_speculative_search = {
            "query": "clima lima",
            "result": {"ok": False, "error": "timeout"},
            "ts": time.monotonic(),
        }
        assert bridge.consume_speculative_search("clima lima") is None
        assert bridge._last_speculative_search is None

        # _dispatch_delegated_tool("web_search", ...) consumes cache before calling executor
        exec_calls: list[tuple[str, dict[str, Any]]] = []

        async def _fake_exec(name: str, args: dict[str, Any], **_kw: Any):
            exec_calls.append((name, dict(args)))
            return SimpleNamespace(ok=True, verified=True, output={"ok": True, "source": "live"}, error=None)

        monkeypatch.setattr(bridge, "_execute_via_executor", _fake_exec)
        bridge._last_speculative_search = {
            "query": "energias renovables",
            "result": {"ok": True, "source": "prefetch"},
            "ts": time.monotonic(),
        }
        out_hit = await bridge._dispatch_delegated_tool("web_search", {"query": "energías renovables"})
        assert out_hit["source"] == "prefetch"
        assert out_hit["speculative_cache_hit"] is True
        assert exec_calls == []

        # Second call misses cache and calls executor
        out_live = await bridge._dispatch_delegated_tool("web_search", {"query": "energías renovables"})
        assert out_live["source"] == "live"
        assert len(exec_calls) == 1
    finally:
        bridge.stop()
