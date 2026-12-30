from __future__ import annotations

import os
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from jarvis.api.routes import _discover_local_lan_ips, create_api_app
from jarvis.app import build_runtime


def test_mobile_bridge_info_requires_token_blocks_foreign_origin_and_allows_native_client() -> None:
    rt = build_runtime(Path(__file__).resolve().parents[2], offline=True)
    try:
        app = create_api_app(rt)
        client = TestClient(app)

        assert client.get("/v1/mobile/bridge-info").status_code == 401
        assert (
            client.get(
                "/v1/mobile/bridge-info",
                headers={"X-Jarvis-Token": rt.api_token, "Origin": "https://evil.example.com"},
            ).status_code
            == 403
        )

        # Native OkHttp Android requests omit Origin and carry X-Jarvis-Token
        with patch("jarvis.api.routes._discover_local_lan_ips", return_value=["192.168.1.44"]):
            r = client.get("/v1/mobile/bridge-info", headers={"X-Jarvis-Token": rt.api_token})
        assert r.status_code == 200
        body = r.json()
        assert body["ok"] is True
        assert body["api_host"] == "127.0.0.1"
        assert body["lan_enabled"] is False
        assert body["suggested_urls"] == [f"http://192.168.1.44:{rt.config.api_port}"]

        rt.config.api_host = "0.0.0.0"
        with patch("jarvis.api.routes._discover_local_lan_ips", return_value=["192.168.1.44"]):
            r_lan = client.get("/v1/mobile/bridge-info", headers={"X-Jarvis-Token": rt.api_token})
        assert r_lan.status_code == 200
        assert r_lan.json()["lan_enabled"] is True
    finally:
        rt.shutdown()


def test_discover_local_lan_ips_excludes_loopback_and_link_local() -> None:
    ips = _discover_local_lan_ips()
    assert isinstance(ips, list)
    for ip in ips:
        assert not ip.startswith("127.")
        assert not ip.startswith("169.254.")
        assert ip != "0.0.0.0"


def test_default_api_host_stays_loopback_unless_lan_bridge_opt_in(monkeypatch) -> None:
    import main as jarvis_main

    monkeypatch.delenv("JARVIS_API_HOST", raising=False)
    rt_default = build_runtime(Path(__file__).resolve().parents[2], offline=True)
    try:
        assert rt_default.config.api_host == "127.0.0.1"
    finally:
        rt_default.shutdown()

    captured: list[str] = []

    def _fake_doctor() -> dict:
        return {"ok": True}

    def _fake_build(root: Path, offline: bool | None = None):
        rt = build_runtime(root, offline=True)
        rt.run_doctor = _fake_doctor  # type: ignore[method-assign]
        captured.append("built")
        return rt

    # Verify --lan-bridge flag switches api_host only when explicitly passed
    seen_hosts: list[str] = []

    class _RtWrapper:
        def __init__(self, inner) -> None:
            self._inner = inner

        def __getattr__(self, item: str):
            return getattr(self._inner, item)

        def shutdown(self) -> None:
            seen_hosts.append(self._inner.config.api_host)
            self._inner.shutdown()

    monkeypatch.setattr(
        "jarvis.app.build_runtime",
        lambda root, offline=None: _RtWrapper(build_runtime(root, offline=True)),
    )
    os.environ["QT_QPA_PLATFORM"] = "offscreen"
    rc = jarvis_main.main(["--doctor", "--lan-bridge"])
    assert rc == 0
    assert seen_hosts == ["0.0.0.0"]


def test_nova_identity_replaces_jarvis_in_prompts_and_desktop_ui() -> None:
    os.environ["QT_QPA_PLATFORM"] = "offscreen"
    from PySide6.QtWidgets import QApplication

    from jarvis.tools.visual_agent import is_jarvis_own_window
    from jarvis.ui.desktop import JarvisMainWindow
    from jarvis.voice.live_session import VOICE_LIVE_COMPACT_INSTRUCTION, VOICE_SYSTEM_INSTRUCTION

    assert "Eres NOVA" in VOICE_LIVE_COMPACT_INSTRUCTION
    assert "Eres NOVA v4.0" in VOICE_SYSTEM_INSTRUCTION
    assert is_jarvis_own_window("NOVA v4.0 — Operador Digital Autónomo") is True
    assert is_jarvis_own_window("NOVA — Orbe Compacto") is True

    rt = build_runtime(Path(__file__).resolve().parents[2], offline=True)
    app = QApplication.instance() or QApplication([])
    try:
        win = JarvisMainWindow(rt)
        assert "Nova Agent" in win.windowTitle() and is_jarvis_own_window(win.windowTitle())
        assert "Nova Agent" in win.btn_close_total.text()
        assert "Nova Agent" in win.compact_orb.windowTitle() and is_jarvis_own_window(win.compact_orb.windowTitle())
        assert "Nova Agent" in win.agent_cursor.windowTitle() and is_jarvis_own_window(win.agent_cursor.windowTitle())
        win.tray.hide()
        win.compact_orb.close()
        win.close()
        app.processEvents()
    finally:
        rt.shutdown()
