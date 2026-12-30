from __future__ import annotations

import json
import shutil
from pathlib import Path
from typing import Any

import pytest
from PySide6.QtCore import QEvent, QPointF, Qt
from PySide6.QtGui import QColor, QMouseEvent, QPainter, QPixmap
from PySide6.QtWidgets import QApplication

import jarvis.tools.visual_agent as vis_mod
import jarvis.tools.windows_control as wc_mod
import jarvis.ui.desktop as desktop_mod
from jarvis.app import JarvisRuntime, build_runtime
from jarvis.ui.desktop import JarvisMainWindow, launch_desktop_ui
from jarvis.ui.skydive_bar import SkydiveFloatingBarWidget

REPO_ROOT = Path(__file__).resolve().parents[2]


def _isolated_repo(tmp_path: Path, name: str) -> Path:
    tmp_repo = tmp_path / name
    tmp_repo.mkdir(parents=True, exist_ok=True)
    shutil.copytree(REPO_ROOT / "configs", tmp_repo / "configs")
    return tmp_repo


def _mouse_event(
    ev_type: QEvent.Type,
    pos: QPointF,
    *,
    button: Qt.MouseButton = Qt.MouseButton.LeftButton,
    buttons: Qt.MouseButton = Qt.MouseButton.LeftButton,
) -> QMouseEvent:
    return QMouseEvent(ev_type, pos, pos, button, buttons, Qt.KeyboardModifier.NoModifier)


def _render_bar(bar: SkydiveFloatingBarWidget) -> QPixmap:
    pm = QPixmap(max(40, bar.width()), max(40, bar.height()))
    pm.fill(QColor(0, 0, 0, 0))
    p = QPainter(pm)
    bar.render_bar(p, float(bar.width()), float(bar.height()), phase=0.5)
    p.end()
    return pm


class _FakeLiveVoice:
    def __init__(self, runtime: Any) -> None:
        self.runtime = runtime
        self.voice_control_state = "listening"
        self._visual_paused = False
        self._visual_op_inflight = False
        self._local_text_inflight = False
        self.pause_calls: list[str] = []
        self.resume_calls: list[dict[str, Any]] = []
        self.stop_calls: list[dict[str, Any]] = []
        self.submitted_texts: list[str] = []

    def pause_session(self, source: str = "ui") -> dict[str, Any]:
        self.voice_control_state = "paused"
        self._visual_paused = True
        self.pause_calls.append(source)
        return {"ok": True, "state": "paused"}

    def resume_session(self, *, reactivate_screen: bool = False, source: str = "ui") -> dict[str, Any]:
        self.voice_control_state = "listening"
        self._visual_paused = False
        self.resume_calls.append({"reactivate_screen": reactivate_screen, "source": source})
        return {"ok": True, "state": "listening", "reactivate_screen": reactivate_screen}

    def stop_session(self, reason: str = "", source: str = "ui") -> dict[str, Any]:
        self.voice_control_state = "stopped"
        self._visual_paused = False
        self.stop_calls.append({"reason": reason, "source": source})
        if self.runtime.screen_consent is not None:
            self.runtime.screen_consent.revoke()
        if self.runtime.capture is not None:
            self.runtime.capture.screen_enabled = False
        return {"ok": True, "state": "stopped"}

    def interrupt_audio(self) -> None:
        return None

    def submit_text_command(self, text: str) -> dict[str, Any]:
        self.submitted_texts.append(text)
        return {"ok": True, "route": "stub"}

    def _sync_loopback_state(self, *, force: bool = False) -> bool:
        return False


def test_v103_compact_startup_shows_only_floating_cloud_and_hides_mission_center(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    app = QApplication.instance() or QApplication([])
    rt = build_runtime(_isolated_repo(tmp_path, "compact_cloud"), offline=True)
    # Even when skydive_silent_mode is False (normal everyday voice mode), --compact opens ONLY the floating cloud
    rt.voice.set_skydive_silent_mode(False, source="test")
    created: list[JarvisMainWindow] = []
    snapshot: dict[str, Any] = {}
    orig_cls = desktop_mod.JarvisMainWindow

    def _capture_win(runtime_arg: Any) -> JarvisMainWindow:
        w = orig_cls(runtime_arg)
        created.append(w)
        return w

    def _inspect_on_exec() -> int:
        w = created[0]
        snapshot["main_visible"] = w.isVisible()
        snapshot["orb_visible"] = w.compact_orb.isVisible()
        snapshot["indicator_visible"] = bool(w.indicator is not None and w.indicator.isVisible())
        snapshot["cloud_active"] = bool(w.skydive_bar.is_active)
        snapshot["cloud_visible"] = bool(w.skydive_bar.isVisible())
        snapshot["cloud_collapsed"] = bool(w.skydive_bar.is_collapsed)
        snapshot["bar_mode"] = bool(w.skydive_bar.is_bar_mode)
        snapshot["inline_input_visible"] = bool(w.skydive_bar.inline_input.isVisible())
        snapshot["has_trial_notice"] = bool(w.skydive_bar.has_trial_notice)
        snapshot["always_on_top"] = bool(w.skydive_bar.windowFlags() & Qt.WindowType.WindowStaysOnTopHint)
        snapshot["frameless"] = bool(w.skydive_bar.windowFlags() & Qt.WindowType.FramelessWindowHint)
        w.skydive_bar.collapse_to_cloud()
        snapshot["collapsed_after_toggle"] = bool(w.skydive_bar.is_collapsed)
        return 0

    monkeypatch.setattr(desktop_mod, "JarvisMainWindow", _capture_win)
    monkeypatch.setattr(app, "exec", _inspect_on_exec)
    rc = launch_desktop_ui(rt, compact=True)
    assert rc == 0
    assert snapshot == {
        "main_visible": False,
        "orb_visible": False,
        "indicator_visible": False,
        "cloud_active": True,
        "cloud_visible": True,
        "cloud_collapsed": False,
        "bar_mode": True,
        "inline_input_visible": True,
        "has_trial_notice": False,
        "always_on_top": True,
        "frameless": True,
        "collapsed_after_toggle": True,
    }
    assert created[0]._resources_released is True


def test_v103_startup_authorized_permissions_and_screen_consent_ready_without_manual_clicks(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tmp_repo = _isolated_repo(tmp_path, "startup_perms")
    data_dir = tmp_repo / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    # Pre-authorized persisted resource permissions (mirroring user's existing data/permissions_state.json)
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
    rt = build_runtime(tmp_repo, offline=True)
    try:
        assert rt.persistent_permissions.is_resource_enabled("screen") is True
        assert rt.persistent_permissions.is_resource_enabled("microphone") is True
        assert rt.persistent_permissions.is_resource_enabled("keyboard_mouse") is True
        assert rt.capture.screen_enabled is True
        assert rt.config.screen_share_on_startup is True

        # Simulate online GUI launch (non-offscreen) for activate_screen_sharing_on_startup
        rt.config.offline_only = False
        rt.router.offline_only = False
        monkeypatch.setenv("QT_QPA_PLATFORM", "windows")
        assert JarvisRuntime.activate_screen_sharing_on_startup(rt) is True
        assert rt.screen_consent.is_active() is True
        assert rt.router.screen_cloud_allowed() is True

        # Revoking once (e.g. STOP) prevents startup helper from re-granting automatically
        rt.screen_consent.revoke()
        assert JarvisRuntime.activate_screen_sharing_on_startup(rt) is False
        assert rt.screen_consent.is_active() is False
    finally:
        rt.shutdown()


def test_v103_floating_cloud_controls_screen_ai_one_click_text_voice_and_expand_collapse(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    _app = QApplication.instance() or QApplication([])
    tmp_repo = _isolated_repo(tmp_path, "cloud_controls")
    rt = build_runtime(tmp_repo, offline=True)
    rt.router.offline_only = False
    rt.persistent_permissions.set_resource_permission("screen", True)
    rt.capture.screen_enabled = True
    rt.screen_consent.grant()
    fake_live = _FakeLiveVoice(rt)
    rt.live_voice = fake_live

    win = JarvisMainWindow(rt)
    try:
        # Enter everyday floating cloud mode (Mission Center stays hidden)
        win.switch_to_compact(force_skydive=True)
        assert win.isVisible() is False
        assert win.skydive_bar.is_active is True
        assert win.skydive_bar.screen_ai_active is True
        assert win.skydive_bar.screen_ai_label == "Pantalla IA: ON"
        assert win.btn_cloud_screen.text() == "PANTALLA IA: ON"

        # Expand pill to access clean v107 inline controls & menu
        win.skydive_bar.expand_bar(now=1.0)
        assert win.skydive_bar.is_collapsed is False
        _render_bar(win.skydive_bar)
        assert not win.skydive_bar._wave_rect.isEmpty()
        assert not win.skydive_bar._inline_input_rect.isEmpty()
        assert not win.skydive_bar._stop_btn_rect.isEmpty()
        assert not win.skydive_bar._menu_btn_rect.isEmpty()

        # 1) 1-click Screen AI disable via floating bar helper/menu
        win.skydive_bar._quick_toggle_screen_ai()
        assert rt.screen_consent.is_active() is False
        assert rt.capture.screen_enabled is False
        assert win.skydive_bar.screen_ai_active is False
        assert win.skydive_bar.screen_ai_label == "Pantalla IA: OFF"
        assert win.btn_cloud_screen.text() == "PANTALLA IA: OFF"

        # 2) Plain text prompt submission via floating bar inline input MUST NOT reactivate revoked Screen AI
        win.skydive_bar.inline_input.setText("¿Qué hora es?")
        win.skydive_bar.inline_input.returnPressed.emit()
        assert fake_live.submitted_texts == ["¿Qué hora es?"]
        assert rt.screen_consent.is_active() is False
        assert rt.capture.screen_enabled is False

        # 3) Explicit 1-click re-enable of Screen AI via floating bar helper/menu
        win.skydive_bar._quick_toggle_screen_ai()
        assert rt.screen_consent.is_active() is True
        assert rt.capture.screen_enabled is True
        assert win.skydive_bar.screen_ai_label == "Pantalla IA: ON"
        assert win.btn_cloud_screen.text() == "PANTALLA IA: ON"

        # 4) Opening full Mission Center via menu/helper keeps all 8 tabs + LLAMADAS: AUTO intact
        assert win.skydive_bar.open_mission_center() is True
        assert win.isVisible() is True
        assert win.tabs.count() == 8
        assert win.tabs.tabText(0) == "Centro de Misión"
        assert win.btn_call_audio.text() == "📞 LLAMADAS: AUTO"
        assert rt.voice.call_audio_mode == "auto"
        assert "WASAPI loopback" in win.btn_call_audio.toolTip()

        # 5) Collapse button returns cleanly to floating cloud without losing state
        win.btn_compact.click()
        assert win.isVisible() is False
        assert win.skydive_bar.is_active is True
        assert win.compact_orb.isVisible() is False
    finally:
        win.close()
        rt.shutdown()


def test_v103_stop_cancels_tasks_revokes_screen_ai_and_pause_resume_never_reactivates_screen_ai(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    _app = QApplication.instance() or QApplication([])
    tmp_repo = _isolated_repo(tmp_path, "stop_and_pause_sync")
    rt = build_runtime(tmp_repo, offline=True)
    rt.router.offline_only = False
    rt.persistent_permissions.set_resource_permission("screen", True)
    rt.capture.screen_enabled = True
    rt.screen_consent.grant()
    fake_live = _FakeLiveVoice(rt)
    rt.live_voice = fake_live

    stop_all_reasons: list[str] = []
    orig_stop_all = rt.orchestrator.stop_all

    def _spy_stop_all(reason: str = "") -> dict[str, Any]:
        stop_all_reasons.append(reason)
        return orig_stop_all(reason)

    monkeypatch.setattr(rt.orchestrator, "stop_all", _spy_stop_all)
    monkeypatch.setattr(vis_mod, "trigger_visual_safety_stop", lambda **_kw: None)
    monkeypatch.setattr(wc_mod, "release_all_held_inputs", lambda: {"ok": True}, raising=False)

    win = JarvisMainWindow(rt)
    try:
        win.switch_to_compact(force_skydive=True)
        win.skydive_bar.expand_bar(now=1.0)
        _render_bar(win.skydive_bar)
        assert win.skydive_bar.screen_ai_label == "Pantalla IA: ON"

        # Press prominent STOP button on floating cloud
        win.skydive_bar.mousePressEvent(
            _mouse_event(QEvent.Type.MouseButtonPress, win.skydive_bar._stop_btn_rect.center())
        )
        assert len(stop_all_reasons) >= 1
        assert len(fake_live.stop_calls) == 1
        assert fake_live.voice_control_state == "stopped"
        assert rt.screen_consent.is_active() is False
        assert rt.capture.screen_enabled is False
        assert rt.perception.context_store.paused is True
        assert win.skydive_bar.live_state == "stopped"
        assert win.skydive_bar.live_state_label == "Detenido (STOP)"
        assert win.skydive_bar.screen_ai_label == "Pantalla IA: OFF"
        assert win.btn_cloud_screen.text() == "PANTALLA IA: OFF"
        assert win.btn_screen.text() == "👁 PANTALLA OFF"

        # Explicit Pause/Resume cycle on floating cloud lifts voice state -> listening
        # WITHOUT reactivating revoked Screen AI!
        win.skydive_bar.mousePressEvent(
            _mouse_event(QEvent.Type.MouseButtonPress, win.skydive_bar._pause_btn_rect.center())
        )
        assert win.skydive_bar.live_state == "listening"
        assert win.skydive_bar.live_state_label == "Escuchando"
        assert fake_live.resume_calls[-1]["reactivate_screen"] is False
        assert rt.screen_consent.is_active() is False
        assert rt.capture.screen_enabled is False
        assert win.skydive_bar.screen_ai_label == "Pantalla IA: OFF"

        # Pause again -> Pausado, then Resume -> Escuchando, still Pantalla IA: OFF
        win.skydive_bar.mousePressEvent(
            _mouse_event(QEvent.Type.MouseButtonPress, win.skydive_bar._pause_btn_rect.center())
        )
        assert win.skydive_bar.live_state == "paused"
        assert win.skydive_bar.live_state_label == "Pausado"
        assert len(fake_live.pause_calls) == 1
        assert rt.screen_consent.is_active() is False

        win.skydive_bar.mousePressEvent(
            _mouse_event(QEvent.Type.MouseButtonPress, win.skydive_bar._pause_btn_rect.center())
        )
        assert win.skydive_bar.live_state == "listening"
        assert fake_live.resume_calls[-1]["reactivate_screen"] is False
        assert rt.screen_consent.is_active() is False
        assert rt.capture.screen_enabled is False

        # Live voice_state bus events also sync cloud indicator accurately
        rt.event_bus.publish("agent.voice_state", {"state": "paused", "status": "Pausado"})
        win.skydive_bar.process_pending_events(now=2.0)
        assert win.skydive_bar.live_state == "paused"
        assert win.skydive_bar.live_state_label == "Pausado"

        rt.event_bus.publish("agent.voice_state", {"state": "stopped"})
        win.skydive_bar.process_pending_events(now=2.5)
        assert win.skydive_bar.live_state == "stopped"
        assert win.skydive_bar.live_state_label == "Detenido (STOP)"
        assert rt.screen_consent.is_active() is False
    finally:
        win.close()
        rt.shutdown()


def test_v103_llamadas_auto_cycles_modes_and_is_strictly_passive_audio_listening(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    _app = QApplication.instance() or QApplication([])
    rt = build_runtime(_isolated_repo(tmp_path, "llamadas_auto"), offline=True)
    rt.live_voice = _FakeLiveVoice(rt)
    win = JarvisMainWindow(rt)
    try:
        assert rt.voice.call_audio_mode == "auto"
        assert win.btn_call_audio.text() == "📞 LLAMADAS: AUTO"
        win._cycle_call_audio_mode()
        assert rt.voice.call_audio_mode == "on"
        assert win.btn_call_audio.text() == "📞 LLAMADAS: SIEMPRE ON"
        win._cycle_call_audio_mode()
        assert rt.voice.call_audio_mode == "off"
        assert win.btn_call_audio.text() == "📞 LLAMADAS: OFF"
        win._cycle_call_audio_mode()
        assert rt.voice.call_audio_mode == "auto"
        assert win.btn_call_audio.text() == "📞 LLAMADAS: AUTO"
    finally:
        win.close()
        rt.shutdown()
