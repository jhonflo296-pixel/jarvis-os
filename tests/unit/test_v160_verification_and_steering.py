"""Tests for NOVA v160: post-action frame verification, anti-false-yield, desktop routing & smooth steering."""

from __future__ import annotations

import io
from types import SimpleNamespace
from typing import Any

from PIL import Image, ImageDraw

from jarvis.tools import visual_agent as va
from jarvis.voice.live_session import LiveVoiceBridge


def _solid_jpeg(color: tuple[int, int, int], *, mark: bool = False) -> bytes:
    img = Image.new("RGB", (320, 180), color)
    if mark:
        ImageDraw.Draw(img).rectangle((40, 40, 160, 120), fill=(255, 220, 60))
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=90)
    return buf.getvalue()


def test_v160_wait_for_ui_settle_preserves_screen_changed_from_pre(monkeypatch) -> None:
    f0 = _solid_jpeg((30, 30, 30))
    f1 = _solid_jpeg((30, 30, 30), mark=True)
    pre_hash, _ = va._compute_frame_hash(f0)

    # Simulate capture_screen: poll 1 sees change (True), poll 2 stabilizes vs poll 1 (False)
    polls = [
        {"ok": True, "jpeg_bytes": f1, "screen_changed": True, "window_title": "App"},
        {"ok": True, "jpeg_bytes": f1, "screen_changed": False, "window_title": "App"},
    ]
    idx = {"i": 0}

    class _Cap:
        def capture_screen(self, **_kw: Any) -> dict[str, Any]:
            i = min(idx["i"], len(polls) - 1)
            idx["i"] += 1
            return dict(polls[i])

    monkeypatch.setattr(va, "_visual_interruptible_wait", lambda _s: True)
    res = va._wait_for_ui_settle(_Cap(), pre_hash, speed="fast", is_submit=False)
    assert res["ok"] is True
    assert res["screen_changed"] is True
    assert res["screen_changed_from_pre"] is True


def test_v160_rejects_unchanged_final_mutating_step() -> None:
    steps = [
        {"action": "click", "screen_changed": True},
        {"action": "click", "screen_changed": False},
    ]
    assert (
        va._should_reject_unchanged_action_done(
            "Haz clic en Guardar",
            steps,
            has_override=False,
            dry_run=False,
            unchanged_retries=0,
        )
        is True
    )
    # Retry already spent -> do not loop forever
    assert (
        va._should_reject_unchanged_action_done(
            "Haz clic en Guardar",
            steps,
            has_override=False,
            dry_run=False,
            unchanged_retries=1,
        )
        is False
    )
    # Successful final mutating step -> allowed to finish
    steps_ok = [
        {"action": "click", "screen_changed": True},
        {"action": "type_text", "screen_changed": True},
    ]
    assert (
        va._should_reject_unchanged_action_done(
            "Escribe hola en el campo",
            steps_ok,
            has_override=False,
            dry_run=False,
            unchanged_retries=0,
        )
        is False
    )


def test_v160_live_session_pill_classification_and_stale_turn_done_gate() -> None:
    # 1) 'superseded' never produces 'Sin verificar' or 'Detenido'
    st, ver, ok, lbl = LiveVoiceBridge._classify_tool_result_for_pill(
        "operate_screen_and_web",
        {"ok": True, "status": "superseded", "superseded": True},
    )
    assert st == "cancelled" and ver is False and ok is False
    assert lbl == "Redirigiendo…"

    # 2) _publish_task_pill allows terminal/clear events even when turn is stale
    published: list[tuple[str, dict[str, Any]]] = []
    bridge = object.__new__(LiveVoiceBridge)
    bridge.runtime = SimpleNamespace(
        event_bus=SimpleNamespace(publish=lambda t, p: published.append((t, dict(p)))),
        voice=SimpleNamespace(skydive_silent_mode=False),
    )
    bridge._voice_control_state = "listening"
    bridge._visual_paused = False

    import jarvis.voice.live_session as ls_mod

    orig_stale = ls_mod.stale_turn
    try:
        ls_mod.stale_turn = lambda: True  # type: ignore[assignment]
        # Running pill on stale turn is still suppressed
        bridge._publish_task_pill(
            phase="running", task_id="t1", kind="task", label="Viejo", status="running", verified=None, ok=None
        )
        assert published == []
        # Done and clear pills on stale turn MUST pass through so pills never stick
        bridge._publish_task_pill(
            phase="clear", task_id="t1", kind="task", label="", status="cancelled", verified=None, ok=None
        )
        bridge._publish_task_pill(
            phase="done", task_id="t2", kind="task", label="Detenido", status="cancelled", verified=False, ok=False
        )
        assert [p["phase"] for _t, p in published] == ["clear", "done"]
    finally:
        ls_mod.stale_turn = orig_stale  # type: ignore[assignment]
