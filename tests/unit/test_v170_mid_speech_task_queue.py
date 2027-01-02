"""Unit tests for v170: mid-speech multi-task queue (#41) and v163 stop/verb polish."""

from __future__ import annotations

import asyncio
import threading
import time
from types import SimpleNamespace
from typing import Any

import pytest

from jarvis.core.state import BoundedEventBus
from jarvis.core.task_queue import MidSpeechTaskQueue, QueuedVoiceTask
from jarvis.tools import visual_agent as va
from jarvis.voice.audio import VoiceSubsystem
from jarvis.voice.live_session import (
    _SKYDIVE_STOP_WORD_RE,
    LiveVoiceBridge,
    classify_passive_utterance,
    is_illustrative_example_utterance,
)


def _mk_msg(
    *,
    in_text: str | None = None,
    turn_complete: bool = False,
) -> Any:
    sc = SimpleNamespace(
        interrupted=False,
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


def test_task_queue_priority_fifo_dedup_cap_cancel_clear() -> None:
    q = MidSpeechTaskQueue(max_size=3)

    t1 = q.enqueue("Calcula 10 + 20", intent="command", priority=0, dedup_window_s=8.0)
    assert isinstance(t1, QueuedVoiceTask)
    assert t1.status == "pending"
    assert t1.created_at > 0.0

    # Normalized duplicate (case, whitespace, punctuation, accents) skipped within window
    assert q.enqueue("  calcula   10 + 20. ", dedup_window_s=8.0) is None
    assert q.enqueue("Investigá energía solar", dedup_window_s=8.0) is not None
    assert q.enqueue("investiga energia solar!", dedup_window_s=8.0) is None

    # Higher priority pops first, then FIFO among equal priorities
    t_hi = q.enqueue("Genera un resumen", priority=5, dedup_window_s=8.0)
    assert t_hi is not None

    # Capacity cap reached (3 items)
    assert q.enqueue("Organiza archivos", dedup_window_s=8.0) is None
    assert len(q) == 3

    pending = q.list_pending()
    assert [t.task_id for t in pending] == [t_hi.task_id, pending[1].task_id, pending[2].task_id]
    assert pending[1].task_id == t1.task_id
    # Snapshot mutation does not corrupt queue
    pending[0].text = "MUTATED"
    assert q.list_pending()[0].text == "Genera un resumen"

    popped = q.pop_next()
    assert popped is not None and popped.task_id == t_hi.task_id
    assert popped.status == "dispatched"

    # Cancel pending item removes it and clears its dedup key so it can be re-queued
    assert q.cancel(t1.task_id) is True
    assert q.cancel(t1.task_id) is False
    assert q.enqueue("Calcula 10 + 20", dedup_window_s=8.0) is not None

    # Clear removes all remaining items and resets dedup history
    removed = q.clear()
    assert removed == 2
    assert len(q) == 0
    assert q.pop_next() is None
    assert q.enqueue("Genera un resumen", dedup_window_s=8.0) is not None


def test_task_queue_dedup_window_expires() -> None:
    q = MidSpeechTaskQueue()
    assert q.enqueue("Calcula 2 + 2", dedup_window_s=0.05) is not None
    assert q.enqueue("calcula 2 + 2", dedup_window_s=0.05) is None
    time.sleep(0.08)
    assert q.enqueue("calcula 2 + 2", dedup_window_s=0.05) is not None


def test_task_queue_thread_safety() -> None:
    q = MidSpeechTaskQueue(max_size=20)
    errors: list[BaseException] = []
    added: list[str] = []
    lock = threading.Lock()

    def _producer(worker_id: int) -> None:
        try:
            for i in range(10):
                t = q.enqueue(f"Calcula tarea {worker_id} numero {i}", priority=i % 3)
                if t is not None:
                    with lock:
                        added.append(t.task_id)
        except BaseException as exc:  # pragma: no cover - defensive
            errors.append(exc)

    threads = [threading.Thread(target=_producer, args=(w,)) for w in range(4)]
    for th in threads:
        th.start()
    for th in threads:
        th.join()

    assert errors == []
    assert len(q) == 20
    assert len(added) == 20
    drained = []
    while (item := q.pop_next()) is not None:
        drained.append(item)
    assert len(drained) == 20
    assert [d.priority for d in drained] == sorted([d.priority for d in drained], reverse=True)


def test_v163_caveats_inverted_exclamation_stop_and_dame_verb() -> None:
    # Leading inverted exclamation matches even when op_active=False
    assert _SKYDIVE_STOP_WORD_RE.match("¡Para!") is not None
    stop_cls = classify_passive_utterance("¡Para!", op_active=False, passive_mode=True)
    assert stop_cls["should_respond"] is True
    assert stop_cls["kind"] == "urgent_control"
    # Prepositional question does NOT falsely trigger stop
    assert _SKYDIVE_STOP_WORD_RE.match("¿para qué?") is None

    # "dame" is now classified as actionable command, while illustrative examples stay suppressed
    assert is_illustrative_example_utterance("dame un ejemplo de contrato") is False
    dame_cls = classify_passive_utterance(
        "dame un ejemplo de contrato",
        op_active=False,
        passive_mode=True,
    )
    assert dame_cls["should_respond"] is True
    assert dame_cls["kind"] == "command"

    ex_cls = classify_passive_utterance(
        "por ejemplo, abre Gmail",
        op_active=False,
        passive_mode=True,
    )
    assert ex_cls["should_respond"] is False
    assert ex_cls["kind"] == "example"


@pytest.mark.asyncio
async def test_live_bridge_queues_distinct_command_during_active_op_and_preserves_turn(
    tmp_path,
) -> None:
    bridge = _make_bridge(tmp_path, passive_listening=True)
    pills: list[dict[str, Any]] = []
    bridge.runtime.event_bus.subscribe(
        "agent.task_pill",
        lambda _topic, payload: pills.append(dict(payload)),
    )
    try:
        active_turn = bridge._turns.begin(False)
        bridge._visual_op_inflight = True
        bridge._visual_op_started_ts = time.monotonic() - 1.0
        bridge._visual_owner = active_turn
        seq_before = bridge._user_turn_seq

        # 1) Finalized distinct command gets queued with "En cola:" pill, never cancelling active turn
        await _feed(bridge, [_mk_msg(in_text="calcula 15 por 20", turn_complete=True)])
        assert not active_turn.cancelled()
        assert bridge._user_turn_seq == seq_before
        queued = bridge.list_queued_tasks()
        assert len(queued) == 1
        assert queued[0].text == "calcula 15 por 20"
        assert len(pills) == 1
        assert pills[0]["label"].startswith("En cola:")
        assert pills[0]["phase"] == "running"
        assert pills[0]["status"] == "queued"

        # 2) Duplicate within dedup window is ignored without duplicate pill or turn cancel
        await _feed(bridge, [_mk_msg(in_text="Calcula 15 por 20.", turn_complete=True)])
        assert not active_turn.cancelled()
        assert len(bridge.list_queued_tasks()) == 1
        assert len(pills) == 1

        # 3) Multi-chunk distinct command waits for turn completion before enqueuing
        await _feed(
            bridge,
            [
                _mk_msg(in_text="genera un", turn_complete=False),
                _mk_msg(in_text=" resumen corto", turn_complete=True),
            ],
        )
        assert not active_turn.cancelled()
        assert bridge._user_turn_seq == seq_before
        assert [t.text for t in bridge.list_queued_tasks()] == [
            "calcula 15 por 20",
            "genera un resumen corto",
        ]

        # 4) Non-command / illustrative example does NOT get queued
        await _feed(bridge, [_mk_msg(in_text="por ejemplo, abre Gmail", turn_complete=True)])
        assert not active_turn.cancelled()
        assert len(bridge.list_queued_tasks()) == 2

        # 5) Drain helpers pop FIFO cleanly
        first = bridge.pop_next_queued_task()
        assert first is not None and first.text == "calcula 15 por 20"
        assert len(bridge.list_queued_tasks()) == 1

        # 6) stop_session clears remaining queued tasks
        bridge.stop_session(reason="test", source="ui")
        assert bridge.list_queued_tasks() == []
    finally:
        va.clear_visual_safety_stop()
        bridge.stop()


@pytest.mark.asyncio
async def test_live_bridge_redirect_and_stop_bypass_queue(tmp_path, monkeypatch) -> None:
    bridge = _make_bridge(tmp_path, passive_listening=True)
    redirects: list[str] = []
    monkeypatch.setattr(
        bridge,
        "_trigger_visual_redirect",
        lambda *, redirect_text, source="voice": redirects.append(redirect_text),
    )
    try:
        # Redirect still preempts instead of queuing
        t1 = bridge._turns.begin(False)
        bridge._visual_op_inflight = True
        bridge._visual_op_started_ts = time.monotonic() - 1.0
        bridge._visual_owner = t1
        await _feed(bridge, [_mk_msg(in_text="no, pon otro correo", turn_complete=True)])
        assert t1.cancelled()
        assert redirects == ["no, pon otro correo"]
        assert bridge.list_queued_tasks() == []

        # Queue one distinct command, then urgent STOP clears it and stops
        t2 = bridge._turns.begin(False)
        bridge._visual_op_inflight = True
        bridge._visual_op_started_ts = time.monotonic() - 1.0
        bridge._visual_owner = t2
        await _feed(bridge, [_mk_msg(in_text="organiza mis archivos", turn_complete=True)])
        assert len(bridge.list_queued_tasks()) == 1

        await _feed(bridge, [_mk_msg(in_text="¡Para!", turn_complete=True)])
        assert t2.cancelled()
        assert bridge.voice_control_state == "stopped"
        assert bridge.list_queued_tasks() == []
    finally:
        va.clear_visual_safety_stop()
        bridge.stop()
