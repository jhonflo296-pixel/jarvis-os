from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from jarvis.core.contracts import DataSensitivity
from jarvis.core.router import ModelRouter
from jarvis.core.screen_consent import ScreenShareConsent


class MockDecision:
    name = "mock_decision"

    def __init__(self):
        self.calls = 0

    def is_available(self):
        return True

    def decide(self, *_a, **_kw):
        self.calls += 1
        return {"ok": True, "answers": {"visual_check": {"noul": 0.95, "confidence": 0.95}}}


IMAGE = {"type": "image", "mime_type": "image/jpeg", "data": "fake"}
QUESTION = {"visual_check": {"type": "noul", "instructions": "¿Visible?"}}


def test_screen_consent_default_off_and_revoked_generation_is_never_valid():
    consent = ScreenShareConsent()
    assert consent.snapshot() is None and not consent.is_active()
    g1 = consent.grant()
    assert consent.is_active(g1)
    consent.revoke()
    assert not consent.is_active(g1)
    g2 = consent.grant()
    assert g2 != g1 and not consent.is_active(g1) and consent.is_active(g2)
    assert not ScreenShareConsent().is_active()


def test_screen_consent_is_not_general_private_data_permission():
    consent = ScreenShareConsent()
    provider = MockDecision()
    router = ModelRouter({}, priority=[], screen_consent=consent, decision_provider=provider, allow_cloud_for_private=False)
    assert not router.route_screen_decision([IMAGE], QUESTION)["ok"] and provider.calls == 0
    consent.grant()
    assert router.route_screen_decision([IMAGE, {"type": "text", "text": "context"}], QUESTION)["ok"]
    assert provider.calls == 1 and router.allow_cloud_for_private is False
    assert not router.route_decision("private document", QUESTION, sensitivity=DataSensitivity.PRIVATE)["ok"]
    assert not router.route_screen_decision([{"type": "document", "data": "fake"}], QUESTION)["ok"]
    assert not router.route_screen_decision([{"type": "text", "text": "private"}], QUESTION)["ok"]
    assert provider.calls == 1
    consent.revoke()
    assert not router.route_screen_decision([IMAGE], QUESTION)["ok"] and provider.calls == 1


@pytest.mark.parametrize("blocked_by", ["offline", "resource", "budget"])
def test_consent_does_not_override_runtime_policy(blocked_by):
    consent = ScreenShareConsent()
    provider = MockDecision()
    consent.grant()
    router = ModelRouter({}, priority=[], screen_consent=consent, decision_provider=provider,
                         screen_permission_check=lambda: blocked_by != "resource")
    if blocked_by == "offline":
        router.offline_only = True
    elif blocked_by == "budget":
        from types import SimpleNamespace
        router.governor = SimpleNamespace(is_budget_exceeded=lambda: True)
    assert not router.screen_cloud_allowed()
    assert not router.route_screen_decision([IMAGE], QUESTION)["ok"] and provider.calls == 0


def test_ui_screen_consent_requires_explicit_confirmation_and_can_be_revoked(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from PySide6.QtWidgets import QApplication, QMessageBox

    from jarvis.app import build_runtime
    from jarvis.ui.desktop import JarvisMainWindow

    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    shutil.copytree(Path(__file__).resolve().parents[2] / "configs", tmp_path / "configs")
    rt = build_runtime(tmp_path, offline=True)
    app = QApplication.instance() or QApplication([])
    win = None
    try:
        win = JarvisMainWindow(rt)
        monkeypatch.setattr(QMessageBox, "information", lambda *_a, **_kw: QMessageBox.StandardButton.Ok)
        monkeypatch.setattr(QMessageBox, "question", lambda *_a, **_kw: QMessageBox.StandardButton.No)
        assert win.btn_cloud_screen.text().endswith("OFF")
        win._toggle_cloud_screen()
        assert not rt.screen_consent.is_active()
        rt.router.offline_only = False
        win._toggle_cloud_screen()
        assert not rt.screen_consent.is_active()
        monkeypatch.setattr(QMessageBox, "question", lambda *_a, **_kw: QMessageBox.StandardButton.Yes)
        win._toggle_cloud_screen()
        assert rt.screen_consent.is_active() and win.btn_cloud_screen.text().endswith("ON")
        assert rt.router.allow_cloud_for_private is False
        assert win._tray_cloud_screen_act.text().endswith("ON")
        assert any(a.text() == "Desactivar Pantalla IA" for a in win.skydive_bar.build_context_menu().actions())
        win.skydive_bar._toggle_screen_consent()
        assert not rt.screen_consent.is_active() and win.btn_cloud_screen.text().endswith("OFF")
    finally:
        if win is not None:
            win.tray.hide()
            win.compact_orb.close()
            win.close()
            app.processEvents()
        rt.shutdown()

def test_live_worker_rechecks_consent_generation_before_capture_and_discards_revoked_frame(tmp_path):
    from types import SimpleNamespace

    from test_v94_live_continuous_vision import _make_stub_runtime

    from jarvis.voice.live_session import LiveVoiceBridge

    consent = ScreenShareConsent()
    rt = _make_stub_runtime(tmp_path, screen_enabled=True)
    rt.router = SimpleNamespace(
        offline_only=False, screen_cloud_allowed=consent.is_active, screen_share_generation=consent.snapshot,
    )
    bridge = LiveVoiceBridge(rt, model="synthetic-only")
    calls = []

    def capture(*_args):
        calls.append(True)
        consent.revoke()
        return {"ok": True, "jpeg_bytes": b"synthetic"}

    try:
        old = consent.grant()
        consent.revoke()
        new = consent.grant()
        assert bridge._capture_screen_for_generation(capture, 100, 100, 50, old)["ok"] is False
        assert calls == []
        assert bridge._capture_screen_for_generation(capture, 100, 100, 50, new)["ok"] is False
        assert calls == [True]
    finally:
        bridge.stop()
