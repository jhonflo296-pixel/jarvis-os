from __future__ import annotations

import json
import os
import shutil
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from PySide6.QtCore import Qt
from PySide6.QtGui import QColor, QPainter, QPixmap
from PySide6.QtWidgets import QApplication

import jarvis.voice.live_session as live_mod
from jarvis.app import build_runtime
from jarvis.core.contracts import OperatingMode, RiskLevel
from jarvis.core.planner import CognitivePlanner
from jarvis.core.router import ModelRouter
from jarvis.providers.llm import LocalHeuristicPlannerProvider
from jarvis.tools.registry import InMemoryToolRegistry
from jarvis.ui.desktop import JarvisMainWindow
from jarvis.ui.skydive_bar import SkydiveFloatingBarWidget
from jarvis.voice.live_session import (
    LIVE_FAST_TOOLS,
    VOICE_LIVE_COMPACT_INSTRUCTION,
    VOICE_SYSTEM_INSTRUCTION,
    VOICE_TOOLS,
    LiveVoiceBridge,
    detect_skydive_silent_voice_toggle,
)


def _isolated_repo(tmp_path: Path, name: str = "jarvis_v87") -> Path:
    repo_src = Path(__file__).resolve().parents[2]
    tmp_repo = tmp_path / name
    tmp_repo.mkdir(parents=True, exist_ok=True)
    shutil.copytree(repo_src / "configs", tmp_repo / "configs")
    return tmp_repo


def test_detect_skydive_silent_voice_toggle_triggers_and_guards() -> None:
    for phrase in (
        "modo Skydive",
        "Activa modo Skydive",
        "Entra al modo SkyDrive",
        "modo Skydive silencioso",
        "solo escucha y escribe",
        "responde solo con texto",
    ):
        assert detect_skydive_silent_voice_toggle(phrase) is True, phrase

    for phrase in (
        "Salir del modo Skydive",
        "Desactiva modo Skydive",
        "Apaga el modo SkyDrive",
        "vuelve a hablar",
        "habla normal",
        "modo voz normal",
    ):
        assert detect_skydive_silent_voice_toggle(phrase) is False, phrase

    # Guidance tasks and casual chat must NOT flip silent mode
    for phrase in (
        "Usa modo skydive para ubicar el menú",
        "Modo skydive para señalar el botón Enviar",
        "Hola, ¿cómo estás hoy?",
        "Abre mi Facebook",
    ):
        assert detect_skydive_silent_voice_toggle(phrase) is None, phrase


def test_voice_subsystem_skydive_silent_state_and_bus_events(tmp_path: Path) -> None:
    rt = build_runtime(_isolated_repo(tmp_path, "v87_voice"), offline=True)
    mode_evs: list[dict[str, Any]] = []
    bar_evs: list[dict[str, Any]] = []
    s1 = rt.event_bus.subscribe("agent.skydive_mode", lambda _t, p: mode_evs.append(dict(p)))
    s2 = rt.event_bus.subscribe("agent.skydive_bar", lambda _t, p: bar_evs.append(dict(p)))
    try:
        assert rt.voice.skydive_silent_mode is False
        rt.voice.gate.is_speaking = True

        assert rt.voice.set_skydive_silent_mode(True, event_bus=rt.event_bus, source="test") is True
        assert rt.voice.skydive_silent_mode is True
        assert rt.voice.gate.is_speaking is False
        assert mode_evs[-1] == {"enabled": True, "source": "test", "user_initiated": False}
        assert bar_evs[-1]["action"] == "show"

        assert rt.voice.set_skydive_silent_mode(False, event_bus=rt.event_bus, source="test") is False
        assert rt.voice.skydive_silent_mode is False
        assert mode_evs[-1] == {"enabled": False, "source": "test", "user_initiated": False}
        assert bar_evs[-1] == {"action": "hide"}
    finally:
        rt.event_bus.unsubscribe(s1)
        rt.event_bus.unsubscribe(s2)
        rt.shutdown()


def test_live_voice_drops_audio_and_emits_written_text_in_silent_mode(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rt = build_runtime(_isolated_repo(tmp_path, "v87_audio_drop"), offline=True)
    bridge = LiveVoiceBridge(rt, model="gemini-3.8-live")
    bar_evs: list[dict[str, Any]] = []
    tr_evs: list[dict[str, Any]] = []
    s1 = rt.event_bus.subscribe("agent.skydive_bar", lambda _t, p: bar_evs.append(dict(p)))
    s2 = rt.event_bus.subscribe("voice.transcript", lambda _t, p: tr_evs.append(dict(p)))
    sapi_called: list[str] = []
    monkeypatch.setattr(live_mod.subprocess, "Popen", lambda *_a, **_kw: sapi_called.append("popen"))
    try:
        res_on = bridge.set_skydive_silent_mode(True, source="voice")
        assert res_on["ok"] is True and res_on["skydive_silent_mode"] is True

        # PCM audio MUST be silently discarded while keeping gate.is_speaking False
        pcm = b"\x01\x02" * 2000
        bridge.enqueue_pcm(pcm)
        assert len(bridge._audio_buf) == 0
        assert rt.voice.gate.is_speaking is False
        assert bridge.pull_playback_frame(400) == b"\x00" * 400

        # speak_local_fallback & say_text MUST write text to bar instead of speaking SAPI TTS
        bridge.speak_local_fallback("No tienes suscripciones activas.")
        bridge.say_text("Listo, ya abrí el menú.")
        assert sapi_called == []
        text_evs = [e for e in bar_evs if e.get("action") == "text"]
        assert len(text_evs) == 2
        assert "suscripciones" in text_evs[0]["text"]
        assert "Listo" in text_evs[1]["text"]
        assert tr_evs[-1]["voice_source"] == "skydive_text"

        # Turning silent mode OFF restores normal audio buffering
        res_off = bridge.set_skydive_silent_mode(False, source="voice")
        assert res_off["skydive_silent_mode"] is False
        bridge.enqueue_pcm(pcm)
        assert len(bridge._audio_buf) == len(pcm)
    finally:
        rt.event_bus.unsubscribe(s1)
        rt.event_bus.unsubscribe(s2)
        bridge.stop()
        rt.shutdown()


@pytest.mark.asyncio
async def test_receive_loop_auto_toggles_silent_mode_and_streams_text(tmp_path: Path) -> None:
    rt = build_runtime(_isolated_repo(tmp_path, "v87_recv"), offline=True)
    bridge = LiveVoiceBridge(rt, model="gemini-3.8-live")
    bar_evs: list[dict[str, Any]] = []
    tr_evs: list[dict[str, Any]] = []
    s1 = rt.event_bus.subscribe("agent.skydive_bar", lambda _t, p: bar_evs.append(dict(p)))
    s2 = rt.event_bus.subscribe("voice.transcript", lambda _t, p: tr_evs.append(dict(p)))
    try:
        msgs = [
            # Turn 1: user says "modo Skydive", model replies with audio + output_transcription
            SimpleNamespace(
                interaction_status=None,
                session_resumption_update=None,
                go_away=None,
                tool_call=None,
                server_content=SimpleNamespace(
                    interrupted=False,
                    model_turn=None,
                    input_transcription=SimpleNamespace(text="Activa modo Skydive"),
                    output_transcription=None,
                    turn_complete=False,
                ),
            ),
            SimpleNamespace(
                interaction_status=None,
                session_resumption_update=None,
                go_away=None,
                tool_call=None,
                server_content=SimpleNamespace(
                    interrupted=False,
                    model_turn=SimpleNamespace(parts=[SimpleNamespace(inline_data=SimpleNamespace(data=b"\x05\x06" * 600), text=None)]),
                    input_transcription=None,
                    output_transcription=SimpleNamespace(text="Listo, solo "),
                    turn_complete=False,
                ),
            ),
            SimpleNamespace(
                interaction_status=None,
                session_resumption_update=None,
                go_away=None,
                tool_call=None,
                server_content=SimpleNamespace(
                    interrupted=False,
                    model_turn=None,
                    input_transcription=None,
                    output_transcription=SimpleNamespace(text="te escribo."),
                    turn_complete=True,
                ),
            ),
            # Turn 2: user says "salir del modo Skydive"
            SimpleNamespace(
                interaction_status=None,
                session_resumption_update=None,
                go_away=None,
                tool_call=None,
                server_content=SimpleNamespace(
                    interrupted=False,
                    model_turn=None,
                    input_transcription=SimpleNamespace(text="Salir del modo Skydive"),
                    output_transcription=None,
                    turn_complete=True,
                ),
            ),
        ]

        class _FakeSession:
            async def receive(self):
                for m in msgs:
                    yield m
                bridge.running = False

        import asyncio

        bridge.running = True
        await bridge._receive_loop(_FakeSession(), asyncio.Lock())

        assert len(bridge._audio_buf) == 0
        streaming_evs = [e for e in bar_evs if e.get("action") == "text" and e.get("streaming") is True]
        final_evs = [e for e in bar_evs if e.get("action") == "text" and e.get("streaming") is False]
        assert any("Listo, solo" in e["text"] for e in streaming_evs)
        assert any(e["text"] == "Listo, solo te escribo." for e in final_evs)
        assert any(t.get("voice_source") == "skydive_text" for t in tr_evs)
        assert rt.voice.skydive_silent_mode is False
    finally:
        rt.event_bus.unsubscribe(s1)
        rt.event_bus.unsubscribe(s2)
        bridge.stop()
        rt.shutdown()


def test_skydive_floating_bar_events_expiry_and_rendering(tmp_path: Path) -> None:
    os.environ["QT_QPA_PLATFORM"] = "offscreen"
    _app = QApplication.instance() or QApplication([])
    rt = build_runtime(_isolated_repo(tmp_path, "v87_bar"), offline=True)
    bar = SkydiveFloatingBarWidget(rt)
    try:
        flags = bar.windowFlags()
        assert bool(flags & Qt.WindowType.FramelessWindowHint)
        assert bool(flags & Qt.WindowType.WindowStaysOnTopHint)
        assert bool(flags & Qt.WindowType.WindowDoesNotAcceptFocus)
        assert bar.testAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        assert bar.testAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)

        rt.event_bus.publish("agent.skydive_mode", {"enabled": True, "source": "test"})
        bar.process_pending_events(now=10.0)
        assert bar.is_active is True

        # Render compact listening pill
        pm_compact = QPixmap(410, 44)
        pm_compact.fill(QColor(0, 0, 0, 0))
        p1 = QPainter(pm_compact)
        bar.render_bar(p1, 410, 44, phase=0.5)
        p1.end()
        assert pm_compact.toImage().pixelColor(205, 22).alpha() > 160

        # Stream user echo & assistant text
        rt.event_bus.publish("agent.skydive_bar", {"action": "user", "text": "¿Qué suscripción tengo?"})
        rt.event_bus.publish("agent.skydive_bar", {"action": "text", "text": "No tienes suscripciones activas.", "streaming": True})
        rt.event_bus.publish("agent.thinking", {"active": True})
        bar.process_pending_events(now=11.0)
        assert bar.user_text == "¿Qué suscripción tengo?"
        assert bar.last_reply_text == "No tienes suscripciones activas."
        assert not bar.reply_card_visible
        assert bar.show_reply_card_now(now=11.0)
        assert bar.reply_text == bar.last_reply_text

        # Finalize reply and render expanded state
        rt.event_bus.publish("agent.skydive_bar", {"action": "text", "text": "No tienes suscripciones activas.", "streaming": False, "show_card": True})
        rt.event_bus.publish("agent.cursor", {"state": "click", "label": "Clic en Pagos"})
        bar.process_pending_events(now=12.0)

        pm_exp = QPixmap(620, 120)
        pm_exp.fill(QColor(0, 0, 0, 0))
        p2 = QPainter(pm_exp)
        bar.render_bar(p2, 620, 120, phase=1.0)
        p2.end()
        assert pm_exp.toImage().pixelColor(310, 60).alpha() > 160

        # Reply expires after TTL and collapses back
        assert bar.expire_reply_if_needed(now=40.0) is True
        assert bar.reply_text == ""
        assert bar.user_text == ""

        rt.event_bus.publish("agent.safety_stop", {"source": "double_escape"})
        bar.process_pending_events(now=40.5)
        assert "Detenido" in bar.status_text

        rt.event_bus.publish("agent.skydive_bar", {"action": "hide"})
        bar.process_pending_events(now=41.0)
        assert bar.is_active is False
    finally:
        bar.close()
        rt.shutdown()


def test_routing_tool_execution_and_desktop_toggle_button(tmp_path: Path) -> None:
    os.environ["QT_QPA_PLATFORM"] = "offscreen"
    _app = QApplication.instance() or QApplication([])
    rt = build_runtime(_isolated_repo(tmp_path, "v87_all"), offline=True)
    win = JarvisMainWindow(rt)
    try:
        assert win.tabs.count() == 8
        assert isinstance(win.skydive_bar, SkydiveFloatingBarWidget)
        assert hasattr(win, "btn_skydive_silent")

        # Tool spec registered at R0
        spec = rt.registry.get_spec("set_skydive_silent_mode")
        assert spec is not None and spec.risk_level == RiskLevel.R0

        # Heuristic & planner routing
        router = ModelRouter({"local_offline": LocalHeuristicPlannerProvider()}, priority=["local_offline"], offline_only=True)
        planner = CognitivePlanner(router, InMemoryToolRegistry())
        heuristic = LocalHeuristicPlannerProvider()

        for goal in ("Modo Skydive", "Activa modo SkyDrive", "Modo Skydive silencioso"):
            assert planner.classify_intent(goal).requires_tools is True
            steps, ok = heuristic._plan_clauses(goal)
            assert ok is True and steps[0]["tool_name"] == "set_skydive_silent_mode"
            assert steps[0]["arguments"] == {"action": "on"}

        for goal in ("Salir del modo Skydive", "Desactiva modo Skydive", "Vuelve a hablar"):
            assert planner.classify_intent(goal).requires_tools is True
            steps, ok = heuristic._plan_clauses(goal)
            assert ok is True and steps[0]["tool_name"] == "set_skydive_silent_mode"
            assert steps[0]["arguments"] == {"action": "off"}

        # Non-regression: v85 guidance phrase still maps to guide_on_screen
        g_steps, g_ok = heuristic._plan_clauses("Usa modo skydive para ubicar el menú")
        assert g_ok is True and g_steps[0]["tool_name"] == "guide_on_screen"

        # Execute tool via executor
        res_on, _, _ = rt.executor.execute_step(
            task_id="t_v87_1",
            step_id="s1",
            correlation_id="c1",
            tool_name="set_skydive_silent_mode",
            arguments={"action": "on"},
            mode=OperatingMode.COPILOT,
        )
        assert res_on.ok and res_on.verified and res_on.output["skydive_silent_mode"] is True
        assert rt.voice.skydive_silent_mode is True

        # UI button toggles off cleanly
        win._toggle_skydive_silent_mode()
        assert rt.voice.skydive_silent_mode is False
        assert "VOZ" in win.btn_skydive_silent.text()

        # Live Voice budgets & arg extraction
        assert len(LIVE_FAST_TOOLS) <= 8
        raw_compact = json.dumps([t.model_dump(exclude_none=True) for t in LIVE_FAST_TOOLS], ensure_ascii=False)
        raw_legacy = json.dumps([t.model_dump(exclude_none=True) for t in VOICE_TOOLS], ensure_ascii=False)
        assert len(raw_compact) < 3940
        assert len(raw_compact) * 4 < len(raw_legacy)
        assert len(VOICE_LIVE_COMPACT_INSTRUCTION) < 3970
        assert len(VOICE_LIVE_COMPACT_INSTRUCTION) * 3 < len(VOICE_SYSTEM_INSTRUCTION)
        assert "set_skydive_silent_mode" in [t.name for t in VOICE_TOOLS]
        assert LiveVoiceBridge._extract_run_jarvis_tool_args(
            "set_skydive_silent_mode",
            {"tool_name": "set_skydive_silent_mode", "query": "desactivar"},
        ) == {"action": "off"}
    finally:
        win.close()
        rt.shutdown()
