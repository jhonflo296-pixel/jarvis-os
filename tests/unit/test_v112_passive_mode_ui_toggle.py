from __future__ import annotations

import json
import shutil
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from PySide6.QtWidgets import QApplication

import jarvis.tools.visual_agent as vis_mod
import jarvis.tools.windows_control as wc_mod
from jarvis.app import build_runtime
from jarvis.ui.desktop import JarvisMainWindow
from jarvis.ui.skydive_bar import SkydiveFloatingBarWidget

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
        self.passive_calls: list[tuple[bool, str]] = []
        self.stop_calls: list[dict[str, Any]] = []
        self.pause_calls: list[str] = []

    def set_passive_listening(self, enabled: bool, *, source: str = "voice") -> dict[str, Any]:
        target = bool(enabled)
        self.passive_calls.append((target, source))
        voice = getattr(self.runtime, "voice", None)
        bus = getattr(self.runtime, "event_bus", None)
        if voice is not None and hasattr(voice, "set_passive_listening"):
            voice.set_passive_listening(target, event_bus=bus, source=source)
        else:
            if voice is not None:
                voice.passive_listening = target
            if bus is not None and hasattr(bus, "publish"):
                bus.publish("agent.passive_listening", {"enabled": target, "source": source})
        return {"ok": True, "passive_listening": target, "source": source}

    def pause_session(self, source: str = "ui") -> dict[str, Any]:
        self.voice_control_state = "paused"
        self._visual_paused = True
        self.pause_calls.append(source)
        return {"ok": True, "state": "paused"}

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


def test_v112_passive_listening_reads_default_true_and_initial_runtime_state(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """passive_listening_enabled reads default True from VoiceSubsystem/runtime, respects False if set,
    and is read-only."""
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    _app = QApplication.instance() or QApplication([])
    rt = build_runtime(_isolated_repo(tmp_path, "v112_default_true"), offline=True)
    bar_default = SkydiveFloatingBarWidget(rt)
    bar_false: SkydiveFloatingBarWidget | None = None
    bar_no_voice: SkydiveFloatingBarWidget | None = None
    try:
        assert bar_default.passive_listening_enabled is True
        with pytest.raises(AttributeError):
            bar_default.passive_listening_enabled = False  # type: ignore[misc]

        rt.voice.passive_listening = False
        bar_false = SkydiveFloatingBarWidget(rt)
        assert bar_false.passive_listening_enabled is False

        stub_rt = SimpleNamespace(voice=None, event_bus=None)
        bar_no_voice = SkydiveFloatingBarWidget(stub_rt)
        assert bar_no_voice.passive_listening_enabled is True
    finally:
        bar_default.close()
        if bar_false is not None:
            bar_false.close()
        if bar_no_voice is not None:
            bar_no_voice.close()
        rt.shutdown()


def test_v112_toggle_passive_listening_via_live_voice_voice_fallback_and_clean_menu(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """toggle_passive_listening() flips ON/OFF cleanly via live_voice and voice fallback,
    reflects in ⋯ menu with 0 submenus and full v107/v108 ultra-clean menu + 344x44 contracts."""
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    _app = QApplication.instance() or QApplication([])
    rt = build_runtime(_isolated_repo(tmp_path, "v112_toggle_menu"), offline=True)
    rt.config.offline_only = False
    rt.router.offline_only = False
    rt.capture.screen_enabled = True
    rt.screen_consent.grant()
    spy_lv = _SpyLiveVoice(rt)
    rt.live_voice = spy_lv

    win = JarvisMainWindow(rt)
    try:
        win.switch_to_compact(force_skydive=True)
        bar = win.skydive_bar

        # Bar surface dimensions (344x44) and minimal controls strictly untouched
        assert (bar.width(), bar.height()) == (bar.COMPACT_WIDTH, bar.COMPACT_HEIGHT)
        assert (bar.width(), bar.height()) == (344, 44)
        assert set(bar.visible_bar_controls.keys()) == {"voice_pause", "inline_input", "stop", "menu", "close"}
        assert bar.passive_listening_enabled is True

        # 1) Initial ⋯ menu preserves ALL v107/v108 contracts (0 submenus, no forbidden settings words)
        menu = bar.build_context_menu()
        actions = _menu_actions(menu)
        items = _menu_map(menu)
        assert all(a.menu() is None for a in menu.actions())
        assert actions[0].isEnabled() is False
        assert actions[0].text() == "Voz: Escuchando · Pantalla IA: Activa"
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
            "beta",
            "experimental",
        ):
            assert not any(forbidden.lower() in k.lower() for k in items), f"Forbidden menu token: {forbidden}"

        assert "Desactivar escucha pasiva" in items
        assert "Activar escucha pasiva" not in items

        # 2) Trigger menu toggle -> OFF via live_voice.set_passive_listening
        items["Desactivar escucha pasiva"].trigger()
        assert bar.passive_listening_enabled is False
        assert spy_lv.passive_calls == [(False, "skydive_bar")]

        menu_off = bar.build_context_menu()
        items_off = _menu_map(menu_off)
        assert all(a.menu() is None for a in menu_off.actions())
        assert "Activar escucha pasiva" in items_off
        assert "Desactivar escucha pasiva" not in items_off

        # 3) Trigger menu toggle -> ON via live_voice.set_passive_listening
        items_off["Activar escucha pasiva"].trigger()
        assert bar.passive_listening_enabled is True
        assert spy_lv.passive_calls == [(False, "skydive_bar"), (True, "skydive_bar")]
        assert "Desactivar escucha pasiva" in _menu_map(bar.build_context_menu())

        # 4) Explicit enabled argument works deterministically
        assert bar.toggle_passive_listening(False) is False
        assert bar.passive_listening_enabled is False
        assert bar.toggle_passive_listening(True) is True
        assert bar.passive_listening_enabled is True

        # 5) Fallback to voice.set_passive_listening when live_voice is not attached
        rt.live_voice = None
        voice_calls: list[tuple[bool, Any, str]] = []
        bus_events: list[dict[str, Any]] = []
        sub_id = rt.event_bus.subscribe("agent.passive_listening", lambda _t, p: bus_events.append(dict(p)))
        try:
            def _spy_voice_set(enabled: bool, *, event_bus: Any = None, source: str = "voice") -> bool:
                target = bool(enabled)
                rt.voice.passive_listening = target
                voice_calls.append((target, event_bus, source))
                if event_bus is not None:
                    event_bus.publish("agent.passive_listening", {"enabled": target, "source": source})
                return target

            monkeypatch.setattr(rt.voice, "set_passive_listening", _spy_voice_set, raising=False)
            assert bar.toggle_passive_listening() is False
            assert bar.passive_listening_enabled is False
            assert voice_calls == [(False, rt.event_bus, "skydive_bar")]
            assert bus_events[-1] == {"enabled": False, "source": "skydive_bar"}
            assert "Activar escucha pasiva" in _menu_map(bar.build_context_menu())

            assert bar.toggle_passive_listening() is True
            assert bar.passive_listening_enabled is True
            assert voice_calls[-1] == (True, rt.event_bus, "skydive_bar")
            assert "Desactivar escucha pasiva" in _menu_map(bar.build_context_menu())

            # Voice-initiated state flip reflects immediately in ⋯ menu even before event queue drain
            rt.voice.passive_listening = False
            assert bar.passive_listening_enabled is False
            assert "Activar escucha pasiva" in _menu_map(bar.build_context_menu())
            _menu_map(bar.build_context_menu())["Activar escucha pasiva"].trigger()
            assert bar.passive_listening_enabled is True
        finally:
            rt.event_bus.unsubscribe(sub_id)
    finally:
        win.close()
        rt.shutdown()


def test_v112_passive_listening_bus_event_never_wakes_dismissed_paused_or_stopped_bar(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """agent.passive_listening updates internal state cleanly while keeping paused, stopped,
    and _user_dismissed bars strictly paused/stopped/hidden with zero false wakeups."""
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    _app = QApplication.instance() or QApplication([])
    rt = build_runtime(_isolated_repo(tmp_path, "v112_no_false_wakeups"), offline=True)
    rt.config.offline_only = False
    rt.router.offline_only = False
    rt.capture.screen_enabled = True
    rt.screen_consent.grant()
    spy_lv = _SpyLiveVoice(rt)
    rt.live_voice = spy_lv
    monkeypatch.setattr(vis_mod, "trigger_visual_safety_stop", lambda **_kw: None)
    monkeypatch.setattr(vis_mod, "trigger_visual_pause", lambda **_kw: None)
    monkeypatch.setattr(wc_mod, "release_all_held_inputs", lambda: {"ok": True}, raising=False)

    win = JarvisMainWindow(rt)
    try:
        win.switch_to_compact(force_skydive=True)
        bar = win.skydive_bar
        assert bar.isVisible() is True
        assert bar.passive_listening_enabled is True

        # 1) Active listening bar updates cleanly from EventBus without popping reply card
        rt.event_bus.publish("agent.passive_listening", {"enabled": False, "source": "voice"})
        bar.process_pending_events(now=1.0)
        assert bar.passive_listening_enabled is False
        assert bar.live_state == "listening"
        assert bar.reply_card_visible is False
        assert (bar.width(), bar.height()) == (344, 44)
        assert "Activar escucha pasiva" in _menu_map(bar.build_context_menu())

        # 2) Dismissed (non-stopped) bar stays strictly hidden across agent.passive_listening events
        bar.dismiss_bar(reason="user_close")
        assert bar.isVisible() is False
        assert bar.is_active is False
        assert bar.is_user_dismissed is True

        rt.event_bus.publish(
            "agent.passive_listening",
            {"enabled": True, "source": "voice", "user_initiated": True, "force_show": True},
        )
        bar.process_pending_events(now=2.0)
        assert bar.passive_listening_enabled is True
        assert bar.isVisible() is False
        assert bar.is_active is False
        assert bar.is_user_dismissed is True
        assert bar.reply_card_visible is False
        assert bar.task_pill.isVisible() is False

        # Programmatic toggle while dismissed also never reopens the bar
        assert bar.toggle_passive_listening(False) is False
        bar.process_pending_events(now=2.2)
        assert bar.isVisible() is False
        assert bar.is_active is False
        assert bar.is_user_dismissed is True

        # 3) Explicit summon -> Pause -> agent.passive_listening keeps bar strictly paused
        assert bar.summon_bar(user_initiated=True, now=3.0) is True
        assert bar.isVisible() is True
        bar._toggle_pause_task_action()
        assert bar.is_paused is True
        assert bar.live_state == "paused"

        rt.event_bus.publish("agent.passive_listening", {"enabled": True, "source": "voice"})
        bar.process_pending_events(now=3.5)
        assert bar.passive_listening_enabled is True
        assert bar.is_paused is True
        assert bar.live_state == "paused"
        assert bar.reply_card_visible is False

        # 4) STOP -> agent.passive_listening keeps bar strictly stopped & Screen AI revoked
        bar._trigger_stop_action()
        assert bar.live_state == "stopped"
        assert rt.screen_consent.is_active() is False
        assert rt.capture.screen_enabled is False

        rt.event_bus.publish("agent.passive_listening", {"enabled": False, "source": "voice"})
        bar.process_pending_events(now=4.0)
        assert bar.passive_listening_enabled is False
        assert bar.live_state == "stopped"
        assert rt.screen_consent.is_active() is False
        assert rt.capture.screen_enabled is False
        assert bar.reply_card_visible is False

        # 5) STOP + close (_user_dismissed + _stopped_dismissed) -> stays 100% hidden & stopped
        bar.dismiss_bar(reason="user_close")
        assert bar.isVisible() is False
        assert bar.is_user_dismissed is True
        assert bar.is_stopped_dismissed is True

        rt.event_bus.publish(
            "agent.passive_listening",
            {"enabled": True, "source": "voice", "user_initiated": True, "force_show": True},
        )
        bar.process_pending_events(now=5.0)
        assert bar.passive_listening_enabled is True
        assert bar.isVisible() is False
        assert bar.is_active is False
        assert bar.is_user_dismissed is True
        assert bar.is_stopped_dismissed is True
        assert bar.live_state == "stopped"
        assert bar.task_pill.isVisible() is False
        assert rt.screen_consent.is_active() is False
        assert rt.capture.screen_enabled is False
    finally:
        win.close()
        rt.shutdown()
