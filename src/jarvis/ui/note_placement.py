"""Find quiet space for a text annotation. Coordinates are monitor-local Qt pixels."""

from __future__ import annotations

import io
import time
from typing import Any

import numpy as np
from PIL import Image
from PySide6.QtCore import QPointF, QRectF

DETAIL_FRESHNESS_SECONDS = 5.0
FLAT_REGION_THRESHOLD = 1.6
_VALID_ANCHOR_SIDES = frozenset({"left", "right", "center"})


def recent_detail_map(
    runtime: Any,
    monitor: int | None,
    title: str,
    *,
    max_age_seconds: float = DETAIL_FRESHNESS_SECONDS,
) -> np.ndarray | None:
    """Reduce an existing, permitted frame to an integral edge map. Never request a capture."""
    perception = getattr(runtime, "perception", None)
    read = getattr(getattr(perception, "vision_service", None), "get_latest_jpeg", None)
    context = getattr(perception, "context_store", None)
    permissions = getattr(runtime, "persistent_permissions", None)
    if not callable(read) or not permissions or not getattr(getattr(runtime, "capture", None), "screen_enabled", False):
        return None
    if getattr(context, "paused", True) or not permissions.is_resource_enabled("screen"):
        return None
    jpeg, meta = read()
    if (
        not jpeg or not isinstance(meta, dict) or not meta.get("ok") or meta.get("blocked") or meta.get("is_stale")
        or monitor is None or meta.get("monitor_index") != monitor
        or not isinstance(meta.get("timestamp"), (int, float))
        or not 0 <= time.time() - meta["timestamp"] <= max_age_seconds
        or (title and meta.get("window_title") and meta["window_title"] != title)
    ):
        return None
    try:
        with Image.open(io.BytesIO(jpeg), formats=["JPEG"]) as frame:
            frame.draft("L", (240, 135))
            frame.thumbnail((384, 256), Image.Resampling.BILINEAR)
            pixels = np.asarray(frame.convert("L"), dtype=np.int16)
    except (OSError, ValueError, Image.DecompressionBombError):
        return None

    # Edges catch text, icons, field outlines and detail even on an otherwise flat background.
    edges = np.zeros_like(pixels)
    edges[1:, :] = np.abs(np.diff(pixels, axis=0))
    np.maximum(edges[:, 1:], np.abs(np.diff(pixels, axis=1)), out=edges[:, 1:])
    weights = np.clip(edges - 5, 0, 40)
    return np.pad(weights.cumsum(0).cumsum(1), ((1, 0), (1, 0)))


def region_edge_density(
    detail: np.ndarray | None,
    rect: QRectF,
    viewport: QRectF | None = None,
    *,
    pad: float = 4.0,
) -> float | None:
    """Average clipped edge energy per pixel inside ``rect`` (None when no detail map exists)."""
    if detail is None or detail.ndim != 2 or rect.isEmpty():
        return None
    rows, cols = detail.shape[0] - 1, detail.shape[1] - 1
    if rows <= 0 or cols <= 0:
        return None
    if viewport is not None and not viewport.isEmpty():
        vw, vh = float(viewport.width()), float(viewport.height())
        rx0 = float(rect.left() - viewport.left())
        ry0 = float(rect.top() - viewport.top())
        rx1 = float(rect.right() - viewport.left())
        ry1 = float(rect.bottom() - viewport.top())
    else:
        vw, vh = float(cols), float(rows)
        rx0, ry0, rx1, ry1 = float(rect.left()), float(rect.top()), float(rect.right()), float(rect.bottom())
    x0 = max(0, min(cols - 1, int(np.floor((rx0 - pad) * cols / vw))))
    y0 = max(0, min(rows - 1, int(np.floor((ry0 - pad) * rows / vh))))
    x1 = max(x0 + 1, min(cols, int(np.ceil((rx1 + pad) * cols / vw))))
    y1 = max(y0 + 1, min(rows, int(np.ceil((ry1 + pad) * rows / vh))))
    energy = float(detail[y1, x1] - detail[y0, x1] - detail[y1, x0] + detail[y0, x0])
    area = max(1, (x1 - x0) * (y1 - y0))
    return energy / float(area)


def is_region_flat(
    detail: np.ndarray | None,
    rect: QRectF,
    threshold: float = FLAT_REGION_THRESHOLD,
    *,
    viewport: QRectF | None = None,
    pad: float = 4.0,
) -> bool:
    """Return True only when a recent detail map proves ``rect`` is flat/clean enough for bare text."""
    density = region_edge_density(detail, rect, viewport, pad=pad)
    if density is None:
        return False
    return density <= float(threshold)


def _overlap(x, y, w: float, h: float, rect: QRectF) -> np.ndarray:
    dx = np.minimum(x + w, rect.right()) - np.maximum(x, rect.left())
    dy = np.minimum(y + h, rect.bottom()) - np.maximum(y, rect.top())
    return np.maximum(0, dx) * np.maximum(0, dy)


def choose_note_rect(
    viewport: QRectF,
    available: QRectF,
    size: tuple[float, float],
    *,
    obstacles: list[QRectF],
    occupied: list[QRectF],
    window: QRectF | None = None,
    detail: np.ndarray | None = None,
    anchor_side: str | None = None,
    prefer_near: QPointF | QRectF | None = None,
) -> QRectF | None:
    """Prefer no overlap, then quiet pixels away from the work area. Never stack two notes."""
    w, h = size
    # The caller already removed the screen margin and taskbar from available.
    if w > available.width() or h > available.height():
        return None
    # Sample both the screen and exact gap boundaries. A uniform grid alone can miss
    # a narrow slot between a toolbar, another annotation and the edge of the monitor.
    left, right = available.left(), available.right() - w
    top, bottom = available.top(), available.bottom() - h
    reserved = [r.adjusted(-10, -10, 10, 10) for r in occupied]
    controls = [r.adjusted(-9, -9, 9, 9) for r in obstacles if not r.isEmpty() and r.intersects(available)]
    xs, ys = list(np.linspace(left, right, 41)), list(np.linspace(top, bottom, 31))
    for box in reserved + controls[:64]:
        xs.extend((box.left() - w, box.right()))
        ys.extend((box.top() - h, box.bottom()))
    x, y = np.meshgrid(np.unique(np.clip(xs, left, right)), np.unique(np.clip(ys, top, bottom)))
    x, y = x.ravel(), y.ravel()
    for other in reserved:
        free = _overlap(x, y, w, h, other) == 0
        x, y = x[free], y[free]
    if not x.size:
        return None

    # A covered small button matters just as much as a covered large one.
    blocked = np.zeros_like(x)
    for box in controls:
        overlap = _overlap(x, y, w, h, box)
        blocked += (overlap > 0) + overlap / min(w * h, box.width() * box.height())

    vw, vh = viewport.width(), viewport.height()
    cx, cy = (x + w / 2) / vw, (y + h / 2) / vh
    side = str(anchor_side or "").strip().lower()
    if side not in _VALID_ANCHOR_SIDES:
        side = ""
    if side == "left":
        cost = 0.16 * cx + 0.04 * np.abs(cy - 0.23)
    elif side == "right":
        cost = 0.16 * (1.0 - cx) + 0.04 * np.abs(cy - 0.23)
    elif side == "center":
        cost = 0.14 * np.abs(cx - 0.5) + 0.04 * np.abs(cy - 0.20)
    else:
        # Prefer side margins below the toolbar. Avoid the center and the bottom status strip.
        cost = 0.16 * np.minimum(cx, 1 - cx) + 0.04 * np.abs(cy - 0.23)
    if isinstance(prefer_near, QRectF) and not prefer_near.isEmpty():
        px, py = float(prefer_near.center().x()), float(prefer_near.center().y())
        cost = cost + 0.08 * np.hypot((x + w / 2.0 - px) / vw, (y + h / 2.0 - py) / vh)
    elif isinstance(prefer_near, QPointF):
        px, py = float(prefer_near.x()), float(prefer_near.y())
        cost = cost + 0.08 * np.hypot((x + w / 2.0 - px) / vw, (y + h / 2.0 - py) / vh)
    cost += 0.22 * ((y < min(vh * 0.13, 110)) | (y + h > vh - 54))
    if window and not window.isEmpty():
        cost += 0.12 * _overlap(x, y, w, h, window) / (w * h)
        toolbar = QRectF(window.left(), window.top(), window.width(), min(105.0, window.height() * 0.18))
        cost += 0.4 * _overlap(x, y, w, h, toolbar) / (w * h)
    if detail is not None:
        rows, cols = detail.shape[0] - 1, detail.shape[1] - 1
        x0 = np.maximum(0, np.floor((x - 6) * cols / vw).astype(int))
        y0 = np.maximum(0, np.floor((y - 6) * rows / vh).astype(int))
        x1 = np.minimum(cols, np.ceil((x + w + 6) * cols / vw).astype(int))
        y1 = np.minimum(rows, np.ceil((y + h + 6) * rows / vh).astype(int))
        energy = detail[y1, x1] - detail[y0, x1] - detail[y1, x0] + detail[y0, x0]
        cost += energy / np.maximum(1, (x1 - x0) * (y1 - y0))

    # On a crowded screen use the least obstructive candidate, with deterministic ties.
    best = np.lexsort((cost, blocked))[0]
    return QRectF(float(x[best]), float(y[best]), w, h)
