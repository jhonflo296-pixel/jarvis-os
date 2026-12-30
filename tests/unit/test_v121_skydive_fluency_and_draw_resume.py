"""Tests for NOVA v121: smooth note transitions, dynamic anti-obstruction placement, optional connectors, and post-STOP draw resume."""

from __future__ import annotations

import io
import json
import shutil
import time
from pathlib import Path
from typing import Any

import numpy as np
import pytest
from PIL import Image
from PySide6.QtCore import QPointF, QRectF, Qt
from PySide6.QtGui import QImage, QPainter
from PySide6.QtWidgets import QApplication

import jarvis.tools.visual_agent as vis_mod
import jarvis.tools.windows_control as wc_mod
from jarvis.app import build_runtime
from jarvis.core.desktop_turn import bind_turn
from jarvis.ui.guidance_overlay import (
    ENTRANCE_ANIM_SECONDS,
    GLIDE_ANIM_SECONDS,
    ScreenGuidanceOverlayWidget,
)
from jarvis.ui.note_placement import choose_note_rect
from jarvis.voice.live_session import (
    LIVE_FAST_TOOLS,
    VOICE_LIVE_COMPACT_INSTRUCTION,
    LiveVoiceBridge,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
MONITOR = {"left": 0, "top": 0, "width": 1280, "height": 720}


def _isolated_repo(tmp_path: Path, name: str) -> Path:
    root = tmp_path / name
    root.mkdir(parents=True, exist_ok=True)
    shutil.copytree(REPO_ROOT / "configs", root / "configs")
    return root


def _make_jpeg_from_array(arr: np.ndarray) -> bytes:
    img = Image.fromarray(arr.astype(np.uint8), mode="RGB")
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=85)
    return buf.getvalue()


def _flat_jpeg(val: int = 240, w: int = 640, h: int = 360) -> bytes:
    return _make_jpeg_from_array(np.full((h, w, 3), val, dtype=np.uint8))


def _half_busy_jpeg(busy_side: str = "left", w: int = 640, h: int = 360) -> bytes:
    arr = np.full((h, w, 3), 240, dtype=np.uint8)
    x0, x1 = (0, w // 2) if busy_side == "left" else (w // 2, w)
    # High-contrast checkerboard creates heavy edge density on the busy half
    yy, xx = np.indices((h, x1 - x0))
    checker = ((xx // 4) + (yy // 4)) % 2 == 0
    arr[:, x0:x1][checker] = 20
    return _make_jpeg_from_array(arr)


def _attach_capture_tripwire(rt: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    cap = getattr(rt, "capture", None)
    if cap is None:
        return

    def _forbid(*_args: Any, **_kwargs: Any) -> Any:
        pytest.fail("v121 overlay placement must NEVER capture new frames")

    for name in ("capture_screen", "capture_stream_jpeg", "capture_full_screen"):
        if hasattr(cap, name):
            monkeypatch.setattr(cap, name, _forbid)


def _render_frame(
    view: ScreenGuidanceOverlayWidget,
    *,
    now: float | None,
    w: int = 1280,
    h: int = 720,
) -> QImage:
    view.resize(w, h)
    img = QImage(w, h, QImage.Format.Format_ARGB32_Premultiplied)
    img.fill(Qt.GlobalColor.transparent)
    p = QPainter(img)
    try:
        view.render_annotations(p, w, h, dpr=1.0, phase=0.25, draw_progress=1.0, now=now)
    finally:
        p.end()
    return img


def _mean_alpha(img: QImage) -> float:
    raw = memoryview(img.constBits()).cast("B")
    return sum(raw[3::4]) / float(max(1, img.width() * img.height()))


def _cyan_pixel_count(img: QImage) -> int:
    count = 0
    raw = memoryview(img.constBits()).cast("B")
    # Format_ARGB32_Premultiplied is BGRA in little-endian memory
    for i in range(0, len(raw), 4):
        b, g, r, a = raw[i], raw[i + 1], raw[i + 2], raw[i + 3]
        if a > 80 and b > 180 and g > 140 and r < 110:
            count += 1
    return count


def _alpha_centroid_y(img: QImage) -> float:
    w, h = img.width(), img.height()
    arr = np.frombuffer(img.constBits(), dtype=np.uint8).reshape((h, w, 4))
    alpha = arr[:, :, 3].astype(np.float64)
    total = float(alpha.sum())
    if total <= 0.0:
        return -1.0
    ys = np.arange(h, dtype=np.float64)[:, None]
    return float((alpha * ys).sum() / total)


# ---------------------------------------------------------------------------
# 1. Contextual proximity placement (prefer_near)
# ---------------------------------------------------------------------------


def test_v121_choose_note_rect_prefers_near_free_slot_without_overlap() -> None:
    vp = QRectF(0, 0, 1280, 720)
    avail = QRectF(20, 20, 1240, 680)
    r_top = choose_note_rect(
        vp,
        avail,
        (180, 48),
        obstacles=[],
        occupied=[],
        prefer_near=QPointF(1100, 180),
    )
    r_bot = choose_note_rect(
        vp,
        avail,
        (180, 48),
        obstacles=[],
        occupied=[],
        prefer_near=QPointF(1100, 560),
    )
    assert r_top is not None and r_bot is not None
    assert r_bot.center().y() > r_top.center().y() + 180.0

    # Must strictly avoid occupied and obstacles even when prefer_near is right on top of them
    occ = QRectF(1000, 520, 200, 70)
    r_avoid = choose_note_rect(
        vp,
        avail,
        (180, 48),
        obstacles=[QRectF(1000, 440, 200, 60)],
        occupied=[occ],
        prefer_near=occ.center(),
    )
    assert r_avoid is not None
    assert not r_avoid.intersects(occ)


# ---------------------------------------------------------------------------
# 2. Smooth entrance fade-in/slide-up & glide interpolation
# ---------------------------------------------------------------------------


def test_v121_smooth_entrance_and_glide_interpolation_respect_synthetic_clock(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    _app = QApplication.instance() or QApplication([])
    rt = build_runtime(_isolated_repo(tmp_path, "v121_anim"), offline=True)
    overlay = ScreenGuidanceOverlayWidget(
        rt,
        backdrop_luminance_probe=lambda _rect=None: 240.0,
        window_probe=lambda _: {"monitor_index": 1, "monitor_bounds": MONITOR, "title": "Editor"},
    )
    try:
        overlay.resize(1280, 720)
        overlay._monitor_index = 1
        overlay._monitor_bounds = dict(MONITOR)
        overlay._dpi_scale = 1.0
        overlay.show_annotations(
            [{"shape": "note", "note_id": "n_anim", "text": "Nota suave", "keep_visible": True}],
            now=100.0,
        )
        # Mid-entrance vs settled entrance (explicit matching synthetic clock)
        img_t0 = _render_frame(overlay, now=100.0)
        img_settled = _render_frame(overlay, now=100.0 + ENTRANCE_ANIM_SECONDS + 0.05)
        assert _mean_alpha(img_t0) > 0.0
        assert _mean_alpha(img_settled) > _mean_alpha(img_t0)

        # Without explicit `now`, synthetic clock note must still render fully opaque (no invisible bug)
        img_no_now = _render_frame(overlay, now=None)
        assert abs(_mean_alpha(img_no_now) - _mean_alpha(img_settled)) < 0.5

        # Glide interpolation from old rect -> new rect over GLIDE_ANIM_SECONDS
        ann = overlay._annotations[0]
        target = ann["layout_rect"]
        ann["_anim_from_rect"] = QRectF(target.left(), target.top() + 180.0, target.width(), target.height())
        ann["_anim_start_ts"] = 200.0
        ann["_anim_synthetic_clock"] = True

        img_g0 = _render_frame(overlay, now=200.0)
        img_gmid = _render_frame(overlay, now=200.0 + GLIDE_ANIM_SECONDS * 0.5)
        img_gend = _render_frame(overlay, now=200.0 + GLIDE_ANIM_SECONDS + 0.02)
        cy0 = _alpha_centroid_y(img_g0)
        cym = _alpha_centroid_y(img_gmid)
        cye = _alpha_centroid_y(img_gend)
        assert cy0 > cym > cye
        assert "_anim_from_rect" not in ann
    finally:
        overlay.close()
        rt.shutdown()


# ---------------------------------------------------------------------------
# 3. Dynamic anti-obstruction repositioning (0 captures) & pause safety
# ---------------------------------------------------------------------------


def test_v121_reposition_obstructed_notes_glides_away_without_capture_and_respects_pause(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    _app = QApplication.instance() or QApplication([])
    rt = build_runtime(_isolated_repo(tmp_path, "v121_repose"), offline=True)
    rt.capture.screen_enabled = True
    rt.persistent_permissions.set_resource_permission("screen", True)
    rt.perception.context_store.set_paused(False)
    _attach_capture_tripwire(rt, monkeypatch)

    latest_frame: dict[str, Any] = {
        "jpeg": _flat_jpeg(240),
        "meta": {"ok": True, "blocked": False, "is_stale": False, "monitor_index": 1, "timestamp": time.time(), "window_title": "Editor"},
    }
    monkeypatch.setattr(rt.perception.vision_service, "get_latest_jpeg", lambda: (latest_frame["jpeg"], dict(latest_frame["meta"])))
    monkeypatch.setattr(vis_mod, "cached_control_bounds", lambda _hwnd: [])

    overlay = ScreenGuidanceOverlayWidget(
        rt,
        backdrop_luminance_probe=lambda _rect=None: 240.0,
        window_probe=lambda _: {"monitor_index": 1, "monitor_bounds": MONITOR, "title": "Editor"},
    )
    try:
        overlay.resize(1280, 720)
        overlay._monitor_index = 1
        overlay._monitor_bounds = dict(MONITOR)
        overlay._source_window_title = "Editor"
        overlay._dpi_scale = 1.0
        overlay.show_annotations(
            [
                {
                    "shape": "note",
                    "note_id": "n_bare",
                    "text": "Zona limpia",
                    "surface": "bare",
                    "anchor_side": "left",
                    "keep_visible": True,
                }
            ],
            now=50.0,
        )
        ann = overlay._annotations[0]
        old_rect = QRectF(ann["layout_rect"])
        assert ann["_region_flat"] is True

        # Now the left half becomes densely cluttered (zero new captures — cached frame updated)
        latest_frame["jpeg"] = _half_busy_jpeg("left")
        latest_frame["meta"]["timestamp"] = time.time()
        ann["anchor_side"] = ""  # allow gliding across to clean side

        # While paused, repositioning MUST NOT run
        rt.perception.context_store.set_paused(True)
        assert overlay.reposition_obstructed_notes(now=55.0, force=True) == 0

        # Resume -> note glides cleanly to quiet right half and updates surface state
        rt.perception.context_store.set_paused(False)
        moved = overlay.reposition_obstructed_notes(now=56.0, force=True)
        assert moved == 1
        assert ann["layout_rect"].left() > old_rect.left() + 200.0
        assert isinstance(ann.get("_anim_from_rect"), QRectF)
        assert ann["_region_flat"] is True
    finally:
        overlay.close()
        rt.shutdown()


# ---------------------------------------------------------------------------
# 4. Optional subtle contextual connector
# ---------------------------------------------------------------------------


def test_v121_optional_contextual_connector_only_draws_when_requested(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    _app = QApplication.instance() or QApplication([])
    rt = build_runtime(_isolated_repo(tmp_path, "v121_conn"), offline=True)
    overlay = ScreenGuidanceOverlayWidget(
        rt,
        backdrop_luminance_probe=lambda _rect=None: 240.0,
        window_probe=lambda _: {"monitor_index": 1, "monitor_bounds": MONITOR, "title": "Editor"},
    )
    try:
        overlay.resize(1280, 720)
        overlay._monitor_index = 1
        overlay._monitor_bounds = dict(MONITOR)
        overlay._dpi_scale = 1.0

        overlay.show_annotations(
            [
                {
                    "shape": "note",
                    "note_id": "n_plain",
                    "text": "Normal",
                    "x": 960,
                    "y": 240,
                    "target_x": 360,
                    "target_y": 240,
                    "show_connector": False,
                    "keep_visible": True,
                }
            ],
            now=10.0,
        )
        img_plain = _render_frame(overlay, now=11.0)
        plain_cyan = _cyan_pixel_count(img_plain)

        overlay.show_annotations(
            [
                {
                    "shape": "note",
                    "note_id": "n_conn",
                    "text": "Normal",
                    "x": 960,
                    "y": 240,
                    "target_x": 360,
                    "target_y": 240,
                    "show_connector": True,
                    "keep_visible": True,
                }
            ],
            now=10.0,
        )
        img_conn = _render_frame(overlay, now=11.0)
        conn_cyan = _cyan_pixel_count(img_conn)
        assert conn_cyan > plain_cyan + 80
    finally:
        overlay.close()
        rt.shutdown()


# ---------------------------------------------------------------------------
# 5. Post-STOP recovery for Paint draw_on_canvas & truthful verification message
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_v121_post_stop_resume_allows_draw_on_canvas_and_blocks_active_stop(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    rt = build_runtime(_isolated_repo(tmp_path, "v121_draw_resume"), offline=True)
    rt.capture.screen_enabled = True
    rt.persistent_permissions.set_resource_permission("screen", True)
    rt.persistent_permissions.set_resource_permission("keyboard_mouse", True)
    rt.screen_consent.grant()
    turns = rt.desktop_turns
    bridge = LiveVoiceBridge(rt, model="synthetic-only")

    paint_rect = {"left": 0, "top": 0, "right": 1280, "bottom": 720, "width": 1280, "height": 720}
    monkeypatch.setattr(vis_mod, "get_foreground_window_title", lambda: "Sin título - Paint")
    monkeypatch.setattr(vis_mod, "get_foreground_hwnd", lambda: 5151)
    monkeypatch.setattr(vis_mod, "verify_foreground_hwnd", lambda exp: exp <= 0 or exp == 5151)
    monkeypatch.setattr(wc_mod, "get_foreground_hwnd", lambda: 5151)
    monkeypatch.setattr(wc_mod, "verify_foreground_hwnd", lambda exp: exp <= 0 or exp == 5151)
    monkeypatch.setattr(vis_mod, "_get_window_rect_for_hwnd", lambda _h: dict(paint_rect))
    monkeypatch.setattr(vis_mod, "_get_foreground_process_name", lambda _h=0: "mspaint.exe")
    monkeypatch.setattr(vis_mod, "_get_physical_cursor_pos", lambda: None)
    monkeypatch.setattr(vis_mod, "_detect_physical_mouse_takeover", lambda *_a, **_kw: False)
    monkeypatch.setattr(vis_mod, "_detect_physical_keyboard_takeover", lambda *_a, **_kw: False)
    monkeypatch.setattr(vis_mod, "_snapshot_foreground_uia_controls", lambda *_a, **_kw: [])
    monkeypatch.setattr(vis_mod, "_focus_target_environment", lambda **_kw: {"ok": True, "focused": True})
    monkeypatch.setattr(vis_mod, "_focus_any_browser_or_previous_window", lambda **_kw: {"ok": True, "focused": True})
    monkeypatch.setattr(vis_mod, "release_all_held_inputs", lambda: {"ok": True})
    monkeypatch.setattr(vis_mod.time, "sleep", lambda _s: None)
    monkeypatch.setattr(vis_mod._GlobalEscapeMonitor, "start", lambda self: None)
    monkeypatch.setattr(vis_mod._GlobalEscapeMonitor, "stop", lambda self: None)
    monkeypatch.setattr(
        wc_mod,
        "_dispatch_canvas_stroke_points",
        lambda pts, **_kw: {
            "ok": True,
            "points_drawn": len(pts),
            "total_points": len(pts),
            "cancelled": False,
            "released": True,
            "start_xy": [int(pts[0][0]), int(pts[0][1])],
            "end_xy": [int(pts[-1][0]), int(pts[-1][1])],
        },
    )
    frame_idx = {"i": 0}
    frames = [_flat_jpeg(255), _flat_jpeg(30)]

    def _cap(**_kw: Any) -> dict[str, Any]:
        idx = min(frame_idx["i"], len(frames) - 1)
        frame_idx["i"] += 1
        return {
            "ok": True,
            "blocked": False,
            "width": 1280,
            "height": 720,
            "monitor_left": 0,
            "monitor_top": 0,
            "jpeg_bytes": frames[idx],
            "window_title": "Sin título - Paint",
        }

    rt.capture.capture_screen = _cap  # type: ignore[method-assign]
    try:
        # 1) Active STOP must immediately block draw_on_canvas
        turns.stop()
        vis_mod.trigger_visual_safety_stop(event_bus=None)
        bridge.stop_session(reason="test_stop", source="ui")
        res_stopped = await bridge._run_canvas_draw_operator({"subject": "reloj", "target_app": "Paint"})
        assert res_stopped["ok"] is False and res_stopped["blocked"] is True

        # 2) Voice resume must NOT lift STOP
        r_voice = bridge.resume_session(source="voice_instant")
        assert r_voice["ok"] is False and r_voice["stopped"] is True

        # 3) Explicit UI resume + screen re-enable + fresh bound turn -> Paint drawing succeeds cleanly!
        r_ui = bridge.resume_session(reactivate_screen=True, source="ui")
        assert r_ui["ok"] is True and r_ui["state"] == "listening"
        rt.capture.screen_enabled = True
        rt.screen_consent.grant()
        fresh_turn = turns.begin(guide=False)
        # Re-latch a stale safety stop (age simulated by clear_stale_stop=True from _run_canvas_draw_operator)
        vis_mod.trigger_visual_safety_stop(event_bus=None)
        with bind_turn(fresh_turn):
            res_ok = await bridge._run_canvas_draw_operator({"subject": "reloj", "target_app": "Paint"})
        assert res_ok.get("ok") is True and res_ok.get("verified") is True
        assert int(res_ok.get("strokes_drawn") or 0) == 16
    finally:
        vis_mod.clear_visual_safety_stop()
        vis_mod.clear_visual_pause()
        bridge.stop()
        rt.shutdown()


def test_v121_verification_required_message_is_truthful_and_budgets_intact() -> None:
    gated = LiveVoiceBridge._apply_truthful_verification_gate(
        "operate_screen_and_web",
        {
            "ok": False,
            "verified": False,
            "status": "unverified",
            "blocker_type": "verification_required",
            "visual_decision_probability": 0.55,
        },
    )
    assert gated["ok"] is False and gated["verified"] is False
    assert "pausa de seguridad" not in gated["summary_es"].lower()
    assert "suficiente certeza" in gated["summary_es"].lower()
    assert "PROHIBIDO" in gated["verification_directive"]

    assert len(VOICE_LIVE_COMPACT_INSTRUCTION) <= 3920
    assert len(VOICE_LIVE_COMPACT_INSTRUCTION.encode("utf-8")) < 3940
    assert len(LIVE_FAST_TOOLS) <= 8
    raw_tools = json.dumps([t.model_dump(exclude_none=True) for t in LIVE_FAST_TOOLS], ensure_ascii=False)
    assert len(raw_tools.encode("utf-8")) < 3940
    assert "drag_drop" not in VOICE_LIVE_COMPACT_INSTRUCTION
