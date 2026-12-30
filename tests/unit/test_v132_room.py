"""Unit tests for Skydive v132 LiveRoomAwareness wiring."""

from __future__ import annotations

import os
from types import SimpleNamespace
from typing import Any

from PySide6.QtWidgets import QApplication

from jarvis.core.skydive_v128 import OverlayChecklist, SpeakerTracker
from jarvis.core.skydive_v132_room import LiveRoomAwareness
from jarvis.ui.guidance_overlay import ScreenGuidanceOverlayWidget


class _FakeChecklistOverlay:
    def __init__(self, return_value: int = 1) -> None:
        self.return_value = return_value
        self.calls: list[tuple[OverlayChecklist, dict[str, Any]]] = []

    def show_checklist(self, checklist: OverlayChecklist, **kwargs: Any) -> int:
        self.calls.append((checklist, kwargs))
        return self.return_value


def _ensure_qapp() -> QApplication:
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    assert isinstance(app, QApplication)
    return app


class TestMultiSpeakerDiarization:
    def test_distinguishes_primary_vs_secondary_and_filters_empty(self) -> None:
        room = LiveRoomAwareness(primary_speaker_id="spk-owner")
        room.register_speaker("spk-owner", "Jhon")
        room.register_speaker("spk-guest", "Invitado")

        d1 = room.ingest_segment("spk-owner", "Abre el correo", 0.0, 1.5)
        d2 = room.ingest_segment("spk-guest", "Hola, pásame el agua", 1.6, 3.0)
        d3 = room.ingest_segment("spk-owner", "   ", 3.1, 3.4)
        d4 = room.ingest_segment("spk-unknown", "Repite eso", 3.5, 4.8)

        assert d1.is_primary is True
        assert d1.should_attend is True
        assert d1.label == "Jhon"
        assert d1.reason == "primary_speaker"

        assert d2.is_primary is False
        assert d2.should_attend is False
        assert d2.label == "Invitado"
        assert d2.reason == "secondary_speaker_ignored"

        assert d3.is_primary is True
        assert d3.should_attend is False
        assert d3.reason == "empty_utterance"

        assert d4.is_primary is False
        assert d4.should_attend is False
        assert d4.label == "spk-unknown"
        assert d4.reason == "secondary_speaker_ignored"

        assert room.active_speakers() == ["spk-owner", "spk-guest", "spk-unknown"]
        assert room.last_speaker() == "spk-unknown"
        assert len(room.primary_segments()) == 2
        assert [s.text for s in room.attended_segments()] == ["Abre el correo"]
        assert len(room.decisions()) == 4

    def test_secondary_attendance_override_and_injected_tracker(self) -> None:
        tracker = SpeakerTracker(primary_speaker_id="host")
        tracker.register_speaker("host", "Anfitrión")
        tracker.record("host", "Inicio", 0.0, 0.8)

        room = LiveRoomAwareness(speaker_tracker=tracker, attend_secondary=False)
        ignored = room.ingest_segment("guest", "Conversación de fondo", 1.0, 2.0)
        allowed = room.ingest_segment(
            "guest",
            "Jarvis, pausa el video",
            2.1,
            3.5,
            attend_secondary=True,
        )

        assert ignored.should_attend is False
        assert ignored.reason == "secondary_speaker_ignored"
        assert allowed.should_attend is True
        assert allowed.reason == "secondary_speaker_allowed"

        open_room = LiveRoomAwareness(primary_speaker_id="host", attend_secondary=True)
        d = open_room.ingest_segment("guest", "Sube el volumen", 0.5, 1.4)
        assert d.is_primary is False
        assert d.should_attend is True
        assert d.reason == "secondary_speaker_allowed"


class TestWebcamChecklistPublishing:
    def test_maps_webcam_ocr_without_overlay(self) -> None:
        room = LiveRoomAwareness()
        raw = """
        - 200g harina
        * 2 huevos
        • pizca de sal
        """
        result = room.map_webcam_text_to_checklist(raw, title="Receta")

        assert result.item_count == 3
        assert result.published is False
        assert result.overlay_result is None
        assert result.checklist.title == "Receta"
        assert result.checklist.progress() == (0, 3)
        assert result.checklist.render_lines() == [
            "[ ] 200g harina",
            "[ ] 2 huevos",
            "[ ] pizca de sal",
        ]
        assert room.last_checklist() is result.checklist

    def test_publishes_directly_to_fake_overlay_and_respects_guards(self) -> None:
        overlay = _FakeChecklistOverlay(return_value=1)
        room = LiveRoomAwareness(overlay=overlay)
        raw = """
        1. 500ml leche
        2. 30g mantequilla
        """

        res = room.map_webcam_text_to_checklist(
            raw,
            title="Ingredientes",
            note_id="cam-receta-1",
            ttl_seconds=15.0,
            keep_visible=False,
            anchor_side="right",
            now=42.0,
        )
        assert res.item_count == 2
        assert res.published is True
        assert res.overlay_result == 1
        assert len(overlay.calls) == 1
        published_cl, kwargs = overlay.calls[0]
        assert published_cl is res.checklist
        assert kwargs == {
            "note_id": "cam-receta-1",
            "keep_visible": False,
            "ttl_seconds": 15.0,
            "anchor_side": "right",
            "now": 42.0,
        }

        # publish=False skips overlay call
        no_pub = room.map_webcam_text_to_checklist(raw, publish=False)
        assert no_pub.published is False
        assert len(overlay.calls) == 1

        # Empty/noise OCR skips overlay call
        empty = room.map_webcam_text_to_checklist("   \n-\n* \n")
        assert empty.item_count == 0
        assert empty.published is False
        assert len(overlay.calls) == 1

        # Overlay returning 0 marks published=False
        closed_overlay = _FakeChecklistOverlay(return_value=0)
        closed_res = room.map_webcam_text_to_checklist(raw, overlay=closed_overlay)
        assert closed_res.item_count == 2
        assert closed_res.published is False
        assert closed_res.overlay_result == 0

    def test_publishes_to_real_guidance_overlay_widget(self) -> None:
        _ensure_qapp()
        runtime = SimpleNamespace(event_bus=None, perception=None)
        overlay = ScreenGuidanceOverlayWidget(
            runtime,
            backdrop_luminance_probe=lambda _rect=None: 20.0,
        )
        try:
            room = LiveRoomAwareness(overlay=overlay)
            raw = "- 200g harina\n- 1 taza agua"
            res = room.map_webcam_text_to_checklist(
                raw,
                title="Mesa webcam",
                note_id="webcam-live-1",
                now=10.0,
            )
            assert res.item_count == 2
            assert res.published is True
            assert res.overlay_result == 1
            assert overlay.active_annotations_count == 1
            note = overlay._annotations[0]
            assert note["note_id"] == "webcam-live-1"
            assert "Mesa webcam (0/2)" in note["text"]
            assert "[ ] 200g harina" in note["text"]
            assert "[ ] 1 taza agua" in note["text"]
        finally:
            overlay.close()
