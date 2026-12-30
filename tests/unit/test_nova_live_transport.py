"""Wire-level Live contract. Only an ephemeral loopback socket and generated PCM."""
from __future__ import annotations

import asyncio
import base64
import json
import shutil
import struct
from types import SimpleNamespace

import google.genai.live as sdk
import pytest
from websockets.asyncio.server import serve

from jarvis.app import build_runtime
from jarvis.voice import live_session as live


@pytest.mark.asyncio
@pytest.mark.parametrize("finish", ["quota", "cancel"])
async def test_live_sdk_duplex_audio_text_interrupt_and_quota(tmp_path, monkeypatch, finish):
    from pathlib import Path

    for name in ("GOOGLE_API_KEY", "GEMINI_API_KEY", "GOOGLE_GENAI_USE_VERTEXAI",
                 "GOOGLE_GEMINI_BASE_URL", "GOOGLE_VERTEX_BASE_URL"):
        monkeypatch.delenv(name, raising=False)
    shutil.copytree(Path(__file__).resolve().parents[2] / "configs", tmp_path / "configs")
    rt = build_runtime(tmp_path, offline=True)
    rt.capture.screen_enabled = False
    rt.voice.skydive_silent_mode = False
    rt.voice.set_muted(False)
    bridge = live.LiveVoiceBridge(rt, model="gemini-live-1")
    bridge.running = True
    bridge._greeted = True
    bridge._enable_google_search_grounding = False
    monkeypatch.setattr(bridge, "_meet_bridge", lambda: None)
    monkeypatch.setattr(bridge, "_schedule_loopback_sync", lambda: None)
    monkeypatch.setattr(bridge, "_maybe_warmup_local_stt", lambda: None)
    monkeypatch.setattr(bridge, "_can_start_local_fallback_mic", lambda: False)
    # There is neither a speaker worker nor a microphone.
    mic = asyncio.Event()
    callback = []

    class Source:
        def __init__(self, **kw):
            assert kw["samplerate"] == 16000 and kw["channels"] == 1
            assert kw["dtype"] == "int16" and kw["blocksize"] == 320
            callback.append(kw["callback"])

        def __enter__(self):
            mic.set()
            return self

        def __exit__(self, *args):
            mic.clear()

    monkeypatch.setattr(live, "sd", SimpleNamespace(RawInputStream=Source))
    monkeypatch.setattr(rt.capture, "capture_screen", lambda **kw: pytest.fail("Unexpected desktop access"))
    monkeypatch.setattr(rt.capture, "capture_stream_jpeg", lambda **kw: pytest.fail("Unexpected stream"))
    raw = struct.pack("<320h", *[1200 if i % 32 < 16 else -1200 for i in range(320)])
    response = struct.pack("<480h", *[800 if i % 48 < 24 else -800 for i in range(480)])
    monkeypatch.setattr(rt.voice.gate, "process_frame", lambda frame: (frame, True, False))
    setup = asyncio.Queue()
    messages = asyncio.Queue()
    links = asyncio.Queue()

    async def server(ws):
        config = json.loads(await ws.recv())["setup"]
        setup.put_nowait(config)
        await ws.send(json.dumps({"setupComplete": {"sessionId": "demo"}}))
        links.put_nowait(ws)
        try:
            async for data in ws:
                messages.put_nowait(json.loads(data))
        except sdk.ConnectionClosed:
            pass

    backoffs = []

    async def backoff(delay, *, category):
        backoffs.append((category, delay))
        bridge.running = False

    monkeypatch.setattr(bridge, "_wait_backoff_with_local_fallback", backoff)

    async def until(fn):
        while not fn():
            await asyncio.sleep(0.005)

    client = live._create_verified_live_client("fixture-local-no-credentials")
    try:
        async with serve(server, "127.0.0.1", 0) as listener:
            port = listener.sockets[0].getsockname()[1]
            connect = sdk.ws_connect

            def loopback(uri, **opts):
                # Keep the SDK codecs intact. Never use its remote address or headers.
                assert uri.startswith("wss://") and "BidiGenerateContent" in uri
                context = opts.get("ssl")
                if context is not None:
                    assert context.check_hostname
                return connect(f"ws://127.0.0.1:{port}", open_timeout=2, close_timeout=1)

            monkeypatch.setattr(sdk, "ws_connect", loopback)
            task = asyncio.create_task(bridge._live_session_loop(client))
            try:
                async with asyncio.timeout(9):
                    cfg = await setup.get()
                    assert cfg["model"] == "models/gemini-live-1"
                    assert cfg["generationConfig"]["responseModalities"] == ["AUDIO"]
                    realtime = cfg["realtimeInputConfig"]
                    assert realtime.get("activity_handling", realtime.get("activityHandling")) == "START_OF_ACTIVITY_INTERRUPTS"
                    assert cfg["tools"] and cfg["systemInstruction"]
                    ws = await links.get()
                    await mic.wait()
                    callback[0](raw, 320, None, None)
                    packet = (await messages.get())["realtime_input"]["audio"]
                    assert packet.get("mime_type", packet.get("mimeType")) == "audio/pcm;rate=16000"
                    assert base64.b64decode(packet["data"], altchars=b"-_", validate=True) == raw
                    typed = bridge.submit_text_command("Explica qué es una nube")
                    assert typed["ok"] and typed["route"] == "live_session"
                    assert (await messages.get())["realtime_input"]["text"] == "Explica qué es una nube"
                    part = {"inlineData": {"mimeType": "audio/pcm;rate=24000",
                                           "data": base64.b64encode(response).decode()}}
                    await ws.send(json.dumps({"serverContent": {"modelTurn": {"parts": [part]}}}))
                    await until(lambda: bool(bridge._audio_buf))
                    assert bytes(bridge._audio_buf) == response
                    await ws.send(json.dumps({"serverContent": {"interrupted": True}}))
                    await until(lambda: not bridge._audio_buf)
                    assert not rt.voice.gate.is_speaking
                    if finish == "cancel":
                        task.cancel()
                        await asyncio.gather(task, return_exceptions=True)
                        assert task.cancelled() and not mic.is_set()
                        assert bridge._session is None and not bridge._live_connected
                        assert not backoffs
                        names = {"mic", "meet_audio", "screen", "receive", "watchdog", "loop_lag"}
                        assert not [t for t in asyncio.all_tasks() if t.get_name() in names and not t.done()]
                        return
                    rt.voice.set_mic_muted(True)
                    await until(lambda: not mic.is_set())
                    callback[0](raw, 320, None, None)
                    await asyncio.sleep(0.05)
                    assert messages.empty()
                    await ws.close(code=1011, reason="429 RESOURCE_EXHAUSTED quota exceeded")
                    await task
                    assert len(backoffs) == 1 and backoffs[0][0] == "quota_exceeded" and backoffs[0][1] > 0
                    assert not bridge._live_connected and bridge._session is None
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
    finally:
        bridge.stop()
        await client.aio.aclose()
        client.close()
        rt.shutdown()
