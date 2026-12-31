"""Desktop-free checks for screen annotations. No input, screenshot, network or real windows."""

from __future__ import annotations

import io
import shutil
import time
from types import SimpleNamespace

import numpy as np
import pytest
from PIL import Image
from PySide6.QtCore import QRectF, Qt
from PySide6.QtGui import QImage, QPainter
from PySide6.QtWidgets import QApplication, QDialog, QInputDialog, QLineEdit

from jarvis.app import build_runtime
from jarvis.core.contracts import UserRequest
from jarvis.providers.llm import parse_screen_guidance_request
from jarvis.tools import visual_agent
from jarvis.ui.desktop import JarvisMainWindow
from jarvis.ui.guidance_overlay import ScreenGuidanceOverlayWidget
from jarvis.ui.note_placement import choose_note_rect, recent_detail_map
from jarvis.ui.skydive_bar import SkydiveFloatingBarWidget
from jarvis.voice.live_session import classify_canvas_drawing_request

MONITOR = {"left": -1800, "top": 0, "width": 1800, "height": 1050}
WINDOW = {"x": -1800, "y": 0, "w": 1800, "h": 1050}


def _jpeg(busy_left):
    pixels = np.full((350, 600), 245, dtype=np.uint8)
    pixels[::4, :300] = 20
    buffer = io.BytesIO()
    Image.fromarray(pixels if busy_left else pixels[:, ::-1]).save(buffer, "JPEG")
    return buffer.getvalue()


@pytest.fixture
def app(monkeypatch):
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    return QApplication.instance() or QApplication([])


@pytest.fixture
def session(app, monkeypatch, tmp_path):
    from pathlib import Path

    shutil.copytree(Path(__file__).resolve().parents[2] / "configs", tmp_path / "configs")
    rt = build_runtime(tmp_path, offline=True)
    rt.capture.screen_enabled = True
    rt.persistent_permissions.set_resource_permission("screen", True)
    monkeypatch.setattr(visual_agent, "get_foreground_window_title", lambda: "Editor")
    monkeypatch.setattr(visual_agent, "_check_guidance_excluded_window", lambda *a, **kw: None)
    monkeypatch.setattr(visual_agent, "_resolve_guidance_window_context", lambda *a, **kw: {
        "anchor_hwnd": 177, "anchor_title": "Editor", "anchor_rect": WINDOW,
        "monitor_index": 2, "monitor_bounds": MONITOR, "dpi_scale": 1.5,
    })

    def forbid(*args, **kwargs):
        pytest.fail("An annotation must never type, click, capture a new frame, or call a model")

    for owner, names in (
        (rt.capture, ("capture_screen", "capture_stream_jpeg")),
        (rt.router, ("route_and_generate",)),
        (visual_agent, ("send_vk_combo", "move_mouse", "type_text", "click_mouse")),
    ):
        for name in names:
            if hasattr(owner, name):
                monkeypatch.setattr(owner, name, forbid)

    view = ScreenGuidanceOverlayWidget(rt, backdrop_luminance_probe=lambda: 240.0, window_probe=lambda _: {})
    try:
        yield rt, view
    finally:
        view.close()
        rt.shutdown()


def render(view):
    target = QImage(view.size(), QImage.Format.Format_ARGB32_Premultiplied)
    target.fill(Qt.GlobalColor.transparent)
    painter = QPainter(target)
    try:
        view.render_annotations(painter, view.width(), view.height(), dpr=1.5, phase=0.4, draw_progress=1)
    finally:
        painter.end()
    return target


@pytest.mark.parametrize("prompt", [
    "Muestra una anotación en pantalla: Revisar el total",
    "Añade una anotación de texto sobre mi pantalla que diga «Revisar el total»",
    "Muestra una nota flotante: Revisar el total",
    "Escribe «Revisar el total» sobre la pantalla",
    "Pon en la pantalla una anotación: Revisar el total",
])
def test_show_by_text_and_voice(prompt):
    command = parse_screen_guidance_request(prompt)
    assert command["action"] == "show" and command["preferred_shape"] == "note"
    assert command["text"] == "Revisar el total"


@pytest.mark.parametrize("prompt", ["Borra la anotación", "Borra las anotaciones", "Quita las notas de la pantalla",
                                    "Oculta el texto flotante", "Limpia la pantalla"])
def test_hide_by_text_and_voice(prompt):
    assert parse_screen_guidance_request(prompt) == {"action": "clear"}


@pytest.mark.parametrize("prompt", ["Escribe en el Bloc de notas", "No escribas sobre la pantalla",
                                    "¿Cómo se pone una anotación?", "Borra el texto de Word"])
def test_no_confusion_with_app_or_query(prompt):
    assert parse_screen_guidance_request(prompt) is None


def test_literal_note_cannot_become_a_sequence_of_actions(session):
    rt, view = session
    for text in ("Borra las anotaciones y abre Word", "Dibuja un círculo en Paint y abre el archivo"):
        request = f"Muestra una anotación en pantalla: {text}"
        assert classify_canvas_drawing_request(request, active_window_title="Paint") is None
        plan = rt.planner.try_fast_build_plan("note_check", request)
        assert [step.tool_name for step in plan.steps] == ["guide_on_screen"]
        assert plan.steps[0].arguments["text"] == text
        result = rt.registry.get("guide_on_screen").handler({"goal": request})
        assert result["ok"] and result["note_text"] == text
        view.process_pending_events()
        render(view)
        assert view.last_note_display_text == text


def test_scene_changes_side_no_repeated_sampling_and_no_app_edits(session, monkeypatch):
    rt, view = session
    calls = []
    assert view.width() > 0
    for busy_left in (True, False):
        buf = _jpeg(busy_left)

        def read_cache():
            calls.append(True)
            return buf, {"ok": True, "timestamp": time.time(), "window_title": "Editor", "monitor_index": 2}

        monkeypatch.setattr(rt.perception.vision_service, "get_latest_jpeg", read_cache)
        result = rt.orchestrator.run_mission(UserRequest(text="Muestra una anotación en pantalla: Revisar el total"))
        assert result.status.value == "succeeded"
        view.process_pending_events()
        assert view.isVisible() and view.is_click_through
        assert view.windowFlags() & Qt.WindowType.WindowDoesNotAcceptFocus
        assert view.testAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
        assert view.size().width() == 1200 and view.size().height() == 700
        image = render(view)
        pos = view.last_note_rect
        assert view.last_note_display_text == "Revisar el total"
        assert pos.left() > 600 if busy_left else pos.right() < 600
        assert image.pixelColor(0, 0).alpha() == 0
        assert image.pixelColor(int(pos.left() + 9), int(pos.center().y())).lightness() < 45
        point = pos.center().toPoint()
        view.update_cursor_interaction(point.x(), point.y(), True)
        # v159: overlay is WS_EX_TRANSPARENT click-through — moving/hovering cursor never hides written notes.
        assert render(view).pixelColor(point).alpha() > 200
        view.update_cursor_interaction(0, 0, False, complete_on_release=True)
        assert render(view).pixelColor(point).alpha() > 200
        for _ in range(4):
            render(view)
        result = rt.orchestrator.run_mission(UserRequest(text="Borra las anotaciones"))
        view.process_pending_events()
        assert result.status.value == "succeeded"
        assert not view.isVisible() and not view.has_active_annotations
    assert len(calls) == 2


def test_no_sensitive_stale_or_wrong_monitor_frames(session, monkeypatch):
    rt, view = session
    service = rt.perception.vision_service
    metadata = {"ok": True, "timestamp": time.time(), "monitor_index": 2, "window_title": "Editor"}
    buf = _jpeg(True)
    for changed in ({"timestamp": time.time() - 10}, {"is_stale": True}, {"blocked": True},
                    {"ok": False}, {"monitor_index": 1}, {"window_title": "Otra ventana"}):
        monkeypatch.setattr(service, "get_latest_jpeg", lambda: (buf, {**metadata, **changed}))
        assert recent_detail_map(rt, 2, "Editor") is None
    monkeypatch.setattr(service, "get_latest_jpeg", lambda: (b"bad JPEG", metadata))
    assert recent_detail_map(rt, 2, "Editor") is None
    rt.persistent_permissions.set_resource_permission("screen", False)
    monkeypatch.setattr(service, "get_latest_jpeg", lambda: pytest.fail("Permission revoked"))
    assert recent_detail_map(rt, 2, "Editor") is None
    assert rt.registry.get("guide_on_screen").handler({"text": "No mostrar"})["blocked"]
    view.process_pending_events()
    assert not view.isVisible()


def test_only_recent_control_geometry_from_target_window(monkeypatch):
    control = {"name": "Campo privado", "role": "Edit", "x_norm": 250, "y_norm": 500, "w_norm": 500, "h_norm": 200}
    stamp = time.monotonic()
    monkeypatch.setattr(visual_agent, "_UIA_SNAPSHOT_CACHE", {
        (177, 1800, 1050, -1800, 0, 60, "", "TabItem"): (stamp, [control, {**control, "role": "Document", "x_norm": 800}]),
        (177, 1800, 1050, -1800, 0, 10, "", "TabItem"): (stamp - 10, [{**control, "y_norm": 200}]),
        (178, 1800, 1050, -1800, 0, 60, "", "TabItem"): (stamp, [{**control, "y_norm": 900}]),
    })
    assert visual_agent.cached_control_bounds(177) == [{"x": -1800, "y": 420, "w": 900, "h": 210}]
    assert visual_agent.cached_control_bounds(None) == []


def test_multiple_notes_respect_controls_ttl_and_stop(session, monkeypatch):
    rt, view = session
    monkeypatch.setattr(visual_agent, "cached_control_bounds", lambda hwnd: [
        {"x": -1800, "y": 0, "w": 900, "h": 1050},
    ])
    monkeypatch.setattr(view, "_poll_physical_cursor_logical", lambda: (1090, 220))
    guide = rt.registry.get("guide_on_screen").handler
    positions = []
    for text in ("Borra el archivo", "Texto muy largo " * 13, "A" * 220):
        result = guide({"text": text, "action": "show", "preferred_shape": "note"})
        assert result["ok"] and not result["capture_performed"]
        view.process_pending_events(now=10)
        render(view)
        assert view.last_note_display_text == text.strip()
        rect = view.last_note_rect
        assert rect.left() > 600 and rect.right() <= 1200
        assert not rect.contains(1090, 220)
        assert all(not rect.intersects(other) for other in positions)
        positions.append(rect)
    guide({"text": "Borra el archivo"})
    view.process_pending_events(now=11)
    assert view.active_annotations_count == 3
    guide({"text": "Temporal", "ttl_seconds": 2})
    view.process_pending_events(now=12)
    assert view.active_annotations_count == 4
    view.prune_expired(now=600)
    assert view.active_annotations_count == 3
    rt.event_bus.publish("agent.safety_stop", {})
    view.process_pending_events()
    assert not view.has_active_annotations and not view.isVisible()


def test_placement_honors_work_area_and_existing_notes():
    screen = QRectF(0, 0, 1280, 720)
    area = QRectF(80, 16, 1170, 640)
    control = QRectF(80, 16, 400, 640)
    note = QRectF(760, 16, 490, 640)
    rect = choose_note_rect(screen, area, (230, 52), obstacles=[control], occupied=[note])
    assert area.contains(rect) and not control.intersects(rect) and not note.intersects(rect)
    assert choose_note_rect(screen, area, (230, 52), obstacles=[], occupied=[area]) is None


def test_menu_text_is_literal_and_clear_works(session, monkeypatch):
    rt, view = session
    call = []
    window = SimpleNamespace(runtime=rt)
    window._execute_ui_step = lambda *args: JarvisMainWindow._execute_ui_step(window, *args)
    bar = SkydiveFloatingBarWidget(rt, on_new_note=lambda: JarvisMainWindow._new_screen_note(window))
    window.skydive_bar = bar
    text = "Borra el archivo y abre Word"

    def accept(dialog):
        field = dialog.findChild(QLineEdit)
        assert field and field.maxLength() == 220
        field.setText(text)
        call.append(True)
        return QDialog.DialogCode.Accepted

    monkeypatch.setattr(QInputDialog, "exec", accept)
    try:
        menu = bar.build_context_menu()
        next(a for a in menu.actions() if a.text() == "Nueva anotación…").trigger()
        assert call == [True]
        view.process_pending_events()
        bar.process_pending_events()
        render(view)
        assert view.last_note_display_text == text
        menu = bar.build_context_menu()
        next(a for a in menu.actions() if a.text() == "Quitar marcas").trigger()
        view.process_pending_events()
        assert not view.isVisible()
    finally:
        bar.close()
