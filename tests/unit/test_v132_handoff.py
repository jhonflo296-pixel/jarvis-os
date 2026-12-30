from __future__ import annotations

import os
import shutil
from pathlib import Path

from PySide6.QtWidgets import QApplication

from jarvis.app import build_runtime
from jarvis.core.advanced_skydive import (
    ControlHandoffTracker,
    SessionGestureTriggerRegistry,
    TutorialAutoPauseController,
)
from jarvis.core.skydive_v132_handoff import (
    SkydiveSessionState,
    create_skydive_session_state,
)
from jarvis.ui.skydive_bar import SkydiveFloatingBarWidget


def _isolated_repo(tmp_path: Path, name: str = "jarvis_v132_handoff") -> Path:
    repo_src = Path(__file__).resolve().parents[2]
    tmp_repo = tmp_path / name
    tmp_repo.mkdir(parents=True, exist_ok=True)
    shutil.copytree(repo_src / "configs", tmp_repo / "configs")
    return tmp_repo


def test_session_state_handoff_transitions_and_snapshot() -> None:
    state = create_skydive_session_state()
    assert isinstance(state, SkydiveSessionState)
    assert isinstance(state.handoff, ControlHandoffTracker)
    assert isinstance(state.gestures, SessionGestureTriggerRegistry)
    assert isinstance(state.tutorial_pause, TutorialAutoPauseController)
    assert state.handoff.owner == "user"
    assert state.handoff.banner_text() == "Control: Usuario"

    assert state.apply_bar_state("acting", reason="click enviar") == "ai"
    assert state.handoff.banner_text() == "Control: IA (click enviar)"

    assert state.apply_bar_state("thinking", reason="plan") == "ai"
    assert state.apply_bar_state("paused", reason="manual") == "paused"
    assert state.handoff.banner_text() == "Control: Pausado (manual)"

    assert state.apply_bar_state("stopped", reason="double_escape") == "stopped"
    assert state.handoff.banner_text() == "Control: Detenido (double_escape)"

    assert state.apply_bar_state("listening") == "user"
    snap = state.snapshot()
    assert snap["owner"] == "user"
    assert snap["tutorial_paused"] is False
    assert snap["gestures"] == {}


def test_session_state_gesture_registry_cooldown_and_auto_block() -> None:
    state = create_skydive_session_state()
    fired_log: list[str] = []

    assert state.register_gesture("", "noop") is False
    assert (
        state.register_gesture(
            "  Finger   Snap ",
            "Enviar borrador",
            callback=lambda: fired_log.append("sent") or "ok",
            cooldown_s=1.0,
        )
        is True
    )

    assert state.fire_gesture("unknown", now=10.0) == {"fired": False, "reason": "not_registered"}

    ok = state.fire_gesture("finger snap", now=10.0)
    assert ok == {
        "fired": True,
        "gesture": "finger snap",
        "action_label": "Enviar borrador",
        "result": "ok",
    }
    assert fired_log == ["sent"]

    # Cooldown blocks immediate repeat
    assert state.fire_gesture("finger snap", now=10.4) == {"fired": False, "reason": "cooldown"}

    # Auto-blocks while paused or stopped
    state.apply_bar_state("paused", reason="user")
    assert state.fire_gesture("finger snap", now=15.0) == {"fired": False, "reason": "blocked"}

    state.apply_bar_state("stopped", reason="safety")
    assert state.fire_gesture("finger snap", now=20.0) == {"fired": False, "reason": "blocked"}

    # Explicit override still respected, and listening unblocks
    state.apply_bar_state("listening")
    assert state.fire_gesture("finger snap", now=25.0)["fired"] is True
    assert len(fired_log) == 2

    assert state.clear_gestures() == 1
    assert state.snapshot()["gestures"] == {}


def test_session_state_tutorial_auto_pause_syncs_handoff() -> None:
    state = create_skydive_session_state(idle_threshold_s=4.0, cooldown_s=2.0)

    assert state.evaluate_tutorial_pause(user_busy_seconds=2.5, now=10.0) is None
    assert state.tutorial_pause.is_paused is False
    assert state.handoff.owner == "user"

    assert state.evaluate_tutorial_pause(user_busy_seconds=4.5, now=11.0) == "pause"
    assert state.tutorial_pause.is_paused is True
    assert state.handoff.owner == "paused"
    assert state.handoff.reason == "tutorial_manual_step"

    # Respects cooldown before resuming
    assert state.evaluate_tutorial_pause(user_busy_seconds=0.0, step_completed=True, now=12.0) is None
    assert state.tutorial_pause.is_paused is True

    assert state.evaluate_tutorial_pause(user_busy_seconds=0.0, step_completed=True, now=14.0) == "resume"
    assert state.tutorial_pause.is_paused is False
    assert state.handoff.owner == "user"
    assert state.handoff.reason == "tutorial_step_completed"


def test_skydive_bar_wires_session_state_without_ui_clutter(tmp_path: Path) -> None:
    os.environ["QT_QPA_PLATFORM"] = "offscreen"
    _app = QApplication.instance() or QApplication([])
    rt = build_runtime(_isolated_repo(tmp_path), offline=True)
    bar = SkydiveFloatingBarWidget(rt)
    try:
        assert isinstance(bar.skydive_session_state, SkydiveSessionState)
        assert bar.skydive_session_state.handoff.owner == "user"

        # No extra child widgets/buttons added to the bar
        assert bar.width() == bar.COMPACT_WIDTH
        assert bar.height() == bar.COMPACT_HEIGHT

        rt.event_bus.publish("agent.skydive_mode", {"enabled": True, "source": "test"})
        rt.event_bus.publish("agent.cursor", {"state": "click", "label": "Clic en Guardar"})
        bar.process_pending_events(now=10.0)
        assert bar.skydive_session_state.handoff.owner == "ai"
        assert bar.skydive_session_state.handoff.reason == "Clic en Guardar"

        rt.event_bus.publish("agent.cursor", {"state": "idle"})
        bar.process_pending_events(now=10.5)
        assert bar.skydive_session_state.handoff.owner == "user"

        rt.event_bus.publish("agent.redirecting", {"status": "Ajustando ruta"})
        bar.process_pending_events(now=11.0)
        assert bar.skydive_session_state.handoff.owner == "ai"

        rt.event_bus.publish("agent.paused", {"paused": True, "source": "user_hotkey"})
        bar.process_pending_events(now=11.5)
        assert bar.skydive_session_state.handoff.owner == "paused"

        rt.event_bus.publish("agent.paused", {"paused": False, "source": "user_hotkey"})
        bar.process_pending_events(now=12.0)
        assert bar.skydive_session_state.handoff.owner == "user"

        # Tutorial auto-pause resumes on guidance completion event
        assert bar.skydive_session_state.evaluate_tutorial_pause(user_busy_seconds=5.0, now=15.0) == "pause"
        assert bar.skydive_session_state.tutorial_pause.is_paused is True
        rt.event_bus.publish("agent.guidance_interaction", {"action": "completed"})
        bar.process_pending_events(now=20.0)
        assert bar.skydive_session_state.tutorial_pause.is_paused is False
        assert bar.skydive_session_state.handoff.owner == "user"

        # voice_state thinking -> stopped
        rt.event_bus.publish("agent.voice_state", {"state": "thinking", "status": "Pensando"})
        bar.process_pending_events(now=21.0)
        assert bar.skydive_session_state.handoff.owner == "ai"

        rt.event_bus.publish("agent.safety_stop", {"source": "double_escape"})
        bar.process_pending_events(now=22.0)
        assert bar.skydive_session_state.handoff.owner == "stopped"
        assert bar.skydive_session_state.handoff.reason == "double_escape"
    finally:
        bar.close()
        rt.shutdown()
