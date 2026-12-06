from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from jarvis.voice.audio import VoiceSubsystem
from jarvis.voice.live_session import LiveVoiceBridge


def _make_stub_runtime(tmp_path: Path, *, voice_name: str = "Leda") -> SimpleNamespace:
    voice = VoiceSubsystem()
    voice.set_voice_name(voice_name)
    return SimpleNamespace(
        data_dir=tmp_path,
        voice=voice,
        secrets=SimpleNamespace(get_secret=lambda _k: "fake-api-key"),
        store=SimpleNamespace(
            query_memory=lambda *_a, **_k: [],
            format_recent_dialogue_context=lambda **_k: "",
            append_conversation_turn=lambda **_k: None,
        ),
        learning=SimpleNamespace(recall_for_prompt=lambda **_k: []),
        hermes=SimpleNamespace(
            progressive_disclosure_index=lambda **_k: [],
            profile=SimpleNamespace(compact_summary=lambda **_k: []),
        ),
        capture=SimpleNamespace(screen_enabled=False, last_window_title="", is_window_excluded=lambda _t: False),
        event_bus=SimpleNamespace(subscribe=lambda *_a, **_k: None, unsubscribe=lambda *_a, **_k: None, publish=lambda *_a, **_k: None),
        logger=SimpleNamespace(info=lambda *_a, **_k: None, warning=lambda *_a, **_k: None),
        router=SimpleNamespace(offline_only=False),
        audit=SimpleNamespace(record=lambda *_a, **_k: None),
    )


def test_resume_handle_default_ttl_rejects_stale_10min_handle(tmp_path: Path) -> None:
    rt = _make_stub_runtime(tmp_path)
    bridge = LiveVoiceBridge(rt, model="gemini-3.8-live")  # type: ignore[arg-type]
    try:
        bridge._save_persisted_resume_handle("hdl_fresh_01")
        assert bridge._load_persisted_resume_handle() == "hdl_fresh_01"

        path = tmp_path / "live_session_handle.json"
        data = json.loads(path.read_text(encoding="utf-8"))
        # 10 minutes old exceeds default 480s (8 min) TTL -> ignored to avoid 1008 expired error
        data["updated_at"] = time.time() - 600.0
        path.write_text(json.dumps(data), encoding="utf-8")
        assert bridge._load_persisted_resume_handle() is None

        # 3 minutes old is still within 480s TTL -> loaded
        data["updated_at"] = time.time() - 180.0
        path.write_text(json.dumps(data), encoding="utf-8")
        assert bridge._load_persisted_resume_handle() == "hdl_fresh_01"
    finally:
        bridge.stop()


@pytest.mark.asyncio
async def test_watchdog_recycles_stalled_startup_greeting_and_clears_on_audio(tmp_path: Path) -> None:
    rt = _make_stub_runtime(tmp_path)
    bridge = LiveVoiceBridge(rt, model="gemini-3.8-live")  # type: ignore[arg-type]
    bridge.running = True
    bridge._greeting_stall_timeout_s = 0.08
    bridge._stop_evt = asyncio.Event()
    try:
        # 1) Greeting sent, zero audio received -> watchdog fires fast
        bridge._greeting_pending_since = time.monotonic() - 0.12
        bridge._greeting_spoken = False
        bridge._stall_detected = False
        await asyncio.wait_for(bridge._stall_watchdog(None, asyncio.Lock()), timeout=1.0)
        assert bridge._stall_detected is True
        assert bridge._greeting_pending_since is None

        # 2) Receiving audio in _receive_loop marks _greeting_spoken=True and clears pending timestamp
        bridge._greeting_pending_since = time.monotonic()
        bridge._greeting_spoken = False

        class _AudioSession:
            async def receive(self):
                yield SimpleNamespace(
                    interaction_status=None,
                    session_resumption_update=None,
                    go_away=None,
                    tool_call=None,
                    server_content=SimpleNamespace(
                        interrupted=False,
                        model_turn=SimpleNamespace(
                            parts=[SimpleNamespace(inline_data=SimpleNamespace(data=b"\x01\x02" * 1600))]
                        ),
                        input_transcription=None,
                        output_transcription=SimpleNamespace(text="Buenas tardes, Richie."),
                        turn_complete=True,
                    ),
                )
                bridge.running = False

        await bridge._receive_loop(_AudioSession(), asyncio.Lock())
        assert bridge._greeting_spoken is True
        assert bridge._greeting_pending_since is None

        # Playback buffer should now deliver non-silent PCM frames
        frame = bridge.pull_playback_frame(1920)
        assert len(frame) == 1920
        assert any(b != 0 for b in frame)
    finally:
        bridge.stop()


@pytest.mark.asyncio
async def test_live_forever_retries_greeting_after_stalled_first_session_and_fast_recovers_1008(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rt = _make_stub_runtime(tmp_path)
    bridge = LiveVoiceBridge(rt, model="gemini-3.8-live")  # type: ignore[arg-type]
    bridge._resume_handle = "expired_handle_1008"
    bridge._greeting_stall_timeout_s = 0.06
    bridge.running = True

    connect_calls: list[str | None] = []
    greeting_prompts: list[str] = []
    sleep_delays: list[float] = []

    class _FakeSession:
        def __init__(self, idx: int) -> None:
            self.idx = idx

        async def send_realtime_input(self, **kwargs):
            if "text" in kwargs:
                greeting_prompts.append(str(kwargs["text"]))

        async def receive(self):
            if self.idx == 1:
                # First clean session stalls silently on greeting until cancelled by watchdog
                await asyncio.Event().wait()
                if False:
                    yield None
                return
            # Second clean session emits greeting audio and finishes test
            yield SimpleNamespace(
                interaction_status=None,
                session_resumption_update=None,
                go_away=None,
                tool_call=None,
                server_content=SimpleNamespace(
                    interrupted=False,
                    model_turn=SimpleNamespace(
                        parts=[SimpleNamespace(inline_data=SimpleNamespace(data=b"\x05\x00" * 1500))]
                    ),
                    input_transcription=None,
                    output_transcription=SimpleNamespace(text="Buenas tardes."),
                    turn_complete=True,
                ),
            )
            bridge.running = False

    class _FakeConnectCtx:
        def __init__(self, idx: int) -> None:
            self.idx = idx

        async def __aenter__(self):
            if self.idx == 0:
                raise RuntimeError("APIError: 1008 None. BidiGenerateContent session not found or expired")
            return _FakeSession(self.idx)

        async def __aexit__(self, *_a):
            return False

    class _FakeLive:
        def __init__(self) -> None:
            self.n = 0

        def connect(self, *, model: str, config: object):
            sr = getattr(config, "session_resumption", None)
            connect_calls.append(getattr(sr, "handle", None))
            idx = self.n
            self.n += 1
            return _FakeConnectCtx(idx)

    class _FakeClient:
        def __init__(self, **_k) -> None:
            self.aio = SimpleNamespace(live=_FakeLive())

    async def _noop_task(self, _s, _l):
        while self.running:
            await asyncio.sleep(0.5)

    real_sleep = asyncio.sleep

    async def _tracked_sleep(delay: float):
        sleep_delays.append(delay)
        await real_sleep(min(delay, 0.01))

    monkeypatch.setattr("jarvis.voice.live_session.genai.Client", _FakeClient)
    monkeypatch.setattr(LiveVoiceBridge, "_stream_mic", _noop_task)
    monkeypatch.setattr(LiveVoiceBridge, "_stream_meet_audio", _noop_task)
    monkeypatch.setattr(LiveVoiceBridge, "_stream_screen", _noop_task)
    monkeypatch.setattr("jarvis.voice.live_session.asyncio.sleep", _tracked_sleep)

    try:
        await asyncio.wait_for(bridge._live_forever(), timeout=4.0)
        # Attempt 0: stale handle -> 1008 -> immediate 0.05s retry without backoff
        # Attempt 1: clean session -> greeting sent -> stalls -> watchdog recycles
        # Attempt 2: clean session -> greeting retried -> audio received -> _greeting_spoken=True
        assert connect_calls == ["expired_handle_1008", None, None]
        assert 0.05 in sleep_delays
        assert len(greeting_prompts) == 2
        assert bridge._greeting_spoken is True
        assert bridge._greeting_pending_since is None
    finally:
        bridge.stop()
