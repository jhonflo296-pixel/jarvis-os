"""Unit tests for NOVA v125 Skydive 25-demos polish helpers."""

from __future__ import annotations

from jarvis.core.advanced_skydive import (
    ControlHandoffTracker,
    ModelSpeedProfile,
    compute_2x2_tile_rects,
    format_shortcut_hint_label,
    resolve_model_speed_profile,
)


def _rects_overlap(a: dict[str, int], b: dict[str, int]) -> bool:
    return not (
        a["left"] + a["width"] <= b["left"]
        or b["left"] + b["width"] <= a["left"]
        or a["top"] + a["height"] <= b["top"]
        or b["top"] + b["height"] <= a["top"]
    )


def test_compute_2x2_tile_rects_non_overlapping_within_bounds() -> None:
    bounds = {"left": 100, "top": 50, "width": 1600, "height": 900}
    rects = compute_2x2_tile_rects(bounds, gap=8)
    assert len(rects) == 4
    for r in rects:
        assert r["width"] > 0 and r["height"] > 0
        assert r["left"] >= bounds["left"]
        assert r["top"] >= bounds["top"]
        assert r["left"] + r["width"] <= bounds["left"] + bounds["width"]
        assert r["top"] + r["height"] <= bounds["top"] + bounds["height"]
    for i in range(4):
        for j in range(i + 1, 4):
            assert not _rects_overlap(rects[i], rects[j])


def test_resolve_model_speed_profile_presets_and_fallback() -> None:
    deliberate = resolve_model_speed_profile("deliberate")
    balanced = resolve_model_speed_profile("balanced")
    fastest = resolve_model_speed_profile("FASTEST")
    fallback = resolve_model_speed_profile("unknown_preset")

    assert deliberate["preset"] == "deliberate"
    assert deliberate["quota_multiplier_hint"] == 0.5
    assert balanced["preset"] == "balanced"
    assert balanced["quota_multiplier_hint"] == 1.0
    assert fastest["preset"] == "fastest"
    assert fastest["quota_multiplier_hint"] == 9.0
    assert fallback == balanced
    assert isinstance(ModelSpeedProfile("balanced", "Balanced", 1.0), ModelSpeedProfile)


def test_control_handoff_tracker_transitions_and_banner() -> None:
    tracker = ControlHandoffTracker()
    assert tracker.owner == "user"
    assert tracker.banner_text() == "Control: Usuario"

    assert tracker.take_ai_control() == "ai"
    assert tracker.banner_text() == "Control: IA"

    assert tracker.yield_to_user("toma de ratón") == "user"
    assert tracker.banner_text() == "Control: Usuario (toma de ratón)"

    assert tracker.pause() == "paused"
    assert tracker.banner_text() == "Control: Pausado"

    assert tracker.stop("fin de sesión") == "stopped"
    assert tracker.banner_text() == "Control: Detenido (fin de sesión)"


def test_format_shortcut_hint_label() -> None:
    assert format_shortcut_hint_label("Quick Selection", "W") == "Quick Selection (W)"
    assert format_shortcut_hint_label("Brush Tool") == "Brush Tool"
    assert format_shortcut_hint_label("  Move  ", "  V  ") == "Move (V)"
    assert format_shortcut_hint_label("") == ""
