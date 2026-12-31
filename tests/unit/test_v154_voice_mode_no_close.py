from __future__ import annotations

import ast
import shutil
from pathlib import Path
from typing import Any

import pytest
from PySide6.QtCore import QEvent, QPointF, Qt
from PySide6.QtGui import QMouseEvent
from PySide6.QtWidgets import QApplication

from jarvis.app import build_runtime
from jarvis.core.contracts import OperatingMode
from jarvis.ui.desktop import JarvisMainWindow
from jarvis.voice.live_session import LiveVoiceBridge, detect_skydive_silent_voice_toggle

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


def test_v154_compact_silent_to_voice_keeps_bar_visible_both_drain_orders(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    _app = QApplication.instance() or QApplication([])

    for drain_order in ("bar_first", "win_first"):
        rt = build_runtime(_isolated_repo(tmp_path, f"v154_{drain_order}"), offline=True)
        rt.voice.set_skydive_silent_mode(True, source="test")
        bridge = LiveVoiceBridge(rt, model="gemini-live-1")
        rt.live_voice = bridge
        win = JarvisMainWindow(rt)
        try:
            win.switch_to_compact(force_skydive=True)
            bar = win.skydive_bar
            assert win.isVisible() is False
            assert bar.isVisible() is True
            assert bar.is_active is True
            assert bar.is_user_dismissed is False
            assert bridge.is_bar_dismissed is False

            # 1) Voice instant trigger: "activar modo voz" -> set_skydive_silent_mode(False)
            res = bridge.set_skydive_silent_mode(False, source="voice_instant")
            assert res["ok"] is True and res["skydive_silent_mode"] is False
            if drain_order == "bar_first":
                bar.process_pending_events(now=10.0)
                win._poll_voice_events()
            else:
                win._poll_voice_events()
                bar.process_pending_events(now=10.0)

            assert rt.voice.skydive_silent_mode is False
            assert win._closing is False
            assert win._resources_released is False
            assert bar.is_active is True
            assert bar.isVisible() is True
            assert bar.is_user_dismissed is False
            assert bridge.is_bar_dismissed is False

            # 2) Repeated ON -> OFF via tool call {"mode": "off"} stays alive and un-silenced
            r_on, _, _ = rt.executor.execute_step(
                task_id="t_v154_on",
                step_id="s1",
                correlation_id="c1",
                tool_name="set_skydive_silent_mode",
                arguments={"mode": "on"},
                mode=OperatingMode.COPILOT,
            )
            assert r_on.ok and r_on.output["skydive_silent_mode"] is True
            bar.process_pending_events(now=12.0)
            win._poll_voice_events()
            assert bar.isVisible() is True

            r_off, _, _ = rt.executor.execute_step(
                task_id="t_v154_off",
                step_id="s1",
                correlation_id="c2",
                tool_name="set_skydive_silent_mode",
                arguments={"mode": "off"},
                mode=OperatingMode.COPILOT,
            )
            assert r_off.ok and r_off.output["skydive_silent_mode"] is False
            if drain_order == "bar_first":
                bar.process_pending_events(now=14.0)
                win._poll_voice_events()
            else:
                win._poll_voice_events()
                bar.process_pending_events(now=14.0)

            assert rt.voice.skydive_silent_mode is False
            assert win._closing is False
            assert win._resources_released is False
            assert bar.is_active is True
            assert bar.isVisible() is True
            assert bar.is_user_dismissed is False
            assert bridge.is_bar_dismissed is False
            assert "VOZ" in win.btn_skydive_silent.text()
        finally:
            win.close()
            bridge.stop()
            rt.shutdown()


def test_v154_explicit_user_dismiss_still_hides_and_stays_hidden_on_voice_toggle(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    _app = QApplication.instance() or QApplication([])
    rt = build_runtime(_isolated_repo(tmp_path, "v154_dismiss"), offline=True)
    rt.voice.set_skydive_silent_mode(True, source="test")
    bridge = LiveVoiceBridge(rt, model="gemini-live-1")
    rt.live_voice = bridge
    win = JarvisMainWindow(rt)
    try:
        win.switch_to_compact(force_skydive=True)
        bar = win.skydive_bar
        assert bar.isVisible() is True

        # Close via × button
        bar.mousePressEvent(_mouse_event(QEvent.Type.MouseButtonPress, bar._close_btn_rect.center()))
        assert bar.isVisible() is False
        assert bar.is_user_dismissed is True
        assert bridge.is_bar_dismissed is True

        # Toggling voice mode must NOT reopen a user-dismissed bar
        bridge.set_skydive_silent_mode(False, source="voice_instant")
        bar.process_pending_events(now=5.0)
        win._poll_voice_events()
        assert bar.isVisible() is False
        assert bar.is_user_dismissed is True

        # Reopen and dismiss via menu "Ocultar barra"
        win.summon_skydive_bar()
        assert bar.isVisible() is True
        assert bar.is_user_dismissed is False
        menu = bar.build_context_menu()
        hide_act = next(a for a in menu.actions() if a.text() == "Ocultar barra")
        hide_act.trigger()
        assert bar.isVisible() is False
        assert bar.is_user_dismissed is True
        assert bridge.is_bar_dismissed is True

        bridge.set_skydive_silent_mode(False, source="voice_instant")
        bar.process_pending_events(now=8.0)
        win._poll_voice_events()
        assert bar.isVisible() is False
        assert bar.is_user_dismissed is True
        # Explicit STOP + close path via bus hide
        win.summon_skydive_bar()
        rt.event_bus.publish("agent.skydive_bar", {"action": "hide", "reason": "user_close", "user_initiated": True})
        bar.process_pending_events(now=10.0)
        assert bar.isVisible() is False
        assert bar.is_user_dismissed is True
    finally:
        win.close()
        bridge.stop()
        rt.shutdown()


def test_v154_extract_and_execute_set_skydive_silent_mode_variants(tmp_path: Path) -> None:
    extract = LiveVoiceBridge._extract_run_jarvis_tool_args

    off_cases: list[dict[str, Any]] = [
        {"mode": "off"},
        {"mode": "voice"},
        {"mode": "voz"},
        {"mode": "modo voz"},
        {"state": "off"},
        {"value": "false"},
        {"enabled": "false"},
        {"enabled": False},
        {"query": "desactivar"},
    ]
    for raw in off_cases:
        out = extract("set_skydive_silent_mode", {"tool_name": "set_skydive_silent_mode", **raw})
        assert out.get("action") == "off", (raw, out)
        for dropped in ("mode", "state", "value", "query"):
            assert dropped not in out, (raw, out)

    on_cases: list[dict[str, Any]] = [
        {"mode": "on"},
        {"mode": "silent"},
        {"mode": "silencioso"},
        {"mode": "solo texto"},
        {"state": "on"},
        {"value": "true"},
        {"enabled": "true"},
        {"enabled": True},
        {"query": "activar"},
    ]
    for raw in on_cases:
        out = extract("set_skydive_silent_mode", {"tool_name": "set_skydive_silent_mode", **raw})
        assert out.get("action") == "on", (raw, out)

    rt = build_runtime(_isolated_repo(tmp_path, "v154_exec"), offline=True)
    try:
        for idx, raw in enumerate(
            ({"mode": "on"}, {"mode": "off"}, {"mode": "silent"}, {"mode": "voice"}, {"mode": "voz"}, {"enabled": "true"}, {"enabled": "false"}, {"state": "on"}, {"state": "off"})
        ):
            expected = idx in (0, 2, 5, 7)
            res, _, _ = rt.executor.execute_step(
                task_id=f"t_v154_var_{idx}",
                step_id="s1",
                correlation_id=f"c_{idx}",
                tool_name="set_skydive_silent_mode",
                arguments=raw,
                mode=OperatingMode.COPILOT,
            )
            assert res.ok and res.verified, (raw, res)
            assert res.output["skydive_silent_mode"] is expected, (raw, res.output)
            assert rt.voice.skydive_silent_mode is expected
    finally:
        rt.shutdown()


def test_v154_detect_skydive_silent_voice_toggle_extended() -> None:
    for phrase in (
        "activar modo voz",
        "¿Le puedes activar el modo voz y hablar por modo voz, por favor?",
        "modo voz",
        "pon modo voz",
        "hablar por modo voz",
        "cambia a modo voz",
    ):
        assert detect_skydive_silent_voice_toggle(phrase) is False, phrase

    for phrase in (
        "desactiva el modo voz",
        "modo silencioso",
        "solo texto",
        "activa modo skydive",
    ):
        assert detect_skydive_silent_voice_toggle(phrase) is True, phrase

    for phrase in (
        "¿Qué hora es?",
        "Abre Chrome",
        "Busca información sobre el clima",
    ):
        assert detect_skydive_silent_voice_toggle(phrase) is None, phrase


def test_v154_main_prewarm_starts_after_core_imports() -> None:
    main_path = REPO_ROOT / "main.py"
    src = main_path.read_text(encoding="utf-8")
    tree = ast.parse(src, filename="main.py")

    import_build_line = None
    import_req_line = None
    prewarm_start_line = None
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module == "jarvis.app":
            if any(alias.name == "build_runtime" for alias in node.names):
                import_build_line = node.lineno
        if isinstance(node, ast.ImportFrom) and node.module == "jarvis.core.contracts":
            if any(alias.name == "UserRequest" for alias in node.names):
                import_req_line = node.lineno
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "start":
            if "target=_prewarm_voice_imports" in ast.unparse(node):
                prewarm_start_line = node.lineno

    assert import_build_line is not None
    assert import_req_line is not None
    assert prewarm_start_line is not None
    assert prewarm_start_line > import_build_line
    assert prewarm_start_line > import_req_line
