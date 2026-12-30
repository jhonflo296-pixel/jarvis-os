"""Tests for NOVA v124: advanced Skydive-inspired session helpers."""

from __future__ import annotations

from jarvis.core.advanced_skydive import (
    ScreenClipPlan,
    SessionGestureTriggerRegistry,
    TutorialAutoPauseController,
    validate_mobile_bridge_command,
)


def test_v124_gesture_trigger_registry_cooldown_and_block() -> None:
    calls: list[str] = []
    reg = SessionGestureTriggerRegistry()
    assert reg.register("  Finger Snap ", "Enviar borrador", callback=lambda: calls.append("snap"), cooldown_s=2.0) is True
    assert reg.list_triggers() == {"finger snap": "Enviar borrador"}

    res1 = reg.fire("finger snap", now=10.0)
    assert res1["fired"] is True and calls == ["snap"]

    # Cooldown prevents duplicate fire
    res2 = reg.fire("finger snap", now=11.0)
    assert res2 == {"fired": False, "reason": "cooldown"}

    # After cooldown, blocked state prevents fire
    res3 = reg.fire("finger snap", now=13.0, blocked=True)
    assert res3 == {"fired": False, "reason": "blocked"}

    # After cooldown and unblocked, fires again
    res4 = reg.fire("finger snap", now=13.5)
    assert res4["fired"] is True and len(calls) == 2

    assert reg.clear() == 1
    assert reg.fire("finger snap", now=20.0) == {"fired": False, "reason": "not_registered"}


def test_v124_tutorial_auto_pause_controller() -> None:
    ctrl = TutorialAutoPauseController(idle_threshold_s=4.0, cooldown_s=2.0)
    assert ctrl.evaluate(user_busy_seconds=2.0, now=1.0) is None
    assert ctrl.evaluate(user_busy_seconds=5.0, now=2.0) == "pause"
    assert ctrl.is_paused is True
    # Cooldown suppresses immediate flip
    assert ctrl.evaluate(user_busy_seconds=0.0, step_completed=True, now=3.0) is None
    # After cooldown, step completion resumes tutorial
    assert ctrl.evaluate(user_busy_seconds=0.0, step_completed=True, now=5.0) == "resume"
    assert ctrl.is_paused is False


def test_v124_screen_clip_plan_in_memory_only() -> None:
    clip = ScreenClipPlan()
    start = clip.start(duration_s=3.0, now=10.0)
    assert start == {"active": True, "duration_s": 3.0, "persist_to_disk": False}
    assert clip.record_frame(now=11.0) is True
    assert clip.record_frame(now=12.5) is True
    assert clip.record_frame(now=13.5) is False
    summary = clip.stop()
    assert summary["active"] is False and summary["frames_count"] == 2


def test_v124_validate_mobile_bridge_command() -> None:
    assert validate_mobile_bridge_command({"text": "Abre Chrome", "source": "android"}) == {
        "ok": True,
        "text": "Abre Chrome",
        "source": "android",
        "requires_confirmation": False,
    }
    assert validate_mobile_bridge_command({"text": "Borra todo", "sensitive": True})["requires_confirmation"] is True
    assert validate_mobile_bridge_command({"text": "Abre Chrome"}, session_state="stopped") == {
        "ok": False,
        "error": "session_not_active",
        "state": "stopped",
    }
    assert validate_mobile_bridge_command({"text": "   "}) == {"ok": False, "error": "empty_command"}
