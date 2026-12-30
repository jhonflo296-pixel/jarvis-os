"""Verified TLS reuse and cancellable SDK setup, without network."""
import asyncio
import ssl
import threading
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from google.genai import live as sdk_live
from test_v94_live_continuous_vision import _make_stub_runtime

from jarvis.voice import live_session as live


@pytest.mark.asyncio
async def test_actual_sdk_shared_tls_and_normal_schema(tmp_path, monkeypatch):
    def forbidden(*_a, **_kw):
        raise AssertionError("Network forbidden")

    monkeypatch.delenv("GOOGLE_GENAI_USE_VERTEXAI", raising=False)
    monkeypatch.setattr("socket.socket.connect", forbidden)
    monkeypatch.setattr("socket.create_connection", forbidden)
    monkeypatch.setattr("httpx.Client.request", forbidden)
    monkeypatch.setattr("httpx.AsyncClient.request", forbidden)
    client = await asyncio.to_thread(live._create_verified_live_client, "SYNTHETIC_NO_REAL_KEY")
    try:
        api = client._api_client
        context = api._websocket_ssl_ctx["ssl"]
        assert context.verify_mode == ssl.CERT_REQUIRED and context.check_hostname
        assert context is api._async_client_session_request_args["ssl"]
        rt = _make_stub_runtime(tmp_path)
        bridge = live.LiveVoiceBridge(rt, model="synthetic")
        config = bridge._build_live_connect_config("Synthetic laboratory")
        setup = []

        class Wire:
            async def send(self, text):
                import json

                setup.append(json.loads(text))

            async def recv(self, **_kw):
                return '{"setupComplete":{"sessionId":"synthetic"}}'

        @asynccontextmanager
        async def fake_ws(*_a, **kw):
            assert kw["ssl"] is context
            yield Wire()

        monkeypatch.setattr(sdk_live, "ws_connect", fake_ws)
        async with client.aio.live.connect(model="synthetic", config=config):
            pass
        tools = setup[0]["setup"]["tools"]
        declarations = [d for t in tools for d in t.get("functionDeclarations",[])]
        tool = next(d for d in declarations if d["name"]=="execute_jarvis_mission")
        assert set(tool["parameters"]["properties"]) == {"instruction","window_title","field_label","value"}
    finally:
        await client.aio.aclose()
        client.close()


@pytest.mark.asyncio
async def test_stop_during_local_client_setup_never_connects(tmp_path, monkeypatch):
    rt = _make_stub_runtime(tmp_path)
    bridge = live.LiveVoiceBridge(rt, model="synthetic")
    bridge.running = True
    started = threading.Event()
    release = threading.Event()
    close = AsyncMock()
    fake = SimpleNamespace(aio=SimpleNamespace(aclose=close))
    connection_loop = AsyncMock()
    monkeypatch.setattr(bridge, "_live_session_loop", connection_loop)

    def constructor(_key):
        started.set()
        assert release.wait(3)
        return fake

    monkeypatch.setattr(live, "_create_verified_live_client", constructor)
    work = asyncio.create_task(bridge._live_forever())
    try:
        assert await asyncio.to_thread(started.wait, 2)
        bridge.running = False
    finally:
        release.set()
    await asyncio.wait_for(work, 3)
    connection_loop.assert_not_called()
    close.assert_awaited_once()
