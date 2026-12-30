from __future__ import annotations

import shutil
import statistics
import time
from pathlib import Path

import pytest
from PySide6.QtCore import QRect, QRectF, Qt
from PySide6.QtGui import QColor, QImage, QPainter, QPixmap
from PySide6.QtWidgets import QApplication

from jarvis.app import build_runtime
from jarvis.ui.guidance_overlay import (
    DoubleEscapeStopDetector,
    ScreenGuidanceOverlayWidget,
)

REPO_ROOT = Path(__file__).resolve().parents[2]


def _isolated_repo(tmp_path: Path, name: str) -> Path:
    tmp_repo = tmp_path / name
    tmp_repo.mkdir(parents=True, exist_ok=True)
    shutil.copytree(REPO_ROOT / "configs", tmp_repo / "configs")
    return tmp_repo


def _luminance(color: QColor) -> float:
    return 0.299 * color.red() + 0.587 * color.green() + 0.114 * color.blue()


def _median_rgb(img: QImage, rect: QRectF) -> tuple[float, float, float, float]:
    rs: list[float] = []
    gs: list[float] = []
    bs: list[float] = []
    lums: list[float] = []
    x0 = max(0, int(rect.left() + 6))
    y0 = max(0, int(rect.top() + 5))
    x1 = min(img.width(), int(rect.right() - 6))
    y1 = min(img.height(), int(rect.bottom() - 5))
    for y in range(y0, y1, 2):
        for x in range(x0, x1, 2):
            c = img.pixelColor(x, y)
            if c.alpha() >= 200:
                rs.append(float(c.red()))
                gs.append(float(c.green()))
                bs.append(float(c.blue()))
                lums.append(_luminance(c))
    assert lums, "Expected opaque painted surface pixels in sampled region"
    return (
        statistics.median(rs),
        statistics.median(gs),
        statistics.median(bs),
        statistics.median(lums),
    )


def _count_diff_pixels(img_a: QImage, img_b: QImage, rect: QRectF) -> int:
    assert img_a.size() == img_b.size()
    diff = 0
    x0 = max(0, int(rect.left()))
    y0 = max(0, int(rect.top()))
    x1 = min(img_a.width(), int(rect.right()) + 1)
    y1 = min(img_a.height(), int(rect.bottom()) + 1)
    for y in range(y0, y1):
        for x in range(x0, x1):
            if img_a.pixelColor(x, y) != img_b.pixelColor(x, y):
                diff += 1
    return diff


def _count_color_pixels(
    img: QImage,
    rect: QRectF,
    *,
    predicate,
    step: int = 2,
) -> int:
    hits = 0
    x0 = max(0, int(rect.left()))
    y0 = max(0, int(rect.top()))
    x1 = min(img.width(), int(rect.right()) + 1)
    y1 = min(img.height(), int(rect.bottom()) + 1)
    for y in range(y0, y1, step):
        for x in range(x0, x1, step):
            if predicate(img.pixelColor(x, y)):
                hits += 1
    return hits


def _render_overlay(
    overlay: ScreenGuidanceOverlayWidget,
    width: int = 1280,
    height: int = 720,
    *,
    dpr: float | None = 1.0,
    now: float | None = None,
) -> QPixmap:
    pm = QPixmap(width, height)
    pm.fill(QColor(0, 0, 0, 0))
    p = QPainter(pm)
    overlay.render_annotations(
        p,
        float(width),
        float(height),
        dpr=dpr,
        phase=0.4,
        draw_progress=1.0,
        now=now,
    )
    p.end()
    return pm


# ---------------------------------------------------------------------------
# 1. Numbered Multi-Step UI Walkthroughs (EventBus, show_annotations, Multi-Monitor & DPI)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("dpi_scale", "monitor_bounds", "expected_view"),
    [
        (1.0, {"left": 0, "top": 0, "width": 1280, "height": 720}, (1280, 720)),
        (1.25, {"left": -1920, "top": 0, "width": 1920, "height": 1080}, (1536, 864)),
        (1.5, {"left": -1920, "top": -1080, "width": 1920, "height": 1080}, (1280, 720)),
    ],
)
def test_v114_numbered_walkthrough_multimonitor_negative_origin_and_dpi_clamping(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    dpi_scale: float,
    monitor_bounds: dict[str, int],
    expected_view: tuple[int, int],
) -> None:
    """Numbered 4-step Codex-style walkthrough renders circular badges + rounded pills + curved
    cyan pointer arrows clamped strictly inside monitor bounds across 100%-150% DPI and negative
    secondary monitor coordinates, strictly click-through and zero clicks."""
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    _app = QApplication.instance() or QApplication([])
    rt = build_runtime(_isolated_repo(tmp_path, f"v114_wt_{int(dpi_scale * 100)}"), offline=True)
    overlay = ScreenGuidanceOverlayWidget(rt, backdrop_luminance_probe=lambda: 235.0)
    try:
        assert overlay.is_click_through is True
        assert overlay.walkthrough_steps() == []

        left = monitor_bounds["left"]
        top = monitor_bounds["top"]
        w = monitor_bounds["width"]
        h = monitor_bounds["height"]
        steps = [
            {
                "step_number": 1,
                "label": "Nuevo chat",
                "x": left + int(w * 0.24),
                "y": top + int(h * 0.14),
                "target_x": left + int(w * 0.08),
                "target_y": top + int(h * 0.12),
                "color": "cyan",
            },
            {
                "step_number": 2,
                "label": "Elegir proyecto",
                "x": left + int(w * 0.26),
                "y": top + int(h * 0.34),
                "target_x": left + int(w * 0.10),
                "target_y": top + int(h * 0.32),
                "color": "cyan",
            },
            {
                "step_number": 3,
                "label": "Reabrir hilo",
                "x": left + int(w * 0.28),
                "y": top + int(h * 0.54),
                "target_x": left + int(w * 0.10),
                "target_y": top + int(h * 0.52),
                "color": "cyan",
            },
            {
                "step_number": 4,
                "label": "Describir tarea",
                # Deliberately push near bottom-right corner to verify strict clamping
                "x": left + w - 8,
                "y": top + h - 8,
                "target_x": left + int(w * 0.55),
                "target_y": top + int(h * 0.88),
                "color": "cyan",
            },
        ]

        rt.event_bus.publish(
            "agent.floating_widget",
            {
                "action": "walkthrough",
                "steps": steps,
                "monitor_bounds": monitor_bounds,
                "dpi_scale": dpi_scale,
            },
        )
        overlay.process_pending_events(now=10.0)

        vw, vh = expected_view
        assert overlay.isVisible() is True
        assert overlay.is_click_through is True
        assert bool(overlay.windowFlags() & Qt.WindowType.WindowDoesNotAcceptFocus) is True
        assert overlay.testAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents) is True
        assert overlay.geometry() == QRect(
            int(round(left / dpi_scale)),
            int(round(top / dpi_scale)),
            vw,
            vh,
        )

        snap = overlay.walkthrough_steps()
        assert len(snap) == 4
        assert [s["step_number"] for s in snap] == [1, 2, 3, 4]
        assert [s["label"] for s in snap] == [
            "Nuevo chat",
            "Elegir proyecto",
            "Reabrir hilo",
            "Describir tarea",
        ]
        # Returned snapshot must be read-only (mutating it does not mutate overlay state)
        snap[0]["label"] = "MUTATED"
        assert overlay.walkthrough_steps()[0]["label"] == "Nuevo chat"

        pm = _render_overlay(overlay, vw, vh, dpr=dpi_scale, now=10.5)
        img = pm.toImage()
        wt_rects = overlay.last_walkthrough_rects
        assert len(wt_rects) == 4

        for idx, rec in enumerate(wt_rects):
            pr = rec["pill_rect"]
            br = rec["badge_rect"]
            tp = rec["target_point"]
            assert rec["step_number"] == idx + 1
            # Strict viewport clamping (margin = 14px)
            assert pr.left() >= 14.0 - 0.1
            assert pr.top() >= 14.0 - 0.1
            assert pr.right() <= vw - 14.0 + 0.1
            assert pr.bottom() <= vh - 14.0 + 0.1
            # Badge lies cleanly inside pill
            assert pr.contains(br.center())
            # Target point clamped inside viewport and its exact center pixel remains readable (hollow beacon)
            assert 6.0 <= tp.x() <= vw - 6.0
            assert 6.0 <= tp.y() <= vh - 6.0
            assert img.pixelColor(int(round(tp.x())), int(round(tp.y()))).alpha() == 0
            # Visible cyan badge & arrow ink
            cyan_badge = _count_color_pixels(
                img,
                br,
                predicate=lambda c: c.alpha() >= 180 and c.blue() > 180 and c.green() > 140,
                step=1,
            )
            assert cyan_badge > 20, f"Step {idx + 1} missing crisp cyan badge ink"

            arrow_bounds = QRectF(rec["arrow_start"], rec["arrow_end"]).normalized().adjusted(-20.0, -20.0, 20.0, 20.0)
            cyan_arrow = _count_color_pixels(
                img,
                arrow_bounds,
                predicate=lambda c: c.alpha() >= 160 and c.blue() > 170 and c.green() > 130,
                step=2,
            )
            assert cyan_arrow > 12, f"Step {idx + 1} missing curved cyan pointer arrow"

        # Pills must not overlap each other
        for i in range(len(wt_rects)):
            for j in range(i + 1, len(wt_rects)):
                assert not wt_rects[i]["pill_rect"].intersects(wt_rects[j]["pill_rect"])

        # Clear walkthrough via EventBus and verify clean hide
        rt.event_bus.publish("agent.floating_widget", {"action": "walkthrough_clear"})
        overlay.process_pending_events(now=11.0)
        assert overlay.walkthrough_steps() == []
        assert overlay.isVisible() is False
    finally:
        overlay.close()
        rt.shutdown()


def test_v114_walkthrough_via_show_annotations_and_agent_guidance(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Optional step_number + target_x/target_y also works through show_annotations() and
    agent.guidance EventBus topic, exposed via walkthrough_steps() and cleared by clear_walkthrough()."""
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    _app = QApplication.instance() or QApplication([])
    rt = build_runtime(_isolated_repo(tmp_path, "v114_wt_guidance"), offline=True)
    overlay = ScreenGuidanceOverlayWidget(rt, backdrop_luminance_probe=lambda: 20.0)
    try:
        rt.event_bus.publish(
            "agent.guidance",
            {
                "action": "show",
                "annotations": [
                    {
                        "shape": "arrow",
                        "step_number": 1,
                        "label": "Nuevo chat",
                        "x": 340,
                        "y": 140,
                        "target_x": 120,
                        "target_y": 120,
                        "color": "cyan",
                    },
                    {
                        "shape": "arrow",
                        "step_number": 2,
                        "label": "Elegir proyecto",
                        "x": 360,
                        "y": 240,
                        "target_x": 140,
                        "target_y": 220,
                        "color": "cyan",
                    },
                ],
                "monitor_bounds": {"left": 0, "top": 0, "width": 1280, "height": 720},
                "dpi_scale": 1.0,
            },
        )
        overlay.process_pending_events(now=20.0)

        steps = overlay.walkthrough_steps()
        assert len(steps) == 2
        assert steps[0]["step_number"] == 1
        assert steps[0]["target_x"] == pytest.approx(120.0)
        assert steps[1]["step_number"] == 2
        assert steps[1]["label"] == "Elegir proyecto"

        pm = _render_overlay(overlay, 1280, 720, dpr=1.0, now=20.5)
        assert len(overlay.last_walkthrough_rects) == 2
        # Dark backdrop -> light pill surface (median lum > 190)
        _r, _g, _b, pill_lum = _median_rgb(pm.toImage(), overlay.last_walkthrough_rects[0]["pill_rect"])
        assert pill_lum > 180.0

        removed = overlay.clear_walkthrough()
        assert removed == 2
        assert overlay.walkthrough_steps() == []
        assert overlay.has_active_annotations is False
        assert overlay.isVisible() is False
    finally:
        overlay.close()
        rt.shutdown()


# ---------------------------------------------------------------------------
# 2. Floating Checklist Card (Upsert, Check-off by Index/Label, Streaming ●, Pin Zone)
# ---------------------------------------------------------------------------


def test_v114_checklist_card_upsert_check_by_index_and_label_streaming_dot_and_pin_zone(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Floating checklist card anchors at _preferred_anchor_pos when x/y omitted, supports
    check-off by 0-based index, 1-based voice one_based=True, accent-insensitive label & ordinal,
    visually marks checked items (emerald check + strikethrough), renders solid ● streaming dot
    that disappears on streaming=False, and clamps across multi-monitor DPI."""
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    _app = QApplication.instance() or QApplication([])
    rt = build_runtime(_isolated_repo(tmp_path, "v114_checklist"), offline=True)
    lum_state = {"value": 236.0}
    overlay = ScreenGuidanceOverlayWidget(rt, backdrop_luminance_probe=lambda: lum_state["value"])
    try:
        # Pin preferred zone on a negative left monitor at 125% DPI
        left_mb = {"left": -1920, "top": 0, "width": 1920, "height": 1080}
        overlay.pin_overlay_zone(x=-960, y=540, monitor_bounds=left_mb, dpi_scale=1.25)

        # Upsert checklist via EventBus WITHOUT x/y -> must inherit pinned preferred zone!
        rt.event_bus.publish(
            "agent.floating_widget",
            {
                "action": "checklist_upsert",
                "card_id": "reloj",
                "title": "Reloj Suizo",
                "items": [
                    "Barras gruesas",
                    {"label": "Agujas negras", "checked": False},
                    "Segundero rojo con círculo",
                ],
                "streaming": True,
            },
        )
        overlay.process_pending_events(now=1.0)

        cards = overlay.checklist_cards()
        assert "reloj" in cards
        c0 = cards["reloj"]
        assert c0["title"] == "Reloj Suizo"
        assert c0["x"] == pytest.approx(-960.0)
        assert c0["y"] == pytest.approx(540.0)
        assert c0["streaming"] is True
        assert c0["display_cursor"] == "●"
        assert c0["checked_count"] == 0
        assert c0["total_count"] == 3
        assert [it["glyph"] for it in c0["items"]] == ["☐", "☐", "☐"]

        # Render with streaming=True on bright backdrop -> near-black card centered at pinned logical zone
        pm_stream = _render_overlay(overlay, 1536, 864, dpr=1.25, now=1.2)
        cr = overlay.last_checklist_rects["reloj"]
        assert not cr.isEmpty()
        assert cr.left() >= 14.0 and cr.top() >= 14.0
        assert cr.right() <= 1536.0 - 14.0 and cr.bottom() <= 864.0 - 14.0
        exp_lx = (-960 - (-1920)) / 1.25
        exp_ly = 540 / 1.25
        assert abs(cr.center().x() - exp_lx) < 2.0
        assert abs(cr.center().y() - exp_ly) < 2.0
        _r, _g, _b, dark_lum = _median_rgb(pm_stream.toImage(), cr)
        assert dark_lum < 35.0

        # Finalize streaming=False -> ● cursor dot disappears in snapshot AND rendered pixels
        overlay.upsert_checklist_card(
            "reloj",
            "Reloj Suizo",
            [
                "Barras gruesas",
                "Agujas negras",
                "Segundero rojo con círculo",
            ],
            streaming=False,
        )
        assert overlay.checklist_cards()["reloj"]["streaming"] is False
        assert overlay.checklist_cards()["reloj"]["display_cursor"] == ""
        pm_final = _render_overlay(overlay, 1536, 864, dpr=1.25, now=1.4)
        assert _count_diff_pixels(pm_stream.toImage(), pm_final.toImage(), cr) > 4

        # Check-off item 0 directly (0-based int)
        assert overlay.toggle_checklist_item("reloj", 0, True) is True
        # Check-off item 2 via EventBus using 1-based voice convention ("marca el punto 2" -> item_ref=2, one_based=True)
        rt.event_bus.publish(
            "agent.floating_widget",
            {
                "action": "checklist_check",
                "card_id": "default",  # falls back cleanly to active "reloj" card!
                "item_ref": 2,
                "one_based": True,
                "checked": True,
            },
        )
        overlay.process_pending_events(now=1.5)
        # Check-off item 3 by accent-insensitive label substring ("circulo")
        assert overlay.toggle_checklist_item("reloj", "circulo", True) is True

        c_done = overlay.checklist_cards()["reloj"]
        assert c_done["checked_count"] == 3
        assert [it["checked"] for it in c_done["items"]] == [True, True, True]
        assert [it["glyph"] for it in c_done["items"]] == ["☑", "☑", "☑"]

        # Visual verification: checked state renders emerald checkboxes and visibly differs from unchecked
        pm_checked = _render_overlay(overlay, 1536, 864, dpr=1.25, now=1.6)
        assert _count_diff_pixels(pm_final.toImage(), pm_checked.toImage(), cr) > 80
        emerald_px = _count_color_pixels(
            pm_checked.toImage(),
            cr,
            predicate=lambda c: c.alpha() >= 200 and c.green() > 160 and c.red() < 60,
            step=1,
        )
        assert emerald_px > 120, "Expected emerald ☑ checkboxes rendered inside checklist card"

        # Uncheck item by ordinal string "punto 1" & verify out-of-range returns False
        assert overlay.toggle_checklist_item("reloj", "punto 1", False) is True
        assert overlay.checklist_cards()["reloj"]["items"][0]["checked"] is False
        assert overlay.toggle_checklist_item("reloj", 99, True) is False
        assert overlay.toggle_checklist_item("missing_card", 0, True) is False

        # Dark backdrop -> crisp white card
        lum_state["value"] = 18.0
        overlay.set_backdrop_luminance_probe(lambda: lum_state["value"])
        pm_light = _render_overlay(overlay, 1536, 864, dpr=1.25, now=1.7)
        _rl, _gl, _bl, light_lum = _median_rgb(pm_light.toImage(), overlay.last_checklist_rects["reloj"])
        assert light_lum > 220.0

        # Clear checklist via EventBus -> hides cleanly
        rt.event_bus.publish("agent.floating_widget", {"action": "checklist_clear", "card_id": "reloj"})
        overlay.process_pending_events(now=1.8)
        assert overlay.checklist_cards() == {}
        assert overlay.isVisible() is False
    finally:
        overlay.close()
        rt.shutdown()


# ---------------------------------------------------------------------------
# 3. Live Floating Scoreboard / Counter Chips (Create, Increment, Custom Colors, Clamping)
# ---------------------------------------------------------------------------


def test_v114_scoreboard_create_increment_clear_and_edge_clamping(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Floating scoreboard chips ('Ryan 0', 'Luke 0') support dict and list schemas, live
    increment/decrement (accent- & case-insensitive), custom colors, edge clamping across
    negative monitor origins at 150% DPI, and clean clear."""
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    _app = QApplication.instance() or QApplication([])
    rt = build_runtime(_isolated_repo(tmp_path, "v114_scoreboard"), offline=True)
    overlay = ScreenGuidanceOverlayWidget(rt, backdrop_luminance_probe=lambda: 235.0)
    try:
        # 1) Create scoreboard via EventBus (dict schema)
        rt.event_bus.publish(
            "agent.floating_widget",
            {
                "action": "scoreboard_upsert",
                "board_id": "rps",
                "title": "Piedra, Papel o Tijera",
                "scores": {"Ryan": 0, "Luke": 0},
                "x": 640,
                "y": 90,
                "bg_color": "azul",
                "text_color": "blanco",
                "monitor_bounds": {"left": 0, "top": 0, "width": 1280, "height": 720},
                "dpi_scale": 1.0,
            },
        )
        overlay.process_pending_events(now=5.0)

        boards = overlay.scoreboards()
        assert "rps" in boards
        assert boards["rps"]["scores"] == {"Ryan": 0, "Luke": 0}
        assert boards["rps"]["bg_color"] == "#3b82f6"
        assert boards["rps"]["text_color"] == "#f8fafc"
        assert overlay.isVisible() is True

        pm0 = _render_overlay(overlay, 1280, 720, dpr=1.0, now=5.1)
        sr = overlay.last_scoreboard_rects["rps"]
        assert not sr.isEmpty()
        assert sr.left() >= 14.0 and sr.top() >= 14.0
        assert sr.right() <= 1280.0 - 14.0 and sr.bottom() <= 720.0 - 14.0
        # Custom blue background renders visibly blue
        r_m, _g_m, b_m, _l_m = _median_rgb(pm0.toImage(), sr)
        assert b_m > r_m + 80.0

        # 2) Increment via EventBus (case-insensitive + default fallback) -> Ryan leads 1-0!
        rt.event_bus.publish(
            "agent.floating_widget",
            {
                "action": "scoreboard_increment",
                "board_id": "default",
                "player": "ryan",
                "delta": 1,
            },
        )
        overlay.process_pending_events(now=5.2)
        assert overlay.scoreboards()["rps"]["scores"] == {"Ryan": 1, "Luke": 0}

        pm_lead = _render_overlay(overlay, 1280, 720, dpr=1.0, now=5.25)
        assert _count_diff_pixels(pm0.toImage(), pm_lead.toImage(), sr) > 40

        new_luke = overlay.increment_scoreboard("rps", "Luke", delta=2)
        assert new_luke == 2
        assert overlay.increment_scoreboard("rps", "Luke", delta=-1) == 1
        assert overlay.increment_scoreboard("rps", "UnknownPlayer", delta=1) is None
        assert overlay.increment_scoreboard("nonexistent", "Ryan", delta=1) is None
        assert overlay.scoreboards()["rps"]["scores"] == {"Ryan": 1, "Luke": 1}

        assert overlay.increment_scoreboard("rps", "Ryan", delta=9) == 10
        pm1 = _render_overlay(overlay, 1280, 720, dpr=1.0, now=5.3)
        assert _count_diff_pixels(pm0.toImage(), pm1.toImage(), sr) > 60

        # 3) List-of-dicts schema + multi-monitor negative origin @ 150% DPI edge clamp
        left_mb = {"left": -1920, "top": 0, "width": 1920, "height": 1080}
        overlay.upsert_scoreboard(
            "match2",
            [{"player": "José", "score": 3}, {"name": "Ana", "score": 4}],
            x=-1915,
            y=1075,
            monitor_bounds=left_mb,
            dpi_scale=1.5,
        )
        assert overlay.increment_scoreboard("match2", "jose", delta=1) == 4
        _render_overlay(overlay, 1280, 720, dpr=1.5, now=5.4)
        sr2 = overlay.last_scoreboard_rects["match2"]
        assert sr2.left() >= 14.0 and sr2.top() >= 14.0
        assert sr2.right() <= 1280.0 - 14.0 and sr2.bottom() <= 720.0 - 14.0

        # 4) Clear single board then clear all
        rt.event_bus.publish("agent.floating_widget", {"action": "scoreboard_clear", "board_id": "rps"})
        overlay.process_pending_events(now=5.5)
        assert list(overlay.scoreboards().keys()) == ["match2"]
        assert overlay.isVisible() is True

        rt.event_bus.publish("agent.floating_widget", {"action": "scoreboard_clear"})
        overlay.process_pending_events(now=5.6)
        assert overlay.scoreboards() == {}
        assert overlay.isVisible() is False
    finally:
        overlay.close()
        rt.shutdown()


# ---------------------------------------------------------------------------
# 4. STOP / Double-Escape / Pause Cleanup, Minimalist Timer Invariant & Paint Latency
# ---------------------------------------------------------------------------


def test_v114_stop_escape_pause_cleanup_minimalist_timer_and_paint_latency(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """STOP / Double-Escape / Pause cleanly clears walkthroughs, checklists, scoreboards,
    panels, and timer; preserves v113 minimalist transparent cursor timer (no × button);
    and paints all widgets simultaneously with p50 < 1.5 ms."""
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    _app = QApplication.instance() or QApplication([])
    rt = build_runtime(_isolated_repo(tmp_path, "v114_safety_perf"), offline=True)
    overlay = ScreenGuidanceOverlayWidget(rt, backdrop_luminance_probe=lambda: 235.0)
    try:
        mb = {"left": 0, "top": 0, "width": 1280, "height": 720}

        # Arm ALL overlays simultaneously: walkthrough + checklist + scoreboard + panel + minimalist timer
        overlay.show_walkthrough(
            [
                {"step_number": 1, "label": "Nuevo chat", "x": 300, "y": 120, "target_x": 110, "target_y": 110},
                {"step_number": 2, "label": "Elegir proyecto", "x": 310, "y": 210, "target_x": 110, "target_y": 200},
                {"step_number": 3, "label": "Reabrir hilo", "x": 310, "y": 300, "target_x": 110, "target_y": 290},
                {"step_number": 4, "label": "Describir tarea", "x": 520, "y": 540, "target_x": 360, "target_y": 600},
            ],
            monitor_bounds=mb,
            dpi_scale=1.0,
            now=50.0,
        )
        overlay.upsert_checklist_card(
            "sprint",
            "Plan 7 días",
            [
                {"label": "Definir arquitectura", "checked": True},
                {"label": "Implementar UI", "checked": True},
                {"label": "Correr pruebas", "checked": False},
                {"label": "Publicar demo", "checked": False},
            ],
            x=980,
            y=240,
            streaming=True,
            monitor_bounds=mb,
            dpi_scale=1.0,
            now=50.0,
        )
        overlay.upsert_scoreboard(
            "rps",
            {"Ryan": 2, "Luke": 1},
            title="Marcador",
            x=980,
            y=500,
            monitor_bounds=mb,
            dpi_scale=1.0,
            now=50.0,
        )
        overlay.upsert_floating_panel("sub", "Traducción en vivo", streaming=True, x=640, y=640, now=50.0)
        overlay.start_cursor_timer(x=640, y=90, monitor_bounds=mb, dpi_scale=1.0, now=50.0)

        # Verify minimalist v113 cursor timer invariant: NO visible × button & transparent corners
        pm_all = _render_overlay(overlay, 1280, 720, dpr=1.0, now=52.0)
        tr = overlay.last_timer_rect
        assert not tr.isEmpty()
        assert overlay.last_timer_close_rect.isEmpty() is True
        img_all = pm_all.toImage()
        for cx_p, cy_p in (
            (int(tr.left() + 1), int(tr.top() + 1)),
            (int(tr.right() - 1), int(tr.top() + 1)),
            (int(tr.left() + 1), int(tr.bottom() - 1)),
            (int(tr.right() - 1), int(tr.bottom() - 1)),
        ):
            assert img_all.pixelColor(cx_p, cy_p).alpha() == 0

        # Paint performance check: p50 < 1.5 ms with all v114 widgets + timer active!
        pm_perf = QPixmap(1280, 720)
        pm_perf.fill(QColor(0, 0, 0, 0))
        for _ in range(4):
            pw = QPainter(pm_perf)
            overlay.render_annotations(pw, 1280.0, 720.0, dpr=1.0, phase=0.2, draw_progress=1.0, now=52.0)
            pw.end()

        samples_ms: list[float] = []
        for i in range(30):
            p = QPainter(pm_perf)
            t0 = time.perf_counter()
            overlay.render_annotations(
                p,
                1280.0,
                720.0,
                dpr=1.0,
                phase=0.1 * i,
                draw_progress=1.0,
                now=52.0 + i * 0.05,
            )
            samples_ms.append((time.perf_counter() - t0) * 1000.0)
            p.end()

        p50_ms = statistics.median(samples_ms)
        assert p50_ms < 1.5, f"Combined v114 paint p50 too slow: {p50_ms:.3f} ms"

        # Pause immediately clears walkthroughs, checklists, scoreboards, panels, pauses timer & suppresses late events
        rt.event_bus.publish("agent.paused", {"paused": True, "source": "test"})
        overlay.process_pending_events(now=55.0)
        assert overlay.isVisible() is False
        assert overlay.walkthrough_steps() == []
        assert overlay.checklist_cards() == {}
        assert overlay.scoreboards() == {}
        assert overlay.floating_panels_snapshot() == {}
        assert overlay.timer_state(now=60.0)["running"] is False

        # Late events while paused are suppressed safely
        rt.event_bus.publish("agent.floating_widget", {"action": "checklist_upsert", "title": "Late", "items": ["A"]})
        rt.event_bus.publish("agent.floating_widget", {"action": "scoreboard_upsert", "scores": {"A": 1}})
        rt.event_bus.publish("agent.floating_widget", {"action": "walkthrough", "steps": [{"step_number": 1, "label": "X", "x": 100, "y": 100}]})
        overlay.process_pending_events(now=61.0)
        assert overlay.checklist_cards() == {}
        assert overlay.scoreboards() == {}
        assert overlay.walkthrough_steps() == []
        assert overlay.isVisible() is False

        # Unpause -> re-arm -> Double-Escape / agent.safety_stop clears EVERYTHING including timer!
        rt.event_bus.publish("agent.paused", {"paused": False, "source": "test"})
        rt.event_bus.publish("agent.floating_widget", {"action": "checklist_upsert", "title": "Activo", "items": ["Uno"]})
        rt.event_bus.publish("agent.floating_widget", {"action": "scoreboard_upsert", "scores": {"Ryan": 3}})
        rt.event_bus.publish("agent.floating_widget", {"action": "walkthrough", "steps": [{"step_number": 1, "label": "Paso 1", "x": 200, "y": 200, "target_x": 100, "target_y": 200}]})
        overlay.process_pending_events(now=62.0)
        assert overlay.isVisible() is True

        esc = DoubleEscapeStopDetector(window_s=0.45)
        assert esc.handle_escape_key(rt.event_bus, now=63.0) is False
        assert esc.handle_escape_key(rt.event_bus, now=63.2) is True
        overlay.process_pending_events(now=63.3)

        assert overlay.walkthrough_steps() == []
        assert overlay.checklist_cards() == {}
        assert overlay.scoreboards() == {}
        assert overlay.floating_panels_snapshot() == {}
        assert overlay.timer_state()["active"] is False
        assert overlay.isVisible() is False
        assert overlay.last_clear_reason == "safety_stop"
    finally:
        overlay.close()
        rt.shutdown()
