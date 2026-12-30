from __future__ import annotations

import os
import shutil
from pathlib import Path
from typing import Any

from PySide6.QtCore import Qt
from PySide6.QtGui import QColor, QPainter, QPixmap
from PySide6.QtWidgets import QApplication

from jarvis.app import build_runtime
from jarvis.tools.visual_agent import (
    _refine_coords_with_ocr,
    _refine_coords_with_uia,
    locate_guidance_targets,
)
from jarvis.ui.guidance_overlay import ScreenGuidanceOverlayWidget
from jarvis.ui.skydive_bar import GlobalSkydiveHotkeyListener, SkydiveFloatingBarWidget


def _isolated_repo(tmp_path: Path, name: str = "jarvis_v96") -> Path:
    repo_src = Path(__file__).resolve().parents[2]
    tmp_repo = tmp_path / name
    tmp_repo.mkdir(parents=True, exist_ok=True)
    shutil.copytree(repo_src / "configs", tmp_repo / "configs")
    return tmp_repo


def test_ocr_and_uia_global_snap_fix_horizontal_drift_on_sidebar_items() -> None:
    # Exact reproduction of the Dominios sidebar drift bug (1122x752):
    # Vision drifted to x_norm=285 (~320px), w_norm=260 while OCR found 'Dominios' at (65, 459, 65x12)
    ocr_boxes = {
        "ok": True,
        "width": 1122,
        "height": 752,
        "lines": [
            {"text": "Resumen", "x": 65, "y": 123, "w": 65, "h": 13},
            {"text": "Dominios", "x": 65, "y": 459, "w": 65, "h": 12},
            {"text": "Botón Dominios", "x": 525, "y": 473, "w": 109, "h": 11},  # own HUD callout must be ignored!
        ],
        "words": [
            {"text": "Dominios", "x": 65, "y": 459, "w": 65, "h": 12},
        ],
    }
    res = _refine_coords_with_ocr(
        285,
        645,
        "Botón Dominios",
        "opción Dominios en el menú de la izquierda",
        ocr_boxes,
        1122,
        752,
    )
    assert res["snapped"] is True
    assert res["matched_text"] == "Dominios"
    # Center must snap squarely onto [globe icon + Dominios] (~80..105 px), NOT 320 px or 580 px!
    assert 65 <= res["px"] <= 115
    assert 450 <= res["py"] <= 480
    # Snug frame enclosing icon + word (NOT 290px wide!)
    assert 70 <= res["width"] <= 145
    assert 30 <= res["height"] <= 55

    # Also verify locate_guidance_targets wires OCR snapping cleanly
    loc = locate_guidance_targets(
        b"",
        1122,
        752,
        "Dominios",
        api_key="",
        ocr_boxes=ocr_boxes,
        override_result={
            "summary_es": "Aquí está Dominios.",
            "annotations": [
                {"kind": "circle", "x_norm": 285, "y_norm": 645, "w_norm": 260, "h_norm": 65, "label": "Botón Dominios"}
            ],
        },
    )
    assert loc["ok"] is True
    ann = loc["annotations"][0]
    assert ann["grounded_by"] == "ocr"
    assert 65 <= ann["x"] <= 115
    assert 450 <= ann["y"] <= 480

    # Global high-confidence UIA snap also fixes large horizontal drift (>55 norm units)
    uia_ctrls = [
        {"name": "Dominios", "role": "Hyperlink", "x_norm": 86, "y_norm": 618, "w_norm": 95, "h_norm": 36},
    ]
    u_ref = _refine_coords_with_uia(285, 645, "Botón Dominios", uia_ctrls)
    assert u_ref["snapped"] is True
    assert u_ref["x_norm"] == 86
    assert u_ref["y_norm"] == 618


def test_interactive_guidance_overlay_hover_click_complete_and_window_switch(tmp_path: Path) -> None:
    os.environ["QT_QPA_PLATFORM"] = "offscreen"
    _app = QApplication.instance() or QApplication([])
    rt = build_runtime(_isolated_repo(tmp_path, "v96_ov"), offline=True)
    events: list[dict[str, Any]] = []
    rt.event_bus.subscribe("agent.guidance_interaction", lambda _t, p: events.append(dict(p)))

    ov = ScreenGuidanceOverlayWidget(rt)
    bar = SkydiveFloatingBarWidget(rt, minimal_dock=False)
    try:
        assert bool(ov.windowFlags() & Qt.WindowType.WindowTransparentForInput)
        assert bool(ov.windowFlags() & Qt.WindowType.WindowDoesNotAcceptFocus)

        rt.event_bus.publish("agent.skydive_mode", {"enabled": True, "source": "test"})
        bar.process_pending_events(now=1.0)

        ov.resize(1280, 720)
        count = ov.show_annotations(
            [
                {"kind": "circle", "x": 100, "y": 465, "width": 110, "height": 38, "label": "Dominios", "step_number": 1},
                {"kind": "highlight", "x": 420, "y": 300, "width": 160, "height": 42, "label": "Agregar", "step_number": 2},
                {"kind": "underline", "x": 600, "y": 300, "width": 120, "height": 28, "label": "Guardar", "step_number": 3},
            ],
            goal="Configurar dominio",
            source_window_title="Caffeine - Google Chrome",
            now=10.0,
        )
        assert count == 3

        # Hover inside step 1 triggers interactive hovered state + event
        st_hover = ov.update_cursor_interaction(100.0, 465.0, False, dpr=1.0, now=10.2)
        assert st_hover["hovered"] == 1
        assert st_hover["completed"] is None
        assert ov._annotations[0]["hovered"] is True
        assert any(e.get("action") == "hovered" and e.get("step_number") == 1 for e in events)

        # Render hovered + highlight + underline cleanly offscreen
        pm = QPixmap(1280, 720)
        pm.fill(QColor(0, 0, 0, 0))
        p = QPainter(pm)
        ov.render_annotations(p, 1280.0, 720.0, dpr=1.0, phase=0.5, draw_progress=1.0)
        p.end()

        # Click inside step 1 completes it interactively, schedules quick fade, and updates Skydive bar
        st_click = ov.update_cursor_interaction(100.0, 465.0, True, dpr=1.0, now=10.5)
        assert st_click["completed"] == 1
        assert ov._annotations[0]["completed"] is True
        assert any(e.get("action") == "completed" and e.get("step_number") == 1 and e.get("remaining") == 2 for e in events)
        bar.process_pending_events(now=10.6)
        assert "Paso completado" in bar.status_text

        # After completed_hold_s, step 1 prunes cleanly while step 2 & 3 remain active
        assert ov.prune_expired(now=11.3) is True
        assert len(ov._annotations) == 2
        assert ov._annotations[0]["step_number"] == 2

        # Same browser family keeps guidance; switching to unrelated app clears stale annotations
        assert ov.check_active_window_changed("Ajustes - Google Chrome") is False
        assert ov.check_active_window_changed("NOVA — Skydive Bar") is False
        assert len(ov._annotations) == 2
        assert ov.check_active_window_changed("Sin título: Bloc de notas") is True
        assert len(ov._annotations) == 0

        # New Skydive global hotkey signals exist (Ctrl+Shift+D voice<->text & Ctrl+Shift+C clear whiteboard)
        hk = GlobalSkydiveHotkeyListener()
        assert hasattr(hk, "toggle_input_triggered")
        assert hasattr(hk, "clear_guidance_triggered")
        menu = bar.build_context_menu()
        labels = [a.text() for a in menu.actions() if a.text()]
        assert "Quitar marcas" not in labels
        rt.event_bus.publish("agent.guidance", {
            "action": "show", "annotations": [{"kind": "circle", "x": 100, "y": 80, "r": 15}]
        })
        bar.process_pending_events()
        ov.process_pending_events()
        assert bar.has_active_annotations and ov.active_annotations_count == 1
        menu = bar.build_context_menu()
        next(a for a in menu.actions() if a.text() == "Quitar marcas").trigger()
        ov.process_pending_events()
        assert not bar.has_active_annotations and not ov.active_annotations_count
    finally:
        ov.close()
        bar.close()
        rt.shutdown()
