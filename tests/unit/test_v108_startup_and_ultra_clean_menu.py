from __future__ import annotations

import json
import shutil
from pathlib import Path
from typing import Any

import pytest
from PySide6.QtWidgets import QApplication, QMessageBox

import jarvis.tools.visual_agent as vis_mod
import jarvis.tools.windows_control as wc_mod
import jarvis.ui.desktop as desktop_mod
from jarvis.app import JarvisRuntime, build_runtime
from jarvis.ui.desktop import JarvisMainWindow, launch_desktop_ui
from jarvis.voice.live_session import LiveVoiceBridge

REPO_ROOT = Path(__file__).resolve().parents[2]


def _isolated_repo(tmp_path: Path, name: str, *, with_authorized_perms: bool = True) -> Path:
    tmp_repo = tmp_path / name
    tmp_repo.mkdir(parents=True, exist_ok=True)
    shutil.copytree(REPO_ROOT / "configs", tmp_repo / "configs")
    if with_authorized_perms:
        data_dir = tmp_repo / "data"
        data_dir.mkdir(parents=True, exist_ok=True)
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
    return tmp_repo


def _menu_actions(menu: Any) -> list[Any]:
    return [a for a in menu.actions() if a.text()]


def _menu_map(menu: Any) -> dict[str, Any]:
    return {a.text(): a for a in menu.actions() if a.text()}


class _SpyLiveVoice:
    def __init__(self, runtime: Any) -> None:
        self.runtime = runtime
        self.voice_control_state = "listening"
        self._visual_paused = False
        self.pause_calls: list[str] = []
        self.resume_calls: list[dict[str, Any]] = []
        self.stop_calls: list[dict[str, Any]] = []

    def pause_session(self, source: str = "ui") -> dict[str, Any]:
        self.voice_control_state = "paused"
        self._visual_paused = True
        self.pause_calls.append(source)
        return {"ok": True, "state": "paused"}

    def resume_session(self, *, reactivate_screen: bool = False, source: str = "ui") -> dict[str, Any]:
        src = str(source or "ui").strip().lower()
        if self.voice_control_state == "stopped" and (src.startswith("voice") or src in ("stt", "paused_stt")):
            return {"ok": False, "state": "stopped", "screen_reactivated": False}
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

    def on_bar_dismissed(self, *, stopped: bool = False) -> None:
        return None

    def on_bar_shown(self) -> None:
        return None

    def interrupt_audio(self) -> None:
        return None


def test_v108_startup_activation_order_screen_consent_before_live_voice_and_window_zero_modal(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """In GUI launch, perception.start_background() -> activate_screen_sharing_on_startup()
    runs strictly BEFORE start_live_voice() and JarvisMainWindow(runtime), with ZERO modal dialogs."""
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    app = QApplication.instance() or QApplication([])

    repo = _isolated_repo(tmp_path, "v108_startup_order", with_authorized_perms=True)
    rt = build_runtime(repo, offline=True)
    rt.config.offline_only = False
    rt.router.offline_only = False
    rt.config.screen_share_on_startup = True
    assert rt.persistent_permissions.is_resource_enabled("screen") is True
    assert rt.persistent_permissions.is_resource_enabled("microphone") is True
    assert rt.capture.screen_enabled is True
    assert rt.screen_consent.is_active() is False

    events: list[str] = []
    screen_state_at_call: dict[str, bool] = {}
    modal_prompts: list[str] = []

    def _forbid_modal(*_args: Any, **_kwargs: Any) -> Any:
        modal_prompts.append("modal_shown")
        return QMessageBox.StandardButton.No

    monkeypatch.setattr(QMessageBox, "question", _forbid_modal)
    monkeypatch.setattr(QMessageBox, "information", _forbid_modal)

    monkeypatch.setattr(
        rt.perception,
        "start_background",
        lambda: events.append("perception.start_background"),
    )

    orig_activate = JarvisRuntime.activate_screen_sharing_on_startup

    def _spy_activate() -> bool:
        events.append("activate_screen_sharing_on_startup")
        ok = orig_activate(rt)
        screen_state_at_call["after_activate"] = rt.screen_consent.is_active()
        return ok

    def _spy_start_live_voice() -> bool:
        events.append("start_live_voice")
        screen_state_at_call["at_start_live_voice"] = rt.screen_consent.is_active()
        screen_state_at_call["cloud_allowed_at_start_live_voice"] = rt.router.screen_cloud_allowed()
        return True

    monkeypatch.setattr(rt, "activate_screen_sharing_on_startup", _spy_activate)
    monkeypatch.setattr(rt, "start_live_voice", _spy_start_live_voice)

    class _FakeWin:
        def __init__(self, runtime_arg: Any) -> None:
            events.append("JarvisMainWindow")
            screen_state_at_call["at_window_init"] = runtime_arg.screen_consent.is_active()
            screen_state_at_call["cloud_allowed_at_window_init"] = runtime_arg.router.screen_cloud_allowed()
            self.compact_called = False
            self.released = False

        def _refresh_cloud_screen_ui(self) -> None:
            events.append("_refresh_cloud_screen_ui")

        def switch_to_compact(self, *, force_skydive: bool = False) -> None:
            self.compact_called = force_skydive
            events.append("switch_to_compact")

        def show(self) -> None:
            events.append("show")

        def _release_ui_resources(self) -> None:
            self.released = True

    monkeypatch.setattr(desktop_mod, "JarvisMainWindow", _FakeWin)
    monkeypatch.setattr(app, "setQuitOnLastWindowClosed", lambda _v: None)
    monkeypatch.setattr(app, "exec", lambda: 0)
    monkeypatch.setattr(rt, "shutdown", lambda: events.append("shutdown"))

    # Simulate non-offscreen GUI branch safely with mocked window/voice/perception
    monkeypatch.setenv("QT_QPA_PLATFORM", "windows")
    rc = launch_desktop_ui(rt, compact=True)
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")

    assert rc == 0
    assert modal_prompts == []
    assert events[:6] == [
        "perception.start_background",
        "activate_screen_sharing_on_startup",
        "start_live_voice",
        "JarvisMainWindow",
        "_refresh_cloud_screen_ui",
        "switch_to_compact",
    ]
    assert screen_state_at_call == {
        "after_activate": True,
        "at_start_live_voice": True,
        "cloud_allowed_at_start_live_voice": True,
        "at_window_init": True,
        "cloud_allowed_at_window_init": True,
    }


def test_v108_mission_center_manual_cloud_screen_toggle_still_requires_confirmation_after_revocation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Mission Center _toggle_cloud_screen still asks explicit QMessageBox.question when re-enabling
    after manual revocation, while startup itself shows zero modals."""
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    _app = QApplication.instance() or QApplication([])
    rt = build_runtime(_isolated_repo(tmp_path, "v108_manual_confirm"), offline=True)
    rt.config.offline_only = False
    rt.router.offline_only = False
    rt.capture.screen_enabled = True
    rt.screen_consent.revoke()

    prompts: list[str] = []

    def _ask_no(*_args: Any, **_kwargs: Any) -> QMessageBox.StandardButton:
        prompts.append("question")
        return QMessageBox.StandardButton.No

    win = JarvisMainWindow(rt)
    try:
        monkeypatch.setattr(QMessageBox, "question", _ask_no)
        win._toggle_cloud_screen()
        assert prompts == ["question"]
        assert rt.screen_consent.is_active() is False

        monkeypatch.setattr(QMessageBox, "question", lambda *_a, **_k: QMessageBox.StandardButton.Yes)
        win._toggle_cloud_screen()
        assert rt.screen_consent.is_active() is True
    finally:
        win.close()
        rt.shutdown()


def test_v108_ultra_clean_menu_zero_settings_wall_dynamic_items_and_helpers_preserved(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """⋯ menu has ZERO Ajustes/settings submenu wall, concise single read-only status line,
    dynamic 'Ver última respuesta' & 'Quitar marcas', and preserves all programmatic helpers + Mission Center."""
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    _app = QApplication.instance() or QApplication([])
    rt = build_runtime(_isolated_repo(tmp_path, "v108_ultra_clean_menu"), offline=True)
    rt.config.offline_only = False
    rt.router.offline_only = False
    rt.capture.screen_enabled = True
    rt.screen_consent.grant()
    rt.live_voice = _SpyLiveVoice(rt)
    monkeypatch.setattr(vis_mod, "trigger_visual_safety_stop", lambda **_kw: None)
    monkeypatch.setattr(vis_mod, "trigger_visual_pause", lambda **_kw: None)
    monkeypatch.setattr(wc_mod, "release_all_held_inputs", lambda: {"ok": True}, raising=False)

    win = JarvisMainWindow(rt)
    try:
        win.switch_to_compact(force_skydive=True)
        bar = win.skydive_bar

        # 1) Initial clean listening menu (no reply yet, no annotations yet, not stopped)
        menu = bar.build_context_menu()
        actions = _menu_actions(menu)
        items = _menu_map(menu)

        # ZERO submenus (no Ajustes configuration wall!)
        assert all(a.menu() is None for a in menu.actions())
        for forbidden in (
            "Ajustes",
            "Tema",
            "Modo",
            "Velocidad",
            "Color de guía",
            "Atajo",
            "Instrucciones personalizadas",
            "voz hablada",
            "Icono mínimo",
            "Barra siempre visible",
            "Compartir pantalla con IA",
            "trial",
            "preview",
        ):
            assert not any(forbidden.lower() in k.lower() for k in items), f"Unexpected config item: {forbidden}"

        # Concise read-only status line at top
        status_act = actions[0]
        assert status_act.isEnabled() is False
        assert "Voz: Escuchando" in status_act.text()
        assert "Pantalla IA: Activa" in status_act.text()

        # Core minimal actions present; dynamic items ABSENT when empty/inactive
        expected_core = {
            "Pausar voz",
            "Silenciar micrófono",
            "Desactivar Pantalla IA",
            "Detener todo (STOP)",
            "Contraer a nubecita",
            "Abrir Centro de Misión",
            "Ocultar barra",
        }
        assert expected_core.issubset(set(items.keys()))
        assert "Ver última respuesta" not in items
        assert "Quitar marcas" not in items
        assert "Quitar marcas de pantalla" not in items
        assert "Reactivar todo" not in items

        # 2) Dynamic 'Ver última respuesta' appears ONLY once a reply exists, and opens reply card
        rt.event_bus.publish("agent.skydive_bar", {"action": "text", "text": "Respuesta breve lista."})
        bar.process_pending_events(now=2.0)
        assert bar.reply_card_visible is False
        items_reply = _menu_map(bar.build_context_menu())
        assert "Ver última respuesta" in items_reply
        items_reply["Ver última respuesta"].trigger()
        assert bar.reply_card_visible is True
        assert bar.reply_text == "Respuesta breve lista."
        bar.hide_reply_card()

        # 3) Dynamic 'Quitar marcas' appears ONLY while annotations are active, and clears them
        rt.event_bus.publish(
            "agent.guidance",
            {"action": "show", "annotations": [{"kind": "oval", "x": 120, "y": 140, "w": 60, "h": 28}]},
        )
        bar.process_pending_events(now=3.0)
        assert bar.has_active_annotations is True
        items_marks = _menu_map(bar.build_context_menu())
        assert "Quitar marcas" in items_marks
        items_marks["Quitar marcas"].trigger()
        assert bar.has_active_annotations is False
        assert "Quitar marcas" not in _menu_map(bar.build_context_menu())

        # 4) All programmatic helper methods remain intact & working
        bar._set_bar_theme("dark")
        assert bar._bar_theme() == "dark"
        bar._set_action_mode("guide")
        assert bar.action_mode == "guide"
        bar._set_skydive_speed("normal")
        assert bar.skydive_speed == "normal"
        bar._set_guide_color("#22c55e")
        assert str(rt.voice.skydive_guide_color).lower() == "#22c55e"
        assert bar._set_skydive_hotkey("alt+space") == "alt+space"
        assert win._skydive_hotkey.summon_hotkey == "alt+space"
        assert bar._open_custom_instructions_dialog(text_override="Respuestas cortas.") == "Respuestas cortas."
        assert bar.skydive_custom_instructions == "Respuestas cortas."
        bar._toggle_spoken_voice_mode()
        assert bar._set_minimal_dock_pref(False) is False
        assert bar._quick_toggle_screen_ai() is False
        assert rt.screen_consent.is_active() is False

        # 5) Mission Center still accessible with all 8 tabs & settings intact
        items_mc = _menu_map(bar.build_context_menu())
        items_mc["Abrir Centro de Misión"].trigger()
        assert win.isVisible() is True
        assert win.tabs.count() == 8
        assert win.btn_call_audio.text() == "📞 LLAMADAS: AUTO"
        assert win._show_skydive_instructions_dialog(text_override="Respuestas breves.") == "Respuestas breves."
        assert win.skydive_instructions_input.text() == "Respuestas breves."
    finally:
        win.close()
        rt.shutdown()


def test_v108_stop_reactivate_all_one_click_vs_pause_resume_preserves_revoked_screen_ai(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """After STOP:
    - Screen AI is revoked, perception paused, speech NEVER lifts STOP or re-enables Screen AI.
    - ⋯ menu offers 1-click 'Reactivar todo' that restores voice + perception + already-authorized
      screen_share_on_startup in ONE click (while respecting offline/permission/config guards).
    - 'Reanudar voz' from Pause (or from STOP) NEVER reactivates manually-revoked Screen AI."""
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    vis_mod.clear_visual_safety_stop()
    vis_mod.clear_visual_pause()
    _app = QApplication.instance() or QApplication([])

    repo = _isolated_repo(tmp_path, "v108_stop_reactivate", with_authorized_perms=True)
    rt = build_runtime(repo, offline=True)
    rt.config.offline_only = False
    rt.router.offline_only = False
    rt.config.screen_share_on_startup = True
    rt.capture.screen_enabled = True
    rt.screen_consent.grant()
    bridge = LiveVoiceBridge(rt, model="synthetic-only")
    rt.live_voice = bridge

    monkeypatch.setattr(wc_mod, "release_all_held_inputs", lambda: {"ok": True}, raising=False)

    win = JarvisMainWindow(rt)
    try:
        win.switch_to_compact(force_skydive=True)
        bar = win.skydive_bar

        # 1) STOP revokes Screen AI, pauses perception, stops voice, and sets visual safety stop
        bar._trigger_stop_action()
        assert bar.live_state == "stopped"
        assert bridge.voice_control_state == "stopped"
        assert rt.screen_consent.is_active() is False
        assert rt.capture.screen_enabled is False
        assert rt.perception.context_store.paused is True
        assert vis_mod.is_visual_safety_stop_set() is True

        # Voice speech attempt while stopped MUST NEVER self-reactivate STOP or Screen AI
        denied = bridge.resume_session(reactivate_screen=True, source="voice")
        assert denied["ok"] is False
        assert bridge.voice_control_state == "stopped"
        assert rt.screen_consent.is_active() is False

        # Menu in stopped state exposes 'Reactivar todo' AND 'Reanudar voz'
        stopped_items = _menu_map(bar.build_context_menu())
        assert "Reactivar todo" in stopped_items
        assert "Reanudar voz" in stopped_items
        assert any("Detenido (STOP)" in k and "Desactivada" in k for k in stopped_items)

        # 2) 1-click 'Reactivar todo' restores voice + perception + pre-authorized Screen AI
        stopped_items["Reactivar todo"].trigger()
        assert bar.live_state == "listening"
        assert bridge.voice_control_state == "listening"
        assert rt.perception.context_store.paused is False
        assert vis_mod.is_visual_safety_stop_set() is False
        assert rt.screen_consent.is_active() is True
        assert rt.capture.screen_enabled is True
        assert rt.router.screen_cloud_allowed() is True
        assert bar.screen_ai_active is True
        assert win.btn_cloud_screen.text() == "PANTALLA IA: ON"
        assert win.btn_perc_pause.text() == "▶ PERCEPCIÓN ACTIVA"
        assert "Reactivar todo" not in _menu_map(bar.build_context_menu())

        # 3) If screen_share_on_startup is False, 'Reactivar todo' restores voice + perception ONLY (Screen AI stays OFF)
        rt.config.screen_share_on_startup = False
        bar._trigger_stop_action()
        assert rt.screen_consent.is_active() is False
        _menu_map(bar.build_context_menu())["Reactivar todo"].trigger()
        assert bridge.voice_control_state == "listening"
        assert rt.perception.context_store.paused is False
        assert rt.screen_consent.is_active() is False
        assert rt.capture.screen_enabled is False
        rt.config.screen_share_on_startup = True

        # 4) STOP -> 'Reanudar voz' (NOT 'Reactivar todo') resumes voice ONLY, keeping Screen AI OFF
        bar._trigger_stop_action()
        assert rt.screen_consent.is_active() is False
        _menu_map(bar.build_context_menu())["Reanudar voz"].trigger()
        assert bar.live_state == "listening"
        assert bridge.voice_control_state == "listening"
        assert rt.screen_consent.is_active() is False
        assert rt.capture.screen_enabled is False

        # 5) Pause -> 'Reanudar voz' (and 'Reactivar todo' NOT shown in paused state) keeps revoked Screen AI OFF
        _menu_map(bar.build_context_menu())["Pausar voz"].trigger()
        assert bar.is_paused is True
        assert bridge.voice_control_state == "paused"
        paused_items = _menu_map(bar.build_context_menu())
        assert "Reactivar todo" not in paused_items
        assert "Reanudar voz" in paused_items
        paused_items["Reanudar voz"].trigger()
        assert bar.is_paused is False
        assert bridge.voice_control_state == "listening"
        assert rt.screen_consent.is_active() is False
        assert rt.capture.screen_enabled is False
    finally:
        vis_mod.clear_visual_safety_stop()
        vis_mod.clear_visual_pause()
        bridge.stop()
        win.close()
        rt.shutdown()
