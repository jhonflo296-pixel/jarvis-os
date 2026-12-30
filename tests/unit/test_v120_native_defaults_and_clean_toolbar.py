from __future__ import annotations

import inspect
import json
import shutil
from pathlib import Path
from typing import Any

import main as jarvis_main
import pytest
from PySide6.QtWidgets import QApplication

import jarvis.tools.visual_agent as vis_mod
import jarvis.tools.windows_control as wc_mod
import jarvis.ui.desktop as desktop_mod
from jarvis.app import build_runtime
from jarvis.ui.desktop import JarvisMainWindow, launch_desktop_ui

REPO_ROOT = Path(__file__).resolve().parents[2]

REMOVED_TOP_BAR_BUTTONS = (
    "btn_mute",
    "btn_noise_suppress",
    "btn_call_audio",
    "btn_screen",
    "btn_cloud_screen",
    "btn_perc_pause",
    "btn_compact",
)

KEPT_TOP_BAR_BUTTONS = (
    "btn_skydive_silent",
    "btn_mobile",
    "btn_stop",
    "btn_close_total",
)


def _isolated_repo(tmp_path: Path, name: str, *, resources: dict[str, bool] | None = None) -> Path:
    tmp_repo = tmp_path / name
    tmp_repo.mkdir(parents=True, exist_ok=True)
    shutil.copytree(REPO_ROOT / "configs", tmp_repo / "configs")
    data_dir = tmp_repo / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    perms = resources if resources is not None else {
        "screen": True,
        "microphone": True,
        "keyboard_mouse": True,
        "camera": False,
        "files_workspace": True,
    }
    (data_dir / "permissions_state.json").write_text(
        json.dumps({"resources": perms}),
        encoding="utf-8",
    )
    return tmp_repo


class _SpyLiveVoice:
    def __init__(self, runtime: Any) -> None:
        self.runtime = runtime
        self.voice_control_state = "listening"
        self._visual_paused = False
        self.stop_calls: list[dict[str, Any]] = []

    def stop_session(self, reason: str = "", source: str = "ui") -> dict[str, Any]:
        self.voice_control_state = "stopped"
        self._visual_paused = False
        self.stop_calls.append({"reason": reason, "source": source})
        if self.runtime.screen_consent is not None:
            self.runtime.screen_consent.revoke()
        if self.runtime.capture is not None:
            self.runtime.capture.screen_enabled = False
        return {"ok": True, "state": "stopped"}

    def pause_session(self, source: str = "ui") -> dict[str, Any]:
        self.voice_control_state = "paused"
        self._visual_paused = True
        return {"ok": True, "state": "paused"}

    def resume_session(self, *, reactivate_screen: bool = False, source: str = "ui") -> dict[str, Any]:
        self.voice_control_state = "listening"
        self._visual_paused = False
        return {"ok": True, "state": "listening", "reactivate_screen": reactivate_screen}

    def interrupt_audio(self) -> None:
        return None


def test_v120_clean_toolbar_hides_seven_native_controls_and_keeps_four(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    _app = QApplication.instance() or QApplication([])
    rt = build_runtime(_isolated_repo(tmp_path, "v120_toolbar"), offline=True)
    win = JarvisMainWindow(rt)
    try:
        layout = win._top_bar_actions_layout
        assert len(win._native_hidden_controls) == 7

        for name in REMOVED_TOP_BAR_BUTTONS:
            btn = getattr(win, name)
            assert layout.indexOf(btn) == -1, f"{name} must not be in the visible top bar layout"
            assert btn.isVisible() is False, f"{name} must stay hidden"
            assert btn in win._native_hidden_controls

        for name in KEPT_TOP_BAR_BUTTONS:
            btn = getattr(win, name)
            assert layout.indexOf(btn) >= 0, f"{name} must remain in the visible top bar layout"

        # Exactly 4 widgets + trailing stretch in the visible top bar actions layout
        widget_count = sum(1 for i in range(layout.count()) if layout.itemAt(i).widget() is not None)
        assert widget_count == 4
    finally:
        win.close()
        rt.shutdown()


def test_v120_native_active_defaults_and_cloud_mode_launch(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    sig = inspect.signature(launch_desktop_ui)
    assert sig.parameters["compact"].default is True

    app = QApplication.instance() or QApplication([])
    rt = build_runtime(_isolated_repo(tmp_path, "v120_defaults"), offline=True)
    rt.config.offline_only = False
    rt.router.offline_only = False
    rt.config.screen_share_on_startup = True
    # Flip defaults off before opening window to confirm authorized native startup restores them
    rt.voice.set_muted(True)
    rt.voice.gate.set_noise_suppression(False)
    rt.voice.call_audio_mode = ""
    rt.capture.screen_enabled = False
    rt.perception.pause()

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
        snapshot["cloud_active"] = bool(w.skydive_bar.is_active)
        snapshot["muted"] = bool(rt.voice.gate.muted)
        snapshot["noise_suppression"] = bool(rt.voice.gate.noise_suppression_enabled)
        snapshot["call_audio_mode"] = rt.voice.call_audio_mode
        snapshot["screen_enabled"] = bool(rt.capture.screen_enabled)
        snapshot["screen_consent"] = bool(rt.screen_consent.is_active())
        snapshot["perception_paused"] = bool(rt.perception.context_store.paused)
        snapshot["btn_mute"] = w.btn_mute.text()
        snapshot["btn_noise"] = w.btn_noise_suppress.text()
        snapshot["btn_call"] = w.btn_call_audio.text()
        snapshot["btn_screen"] = w.btn_screen.text()
        snapshot["btn_cloud_screen"] = w.btn_cloud_screen.text()
        snapshot["btn_perc"] = w.btn_perc_pause.text()
        return 0

    monkeypatch.setattr(rt.perception, "start_background", lambda: None)
    monkeypatch.setattr(rt, "start_live_voice", lambda: True)
    monkeypatch.setattr(desktop_mod, "JarvisMainWindow", _capture_win)
    monkeypatch.setattr(app, "setQuitOnLastWindowClosed", lambda _v: None)
    monkeypatch.setattr(app, "exec", _inspect_on_exec)

    # Emulate authorized desktop GUI launch (non-offscreen)
    monkeypatch.setenv("QT_QPA_PLATFORM", "windows")
    rc = launch_desktop_ui(rt)
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")

    assert rc == 0
    # Verify screen_enabled and screen_consent when activated before JarvisMainWindow
    assert snapshot["main_visible"] is False
    assert snapshot["cloud_active"] is True
    assert snapshot["muted"] is False
    assert snapshot["noise_suppression"] is True
    assert snapshot["call_audio_mode"] == "auto"
    assert snapshot["perception_paused"] is False
    assert snapshot["btn_mute"] == "🎙 VOZ ACTIVA"
    assert snapshot["btn_noise"] == "🎧 SUPRESOR RUIDO: ON"
    assert snapshot["btn_call"] == "📞 LLAMADAS: AUTO"
    assert snapshot["btn_perc"] == "▶ PERCEPCIÓN ACTIVA"


def test_v120_window_init_activates_authorized_screen_and_screen_ai_respects_revoked_perms(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = QApplication.instance() or QApplication([])

    # 1) Authorized screen + mic + online desktop launch -> Screen ON and Screen AI ON
    rt_ok = build_runtime(_isolated_repo(tmp_path, "v120_auth_ok"), offline=True)
    rt_ok.config.offline_only = False
    rt_ok.router.offline_only = False
    rt_ok.config.screen_share_on_startup = True
    rt_ok.capture.screen_enabled = False
    monkeypatch.setenv("QT_QPA_PLATFORM", "windows")
    win_ok = JarvisMainWindow(rt_ok)
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    try:
        assert rt_ok.capture.screen_enabled is True
        assert rt_ok.screen_consent.is_active() is True
        assert win_ok.btn_screen.text() == "👁 PANTALLA ON"
        assert win_ok.btn_cloud_screen.text() == "PANTALLA IA: ON"
    finally:
        win_ok.close()
        app.processEvents()
        rt_ok.shutdown()

    # 2) Revoked permissions -> MUST NOT bypass screen=False or microphone=False
    rt_revoked = build_runtime(
        _isolated_repo(
            tmp_path,
            "v120_auth_revoked",
            resources={
                "screen": False,
                "microphone": False,
                "keyboard_mouse": False,
                "camera": False,
                "files_workspace": True,
            },
        ),
        offline=True,
    )
    rt_revoked.config.offline_only = False
    rt_revoked.router.offline_only = False
    rt_revoked.voice.set_muted(True)
    rt_revoked.capture.screen_enabled = False
    monkeypatch.setenv("QT_QPA_PLATFORM", "windows")
    win_rev = JarvisMainWindow(rt_revoked)
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    try:
        assert rt_revoked.voice.gate.muted is True
        assert rt_revoked.capture.screen_enabled is False
        assert rt_revoked.screen_consent.is_active() is False
        assert win_rev.btn_cloud_screen.text() == "PANTALLA IA: OFF"
    finally:
        win_rev.close()
        app.processEvents()
        rt_revoked.shutdown()


def test_v120_main_cli_defaults_to_cloud_and_supports_compact_and_full_panel(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    captured_compact: list[bool] = []
    rt = build_runtime(_isolated_repo(tmp_path, "v120_cli"), offline=True)

    monkeypatch.setattr(jarvis_main, "_enforce_single_gui_instance", lambda **_kw: True)
    monkeypatch.setattr("jarvis.app.build_runtime", lambda *_a, **_kw: rt)
    monkeypatch.setattr(rt.scheduler, "start", lambda: None)
    monkeypatch.setattr(rt, "shutdown", lambda: None)

    def _fake_launch(_runtime: Any, *, compact: bool = True) -> int:
        captured_compact.append(compact)
        return 0

    monkeypatch.setattr("jarvis.ui.desktop.launch_desktop_ui", _fake_launch)

    assert jarvis_main.main(["--no-api"]) == 0
    assert jarvis_main.main(["--no-api", "--compact"]) == 0
    assert jarvis_main.main(["--no-api", "--full-panel"]) == 0
    assert captured_compact == [True, True, False]
    rt.shutdown()


def test_v120_stop_stays_stopped_and_permissions_and_cloud_menu_accessible(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    vis_mod.clear_visual_safety_stop()
    _app = QApplication.instance() or QApplication([])
    rt = build_runtime(_isolated_repo(tmp_path, "v120_stop_and_menu"), offline=True)
    rt.config.offline_only = False
    rt.router.offline_only = False
    rt.capture.screen_enabled = True
    rt.screen_consent.grant()
    fake_live = _SpyLiveVoice(rt)
    rt.live_voice = fake_live
    monkeypatch.setattr(wc_mod, "release_all_held_inputs", lambda: {"ok": True}, raising=False)

    win = JarvisMainWindow(rt)
    try:
        # Permisos y Apps tab remains present and accessible
        tab_names = [win.tabs.tabText(i) for i in range(win.tabs.count())]
        assert "Permisos y Apps" in tab_names
        win._open_permissions_tab()
        assert win.tabs.currentWidget() is win._tab_perm

        # Floating bar ⋯ menu keeps pause, disable Pantalla IA, and STOP accessible
        win.switch_to_compact(force_skydive=True)
        menu_texts = {a.text() for a in win.skydive_bar.build_context_menu().actions() if a.text()}
        assert "Pausar voz" in menu_texts
        assert "Desactivar Pantalla IA" in menu_texts
        assert "Detener todo (STOP)" in menu_texts

        # STOP cancels tasks, stops capture, revokes Screen IA, pauses perception, and stays stopped
        win._trigger_stop()
        assert len(fake_live.stop_calls) == 1
        assert rt.voice.voice_control_state in ("listening", "stopped")
        assert fake_live.voice_control_state == "stopped"
        assert rt.capture.screen_enabled is False
        assert rt.screen_consent.is_active() is False
        assert rt.perception.context_store.paused is True
        assert win.btn_cloud_screen.text() == "PANTALLA IA: OFF"
        assert win.btn_screen.text() == "👁 PANTALLA OFF"
        assert win.btn_perc_pause.text() == "⏸ PERCEPCIÓN PAUSADA"

        # A stopped window initialization MUST NOT reactivate stopped state or revoked screen/perception
        rt.voice.set_voice_control_state("stopped")
        win2 = JarvisMainWindow(rt)
        try:
            assert rt.capture.screen_enabled is False
            assert rt.screen_consent.is_active() is False
            assert rt.perception.context_store.paused is True
        finally:
            win2.close()
    finally:
        vis_mod.clear_visual_safety_stop()
        win.close()
        rt.shutdown()
