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
    "listening": ("#bae6fd", "#22d3ee", "#06b6d4"),
    "thinking": ("#c7d2fe", "#818cf8", "#6366f1"),
    "speaking": ("#fde68a", "#fbbf24", "#f59e0b"),
    "muted": ("#94a3b8", "#64748b", "#475569"),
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
) -> None:
    orb_r = radius * (0.78 + 0.07 * energy + 0.022 * math.sin(phase * 1.6))

    # Rotating/subtle outer perimeter ring
    conic = QConicalGradient(cx, cy, math.degrees(phase * 1.5))
    c_edge_hi = QColor(c_core)
    c_edge_hi.setAlpha(235 if state != "muted" else 110)
    c_edge_mid = QColor(c_ring)
    c_edge_mid.setAlpha(155 if state != "muted" else 80)
    conic.setColorAt(0.0, c_edge_hi)
    conic.setColorAt(0.45, c_edge_mid)
    conic.setColorAt(0.85, c_edge_hi)
    conic.setColorAt(1.0, c_edge_hi)

    body_grad = QRadialGradient(cx - orb_r * 0.28, cy - orb_r * 0.30, orb_r * 1.25)
    body_grad.setColorAt(0.0, QColor(36, 98, 168, 245) if state != "thinking" else QColor(67, 56, 202, 245))
    if state == "speaking":
        body_grad.setColorAt(0.0, QColor(180, 118, 24, 245))
    body_grad.setColorAt(0.55, QColor(11, 30, 58, 248))
    body_grad.setColorAt(1.0, QColor(5, 13, 28, 252))

    ring_w = max(2.0, orb_r * (0.095 + 0.045 * energy))
    p.setPen(QPen(conic, ring_w))
    p.setBrush(body_grad)
    p.drawEllipse(QPointF(cx, cy), orb_r, orb_r)

    # Inner glowing core pulse
    pulse_r = orb_r * (0.34 + 0.16 * energy + 0.03 * math.sin(phase * 2.2))
    core_grad = QRadialGradient(cx, cy, pulse_r)
    c_in0 = QColor(255, 255, 255, 235 if state != "muted" else 110)
    c_in1 = QColor(c_core)
    c_in1.setAlpha(175 if state != "muted" else 65)
    c_in2 = QColor(c_halo)
    c_in2.setAlpha(0)
    core_grad.setColorAt(0.0, c_in0)
    core_grad.setColorAt(0.45, c_in1)
    core_grad.setColorAt(1.0, c_in2)
    p.setPen(Qt.PenStyle.NoPen)
    p.setBrush(core_grad)
    p.drawEllipse(QPointF(cx, cy), pulse_r * 1.35, pulse_r * 1.35)

    # Minimal clean crescent highlight on upper-left rim
    spec_path = QPainterPath()
    arc_rect = QRectF(cx - orb_r * 0.72, cy - orb_r * 0.72, orb_r * 1.44, orb_r * 1.44)
    spec_path.arcMoveTo(arc_rect, 115)
    spec_path.arcTo(arc_rect, 115, 58)
    p.setPen(QPen(QColor(255, 255, 255, 95), max(1.4, orb_r * 0.055), Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
    p.setBrush(Qt.BrushStyle.NoBrush)
    p.drawPath(spec_path)

    # Spinning comet arc during thinking state
    if state == "thinking":
        arc_r = orb_r * 1.14
        rect = QRectF(cx - arc_r, cy - arc_r, arc_r * 2.0, arc_r * 2.0)
        p.setPen(QPen(QColor(199, 210, 254, 210), max(1.8, orb_r * 0.06), Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
        p.drawArc(rect, int((-phase * 140.0) * 16), 95 * 16)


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
) -> None:
    core_hex, ring_hex, halo_hex = _STATE_PALETTES.get(state, _STATE_PALETTES["idle"])
    c_core = QColor(core_hex)
    c_ring = QColor(ring_hex)
    c_halo = QColor(halo_hex)

    # 1. Soft atmospheric halo
    halo_r = radius * (1.28 + 0.14 * energy + 0.03 * math.sin(phase * 1.4))
    grad_halo = QRadialGradient(cx, cy, halo_r)
    c_h0 = QColor(c_halo)
    c_h0.setAlpha(int(68 + 65 * energy) if state != "muted" else 28)
    c_h1 = QColor(c_halo)
    c_h1.setAlpha(0)
    grad_halo.setColorAt(0.25, c_h0)
    grad_halo.setColorAt(1.0, c_h1)
    p.setPen(Qt.PenStyle.NoPen)
    p.setBrush(grad_halo)
    p.drawEllipse(QPointF(cx, cy), halo_r, halo_r)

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
        return

    _draw_luminous_orb_vector(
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


def render_minimal_orb_pixmap(size: int = 256, *, style: str = "orb") -> QPixmap:
    dim = max(32, int(size))
    pm = QPixmap(dim, dim)
    pm.fill(Qt.GlobalColor.transparent)
    p = QPainter(pm)
    p.setRenderHint(QPainter.RenderHint.Antialiasing)
    clean_style = "crest" if str(style).strip().lower() == "crest" else "orb"
    _draw_orb_vector(
        p,
        dim / 2.0,
        dim / 2.0,
        dim * 0.41,
        style=clean_style,
        state="idle",
        phase=0.6,
        energy=0.32,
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
        self._smooth_energy = 0.0

        saved = self._load_appearance()
        chosen_style = (style or saved.get("style") or "orb").strip().lower()
        self._style = chosen_style if chosen_style in self.STYLES else "orb"
        chosen_size = str(saved.get("size") or "medium").strip().lower()
        self._size_key = chosen_size if chosen_size in self.SIZES else "medium"

        self.setWindowTitle("NOVA — Orbe Compacto")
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
        bus = getattr(runtime, "event_bus", None)
        if bus is not None and hasattr(bus, "subscribe"):
            self._think_sub_id = bus.subscribe("agent.thinking", self._on_thinking)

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
            act_quit = menu.addAction("⏻ Cerrar NOVA por completo")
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
        if bus is not None and self._think_sub_id is not None:
            try:
                bus.unsubscribe(self._think_sub_id)
            except Exception:
                pass
            self._think_sub_id = None
        super().closeEvent(event)

    def _read_voice_state(self) -> tuple[str, float]:
        voice = getattr(self.runtime, "voice", None)
        gate = getattr(voice, "gate", None)
        if gate is None:
            return "idle", 0.0
        if bool(getattr(gate, "muted", False)):
            return "muted", 0.0
        now = time.monotonic()
        if bool(getattr(gate, "is_speaking", False)):
            out_lvl = float(getattr(gate, "output_level", 0.0) or 0.0)
            return "speaking", max(0.32, min(1.0, out_lvl))
        if self._active_thinking or now < self._thinking_until:
            return "thinking", 0.35
        in_lvl = float(getattr(gate, "level", 0.0) or 0.0)
        if (now - float(getattr(gate, "last_user_ts", 0.0) or 0.0)) < 1.2 or in_lvl > 0.06:
            return "listening", max(0.15, min(1.0, in_lvl))
        return "idle", 0.0

    def _tick(self) -> None:
        state, lvl = self._read_voice_state()
        target_ms = self.IDLE_TICK_MS if state in ("idle", "muted") else self.ACTIVE_TICK_MS
        if target_ms != self._cur_interval_ms:
            self._cur_interval_ms = target_ms
            self._timer.setInterval(target_ms)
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
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        cx, cy = self.width() / 2.0, self.height() / 2.0
        radius = min(self.width(), self.height()) * 0.36
        _draw_orb_vector(
            p,
            cx,
            cy,
            radius,
            style=self._style,
            state=state,
            phase=self.phase,
            energy=energy,
        )
        p.end()
