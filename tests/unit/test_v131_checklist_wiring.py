"""Unit tests wiring OverlayChecklist (skydive_v128) into guidance_overlay."""

from __future__ import annotations

import os
from types import SimpleNamespace

import pytest
from PySide6.QtCore import QRectF
from PySide6.QtGui import QImage
from PySide6.QtWidgets import QApplication

from jarvis.core.skydive_v128 import OverlayChecklist
from jarvis.ui.guidance_overlay import ScreenGuidanceOverlayWidget, format_overlay_checklist


def _ensure_qapp() -> QApplication:
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    assert isinstance(app, QApplication)
    return app


def _make_overlay() -> ScreenGuidanceOverlayWidget:
    _ensure_qapp()
    runtime = SimpleNamespace(event_bus=None, perception=None)
    overlay = ScreenGuidanceOverlayWidget(
        runtime,
        backdrop_luminance_probe=lambda _rect=None: 20.0,
    )
    return overlay


class TestFormatOverlayChecklist:
    def test_empty_checklist(self) -> None:
        cl = OverlayChecklist(title="Pasos")
        assert format_overlay_checklist(cl) == "Pasos (0/0)"

    def test_blank_title_falls_back_to_default(self) -> None:
        cl = OverlayChecklist(title="   ")
        cl.add("Abrir app")
        assert format_overlay_checklist(cl) == "Checklist (0/1)\n[ ] Abrir app"

    def test_formats_title_progress_and_lines(self) -> None:
        cl = OverlayChecklist(title="Illustrator")
        a = cl.add("Dibujar círculo")
        cl.add("Agregar manecillas")
        cl.mark_done(a.item_id, now=1.0)
        assert format_overlay_checklist(cl) == (
            "Illustrator (1/2)\n"
            "[x] Dibujar círculo\n"
            "[ ] Agregar manecillas"
        )


class TestShowChecklistInPlace:
    def test_updates_single_note_in_place_without_duplicates(self) -> None:
        overlay = _make_overlay()
        try:
            cl = OverlayChecklist(title="Tarea")
            a = cl.add("Paso 1")
            b = cl.add("Paso 2")

            assert overlay.show_checklist(cl, now=10.0) == 1
            assert overlay.active_annotations_count == 1
            note_ref = overlay._annotations[0]
            assert note_ref["note_id"] == "skydive_checklist"
            assert note_ref["keep_visible"] is True
            assert note_ref["auto_note"] is True
            assert note_ref["localization_source"] == "skydive_checklist"
            assert "Tarea (0/2)" in note_ref["text"]
            assert "[ ] Paso 1" in note_ref["text"]
            assert "[ ] Paso 2" in note_ref["text"]
            initial_left = note_ref["locked_left"]
            initial_top = note_ref["locked_top"]

            cl.mark_done(a.item_id, now=11.0)
            assert overlay.show_checklist(cl, now=12.0) == 1
            assert overlay.active_annotations_count == 1
            assert overlay._annotations[0] is note_ref
            assert note_ref["locked_left"] == pytest.approx(initial_left)
            assert note_ref["locked_top"] == pytest.approx(initial_top)
            assert "Tarea (1/2)" in note_ref["text"]
            assert "[x] Paso 1" in note_ref["text"]
            assert "[ ] Paso 2" in note_ref["text"]

            cl.mark_done(b.item_id, now=13.0)
            assert overlay.show_checklist(cl, now=14.0) == 1
            assert overlay.active_annotations_count == 1
            assert overlay._annotations[0] is note_ref
            assert "Tarea (2/2)" in note_ref["text"]
            assert "[x] Paso 1" in note_ref["text"]
            assert "[x] Paso 2" in note_ref["text"]

            assert overlay.clear_screen_notes("skydive_checklist") == 1
            assert overlay.active_annotations_count == 0
        finally:
            overlay.close()

    def test_custom_note_id_ttl_and_closed_guard(self) -> None:
        overlay = _make_overlay()
        cl = OverlayChecklist(title="Receta")
        a = cl.add("200g harina")
        try:
            assert overlay.show_checklist(
                cl,
                note_id="receta-1",
                ttl_seconds=20.0,
                keep_visible=False,
                anchor_side="right",
                now=5.0,
            ) == 1
            note = overlay._annotations[0]
            assert note["note_id"] == "receta-1"
            assert note["keep_visible"] is False
            assert note["anchor_side"] == "right"
            assert note["expires_at"] == pytest.approx(25.0)

            cl.mark_done(a.item_id, now=6.0)
            assert overlay.show_checklist(
                cl,
                note_id="receta-1",
                ttl_seconds=20.0,
                keep_visible=False,
                now=10.0,
            ) == 1
            assert overlay.active_annotations_count == 1
            assert overlay._annotations[0] is note
            assert note["expires_at"] == pytest.approx(30.0)
            assert "Receta (1/1)" in note["text"]

            # Render smoke check on offscreen image
            img = QImage(1280, 720, QImage.Format.Format_ARGB32_Premultiplied)
            img.fill(0)
            overlay.render(img)
            assert isinstance(overlay.last_note_rect, QRectF)
            assert "Receta (1/1)" in overlay.last_note_display_text
        finally:
            overlay.close()

        assert overlay.show_checklist(cl, note_id="receta-1", now=40.0) == 0
