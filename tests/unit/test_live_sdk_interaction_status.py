"""SDK 3.6+ nested interaction status compatibility for the real receive loop."""
import asyncio
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from google.genai import types
from test_v94_live_continuous_vision import _make_stub_runtime

from jarvis.voice.live_session import LiveVoiceBridge


def message(status=None, complete=None):
    return types.LiveServerMessage(
        server_content=types.LiveServerContent(interaction_status=status, turn_complete=complete)
    )


@pytest.mark.asyncio
async def test_nested_status_drives_thinking_and_turn_completion(tmp_path, monkeypatch):
    rt = _make_stub_runtime(tmp_path)
    events = []
    rt.event_bus.publish = lambda name, data: events.append((name, data))
    bridge = LiveVoiceBridge(rt, model="synthetic-test")
    flush = Mock()
    monkeypatch.setattr(bridge, "flush_turn_audio", flush)
    bridge.running = True
    status = types.InteractionStatus

    class Session:
        async def receive(self):
            yield message(status.IN_PROGRESS, True)
            assert bridge._model_thinking
            assert flush.call_count == 0  # specified IN_PROGRESS supersedes legacy flag
            yield message(status.IDLE, False)
            assert not bridge._model_thinking
            assert flush.call_count == 1  # IDLE completes without turn_complete
            bridge.running = False

    await bridge._receive_loop(Session(), asyncio.Lock())
    assert ("agent.thinking", {"active": True}) in events
    assert ("agent.thinking", {"active": False}) in events


@pytest.mark.asyncio
async def test_legacy_completion_remains_compatible(tmp_path, monkeypatch):
    rt = _make_stub_runtime(tmp_path)
    bridge = LiveVoiceBridge(rt, model="synthetic-test")
    flush = Mock()
    monkeypatch.setattr(bridge, "flush_turn_audio", flush)
    bridge.running = True

    class Session:
        async def receive(self):
            yield message(types.InteractionStatus.INTERACTION_STATUS_UNSPECIFIED, True)
            assert flush.call_count == 1
            yield message(None, True)
            assert flush.call_count == 2
            bridge.running = False

    await bridge._receive_loop(Session(), asyncio.Lock())


@pytest.mark.asyncio
async def test_top_level_status_fallback_does_not_drop_legacy_turn(tmp_path, monkeypatch):
    rt = _make_stub_runtime(tmp_path)
    events = []
    rt.event_bus.publish = lambda name, data: events.append((name, data))
    bridge = LiveVoiceBridge(rt, model="synthetic-test")
    flush = Mock()
    monkeypatch.setattr(bridge, "flush_turn_audio", flush)
    bridge.running = True

    class Session:
        async def receive(self):
            yield SimpleNamespace(
                interaction_status="IN_PROGRESS", server_content=None,
                session_resumption_update=None, go_away=None, tool_call=None,
            )
            assert bridge._model_thinking
            yield message(None, True)
            assert flush.call_count == 1
            assert not bridge._model_thinking
            bridge.running = False

    await bridge._receive_loop(Session(), asyncio.Lock())
    assert ("agent.thinking", {"active": True}) in events
