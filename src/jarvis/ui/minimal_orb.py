from __future__ import annotations

import json
import math
import os
import tempfile
import time
from pathlib import Path
from typing import Any

from PySide6.QtCore import QPoint, QPointF, QRectF, Qt, QTimer
from PySide6.QtGui import (
    QColor,
    QConicalGradient,
    QGuiApplication,
    QIcon,
    QLinearGradient,
    QPainter,
    QPainterPath,
    QPen,
    QPixmap,
    QPolygonF,
    QRadialGradient,
)
from PySide6.QtWidgets import QMenu, QWidget

_STATE_PALETTES: dict[str, tuple[str, str, str]] = {
    # (core_highlight, ring_primary, halo_tint)
    "idle": ("#7dd3fc", "#38bdf8", "#0284c7"),
    "listening": ("#a5f3fc", "#22d3ee", "#06b6d4"),
    "thinking": ("#ddd6fe", "#a78bfa", "#7c3aed"),
    "speaking": ("#fef08a", "#fbbf24", "#d97706"),
    "directing_flow": ("#c4b5fd", "#38bdf8", "#7c3aed"),
    "muted": ("#94a3b8", "#64748b", "#334155"),
}

_STATE_LABELS: dict[str, str] = {
    "idle": "En espera",
    "listening": "Escuchando",
    "thinking": "Pensando",
    "speaking": "Hablando",
    "directing_flow": "Dirigiendo Google Flow",
    "muted": "Silenciado",
}

_STATE_ACCENTS: dict[str, str] = {
    "idle": "#38bdf8",
    "listening": "#22d3ee",
    "thinking": "#a78bfa",
    "speaking": "#fbbf24",
    "directing_flow": "#f59e0b",
    "muted": "#64748b",
}


def default_orb_assets_dir() -> Path:
    return Path(__file__).resolve().parents[3] / "assets"


def default_orb_icon_path() -> Path:
    assets = default_orb_assets_dir()
    for name in ("nova_orb_icon.png", "nova_orb_icon.ico"):
        cand = assets / name
        if cand.exists():
            return cand
    return assets / "nova_orb_icon.png"


def _build_scalloped_cloud_path(
    cx: float,
    cy: float,
    radius: float,
    *,
    lobes: int = 7,
    amplitude: float = 0.135,
    roundness: float = 0.56,
    phase_offset_deg: float = -100.0,
    samples: int = 280,
) -> QPainterPath:
    """Builds a plump 7-lobed puffy cloud/rosette path matching the Skydive icon silhouette."""
    path = QPainterPath()
    if radius <= 0.5:
        return path
    base_angle = math.radians(phase_offset_deg)
    r_valley = radius * (1.0 - amplitude)
    r_span = radius * amplitude

    for i in range(samples):
        theta = (math.tau * i) / samples
        u = float(lobes) * (theta - base_angle)
        # Smooth [0, 1] lobe profile shaped with power < 1 for broad, pillowy cloud puffs
        t = 0.5 + 0.5 * math.cos(u)
        lobe = (t + 0.015) ** roundness / (1.015 ** roundness)
        r = r_valley + r_span * lobe
        x = cx + r * math.cos(theta)
        y = cy + r * math.sin(theta)
        if i == 0:
            path.moveTo(x, y)
        else:
            path.lineTo(x, y)
    path.closeSubpath()
    return path


def _build_rounded_pointer_path(
    cx: float,
    cy: float,
    scale: float,
    *,
    angle_deg: float = -42.0,
) -> QPainterPath:
    """Builds a chunky, softly rounded cursor arrow pointing upper-left with a smooth concave notch."""
    # Symmetric chunky rounded cursor pointing straight up (0, -1), rotated counter-clockwise.
    rad = math.radians(angle_deg)
    ca = math.cos(rad)
    sa = math.sin(rad)

    def _pt(lx: float, ly: float) -> QPointF:
        rx = (lx * ca - ly * sa) * scale + cx
        ry = (lx * sa + ly * ca) * scale + cy
        return QPointF(rx, ry)

    path = QPainterPath()
    # Start on upper-left shoulder
    path.moveTo(_pt(-0.27, -0.66))
    # Broad, friendly rounded tip cap
    path.cubicTo(_pt(-0.11, -1.02), _pt(0.11, -1.02), _pt(0.27, -0.66))
    # Right flank sweeping down to plump rounded right wing
    path.lineTo(_pt(0.76, 0.30))
    path.cubicTo(_pt(0.95, 0.66), _pt(0.74, 0.90), _pt(0.38, 0.67))
    # Smooth gentle concave base notch
    path.cubicTo(_pt(0.14, 0.50), _pt(-0.14, 0.50), _pt(-0.38, 0.67))
    # Plump rounded left wing sweeping back up
    path.cubicTo(_pt(-0.74, 0.90), _pt(-0.95, 0.66), _pt(-0.76, 0.30))
    path.closeSubpath()
    return path


def draw_red_skydive_badge(
    painter: QPainter,
    rect: QRectF,
    *,
    phase: float = 0.0,
    state: str = "listening",
    muted: bool = False,
) -> None:
    """High-DPI Qt vector painter for NOVA's red 7-lobed translucent scalloped Skydive badge."""
    if rect.width() <= 4.0 or rect.height() <= 4.0:
        return

    painter.save()
    painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)

    cx = rect.center().x()
    cy = rect.center().y()
    base_r = min(rect.width(), rect.height()) * 0.455

    is_muted = bool(muted) or str(state or "").strip().lower() == "muted"
    clean_state = str(state or "listening").strip().lower()
    active_breath = (
        0.0
        if (is_muted or clean_state in ("stopped", "idle"))
        else (0.016 * math.sin(float(phase) * 1.45))
    )
    outer_r = base_r * (1.0 + active_breath)

    # 1. Soft multi-layered ambient drop shadow underneath the puffy scalloped cloud
    painter.setPen(Qt.PenStyle.NoPen)
    for dy_f, scale_f, alpha in (
        (0.090, 1.045, 11),
        (0.062, 1.028, 16),
        (0.036, 1.012, 20),
        (0.016, 1.003, 18),
    ):
        sh_path = _build_scalloped_cloud_path(
            cx,
            cy + outer_r * dy_f,
            outer_r * scale_f,
        )
        painter.setBrush(QColor(68, 12, 22, alpha) if not is_muted else QColor(28, 24, 28, alpha))
        painter.drawPath(sh_path)

    # 2. Outer frosted translucent glass rim/halo (~12% border thickness, smooth glass surface)
    outer_path = _build_scalloped_cloud_path(cx, cy, outer_r)
    rim_grad = QLinearGradient(
        cx - outer_r * 0.25,
        cy - outer_r,
        cx + outer_r * 0.25,
        cy + outer_r,
    )
    if is_muted:
        rim_grad.setColorAt(0.0, QColor(248, 244, 246, 224))
        rim_grad.setColorAt(0.50, QColor(232, 224, 228, 208))
        rim_grad.setColorAt(1.0, QColor(206, 194, 200, 198))
        rim_edge = QColor(120, 106, 112, 58)
    else:
        rim_grad.setColorAt(0.0, QColor(255, 244, 246, 232))
        rim_grad.setColorAt(0.45, QColor(255, 224, 230, 214))
        rim_grad.setColorAt(1.0, QColor(244, 192, 202, 204))
        rim_edge = QColor(168, 36, 62, 42)

    painter.setBrush(rim_grad)
    painter.setPen(QPen(rim_edge, max(0.7, outer_r * 0.020)))
    painter.drawPath(outer_path)

    # 3. Smooth airbrushed feathering from the frosted rim into the inner crimson cloud (no hard rings!)
    painter.setPen(Qt.PenStyle.NoPen)
    feather_steps = 8
    for step in range(feather_steps):
        frac = step / float(feather_steps - 1)
        step_r = outer_r * (0.945 - 0.095 * frac)
        step_path = _build_scalloped_cloud_path(cx, cy, step_r)
        step_grad = QLinearGradient(
            cx - step_r * 0.16,
            cy - step_r * 0.96,
            cx + step_r * 0.16,
            cy + step_r * 0.96,
        )
        # Progressive soft alpha accumulation creates a true frosted-glass blur edge
        layer_alpha = int(20 + 26 * frac) if step < feather_steps - 1 else 224
        if is_muted:
            step_grad.setColorAt(0.0, QColor(214, 196, 200, layer_alpha))
            step_grad.setColorAt(0.50, QColor(164, 138, 146, layer_alpha))
            step_grad.setColorAt(1.0, QColor(116, 92, 100, min(238, layer_alpha + 10)))
        elif clean_state in ("acting", "thinking", "speaking", "directing_flow"):
            pulse_boost = int(8.0 * (0.5 + 0.5 * math.sin(float(phase) * 2.2)))
            step_grad.setColorAt(
                0.0,
                QColor(255, min(255, 138 + pulse_boost), min(255, 152 + pulse_boost), layer_alpha),
            )
            step_grad.setColorAt(0.38, QColor(246, 78, 92, layer_alpha))
            step_grad.setColorAt(0.72, QColor(218, 34, 48, min(240, layer_alpha + 8)))
            step_grad.setColorAt(1.0, QColor(156, 22, 36, min(244, layer_alpha + 12)))
        elif clean_state == "stopped":
            step_grad.setColorAt(0.0, QColor(246, 122, 134, layer_alpha))
            step_grad.setColorAt(0.45, QColor(212, 42, 56, layer_alpha))
            step_grad.setColorAt(1.0, QColor(136, 20, 34, min(244, layer_alpha + 12)))
        else:
            step_grad.setColorAt(0.0, QColor(253, 142, 156, layer_alpha))
            step_grad.setColorAt(0.34, QColor(244, 84, 98, layer_alpha))
            step_grad.setColorAt(0.68, QColor(218, 36, 52, min(240, layer_alpha + 8)))
            step_grad.setColorAt(1.0, QColor(154, 22, 36, min(244, layer_alpha + 12)))
        painter.setBrush(step_grad)
        painter.drawPath(step_path)

    # 4. Clipped upper atmospheric frosted light & soft lower ruby volume inside the badge
    painter.save()
    painter.setClipPath(outer_path)

    top_sheen = QRadialGradient(
        cx - outer_r * 0.08,
        cy - outer_r * 0.56,
        outer_r * 0.96,
    )
    top_sheen.setColorAt(0.0, QColor(255, 248, 250, 122 if not is_muted else 82))
    top_sheen.setColorAt(0.46, QColor(255, 212, 220, 42 if not is_muted else 24))
    top_sheen.setColorAt(1.0, QColor(255, 255, 255, 0))
    painter.setBrush(top_sheen)
    painter.drawEllipse(QPointF(cx - outer_r * 0.06, cy - outer_r * 0.42), outer_r * 1.05, outer_r * 0.85)

    # Subtle rich ruby glow in lower half for frosted glass depth
    lower_depth = QRadialGradient(
        cx + outer_r * 0.06,
        cy + outer_r * 0.52,
        outer_r * 0.88,
    )
    lower_depth.setColorAt(0.0, QColor(136, 16, 30, 56 if not is_muted else 38))
    lower_depth.setColorAt(1.0, QColor(136, 16, 30, 0))
    painter.setBrush(lower_depth)
    painter.drawEllipse(QPointF(cx + outer_r * 0.06, cy + outer_r * 0.46), outer_r * 0.96, outer_r * 0.80)
    painter.restore()

    # Delicate crisp outer glass highlight bevel
    outer_hi_path = _build_scalloped_cloud_path(cx, cy, outer_r * 0.985)
    painter.setBrush(Qt.BrushStyle.NoBrush)
    painter.setPen(QPen(QColor(255, 255, 255, 130 if not is_muted else 95), max(0.65, outer_r * 0.022)))
    painter.drawPath(outer_hi_path)

    # 5. Centered chunky rounded dark pointer arrow pointing upper-left (~42 deg)
    arrow_cx = cx + outer_r * 0.02
    arrow_cy = cy + outer_r * 0.02
    arrow_scale = outer_r * 0.355

    # Soft grounded shadow under the pointer arrow
    arrow_shadow = _build_rounded_pointer_path(
        arrow_cx,
        arrow_cy + max(0.8, outer_r * 0.032),
        arrow_scale * 1.02,
        angle_deg=-42.0,
    )
    painter.setPen(Qt.PenStyle.NoPen)
    painter.setBrush(QColor(95, 10, 22, 62) if not is_muted else QColor(30, 24, 28, 48))
    painter.drawPath(arrow_shadow)

    arrow_path = _build_rounded_pointer_path(
        arrow_cx,
        arrow_cy,
        arrow_scale,
        angle_deg=-42.0,
    )
    arrow_grad = QLinearGradient(
        arrow_cx - arrow_scale,
        arrow_cy - arrow_scale,
        arrow_cx + arrow_scale,
        arrow_cy + arrow_scale,
    )
    if is_muted:
        arrow_grad.setColorAt(0.0, QColor("#3f444d"))
        arrow_grad.setColorAt(1.0, QColor("#2a2e36"))
    else:
        arrow_grad.setColorAt(0.0, QColor("#2c3038"))
        arrow_grad.setColorAt(0.55, QColor("#22262d"))
        arrow_grad.setColorAt(1.0, QColor("#181b20"))
    painter.setBrush(arrow_grad)
    painter.setPen(QPen(QColor(15, 17, 22, 85), max(0.45, outer_r * 0.012)))
    painter.drawPath(arrow_path)

    painter.restore()


def _draw_crest_vector(
    p: QPainter,
    cx: float,
    cy: float,
    radius: float,
    *,
    state: str,
    phase: float,
    energy: float,
    c_core: QColor,
    c_ring: QColor,
    c_halo: QColor,
) -> None:
    shell_r = radius * 0.88
    shell_grad = QRadialGradient(cx - shell_r * 0.2, cy - shell_r * 0.25, shell_r * 1.3)
    shell_grad.setColorAt(0.0, QColor(14, 34, 62, 245))
    shell_grad.setColorAt(0.72, QColor(7, 17, 34, 248))
    shell_grad.setColorAt(1.0, QColor(4, 10, 22, 250))

    ring_col = QColor(c_ring)
    ring_col.setAlpha(210 if state != "muted" else 115)
    p.setPen(QPen(ring_col, max(1.8, radius * 0.055)))
    p.setBrush(shell_grad)
    p.drawEllipse(QPointF(cx, cy), shell_r, shell_r)

    # Outer rotated hexagon wireframe
    hex_r = shell_r * (0.76 + 0.05 * energy)
    hex_rot = (phase * 0.18) if state == "thinking" else 0.0
    poly = QPolygonF()
    for k in range(6):
        ang = hex_rot + math.radians(60 * k - 90)
        poly.append(QPointF(cx + hex_r * math.cos(ang), cy + hex_r * math.sin(ang)))
    hex_pen = QColor(c_core)
    hex_pen.setAlpha(155 if state != "muted" else 75)
    p.setPen(
        QPen(
            hex_pen,
            max(1.4, radius * 0.042),
            Qt.PenStyle.SolidLine,
            Qt.PenCapStyle.RoundCap,
            Qt.PenJoinStyle.RoundJoin,
        )
    )
    p.setBrush(Qt.BrushStyle.NoBrush)
    p.drawPolygon(poly)

    # Central diamond crest
    dia_h = shell_r * (0.48 + 0.09 * energy)
    dia_w = dia_h * 0.72
    dia = QPolygonF([
        QPointF(cx, cy - dia_h),
        QPointF(cx + dia_w, cy),
        QPointF(cx, cy + dia_h),
        QPointF(cx - dia_w, cy),
    ])
    dia_grad = QLinearGradient(cx, cy - dia_h, cx, cy + dia_h)
    top_c = QColor(c_core)
    top_c.setAlpha(245)
    bot_c = QColor(c_halo)
    bot_c.setAlpha(220)
    dia_grad.setColorAt(0.0, top_c)
    dia_grad.setColorAt(1.0, bot_c)
    p.setPen(QPen(QColor(240, 249, 255, 220), max(1.2, radius * 0.032)))
    p.setBrush(dia_grad)
    p.drawPolygon(dia)

    # Crisp center star dot
    dot_r = max(2.2, radius * (0.095 + 0.03 * energy))
    p.setPen(Qt.PenStyle.NoPen)
    p.setBrush(QColor(255, 255, 255, 235 if state != "muted" else 130))
    p.drawEllipse(QPointF(cx, cy), dot_r, dot_r)


def _draw_audio_pulse_rings(
    p: QPainter,
    cx: float,
    cy: float,
    orb_r: float,
    *,
    state: str,
    phase: float,
    energy: float,
    c_core: QColor,
    c_ring: QColor,
    c_accent: QColor,
) -> None:
    if state == "muted":
        return

    # Subtle outer audio-reactive breathing ring
    if energy > 0.04 or state in ("listening", "speaking", "directing_flow"):
        wave_speed = 0.55 if state == "speaking" else (0.45 if state == "listening" else 0.34)
        wave_t = (phase * wave_speed) % 1.0
        pulse_r = orb_r * (1.06 + (0.30 + 0.16 * energy) * wave_t)
        fade = max(0.0, 1.0 - wave_t)
        pulse_col = QColor(c_accent if state == "directing_flow" else c_ring)
        pulse_col.setAlpha(int((55 + 115 * energy) * fade))
        p.setPen(QPen(pulse_col, max(1.1, orb_r * (0.042 + 0.025 * energy))))
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.drawEllipse(QPointF(cx, cy), pulse_r, pulse_r)

    # Secondary harmonic ring for active voice output/input
    if state in ("speaking", "listening") and energy > 0.12:
        wave2 = ((phase * 0.55) + 0.5) % 1.0
        pulse_r2 = orb_r * (1.04 + (0.24 + 0.14 * energy) * wave2)
        fade2 = max(0.0, 1.0 - wave2)
        c2 = QColor(c_core)
        c2.setAlpha(int((40 + 85 * energy) * fade2))
        p.setPen(QPen(c2, max(1.0, orb_r * 0.03)))
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.drawEllipse(QPointF(cx, cy), pulse_r2, pulse_r2)


def _draw_micro_status_indicator(
    p: QPainter,
    cx: float,
    cy: float,
    radius: float,
    *,
    state: str,
    phase: float,
    energy: float,
    c_core: QColor,
    c_ring: QColor,
    c_accent: QColor,
) -> None:
    """Draws a crisp, ultra-compact translucent status micro-pill below the orb rim."""
    pill_h = max(7.0, min(12.0, radius * 0.28))
    active = state in ("listening", "speaking", "thinking", "directing_flow")
    pill_w = max(20.0, radius * (0.86 if active else 0.56))
    pill_y = cy + radius * 0.88 - pill_h * 0.32
    pill_rect = QRectF(cx - pill_w / 2.0, pill_y, pill_w, pill_h)

    bg = QColor(6, 14, 28, 224)
    border = QColor(c_accent if state == "directing_flow" else c_ring)
    border.setAlpha(195 if state != "muted" else 95)
    p.setPen(QPen(border, 1.05))
    p.setBrush(bg)
    p.drawRoundedRect(pill_rect, pill_h / 2.0, pill_h / 2.0)

    # Beacon dot inside pill
    dot_r = max(1.9, pill_h * 0.25)
    dot_x = pill_rect.left() + pill_h * 0.58 if active else cx
    dot_y = pill_rect.center().y()
    beacon_col = QColor(c_accent if state in ("speaking", "directing_flow") else c_core)
    beacon_col.setAlpha(245 if state != "muted" else 130)
    p.setPen(Qt.PenStyle.NoPen)
    p.setBrush(beacon_col)
    p.drawEllipse(QPointF(dot_x, dot_y), dot_r, dot_r)

    if not active:
        return

    # 3 tiny audio/activity micro-bars inside the pill
    bar_w = max(1.6, pill_h * 0.19)
    gap = bar_w * 0.95
    start_x = dot_x + dot_r + max(3.2, pill_h * 0.34)
    max_bar_h = pill_h * 0.56
    bar_col = QColor(c_ring if state != "directing_flow" else c_accent)
    bar_col.setAlpha(230)
    p.setBrush(bar_col)
    for idx in range(3):
        wave = 0.45 + 0.55 * abs(math.sin(phase * 2.2 + idx * 1.05))
        bh = max(2.0, max_bar_h * (0.35 + 0.65 * max(energy, 0.25) * wave))
        bx = start_x + idx * (bar_w + gap)
        if bx + bar_w > pill_rect.right() - pill_h * 0.32:
            break
        p.drawRoundedRect(QRectF(bx, dot_y - bh / 2.0, bar_w, bh), bar_w / 2.0, bar_w / 2.0)


def _draw_luminous_orb_vector(
    p: QPainter,
    cx: float,
    cy: float,
    radius: float,
    *,
    state: str,
    phase: float,
    energy: float,
    c_core: QColor,
    c_ring: QColor,
    c_halo: QColor,
    c_accent: QColor,
) -> None:
    orb_r = radius * (0.76 + 0.065 * energy + 0.02 * math.sin(phase * 1.6))

    _draw_audio_pulse_rings(
        p,
        cx,
        cy,
        orb_r,
        state=state,
        phase=phase,
        energy=energy,
        c_core=c_core,
        c_ring=c_ring,
        c_accent=c_accent,
    )

    # Rotating multi-stop luminous perimeter ring (dark/cyan-violet-amber coherent palette)
    conic = QConicalGradient(cx, cy, math.degrees(phase * 1.6))
    c_edge_hi = QColor(c_core)
    c_edge_hi.setAlpha(242 if state != "muted" else 110)
    c_edge_mid = QColor(c_ring)
    c_edge_mid.setAlpha(168 if state != "muted" else 78)
    c_edge_acc = QColor(c_accent)
    c_edge_acc.setAlpha(220 if state != "muted" else 88)
    conic.setColorAt(0.0, c_edge_hi)
    conic.setColorAt(0.32, c_edge_mid)
    conic.setColorAt(0.64, c_edge_acc)
    conic.setColorAt(0.88, c_edge_hi)
    conic.setColorAt(1.0, c_edge_hi)

    body_grad = QRadialGradient(cx - orb_r * 0.28, cy - orb_r * 0.30, orb_r * 1.28)
    if state == "speaking":
        body_grad.setColorAt(0.0, QColor(186, 122, 26, 245))
        body_grad.setColorAt(0.52, QColor(36, 23, 14, 248))
    elif state == "thinking":
        body_grad.setColorAt(0.0, QColor(91, 61, 204, 245))
        body_grad.setColorAt(0.52, QColor(20, 17, 54, 248))
    elif state == "directing_flow":
        body_grad.setColorAt(0.0, QColor(62, 108, 212, 245))
        body_grad.setColorAt(0.52, QColor(24, 18, 56, 248))
    elif state == "listening":
        body_grad.setColorAt(0.0, QColor(16, 128, 168, 245))
        body_grad.setColorAt(0.52, QColor(8, 32, 54, 248))
    else:
        body_grad.setColorAt(0.0, QColor(30, 88, 158, 245))
        body_grad.setColorAt(0.55, QColor(10, 27, 52, 248))
    body_grad.setColorAt(1.0, QColor(4, 10, 22, 252))

    ring_w = max(2.0, orb_r * (0.092 + 0.042 * energy))
    p.setPen(QPen(conic, ring_w))
    p.setBrush(body_grad)
    p.drawEllipse(QPointF(cx, cy), orb_r, orb_r)

    # Inner glowing core pulse
    pulse_r = orb_r * (0.35 + 0.16 * energy + 0.03 * math.sin(phase * 2.2))
    core_grad = QRadialGradient(cx, cy, pulse_r * 1.38)
    c_in0 = QColor(255, 255, 255, 238 if state != "muted" else 110)
    c_in1 = QColor(c_core)
    c_in1.setAlpha(182 if state != "muted" else 65)
    c_in2 = QColor(c_halo)
    c_in2.setAlpha(0)
    core_grad.setColorAt(0.0, c_in0)
    core_grad.setColorAt(0.42, c_in1)
    core_grad.setColorAt(1.0, c_in2)
    p.setPen(Qt.PenStyle.NoPen)
    p.setBrush(core_grad)
    p.drawEllipse(QPointF(cx, cy), pulse_r * 1.38, pulse_r * 1.38)

    # Minimal clean crescent highlight on upper-left rim + subtle lower-right bounce rim
    spec_path = QPainterPath()
    arc_rect = QRectF(cx - orb_r * 0.72, cy - orb_r * 0.72, orb_r * 1.44, orb_r * 1.44)
    spec_path.arcMoveTo(arc_rect, 114)
    spec_path.arcTo(arc_rect, 114, 58)
    p.setPen(QPen(QColor(255, 255, 255, 105), max(1.3, orb_r * 0.052), Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
    p.setBrush(Qt.BrushStyle.NoBrush)
    p.drawPath(spec_path)

    bounce_path = QPainterPath()
    bounce_path.arcMoveTo(arc_rect, 295)
    bounce_path.arcTo(arc_rect, 295, 42)
    c_bounce = QColor(c_accent)
    c_bounce.setAlpha(90 if state != "muted" else 35)
    p.setPen(QPen(c_bounce, max(1.1, orb_r * 0.036), Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
    p.drawPath(bounce_path)

    # State-specific orbital arcs
    if state == "thinking":
        arc_r = orb_r * 1.15
        rect = QRectF(cx - arc_r, cy - arc_r, arc_r * 2.0, arc_r * 2.0)
        p.setPen(QPen(QColor(221, 214, 254, 215), max(1.8, orb_r * 0.058), Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
        p.drawArc(rect, int((-phase * 145.0) * 16), 92 * 16)
        p.setPen(QPen(QColor(139, 92, 246, 150), max(1.3, orb_r * 0.04), Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
        p.drawArc(rect, int((-phase * 145.0 + 180.0) * 16), 60 * 16)
    elif state == "directing_flow":
        arc_r = orb_r * 1.16
        rect = QRectF(cx - arc_r, cy - arc_r, arc_r * 2.0, arc_r * 2.0)
        p.setPen(QPen(QColor(56, 189, 248, 225), max(1.8, orb_r * 0.056), Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
        p.drawArc(rect, int((-phase * 115.0) * 16), 105 * 16)
        p.setPen(QPen(QColor(251, 191, 36, 215), max(1.6, orb_r * 0.05), Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
        p.drawArc(rect, int((-phase * 115.0 + 175.0) * 16), 80 * 16)


def _draw_orb_vector(
    p: QPainter,
    cx: float,
    cy: float,
    radius: float,
    *,
    style: str,
    state: str,
    phase: float,
    energy: float,
    show_status_indicator: bool = False,
) -> None:
    core_hex, ring_hex, halo_hex = _STATE_PALETTES.get(state, _STATE_PALETTES["idle"])
    accent_hex = _STATE_ACCENTS.get(state, _STATE_ACCENTS["idle"])
    c_core = QColor(core_hex)
    c_ring = QColor(ring_hex)
    c_halo = QColor(halo_hex)
    c_accent = QColor(accent_hex)

    # 1. Soft atmospheric halo only for geometric crest; red scalloped badge paints its own frosted glass rim
    if style == "crest":
        outer_halo_r = radius * (1.34 + 0.14 * energy + 0.03 * math.sin(phase * 1.35))
        grad_outer = QRadialGradient(cx, cy, outer_halo_r)
        c_h0 = QColor(c_halo)
        c_h0.setAlpha(int(56 + 58 * energy) if state != "muted" else 22)
        c_h1 = QColor(c_halo)
        c_h1.setAlpha(int(18 + 20 * energy) if state != "muted" else 8)
        c_h2 = QColor(c_halo)
        c_h2.setAlpha(0)
        grad_outer.setColorAt(0.20, c_h0)
        grad_outer.setColorAt(0.62, c_h1)
        grad_outer.setColorAt(1.0, c_h2)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(grad_outer)
        p.drawEllipse(QPointF(cx, cy), outer_halo_r, outer_halo_r)

        corona_r = radius * (1.06 + 0.08 * energy)
        grad_corona = QRadialGradient(cx, cy, corona_r)
        c_cor0 = QColor(c_ring)
        c_cor0.setAlpha(int(64 + 62 * energy) if state != "muted" else 20)
        c_cor1 = QColor(c_ring)
        c_cor1.setAlpha(0)
        grad_corona.setColorAt(0.45, c_cor0)
        grad_corona.setColorAt(1.0, c_cor1)
        p.setBrush(grad_corona)
        p.drawEllipse(QPointF(cx, cy), corona_r, corona_r)

    if style == "crest":
        _draw_crest_vector(
            p,
            cx,
            cy,
            radius,
            state=state,
            phase=phase,
            energy=energy,
            c_core=c_core,
            c_ring=c_ring,
            c_halo=c_halo,
        )
    else:
        badge_r = radius * (1.16 + 0.05 * energy)
        draw_red_skydive_badge(
            p,
            QRectF(cx - badge_r, cy - badge_r, badge_r * 2.0, badge_r * 2.0),
            phase=phase,
            state=state,
            muted=(state == "muted"),
        )

    if show_status_indicator:
        _draw_micro_status_indicator(
            p,
            cx,
            cy,
            radius,
            state=state,
            phase=phase,
            energy=energy,
            c_core=c_core,
            c_ring=c_ring,
            c_accent=c_accent,
        )


def render_minimal_orb_pixmap(
    size: int = 256,
    *,
    style: str = "orb",
    state: str = "idle",
    energy: float = 0.32,
    phase: float = 0.6,
    show_status_indicator: bool = False,
) -> QPixmap:
    dim = max(16, int(size))
    pm = QPixmap(dim, dim)
    pm.fill(Qt.GlobalColor.transparent)
    p = QPainter(pm)
    p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    p.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
    clean_style = "crest" if str(style).strip().lower() == "crest" else "orb"
    clean_state = state if state in _STATE_PALETTES else "idle"
    if clean_style == "orb" and not show_status_indicator:
        pad = dim * 0.03
        draw_red_skydive_badge(
            p,
            QRectF(pad, pad, dim - 2.0 * pad, dim - 2.0 * pad),
            phase=float(phase),
            state=clean_state,
            muted=(clean_state == "muted"),
        )
    else:
        _draw_orb_vector(
            p,
            dim / 2.0,
            dim / 2.0,
            dim * 0.39,
            style=clean_style,
            state=clean_state,
            phase=float(phase),
            energy=max(0.0, min(1.0, float(energy))),
            show_status_indicator=show_status_indicator,
        )
    p.end()
    return pm


def build_minimal_orb_icon(*, style: str = "orb") -> QIcon:
    """Returns NOVA's lightweight vector minimalist orb icon (with cached PNG/ICO asset lookup)."""
    icon_p = default_orb_icon_path()
    if icon_p.exists() and style == "orb":
        ic = QIcon(str(icon_p))
        if not ic.isNull():
            return ic
    return QIcon(render_minimal_orb_pixmap(128, style=style))


def export_minimal_orb_icon_assets(assets_dir: Path | None = None, *, style: str = "orb") -> dict[str, str]:
    """Generates clean `nova_orb_icon.png` and multi-size `nova_orb_icon.ico` assets once."""
    out_dir = (assets_dir or default_orb_assets_dir()).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    png_path = out_dir / "nova_orb_icon.png"
    ico_path = out_dir / "nova_orb_icon.ico"

    pm = render_minimal_orb_pixmap(256, style=style)
    pm.save(str(png_path), "PNG")

    try:
        from PIL import Image

        with Image.open(png_path) as im:
            rgba = im.convert("RGBA")
            rgba.save(
                ico_path,
                format="ICO",
                sizes=[(16, 16), (24, 24), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)],
            )
    except Exception:
        pm.save(str(ico_path), "ICO")

    return {"png": str(png_path), "ico": str(ico_path)}


class MinimalistOrbWidget(QWidget):
    """Ultra-lightweight pure-vector Qt floating orb / geometric crest for NOVA."""

    SIZES: dict[str, tuple[int, int]] = {
        "small": (84, 84),
        "medium": (112, 112),
        "large": (144, 144),
    }
    STYLES: tuple[str, ...] = ("orb", "crest")
    IDLE_TICK_MS: int = 85
    ACTIVE_TICK_MS: int = 50

    def __init__(
        self,
        runtime: Any,
        on_expand: Any,
        parent: QWidget | None = None,
        *,
        on_quit: Any = None,
        on_open_permissions: Any = None,
        on_toggle_mute: Any = None,
        on_toggle_pause: Any = None,
        on_stop: Any = None,
        style: str | None = None,
    ) -> None:
        super().__init__(parent)
        self.runtime = runtime
        self.on_expand = on_expand
        self.on_quit = on_quit
        self.phase = 0.0
        self._start_ts = time.monotonic()
        self._last_tick_ts = self._start_ts
        self._drag_offset: QPoint | None = None
        self._placed = False
        self._closed = False
        self._thinking_until = 0.0
        self._active_thinking = False
        self._flow_active = False
        self._flow_until = 0.0
        self._smooth_energy = 0.0
        self._last_tooltip_state = ""

        saved = self._load_appearance()
        chosen_style = (style or saved.get("style") or "orb").strip().lower()
        self._style = chosen_style if chosen_style in self.STYLES else "orb"
        chosen_size = str(saved.get("size") or "medium").strip().lower()
        self._size_key = chosen_size if chosen_size in self.SIZES else "medium"

        self.setWindowTitle("Nova Agent — Orbe compacto")
        self.setToolTip("Nova Agent · En espera")
        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.Tool
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.WindowDoesNotAcceptFocus
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
        self.resize(*self.SIZES[self._size_key])

        self._orb_menu = self._build_context_menu(
            on_toggle_mute=on_toggle_mute,
            on_open_permissions=on_open_permissions,
            on_toggle_pause=on_toggle_pause,
            on_stop=on_stop,
            on_quit=on_quit,
        )

        self._think_sub_id = None
        self._flow_sub_id = None
        bus = getattr(runtime, "event_bus", None)
        if bus is not None and hasattr(bus, "subscribe"):
            self._think_sub_id = bus.subscribe("agent.thinking", self._on_thinking)
            self._flow_sub_id = bus.subscribe("google_flow.progress", self._on_flow_progress)

        self._cur_interval_ms = self.IDLE_TICK_MS
        self._timer = QTimer(self)
        self._timer.setInterval(self._cur_interval_ms)
        self._timer.timeout.connect(self._tick)

    def _build_context_menu(
        self,
        *,
        on_toggle_mute: Any = None,
        on_open_permissions: Any = None,
        on_toggle_pause: Any = None,
        on_stop: Any = None,
        on_quit: Any = None,
    ) -> QMenu:
        menu = QMenu(self)
        act_open = menu.addAction("Abrir Centro de Mando")
        act_open.triggered.connect(self.on_expand)

        style_menu = menu.addMenu("Estilo visual")
        act_orb_style = style_menu.addAction("Orbe de luz pulsante")
        act_orb_style.triggered.connect(lambda: self.set_orb_style("orb"))
        act_crest_style = style_menu.addAction("Icono geométrico estilizado")
        act_crest_style.triggered.connect(lambda: self.set_orb_style("crest"))

        size_menu = menu.addMenu("Tamaño del orbe")
        for key, label in (("small", "Pequeño"), ("medium", "Mediano"), ("large", "Grande")):
            act_sz = size_menu.addAction(label)
            act_sz.triggered.connect(lambda _checked=False, k=key: self.set_orb_size(k))

        if callable(on_toggle_mute):
            act_mute = menu.addAction("Silenciar / Activar Voz")
            act_mute.triggered.connect(on_toggle_mute)
        if callable(on_open_permissions):
            act_perm = menu.addAction("Configurar Permisos y Visión")
            act_perm.triggered.connect(on_open_permissions)
        if callable(on_toggle_pause):
            act_pause = menu.addAction("Pausar / Reanudar Percepción")
            act_pause.triggered.connect(on_toggle_pause)
        if callable(on_stop):
            act_stop = menu.addAction("■ Detener Acción (STOP)")
            act_stop.triggered.connect(on_stop)
        if callable(on_quit):
            menu.addSeparator()
            act_quit = menu.addAction("⏻ Cerrar Nova Agent por completo")
            act_quit.triggered.connect(on_quit)
        return menu

    def _appearance_path(self) -> Path | None:
        data_dir = getattr(self.runtime, "data_dir", None)
        if not data_dir:
            return None
        try:
            return Path(data_dir) / "orb_appearance.json"
        except Exception:
            return None

    def _load_appearance(self) -> dict[str, str]:
        p = self._appearance_path()
        if p is not None and p.exists():
            try:
                loaded = json.loads(p.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    return {str(k): str(v) for k, v in loaded.items()}
            except Exception:
                pass
        return {}

    def _save_appearance(self) -> None:
        p = self._appearance_path()
        if p is None:
            return
        tmp_name: str | None = None
        try:
            p.parent.mkdir(parents=True, exist_ok=True)
            payload = json.dumps({"style": self._style, "size": self._size_key}, ensure_ascii=False, indent=2)
            fd, tmp_name = tempfile.mkstemp(prefix=".orb_", suffix=".tmp", dir=str(p.parent))
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(payload)
            os.replace(tmp_name, p)
        except Exception:
            if tmp_name:
                try:
                    os.unlink(tmp_name)
                except Exception:
                    pass

    @property
    def orb_style(self) -> str:
        return self._style

    @property
    def orb_size_key(self) -> str:
        return self._size_key

    def set_orb_style(self, style: str) -> None:
        clean = str(style).strip().lower()
        if clean in self.STYLES:
            self._style = clean
            self._save_appearance()
            self.update()

    def set_orb_size(self, key: str) -> None:
        clean = str(key).strip().lower()
        if clean in self.SIZES:
            self._size_key = clean
            self.resize(*self.SIZES[clean])
            self._save_appearance()
            self.update()

    def _on_thinking(self, _topic: str, payload: dict[str, Any]) -> None:
        active = bool(payload.get("active")) if isinstance(payload, dict) else False
        self._active_thinking = active
        self._thinking_until = (time.monotonic() + 20.0) if active else 0.0

    def _on_flow_progress(self, _topic: str, payload: dict[str, Any]) -> None:
        if not isinstance(payload, dict):
            return
        status = str(payload.get("status") or "").strip().lower()
        if status in ("completed", "cancelled", "failed", "paused_partial", "paused_for_user", "idle"):
            self._flow_active = False
            self._flow_until = 0.0
        elif status:
            self._flow_active = True
            self._flow_until = time.monotonic() + 90.0

    def showEvent(self, event) -> None:  # noqa: N802 - Qt API
        if not self._placed:
            scr = self.screen() or QGuiApplication.primaryScreen()
            if scr is not None:
                geo = scr.availableGeometry()
                self.move(
                    max(geo.left(), geo.right() - self.width() - 24),
                    max(geo.top(), geo.bottom() - self.height() - 24),
                )
            self._placed = True
        if not self._closed and not self._timer.isActive():
            self._last_tick_ts = time.monotonic()
            self._timer.start(self._cur_interval_ms)
        super().showEvent(event)

    def hideEvent(self, event) -> None:  # noqa: N802 - Qt API
        self._timer.stop()
        self._drag_offset = None
        super().hideEvent(event)

    def closeEvent(self, event) -> None:  # noqa: N802 - Qt API
        self._closed = True
        self._timer.stop()
        bus = getattr(self.runtime, "event_bus", None)
        if bus is not None:
            for attr in ("_think_sub_id", "_flow_sub_id"):
                sub_id = getattr(self, attr, None)
                if sub_id is not None:
                    try:
                        bus.unsubscribe(sub_id)
                    except Exception:
                        pass
                    setattr(self, attr, None)
        super().closeEvent(event)

    def _is_directing_flow(self, now: float) -> bool:
        if self._flow_active and now < self._flow_until:
            return True
        mgr = getattr(self.runtime, "google_flow_manager", None)
        if mgr is not None:
            state = getattr(mgr, "_state", None)
            if isinstance(state, dict) and bool(state.get("running")):
                return True
        return False

    def _read_voice_state(self) -> tuple[str, float]:
        now = time.monotonic()
        voice = getattr(self.runtime, "voice", None)
        gate = getattr(voice, "gate", None)
        if gate is None:
            if self._is_directing_flow(now):
                return "directing_flow", 0.48
            if self._active_thinking or now < self._thinking_until:
                return "thinking", 0.35
            return "idle", 0.0
        if bool(getattr(gate, "muted", False)):
            return "muted", 0.0
        if bool(getattr(gate, "is_speaking", False)):
            out_lvl = float(getattr(gate, "output_level", 0.0) or 0.0)
            return "speaking", max(0.32, min(1.0, out_lvl))
        if self._is_directing_flow(now):
            return "directing_flow", 0.48
        if self._active_thinking or now < self._thinking_until:
            return "thinking", 0.35
        in_lvl = float(getattr(gate, "level", 0.0) or 0.0)
        if (now - float(getattr(gate, "last_user_ts", 0.0) or 0.0)) < 1.2 or in_lvl > 0.06:
            return "listening", max(0.15, min(1.0, in_lvl))
        return "idle", 0.0

    def current_visual_state(self) -> tuple[str, str]:
        """Returns `(state_key, localized_label)` for the orb's live micro-status indicator."""
        state, _ = self._read_voice_state()
        return state, _STATE_LABELS.get(state, _STATE_LABELS["idle"])

    def _tick(self) -> None:
        state, lvl = self._read_voice_state()
        target_ms = self.IDLE_TICK_MS if state in ("idle", "muted") else self.ACTIVE_TICK_MS
        if target_ms != self._cur_interval_ms:
            self._cur_interval_ms = target_ms
            self._timer.setInterval(target_ms)
        if state != self._last_tooltip_state:
            self._last_tooltip_state = state
            self.setToolTip(f"Nova Agent · {_STATE_LABELS.get(state, 'En espera')}")
        now = time.monotonic()
        dt = max(0.01, min(0.20, now - self._last_tick_ts))
        self._last_tick_ts = now
        blend = 1.0 - math.exp(-dt / 0.14)
        self._smooth_energy += (lvl - self._smooth_energy) * blend
        step = 0.075 if target_ms == self.IDLE_TICK_MS else 0.12
        self.phase = (self.phase + step) % (math.tau * 450.0)
        if self.isVisible():
            self.update()

    def mousePressEvent(self, event) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self._drag_offset = event.globalPosition().toPoint() - self.pos()
        elif event.button() == Qt.MouseButton.RightButton:
            self._orb_menu.popup(event.globalPosition().toPoint())

    def mouseMoveEvent(self, event) -> None:
        if self._drag_offset is not None and event.buttons() & Qt.MouseButton.LeftButton:
            self.move(event.globalPosition().toPoint() - self._drag_offset)

    def mouseReleaseEvent(self, event) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self._drag_offset = None
        super().mouseReleaseEvent(event)

    def mouseDoubleClickEvent(self, _event) -> None:
        self.on_expand()

    def paintEvent(self, _event) -> None:  # noqa: N802 - Qt API
        state, lvl = self._read_voice_state()
        energy = max(self._smooth_energy, lvl * 0.6)

        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        p.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
        cx, cy = self.width() / 2.0, self.height() * 0.47
        radius = min(self.width(), self.height()) * 0.34
        _draw_orb_vector(
            p,
            cx,
            cy,
            radius,
            style=self._style,
            state=state,
            phase=self.phase,
            energy=energy,
            show_status_indicator=True,
        )
        p.end()
