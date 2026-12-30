"""Render NOVA using Qt offscreen, a synthetic form and a temporary local profile."""
from __future__ import annotations

import argparse
import json
import os
import shutil
import statistics
import sys
import tempfile
import time
from pathlib import Path
from unittest.mock import patch

os.environ["QT_QPA_PLATFORM"] = "offscreen"
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from PySide6.QtCore import QPoint  # noqa: E402
from PySide6.QtGui import QColor, QFont, QFontDatabase, QImage, QPainter  # noqa: E402
from PySide6.QtWidgets import QApplication, QFrame, QLabel, QPushButton, QWidget  # noqa: E402

from jarvis.app import build_runtime  # noqa: E402
from jarvis.tools import visual_agent as visual  # noqa: E402
from jarvis.ui.desktop import JarvisMainWindow  # noqa: E402


def workspace():
    surface = QWidget()
    surface.resize(800, 524)
    surface.setStyleSheet("background:#e6edf5; font-family:'Segoe UI'; color:#273951;")
    page = QFrame(surface)
    page.setGeometry(72, 162, 656, 319)
    page.setStyleSheet("QFrame{background:white;border-radius:16px;}")

    def label(text, y, style):
        field = QLabel(text, page)
        field.setGeometry(32, y, 584, 36)
        field.setStyleSheet(f"background:white;{style}")

    label("BORRADOR   /   DATOS DE EJEMPLO", 18, "color:#52708b;font-size:11px;font-weight:600;")
    label("Plan de lanzamiento", 54, "font-size:24px;font-weight:600;")
    label("Sesión de revisión", 109, "color:#62768d;font-size:14px;")
    label("Revisar la portada y preparar los materiales del equipo.", 140, "font-size:15px;")
    label("Cambios sin guardar", 239, "color:#5c6b80;font-size:13px;")
    button = QPushButton("Guardar", page)
    button.setGeometry(496, 235, 123, 42)
    button.setStyleSheet("background:#2058af;color:white;border:0;border-radius:10px;font:600 15px 'Segoe UI';")
    top = button.mapTo(surface, QPoint(0, 0))
    return surface, {"x": top.x(), "y": top.y(), "w": button.width(), "h": button.height()}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", type=Path, required=True)
    out = parser.parse_args().out
    out.mkdir(parents=True, exist_ok=True)
    app = QApplication.instance() or QApplication([])
    if "Segoe UI" not in QFontDatabase.families():
        for font in ("segoeui", "seguisb", "segoeuib", "seguisym"):
            QFontDatabase.addApplicationFont(str(Path(os.environ["WINDIR"]) / "Fonts" / f"{font}.ttf"))
    app.setFont(QFont("Segoe UI", 10))
    surface, rect = workspace()
    with tempfile.TemporaryDirectory(prefix="nova-lab-") as folder:
        root = Path(folder)
        shutil.copytree(ROOT / "configs", root / "configs")
        rt = build_runtime(root, offline=True)
        rt.capture.screen_enabled = True
        rt.voice.set_muted(True)
        rt.voice.skydive_bar_theme = "light"
        rt.voice.skydive_action_mode = "act"
        rt.voice.skydive_silent_mode = True
        rt.capture.capture_screen = lambda **kw: (_ for _ in ()).throw(AssertionError("No desktop capture"))
        win = JarvisMainWindow(rt)
        bar = win.skydive_bar
        overlay = win.guidance_overlay
        win.switch_to_compact(force_skydive=True)
        timings = []

        def render(name, *, guide=False, save=True):
            app.processEvents()
            bar.process_pending_events()
            overlay.process_pending_events()
            canvas = QImage(surface.size() * 2, QImage.Format.Format_ARGB32_Premultiplied)
            canvas.setDevicePixelRatio(2)
            canvas.fill(QColor("#e6edf5"))
            p = QPainter(canvas)
            try:
                surface.render(p, QPoint())
                if guide:
                    overlay.render_annotations(p, 800, 524, dpr=1, phase=1.0, draw_progress=1.0)
                bar.render(p, QPoint((800 - bar.width()) // 2, 14))
                if bar.task_pill_visible:
                    pill = bar.task_pill
                    pill.render(p, QPoint((800 - pill.width()) // 2, bar.height() + 20))
            finally:
                p.end()
            if save:
                assert canvas.save(str(out / f"{name}.png"))

        ctx = {"anchor_hwnd": 5010, "anchor_title": "Plan de lanzamiento",
               "anchor_rect": {"x": 72, "y": 162, "w": 656, "h": 319},
               "monitor_index": 1, "dpi_scale": 1.0,
               "monitor_bounds": {"left": 0, "top": 0, "width": 800, "height": 524}}
        try:
            with (patch.object(visual, "_resolve_guidance_window_context", return_value=ctx),
                  patch.object(visual, "get_foreground_window_title", return_value="Plan de lanzamiento"),
                  patch.object(visual, "_check_guidance_excluded_window", return_value=""),
                  patch.object(visual, "_snapshot_foreground_uia_controls",
                               return_value=[{"role": "Button", "name": "Guardar", "rect": rect}]),
                  patch.object(overlay, "check_anchor_validity", return_value=None),
                  patch.object(overlay, "check_active_window_changed", return_value=False)):
                bar.focus_inline_input()
                bar.controls.mode.click()
                bar.controls._until = 0
                bar.controls.refresh()
                bar.inline_input.setText("¿Dónde está Guardar?")
                render("01-NOVA")
                start = time.perf_counter()
                bar.inline_input.returnPressed.emit()
                overlay.process_pending_events()
                bar.process_pending_events()
                elapsed = (time.perf_counter() - start) * 1000
                render("02-Guia", guide=True)
                assert overlay.is_click_through and overlay.active_annotations_count == 1, (
                    bar.task_pill_text, bar.last_reply_text
                )
                mark = overlay._annotations[0]
                assert abs(mark["x"] - rect["x"] - rect["w"] / 2) < 2
                assert abs(mark["y"] - rect["y"] - rect["h"] / 2) < 2
                for _ in range(40):
                    render("", guide=True, save=False)
                    timings.append(overlay.last_render_ms)
                dispatch = []
                for _ in range(20):
                    bar._clear_guidance_action()
                    overlay.process_pending_events()
                    assert not overlay.active_annotations_count
                    bar.focus_inline_input()
                    bar.inline_input.setText("¿Dónde está Guardar?")
                    start = time.perf_counter()
                    bar.inline_input.returnPressed.emit()
                    overlay.process_pending_events()
                    bar.process_pending_events()
                    dispatch.append((time.perf_counter() - start) * 1000)
                    assert overlay.active_annotations_count == 1
                    assert overlay._annotations[0]["x"] == mark["x"]
                    assert overlay._annotations[0]["y"] == mark["y"]
                    app.processEvents()
                bar._clear_guidance_action()
                bar.process_pending_events()
                bar.clear_task_pill()
                bar.collapse_to_cloud()
                render("03-Compacta")
                bar.expand_to_bar()
                bar._toggle_pause_task_action()
                bar.focus_inline_input()
                bar.inline_input.setText("Revisar la portada")
                render("04-Pausa")
                bar._trigger_stop_action()
                render("05-Detenida")
                bar._toggle_pause_task_action()
                bar.process_pending_events()
                bar.clear_task_pill()
                bar._set_bar_theme("dark")
                bar.focus_inline_input()
                bar.controls.mode.click()
                bar.controls.screen.click()
                assert not rt.screen_consent.is_active() and not rt.capture.screen_enabled
                bar.controls.screen.click()
                assert rt.capture.screen_enabled and not rt.screen_consent.is_active()
                bar.controls.screen.click()
                assert not rt.screen_consent.is_active()
                render("06-Confirmacion")
                bar.controls._sharing_until = 0
                correction = "Mejor, revisa el título"
                bar.inline_input.setText(correction)
                with patch.object(bar, "_on_submit_text", return_value={
                    "ok": False, "error": "visual_operation_busy"
                }):
                    bar.inline_input.returnPressed.emit()
                assert bar.inline_input.text() == correction and not rt.screen_consent.is_active()
                render("07-Borrador")
                print(json.dumps({"anchor": [mark["x"], mark["y"]], "render_n": len(timings),
                                  "render_p50_ms": statistics.median(timings), "render_p95_ms": sorted(timings)[37],
                                  "cold_submit_ms": round(elapsed, 2), "dispatch_n": len(dispatch),
                                  "dispatch_p50_ms": round(statistics.median(dispatch), 2),
                                  "dispatch_p95_ms": round(sorted(dispatch)[18], 2)}))
        finally:
            win._release_ui_resources()
            rt.shutdown()
            for handler in list(rt.logger.handlers):
                rt.logger.removeHandler(handler)
                handler.close()
            visual.clear_visual_pause()
            visual.clear_visual_safety_stop()
            app.processEvents()


if __name__ == "__main__":
    main()
