"""Unit tests for v140 Skydive overlay parity: clean standalone marks & non-overlapping notes."""

from __future__ import annotations

import os
from types import SimpleNamespace

from PySide6.QtCore import QRectF
from PySide6.QtWidgets import QApplication

from jarvis.ui.guidance_overlay import ScreenGuidanceOverlayWidget

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")


def _app() -> QApplication:
    return QApplication.instance() or QApplication([])


def _make_overlay() -> ScreenGuidanceOverlayWidget:
    class _Bus:
        def subscribe(self, *_a, **_kw):
            return None

        def unsubscribe(self, *_a, **_kw):
            return None

    rt = SimpleNamespace(event_bus=_Bus(), voice=None, capture=None)
    return ScreenGuidanceOverlayWidget(rt)


def test_standalone_circle_and_box_suppress_redundant_pill_card() -> None:
    _app()
    ov = _make_overlay()
    try:
        target = QRectF(420.0, 640.0, 90.0, 26.0)
        for kind in ("circle", "box", "highlight", "underline"):
            ann = {"kind": kind, "label": "Suscribirse", "note": ""}
            assert ov._measure_pill_rect(ann, target, view_w=1920.0, view_h=1080.0, multi_step=False) is None
            # Repeating label inside note must still suppress the redundant pill
            ann_dup = {"kind": kind, "label": "Suscribirse", "note": "Suscribirse"}
            assert ov._measure_pill_rect(ann_dup, target, view_w=1920.0, view_h=1080.0, multi_step=False) is None
    finally:
        ov.close()


def test_circle_with_distinct_note_or_multistep_keeps_pill_card() -> None:
    _app()
    ov = _make_overlay()
    try:
        target = QRectF(420.0, 640.0, 90.0, 26.0)
        ann_note = {"kind": "circle", "label": "Enviar", "note": "Pulsa aquí para mandar el correo"}
        assert ov._measure_pill_rect(ann_note, target, view_w=1920.0, view_h=1080.0, multi_step=False) is not None

        ann_step = {"kind": "circle", "label": "Paso 1", "note": ""}
        assert ov._measure_pill_rect(ann_step, target, view_w=1920.0, view_h=1080.0, multi_step=True) is not None

        ann_arrow = {"kind": "arrow", "label": "Suscribirse", "note": ""}
        assert ov._measure_pill_rect(ann_arrow, target, view_w=1920.0, view_h=1080.0, multi_step=False) is not None

        ann_label = {"kind": "label", "label": "Nueva conversación", "note": ""}
        assert ov._measure_pill_rect(ann_label, target, view_w=1920.0, view_h=1080.0, multi_step=False) is not None
    finally:
        ov.close()
