from __future__ import annotations

import os
import time
from types import SimpleNamespace

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QRectF
from PySide6.QtGui import QColor, QImage, QPainter
from PySide6.QtWidgets import QApplication

from jarvis.ui.guidance_overlay import ScreenGuidanceOverlayWidget
from jarvis.ui.skydive_bar import SkydiveFloatingBarWidget


def _ensure_app() -> QApplication:
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    return app


def _dummy_runtime() -> SimpleNamespace:
    return SimpleNamespace(
        voice=SimpleNamespace(passive_listening=True),
        perception=SimpleNamespace(context_store=SimpleNamespace(paused=False)),
    )


def test_source_label_normalized_merged_and_rendered_cyan() -> None:
    _ensure_app()
    overlay = ScreenGuidanceOverlayWidget(runtime=_dummy_runtime())
    overlay.resize(1280, 720)
    now = time.monotonic()

    ann = overlay._normalize_annotation(
        {
            "kind": "note",
            "note_id": "fact_1",
            "text": "Precio verificado en sitio oficial",
            "source_label": "Fuente: docs.openai.com" + ("x" * 60),
            "placement": "clear_space",
        },
        index=0,
        default_ttl=12.0,
        now=now,
    )
    assert ann is not None
    assert ann["source_label"].startswith("Fuente: docs.openai.com")
    assert len(ann["source_label"]) == 48

    incoming = overlay._normalize_annotation(
        {
            "kind": "note",
            "note_id": "fact_1",
            "text": "Actualizado",
            "source_label": "Fact-check",
            "placement": "clear_space",
        },
        index=0,
        default_ttl=12.0,
        now=now + 1.0,
    )
    assert incoming is not None
    ann["layout_rect"] = QRectF(40.0, 40.0, 320.0, 68.0)
    overlay._merge_note_in_place(ann, incoming, now=now + 1.0)
    assert ann["source_label"] == "Fact-check"

    img = QImage(400, 120, QImage.Format.Format_ARGB32)
    img.fill(QColor(15, 23, 42, 255))
    painter = QPainter(img)
    overlay._draw_whiteboard_note(
        painter,
        QRectF(20.0, 20.0, 320.0, 72.0),
        ann=ann,
        color=QColor("#38BDF8"),
        progress=1.0,
        pulse=0.0,
        multi_step=False,
        now=now + 1.0,
    )
    painter.end()

    cyan_pixels = 0
    for y in range(70, 96):
        for x in range(24, 180):
            c = img.pixelColor(x, y)
            if c.blue() > 200 and c.green() > 140 and c.red() < 120:
                cyan_pixels += 1
    assert cyan_pixels > 0

    normal = overlay._normalize_annotation(
        {"kind": "note", "note_id": "plain_1", "text": "Hola", "placement": "clear_space"},
        index=0,
        default_ttl=12.0,
        now=now,
    )
    assert normal is not None
    assert normal["source_label"] == ""
    assert normal["caption_mode"] is False


def test_caption_mode_places_bottom_center_safe() -> None:
    _ensure_app()
    overlay = ScreenGuidanceOverlayWidget(runtime=_dummy_runtime())
    overlay.resize(1280, 720)
    now = time.monotonic()

    ann = overlay._normalize_annotation(
        {
            "kind": "note",
            "note_id": "cap_1",
            "text": "Subtítulo en vivo",
            "caption_mode": True,
            "placement": "clear_space",
        },
        index=0,
        default_ttl=12.0,
        now=now,
    )
    assert ann is not None
    assert ann["caption_mode"] is True
    overlay._annotations = [ann]
    overlay._place_screen_notes([])
    assert len(overlay._annotations) == 1
    rect = overlay._annotations[0]["layout_rect"]
    assert overlay._annotations[0]["anchor_mode"] == "center_x"
    assert abs(rect.center().x() - 640.0) < 40.0
    assert rect.bottom() > 480.0
    assert rect.bottom() <= 720.0


def test_skydive_bar_keep_focus_and_mouse_speed_preset() -> None:
    _ensure_app()
    bar = SkydiveFloatingBarWidget(runtime=_dummy_runtime())

    assert bar.keep_focus_in_bar is False
    bar.set_keep_focus_in_bar(True)
    assert bar.keep_focus_in_bar is True
    bar.set_keep_focus_in_bar(False)
    assert bar.keep_focus_in_bar is False

    assert bar.mouse_speed_preset == "fast"
    assert bar.set_mouse_speed_preset("deliberate") == "deliberate"
    assert bar.mouse_speed_preset == "deliberate"
    assert bar.set_mouse_speed_preset("balanced") == "balanced"
    assert bar.set_mouse_speed_preset("fast") == "fast"
    assert bar.set_mouse_speed_preset("invalid_preset") == "fast"
