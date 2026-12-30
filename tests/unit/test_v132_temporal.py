"""Unit tests wiring TemporalTickScheduler (skydive_v127) into guidance_overlay."""

from __future__ import annotations

import os
import time
from types import SimpleNamespace

import pytest
from PySide6.QtWidgets import QApplication

from jarvis.core.skydive_v127 import TemporalTickScheduler
from jarvis.ui.guidance_overlay import ScreenGuidanceOverlayWidget


def _ensure_qapp() -> QApplication:
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    assert isinstance(app, QApplication)
    return app


def _make_overlay(
    *,
    temporal_scheduler: TemporalTickScheduler | None = None,
) -> ScreenGuidanceOverlayWidget:
    _ensure_qapp()
    runtime = SimpleNamespace(event_bus=None, perception=None)
    return ScreenGuidanceOverlayWidget(
        runtime,
        backdrop_luminance_probe=lambda _rect=None: 20.0,
        temporal_scheduler=temporal_scheduler,
    )


class TestTemporalSchedulerWiring:
    def test_default_scheduler_is_one_hz(self) -> None:
        overlay = _make_overlay()
        try:
            assert isinstance(overlay.temporal_scheduler, TemporalTickScheduler)
            assert overlay.temporal_scheduler.interval_seconds == pytest.approx(1.0)
            assert overlay.last_temporal_tick is None
        finally:
            overlay.close()

    def test_advance_temporal_ticks_aligned_without_drift(self) -> None:
        clock = [50.0]
        scheduler = TemporalTickScheduler(interval_seconds=1.0, clock=lambda: clock[0])
        overlay = _make_overlay(temporal_scheduler=scheduler)
        seen: list[int] = []
        try:
            overlay.register_temporal_callback(seen.append)
            # Duplicate registration must be ignored.
            overlay.register_temporal_callback(seen.append)

            assert overlay.advance_temporal_ticks() == 0
            assert overlay.last_temporal_tick == 0
            assert seen == [0]

            # Intra-second calls do not re-fire.
            assert overlay.advance_temporal_ticks(50.4) is None
            assert overlay.advance_temporal_ticks(50.99) is None
            assert seen == [0]

            # Late poll aligns directly to elapsed integer second (no drift).
            assert overlay.advance_temporal_ticks(52.35) == 2
            assert overlay.last_temporal_tick == 2
            assert seen == [0, 2]

            # Next tick still fires at origin + 3.0s, not 52.35 + 1.0s.
            assert overlay.advance_temporal_ticks(52.95) is None
            assert overlay.advance_temporal_ticks(53.01) == 3
            assert seen == [0, 2, 3]

            # Unregister stops future invocations.
            assert overlay.unregister_temporal_callback(seen.append) is True
            assert overlay.unregister_temporal_callback(seen.append) is False
            assert overlay.advance_temporal_ticks(54.05) == 4
            assert seen == [0, 2, 3]
        finally:
            overlay.close()

    def test_failing_callback_does_not_block_others(self) -> None:
        scheduler = TemporalTickScheduler(interval_seconds=1.0)
        overlay = _make_overlay(temporal_scheduler=scheduler)
        results: list[int] = []

        def _boom(_tick: int) -> None:
            raise RuntimeError("boom")

        try:
            overlay.register_temporal_callback(_boom)
            overlay.register_temporal_callback(results.append)
            assert overlay.advance_temporal_ticks(10.0) == 0
            assert overlay.advance_temporal_ticks(11.0) == 1
            assert results == [0, 1]
        finally:
            overlay.close()

    def test_tick_loop_advances_temporal_scheduler_and_close_cleans_up(self) -> None:
        clock = [200.0]
        scheduler = TemporalTickScheduler(interval_seconds=1.0, clock=lambda: clock[0])
        overlay = _make_overlay(temporal_scheduler=scheduler)
        ticks: list[int] = []
        try:
            overlay.register_temporal_callback(ticks.append)
            overlay.show_annotations(
                [{"kind": "note", "text": "Estado temporal", "keep_visible": True}],
                now=200.0,
            )
            overlay.show()
            overlay._tick()
            assert ticks == [0]

            clock[0] = 200.5
            overlay._tick()
            assert ticks == [0]

            clock[0] = 201.02
            overlay._tick()
            assert ticks == [0, 1]
        finally:
            overlay.close()

        # Closed overlay ignores registrations and never emits callbacks.
        late_ticks: list[int] = []
        overlay.register_temporal_callback(late_ticks.append)
        assert overlay.advance_temporal_ticks(205.0) is None
        assert ticks == [0, 1]
        assert late_ticks == []

    def test_real_second_monotonic_callback(self) -> None:
        overlay = _make_overlay()
        timestamps: list[tuple[int, float]] = []
        try:
            overlay.register_temporal_callback(
                lambda idx: timestamps.append((idx, time.monotonic()))
            )
            assert overlay.advance_temporal_ticks() == 0
            assert overlay.advance_temporal_ticks() is None

            deadline = time.monotonic() + 1.5
            second_tick: int | None = None
            while time.monotonic() < deadline:
                second_tick = overlay.advance_temporal_ticks()
                if second_tick is not None:
                    break
                time.sleep(0.02)

            assert second_tick == 1
            assert len(timestamps) == 2
            elapsed = timestamps[1][1] - timestamps[0][1]
            assert 0.95 <= elapsed <= 1.5
        finally:
            overlay.close()
