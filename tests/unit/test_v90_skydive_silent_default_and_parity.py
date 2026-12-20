from __future__ import annotations

import asyncio
import json
import os
import shutil
from pathlib import Path
from typing import Any

import pytest
from PySide6.QtCore import QEvent, QPointF, Qt
from PySide6.QtGui import QColor, QMouseEvent, QPainter, QPixmap
from PySide6.QtWidgets import QApplication

import jarvis.voice.live_session as live_mod
from jarvis.app import build_runtime
from jarvis.core.contracts import OperatingMode
from jarvis.core.planner import CognitivePlanner
from jarvis.core.router import ModelRouter
from jarvis.providers.llm import LocalHeuristicPlannerProvider
from jarvis.tools.registry import InMemoryToolRegistry
from jarvis.ui.desktop import JarvisMainWindow
from jarvis.ui.skydive_bar import SkydiveFloatingBarWidget
from jarvis.voice.audio import VoiceSubsystem
from jarvis.voice.live_session import (
    LIVE_FAST_TOOLS,
    VOICE_LIVE_COMPACT_INSTRUCTION,
    VOICE_SYSTEM_INSTRUCTION,
    VOICE_TOOLS,
    LiveVoiceBridge,
    detect_skydive_silent_voice_toggle,
)


def _isolated_repo(tmp_path: Path, name: str = "jarvis_v90") -> Path:
    repo_src = Path(__file__).resolve().parents[2]
    tmp_repo = tmp_path / name
    tmp_repo.mkdir(parents=True, exist_ok=True)
    shutil.copytree(repo_src / "configs", tmp_repo / "configs")
    return tmp_repo


def _make_mouse_event(
    event_type: QEvent.Type,
    local_pos: QPointF,
    *,
    button: Qt.MouseButton = Qt.MouseButton.LeftButton,
    buttons: Qt.MouseButton = Qt.MouseButton.LeftButton,
) -> QMouseEvent:
    return QMouseEvent(event_type, local_pos, local_pos, button, buttons, Qt.KeyboardModifier.NoModifier)


def test_voice_subsystem_persists_skydive_mode_action_and_speed(tmp_path: Path) -> None:
    prefs = tmp_path / "voice_preferences.json"
    vs = VoiceSubsystem(language="es", prefs_path=prefs)
    # Must stay False by default when prefs file is absent (preserves v87 contract)
    assert vs.skydive_silent_mode is False
    assert vs.skydive_action_mode == "act"
    assert vs.skydive_speed == "turbo"

    assert vs.set_skydive_silent_mode(True, source="test") is True
    assert vs.set_skydive_action_mode("guide") == "guide"
    assert vs.set_skydive_speed("normal") == "normal"

    saved = json.loads(prefs.read_text(encoding="utf-8"))
    assert saved["skydive_silent_mode"] is True
    assert saved["skydive_action_mode"] == "guide"
    assert saved["skydive_speed"] == "normal"

    vs2 = VoiceSubsystem(language="es", prefs_path=prefs)
    assert vs2.skydive_silent_mode is True
    assert vs2.skydive_action_mode == "guide"
    assert vs2.skydive_speed == "normal"
    st = vs2.status()
    assert st["mode"] == "skydive_silent"
    assert st["skydive_silent_mode"] is True
    assert st["skydive_action_mode"] == "guide"
    assert st["skydive_speed"] == "normal"


def test_natural_spanish_voice_disable_triggers_and_planner_routing() -> None:
    router = ModelRouter({"local_offline": LocalHeuristicPlannerProvider()}, priority=["local_offline"], offline_only=True)
    planner = CognitivePlanner(router, InMemoryToolRegistry())
    heuristic = LocalHeuristicPlannerProvider()

    for phrase in (
        "Desactiva el modo voz",
        "Desactivar el modo voz de NOVA",
        "Desactiva la voz",
        "Apaga tu voz",
        "Sin voz",
        "Solo texto",
        "No hables",
        "Modo silencioso",
    ):
        assert detect_skydive_silent_voice_toggle(phrase) is True, phrase
        assert planner.classify_intent(phrase).requires_tools is True, phrase
        steps, ok = heuristic._plan_clauses(phrase)
        assert ok is True and steps[0]["tool_name"] == "set_skydive_silent_mode", phrase
        assert steps[0]["arguments"] == {"action": "on"}, phrase

    for phrase in ("Activa el modo voz", "Activa tu voz", "Vuelve a hablar", "Habla normal"):
        assert detect_skydive_silent_voice_toggle(phrase) is False, phrase
        assert planner.classify_intent(phrase).requires_tools is True, phrase
        steps, ok = heuristic._plan_clauses(phrase)
        assert ok is True and steps[0]["tool_name"] == "set_skydive_silent_mode", phrase
        assert steps[0]["arguments"] == {"action": "off"}, phrase


def test_live_voice_skydive_silent_startup_instruction_and_text_composer(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rt = build_runtime(_isolated_repo(tmp_path, "v90_live"), offline=True)
    rt.voice.set_skydive_silent_mode(True, source="test")
    bridge = LiveVoiceBridge(rt, model="gemini-3.8-live")
    bar_evs: list[dict[str, Any]] = []
    s1 = rt.event_bus.subscribe("agent.skydive_bar", lambda _t, p: bar_evs.append(dict(p)))
    sapi_called: list[str] = []
    monkeypatch.setattr(live_mod.subprocess, "Popen", lambda *_a, **_kw: sapi_called.append("popen"))
    try:
        # Offline start in silent mode must NOT speak via SAPI TTS
        bridge.start()
        assert sapi_called == []
        assert any(e.get("action") == "show" for e in bar_evs)

        # Runtime system instruction injects silent-mode OpenAI Skydive directive
        sys_txt = bridge._build_live_system_instruction("Richie")
        assert "MODO SKYDIVE SILENCIOSO ACTIVO" in sys_txt
        assert "DESACTIVADA" in sys_txt

        # Typed stop command cancels immediately without waiting
        stop_res = bridge.submit_text_command("detente")
        assert stop_res["ok"] is True and stop_res["action"] == "stopped"
        assert any(e.get("text") == "Detenido." for e in bar_evs)

        # Typed command toggles voice mode back on when requested
        toggle_res = bridge.submit_text_command("activa el modo voz")
        assert toggle_res["ok"] is True and toggle_res["skydive_silent_mode"] is False
        assert rt.voice.skydive_silent_mode is False

        # Re-enable and verify prompt injection when Live session is active
        rt.voice.set_skydive_silent_mode(True, source="test")
        sent_texts: list[str] = []

        class _FakeLiveSession:
            async def send_realtime_input(self, **kwargs: Any) -> None:
                if "text" in kwargs:
                    sent_texts.append(str(kwargs["text"]))

        async def _check_live_submit() -> None:
            bridge._loop = asyncio.get_running_loop()
            bridge._send_lock = asyncio.Lock()
            bridge._session = _FakeLiveSession()
            res = bridge.submit_text_command("Abre el bloc de notas")
            assert res["ok"] is True and res["route"] == "live_session"
            await asyncio.sleep(0.05)

        asyncio.run(_check_live_submit())
        assert sent_texts == ["Abre el bloc de notas"]
    finally:
        rt.event_bus.unsubscribe(s1)
        bridge.stop()
        rt.shutdown()


def test_skydive_hud_mode_toggle_mic_mute_composer_and_hover_pause(tmp_path: Path) -> None:
    os.environ["QT_QPA_PLATFORM"] = "offscreen"
    _app = QApplication.instance() or QApplication([])
    rt = build_runtime(_isolated_repo(tmp_path, "v90_hud"), offline=True)
    submitted: list[str] = []
    bar = SkydiveFloatingBarWidget(rt, on_submit_text=submitted.append)
    try:
        # Bar itself NEVER accepts focus while closed
        assert bool(bar.windowFlags() & Qt.WindowType.WindowDoesNotAcceptFocus)

        rt.event_bus.publish("agent.skydive_mode", {"enabled": True, "source": "test"})
        rt.event_bus.publish(
            "agent.skydive_bar",
            {"action": "text", "text": "Respuesta de prueba en tarjeta flotante.", "streaming": False},
        )
        bar.process_pending_events(now=10.0)

        pm = QPixmap(bar.width(), bar.height())
        pm.fill(QColor(0, 0, 0, 0))
        painter = QPainter(pm)
        bar.render_bar(painter, float(bar.width()), float(bar.height()), phase=0.5)
        painter.end()

        assert not bar._wave_rect.isEmpty()
        assert not bar._mode_btn_rect.isEmpty()
        assert not bar._type_btn_rect.isEmpty()
        assert not bar._stop_btn_rect.isEmpty()
        assert not bar._exit_btn_rect.isEmpty()
        assert not bar._close_btn_rect.isEmpty()

        # Mode badge toggles act -> guide -> act
        assert bar.action_mode == "act"
        bar.mousePressEvent(_make_mouse_event(QEvent.Type.MouseButtonPress, bar._mode_btn_rect.center()))
        assert bar.action_mode == "guide"
        assert rt.voice.skydive_action_mode == "guide"
        bar.mousePressEvent(_make_mouse_event(QEvent.Type.MouseButtonPress, bar._mode_btn_rect.center()))
        assert bar.action_mode == "act"

        # Clicking waveform toggles mic mute cleanly
        assert rt.voice.gate.muted is False
        bar.mousePressEvent(_make_mouse_event(QEvent.Type.MouseButtonPress, bar._wave_rect.center()))
        assert rt.voice.gate.muted is True
        bar.mousePressEvent(_make_mouse_event(QEvent.Type.MouseButtonPress, bar._wave_rect.center()))
        assert rt.voice.gate.muted is False

        # Hovering over response card pauses TTL expiry
        bar.mouseMoveEvent(_make_mouse_event(QEvent.Type.MouseMove, bar._card_rect.center(), buttons=Qt.MouseButton.NoButton))
        assert bar.expire_reply_if_needed(now=50.0) is False
        bar.leaveEvent(QEvent(QEvent.Type.Leave))
        assert bar.expire_reply_if_needed(now=50.0) is True

        # Clicking ⌨ button opens detached composer and submitting dispatches text cleanly
        bar.mousePressEvent(_make_mouse_event(QEvent.Type.MouseButtonPress, bar._type_btn_rect.center()))
        assert bar.composer.isVisible() is True
        assert bool(bar.windowFlags() & Qt.WindowType.WindowDoesNotAcceptFocus)
        bar.composer.input.setText("¿Qué hay en mi pantalla?")
        bar.composer._handle_submit()
        assert submitted == ["¿Qué hay en mi pantalla?"]
        assert bar.composer.isVisible() is False
    finally:
        bar.close()
        rt.shutdown()


def test_desktop_window_auto_activates_silent_skydive_on_persisted_pref(tmp_path: Path) -> None:
    os.environ["QT_QPA_PLATFORM"] = "offscreen"
    _app = QApplication.instance() or QApplication([])
    tmp_repo = _isolated_repo(tmp_path, "v90_boot")
    data_dir = tmp_repo / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    (data_dir / "voice_preferences.json").write_text(
        json.dumps(
            {
                "voice_name": "Leda",
                "skydive_silent_mode": True,
                "skydive_action_mode": "act",
                "skydive_speed": "turbo",
            }
        ),
        encoding="utf-8",
    )
    rt = build_runtime(tmp_repo, offline=True)
    win = JarvisMainWindow(rt)
    try:
        assert rt.voice.skydive_silent_mode is True
        assert win.skydive_bar.is_active is True
        assert "SOLO TEXTO" in win.btn_skydive_silent.text()
        assert win.indicator is None or win.indicator.isVisible() is False
    finally:
        win.close()
        rt.shutdown()


def test_operate_screen_silent_status_and_awaiting_user_prompt(tmp_path: Path) -> None:
    rt = build_runtime(_isolated_repo(tmp_path, "v90_vis"), offline=True)
    rt.voice.set_skydive_silent_mode(True, source="test")
    rt.voice.set_skydive_speed("turbo")
    bar_evs: list[dict[str, Any]] = []
    sub = rt.event_bus.subscribe("agent.skydive_bar", lambda _t, p: bar_evs.append(dict(p)))
    try:
        res, _, _ = rt.executor.execute_step(
            task_id="t_v90_vis",
            step_id="s1",
            correlation_id="c_v90",
            tool_name="operate_screen_and_web",
            arguments={
                "goal": "Revisar inicio de sesión",
                "dry_run": True,
                "override_steps": [
                    {
                        "status": "awaiting_user_input",
                        "blocker_type": "credentials_required",
                        "user_action_prompt": "Ingresa tu contraseña en pantalla y dime listo.",
                    }
                ],
            },
            mode=OperatingMode.OPERATOR,
        )
        assert res.ok is True
        assert res.output["speed"] == "turbo"
        assert res.output["status"] == "awaiting_user_input"
        assert any(
            e.get("action") == "text" and "contraseña" in str(e.get("text") or "").lower()
            for e in bar_evs
        )
    finally:
        rt.event_bus.unsubscribe(sub)
        rt.shutdown()


def test_v90_live_voice_budgets_unchanged() -> None:
    assert len(LIVE_FAST_TOOLS) <= 8
    raw_compact = json.dumps([t.model_dump(exclude_none=True) for t in LIVE_FAST_TOOLS], ensure_ascii=False)
    raw_legacy = json.dumps([t.model_dump(exclude_none=True) for t in VOICE_TOOLS], ensure_ascii=False)
    assert len(raw_compact) < 3940
    assert len(raw_compact) * 4 < len(raw_legacy)
    assert len(VOICE_LIVE_COMPACT_INSTRUCTION) <= 3920
    assert len(VOICE_LIVE_COMPACT_INSTRUCTION) < 3970
    assert len(VOICE_LIVE_COMPACT_INSTRUCTION) * 3 < len(VOICE_SYSTEM_INSTRUCTION)
