"""No real input, audio, or window activation."""
import asyncio
from types import SimpleNamespace

import pytest

from jarvis.core import action_latency as latency
from jarvis.tools import visual_agent as visual
from jarvis.tools import windows_control as windows
from jarvis.voice.live_session import LiveVoiceBridge
from jarvis.voice.speech_engine import VoiceLatencyTelemetry


@pytest.fixture
def bridge(monkeypatch):
    monkeypatch.setattr(latency, "time", SimpleNamespace(monotonic=lambda: 10.25))
    b = LiveVoiceBridge.__new__(LiveVoiceBridge)
    b.runtime = SimpleNamespace(voice=SimpleNamespace(latency_telemetry=VoiceLatencyTelemetry()))
    b._speech_action_clock()
    return b


def stats(b):
    return b.runtime.voice.latency_telemetry.summary()["stages"]["first_action_ms"]


def test_first_accepted_click_across_executor_threads(bridge, monkeypatch):
    bridge._end_action_clock(10)
    monkeypatch.setattr(windows, "visual_input_cancelled", lambda: False)

    async def body(*args):
        def pulse(sent):
            fake = SimpleNamespace(SendInput=lambda *args: sent)
            return windows._send_mouse_click_pulse(fake, 2, 4, hold_s=0)

        assert not await asyncio.to_thread(pulse, 0)
        assert not stats(bridge)["count"]
        await asyncio.gather(*(asyncio.to_thread(pulse, 1) for _ in range(4)))

    bridge._dispatch_timed_body = body
    asyncio.run(bridge._run_voice_tool_body("interact_with_screen", {}))
    assert stats(bridge) == {"count": 1, "p50": 250, "p95": 250, "max": 250}


@pytest.mark.parametrize("case", ["early", "retired", "new_speech", "dry_run", "expired"])
def test_no_misleading_sample(bridge, case):
    async def body(*args):
        if case == "new_speech":
            bridge._speech_action_clock()
        if case == "retired":
            bridge._retire_action_clock()
        latency.mark_action()

    if case != "early":
        bridge._end_action_clock(-80 if case == "expired" else 10)
    bridge._dispatch_timed_body = body
    asyncio.run(bridge._run_voice_tool_body("interact_with_screen", {"dry_run": case == "dry_run"}))
    assert stats(bridge)["count"] == 0


@pytest.mark.parametrize("current", [101, 202])
def test_focus_wait_only_for_switched_window(monkeypatch, current):
    events = []
    monkeypatch.setattr(visual, "os", SimpleNamespace(name="nt"))
    monkeypatch.setattr(visual, "_enum_visible_windows", lambda: [dict(hwnd=101, title="ChatGPT")])
    monkeypatch.setattr(visual, "get_foreground_hwnd", lambda: current)
    monkeypatch.setattr(visual, "_focus_hwnd_win32", lambda h: events.append(h) or True)
    monkeypatch.setattr(visual, "time", SimpleNamespace(sleep=events.append))
    assert visual._focus_target_environment(target_app="ChatGPT")["ok"]
    assert events == ([] if current == 101 else [101, 0.25])
