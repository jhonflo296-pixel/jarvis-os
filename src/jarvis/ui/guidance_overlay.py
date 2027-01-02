from __future__ import annotations

import ctypes
import inspect
import math
import os
import queue
import time
import unicodedata
from collections.abc import Callable, Iterable
from ctypes import wintypes
from typing import Any

from PySide6.QtCore import QPointF, QRect, QRectF, Qt, QTimer, Signal
from PySide6.QtGui import (
    QColor,
    QFont,
    QFontMetricsF,
    QGuiApplication,
    QPainter,
    QPainterPath,
    QPen,
    QPixmap,
    QTextLayout,
    QTextOption,
)
from PySide6.QtWidgets import QWidget

from jarvis.core.desktop_turn import current_turn
from jarvis.core.skydive_v127 import TemporalTickScheduler
from jarvis.core.skydive_v128 import OverlayChecklist
from jarvis.ui.note_placement import choose_note_rect, is_region_flat, recent_detail_map, region_edge_density

DEFAULT_GUIDE_COLOR = "#38bdf8"
DEFAULT_TTL_SECONDS = 12.0
ENTRANCE_ANIM_SECONDS = 0.16
GLIDE_ANIM_SECONDS = 0.18
REPOSITION_CHECK_INTERVAL_S = 0.8
OBSTRUCTED_EDGE_DENSITY_THRESHOLD = 5.5


def _ease_out_cubic(t: float) -> float:
    clamped = 0.0 if t <= 0.0 else (1.0 if t >= 1.0 else float(t))
    return 1.0 - (1.0 - clamped) ** 3
_BACKDROP_LUMINANCE_THRESHOLD = 140.0
_VALID_KINDS = frozenset({"circle", "box", "arrow", "label", "note", "highlight", "underline"})
_VALID_NOTE_KINDS = frozenset({"note", "handoff", "confirm", "reply"})
_VALID_NOTE_PLACEMENTS = frozenset({"below_anchor", "above_anchor", "clear_space", "auto"})
_VALID_NOTE_SURFACES = frozenset({"auto", "pill", "bare", "bubbles"})
_VALID_ANCHOR_SIDES = frozenset({"left", "right", "center"})
_CYAN_HEADER_COLOR = "#38BDF8"
_KIND_ALIASES: dict[str, str] = {
    "oval": "circle",
    "ellipse": "circle",
    "loop": "circle",
    "ring": "circle",
    "circulo": "circle",
    "círculo": "circle",
    "tag": "label",
    "pill": "label",
    "callout": "label",
    "etiqueta": "label",
    "rotulo": "label",
    "rótulo": "label",
    "rect": "box",
    "rectangle": "box",
    "frame": "box",
    "cuadro": "box",
    "recuadro": "box",
    "pointer": "arrow",
    "flecha": "arrow",
    "handoff": "note",
    "confirm": "note",
    "reply": "note",
}
GWL_EXSTYLE = -20
WS_EX_TRANSPARENT = 0x00000020
WS_EX_TOOLWINDOW = 0x00000080
WS_EX_LAYERED = 0x00080000
WS_EX_NOACTIVATE = 0x08000000
CLICK_THROUGH_WIN32_EX_STYLE = WS_EX_TRANSPARENT | WS_EX_LAYERED | WS_EX_NOACTIVATE
_COLOR_NAME_MAP: dict[str, str] = {
    "cian": "#38bdf8",
    "cyan": "#38bdf8",
    "celeste": "#38bdf8",
    "azul": "#3b82f6",
    "blue": "#3b82f6",
    "rojo": "#f43f5e",
    "red": "#f43f5e",
    "verde": "#22c55e",
    "green": "#22c55e",
    "amarillo": "#facc15",
    "yellow": "#facc15",
    "naranja": "#fb923c",
    "orange": "#fb923c",
    "morado": "#a855f7",
    "violeta": "#a855f7",
    "purple": "#a855f7",
    "púrpura": "#a855f7",
    "purpura": "#a855f7",
    "rosa": "#ec4899",
    "pink": "#ec4899",
    "blanco": "#f8fafc",
    "white": "#f8fafc",
    "negro": "#0a0a0c",
    "black": "#0a0a0c",
    "gris": "#64748b",
    "gray": "#64748b",
    "grey": "#64748b",
}
_RESET_COLOR_TOKENS = frozenset({"auto", "default", "reset", "none"})
_PANEL_FONT_MIN = 10
_PANEL_FONT_MAX = 64
_PANEL_DEFAULT_FONT_SIZE = 12
_PANEL_STACK_GAP_PX = 8.0
_MAX_NAMED_PANELS = 8
_MAX_WALKTHROUGH_STEPS = 12
_MAX_CHECKLIST_CARDS = 6
_MAX_CHECKLIST_ITEMS = 16
_MAX_SCOREBOARDS = 6
_MAX_SCOREBOARD_PLAYERS = 12
_ALIGN_CENTER = int(Qt.AlignmentFlag.AlignCenter)
_ALIGN_LEFT_VCENTER = int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
_ALIGN_RIGHT_VCENTER = int(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
_ALIGN_LEFT_VCENTER_WRAP = int(
    Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter | Qt.TextFlag.TextWordWrap
)
_ALIGN_LEFT_TOP_WRAP = int(
    Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop | Qt.TextFlag.TextWordWrap
)
_TEXT_WORD_WRAP = int(Qt.TextFlag.TextWordWrap)


_BROWSER_FAMILY_TOKENS = (
    "chrome",
    "edge",
    "firefox",
    "brave",
    "opera",
    "vivaldi",
    "safari",
    "chromium",
    "arc",
)
_BROWSER_SUBPAGE_TOKENS = frozenset(
    {
        "ajustes",
        "configuración",
        "configuracion",
        "settings",
        "preferencias",
        "preferences",
        "perfil",
        "profile",
        "cuenta",
        "account",
        "dominios",
        "domains",
        "panel",
        "dashboard",
        "inicio",
        "home",
        "facturación",
        "facturacion",
        "billing",
    }
)


def _safe_float(value: Any, default: float) -> float:
    try:
        out = float(value)
    except (TypeError, ValueError):
        return default
    return out if math.isfinite(out) else default


def _fold_lookup_text(value: Any) -> str:
    """Case- and accent-insensitive lookup normalizer for Spanish/English labels and names."""
    raw = str(value or "").strip().lower()
    if not raw:
        return ""
    decomposed = unicodedata.normalize("NFKD", raw)
    stripped = "".join(ch for ch in decomposed if not unicodedata.combining(ch))
    return " ".join(stripped.split())


def _is_live_reply_note(ann: dict[str, Any]) -> bool:
    """Returns True if an annotation is an ephemeral Skydive live conversational reply."""
    if not isinstance(ann, dict):
        return False
    return bool(
        ann.get("is_live_reply")
        or str(ann.get("localization_source") or "").strip() == "skydive_live_reply"
        or str(ann.get("note_id") or "").strip().startswith("skydive_reply_")
    )


def format_overlay_checklist(checklist: OverlayChecklist) -> str:
    """Formats an OverlayChecklist as a compact single-note body with progress and Skydive checkmarks."""
    done, total = checklist.progress()
    title = str(checklist.title or "Checklist").strip() or "Checklist"
    header = f"{title} ({done}/{total})"
    items = checklist.items
    if not items:
        return header
    rendered = [f"✔ {item.label}" if item.done else f"○ {item.label}" for item in items]
    return "\n".join([header, *rendered])


def _safe_color(raw: Any, default: str = DEFAULT_GUIDE_COLOR) -> QColor:
    text = str(raw or "").strip()
    if text:
        mapped = _COLOR_NAME_MAP.get(text.lower())
        if mapped:
            return QColor(mapped)
        col = QColor(text)
        if col.isValid():
            return col
    return QColor(default)


def _resolve_optional_color(raw: Any) -> QColor | None:
    """Resolves a Spanish/English color name or hex code; returns None if empty/invalid/auto."""
    text = str(raw or "").strip()
    if not text:
        return None
    low = text.lower()
    if low in _RESET_COLOR_TOKENS:
        return None
    mapped = _COLOR_NAME_MAP.get(low)
    if mapped:
        return QColor(mapped)
    col = QColor(text)
    return col if col.isValid() else None


def _color_luminance(col: QColor) -> float:
    return 0.299 * float(col.red()) + 0.587 * float(col.green()) + 0.114 * float(col.blue())


def _get_cursor_pos() -> tuple[int, int]:
    """Returns current physical cursor (x, y); cleanly patchable in tests without host polling."""
    if os.name == "nt" and os.environ.get("QT_QPA_PLATFORM") != "offscreen":
        try:
            pt = wintypes.POINT()
            if ctypes.windll.user32.GetCursorPos(ctypes.byref(pt)):
                return (int(pt.x), int(pt.y))
        except Exception:
            pass
    return (640, 360)


def _format_stopwatch_elapsed(elapsed_s: float) -> str:
    """Formats monotonic elapsed seconds as crisp MM:SS or HH:MM:SS (>= 1 hour)."""
    val = _safe_float(elapsed_s, 0.0)
    total = max(0, int(math.floor(max(0.0, val))))
    hours, rem = divmod(total, 3600)
    mins, secs = divmod(rem, 60)
    if hours > 0:
        return f"{hours:02d}:{mins:02d}:{secs:02d}"
    return f"{mins:02d}:{secs:02d}"


def _clamp(value: float, low: float, high: float) -> float:
    if high < low:
        return low
    return max(low, min(high, value))


def _sample_win32_backdrop_luminance(
    points: list[tuple[int, int]],
    *,
    user32: Any = None,
    gdi32: Any = None,
) -> float | None:
    """Samples 5 desktop pixels via Win32 GetDC(0)+GetPixel (<0.5 ms, 0 screenshots, 0 disk/cloud)."""
    if not points:
        return None
    if user32 is None or gdi32 is None:
        if os.name != "nt" or os.environ.get("QT_QPA_PLATFORM") == "offscreen":
            return None
        try:
            user32 = user32 or ctypes.windll.user32
            gdi32 = gdi32 or ctypes.windll.gdi32
        except Exception:
            return None
    hdc = 0
    try:
        hdc = int(user32.GetDC(0) or 0)
        if hdc == 0:
            return None
        samples: list[float] = []
        for px, py in points:
            cref = int(gdi32.GetPixel(hdc, int(px), int(py)))
            if cref < 0 or cref == 0xFFFFFFFF:
                continue
            r = cref & 0xFF
            g = (cref >> 8) & 0xFF
            b = (cref >> 16) & 0xFF
            samples.append(0.299 * float(r) + 0.587 * float(g) + 0.114 * float(b))
        if not samples:
            return None
        samples.sort()
        return samples[len(samples) // 2]
    except Exception:
        return None
    finally:
        if hdc:
            try:
                user32.ReleaseDC(0, hdc)
            except Exception:
                pass


def _is_nova_window_title(title: str) -> bool:
    low = str(title or "").strip().lower()
    return bool(low) and ("nova" in low or "jarvis" in low or "skydive" in low)


def _parse_anchor_rect(raw: Any) -> dict[str, int] | None:
    if not isinstance(raw, dict):
        return None
    if "x" in raw and "y" in raw and ("w" in raw or "width" in raw) and ("h" in raw or "height" in raw):
        x = _safe_float(raw.get("x"), float("nan"))
        y = _safe_float(raw.get("y"), float("nan"))
        w = _safe_float(raw.get("w") if raw.get("w") is not None else raw.get("width"), float("nan"))
        h = _safe_float(raw.get("h") if raw.get("h") is not None else raw.get("height"), float("nan"))
    elif "left" in raw and "top" in raw:
        x = _safe_float(raw.get("left"), float("nan"))
        y = _safe_float(raw.get("top"), float("nan"))
        if raw.get("width") is not None and raw.get("height") is not None:
            w = _safe_float(raw.get("width"), float("nan"))
            h = _safe_float(raw.get("height"), float("nan"))
        elif raw.get("right") is not None and raw.get("bottom") is not None:
            w = _safe_float(raw.get("right"), float("nan")) - x
            h = _safe_float(raw.get("bottom"), float("nan")) - y
        else:
            return None
    else:
        return None
    if not (math.isfinite(x) and math.isfinite(y) and math.isfinite(w) and math.isfinite(h)):
        return None
    if w <= 0.0 or h <= 0.0:
        return None
    return {"x": int(round(x)), "y": int(round(y)), "w": int(round(w)), "h": int(round(h))}


def _parse_rect_any(raw: Any) -> dict[str, int] | None:
    """Parses dict rect ({x,y,w,h} / {left,top,right,bottom}) OR bbox [x1,y1,x2,y2]."""
    if isinstance(raw, dict):
        return _parse_anchor_rect(raw)
    if isinstance(raw, (list, tuple)) and len(raw) == 4:
        x1 = _safe_float(raw[0], float("nan"))
        y1 = _safe_float(raw[1], float("nan"))
        x2 = _safe_float(raw[2], float("nan"))
        y2 = _safe_float(raw[3], float("nan"))
        if not all(math.isfinite(v) for v in (x1, y1, x2, y2)):
            return None
        left, right = (x1, x2) if x1 <= x2 else (x2, x1)
        top, bottom = (y1, y2) if y1 <= y2 else (y2, y1)
        w = right - left
        h = bottom - top
        if w <= 0.0 or h <= 0.0:
            return None
        return {
            "x": int(round(left)),
            "y": int(round(top)),
            "w": int(round(w)),
            "h": int(round(h)),
        }
    return None


def _parse_monitor_bounds(raw: Any) -> dict[str, int] | None:
    if not isinstance(raw, dict):
        return None
    left_raw = raw.get("left") if raw.get("left") is not None else raw.get("x")
    top_raw = raw.get("top") if raw.get("top") is not None else raw.get("y")
    width_raw = raw.get("width") if raw.get("width") is not None else raw.get("w")
    height_raw = raw.get("height") if raw.get("height") is not None else raw.get("h")
    left = _safe_float(left_raw, float("nan"))
    top = _safe_float(top_raw, float("nan"))
    if width_raw is None and raw.get("right") is not None:
        width = _safe_float(raw.get("right"), float("nan")) - left
    else:
        width = _safe_float(width_raw, float("nan"))
    if height_raw is None and raw.get("bottom") is not None:
        height = _safe_float(raw.get("bottom"), float("nan")) - top
    else:
        height = _safe_float(height_raw, float("nan"))
    if not (math.isfinite(left) and math.isfinite(top) and math.isfinite(width) and math.isfinite(height)):
        return None
    if width <= 0.0 or height <= 0.0:
        return None
    return {
        "left": int(round(left)),
        "top": int(round(top)),
        "width": int(round(width)),
        "height": int(round(height)),
    }


class DoubleEscapeStopDetector:
    """Detects two Escape presses inside a short window without triple-firing."""

    def __init__(self, window_s: float = 0.45) -> None:
        win = _safe_float(window_s, 0.45)
        self.window_s = win if win >= 0.0 else 0.45
        self._last_escape_ts: float | None = None

    def reset(self) -> None:
        self._last_escape_ts = None

    def record_escape(self, now: float | None = None) -> bool:
        ts = time.monotonic() if now is None else _safe_float(now, float("nan"))
        if not math.isfinite(ts):
            return False
        if self._last_escape_ts is None:
            self._last_escape_ts = ts
            return False
        elapsed = ts - self._last_escape_ts
        if elapsed < 0.0:
            # Non-monotonic clock jump backwards: reset baseline instead of false trigger.
            self._last_escape_ts = ts
            return False
        if elapsed <= self.window_s:
            self._last_escape_ts = None
            return True
        self._last_escape_ts = ts
        return False

    def handle_escape_key(self, event_bus: Any = None, now: float | None = None) -> bool:
        triggered = self.record_escape(now=now)
        if triggered and event_bus is not None and hasattr(event_bus, "publish"):
            event_bus.publish("agent.safety_stop", {"source": "double_escape"})
        return triggered


class ScreenGuidanceOverlayWidget(QWidget):
    """Full-screen transparent, click-through Skydive ('Show Me') guidance overlay."""

    TICK_MS = 60
    DRAW_DURATION_S = 0.36
    MAX_ANNOTATIONS = 12
    DEFAULT_CIRCLE_RADIUS = 12.0
    OVAL_STROKE_WIDTH = 2.2
    DEFAULT_BOX_W = 140.0
    DEFAULT_BOX_H = 44.0
    _LOOP_PATH_CACHE: dict[tuple[Any, ...], QPainterPath] = {}
    _LOOP_PATH_CACHE_MAX = 128
    _ARROW_PATH_CACHE: dict[tuple[Any, ...], QPainterPath] = {}
    _ARROW_PATH_CACHE_MAX = 128
    _SURFACE_PIXMAP_CACHE: dict[tuple[Any, ...], tuple[QPixmap, float, float]] = {}
    _SURFACE_PIXMAP_CACHE_MAX = 96
    _PILL_METRICS_CACHE: dict[tuple[str, str, int], tuple[float, float, float]] = {}
    _PILL_METRICS_CACHE_MAX = 128
    _NOTE_METRICS_CACHE: dict[tuple[str, str, int, bool], tuple[float, float, float]] = {}
    _NOTE_METRICS_CACHE_MAX = 128
    _PANEL_METRICS_CACHE: dict[tuple[str, str, int, int], tuple[float, float, float]] = {}
    _PANEL_METRICS_CACHE_MAX = 128
    _TIMER_METRICS_CACHE: dict[tuple[str, str], tuple[float, float, float]] = {}
    _TIMER_METRICS_CACHE_MAX = 64
    _WALKTHROUGH_METRICS_CACHE: dict[tuple[str, str, int], tuple[float, float, float]] = {}
    _WALKTHROUGH_METRICS_CACHE_MAX = 128
    _CHECKLIST_METRICS_CACHE: dict[tuple[Any, ...], tuple[float, float, float, list[float]]] = {}
    _CHECKLIST_METRICS_CACHE_MAX = 128
    _SCOREBOARD_METRICS_CACHE: dict[tuple[Any, ...], tuple[float, float, float, list[tuple[float, float, float]]]] = {}
    _SCOREBOARD_METRICS_CACHE_MAX = 128
    _FONT_CACHE: dict[tuple[str, int, int], QFont] = {}
    _FONT_CACHE_MAX = 64
    _STRIKE_FONT_CACHE: dict[tuple[str, int, int], QFont] = {}
    _STRIKE_FONT_CACHE_MAX = 16
    _PILL_TITLE_FONT: QFont | None = None
    _PILL_NOTE_FONT: QFont | None = None
    _NOTE_BODY_FONT: QFont | None = None
    _ANNOTATION_FONT: QFont | None = None
    _NOTE_EYEBROW_FONT: QFont | None = None
    _TIMER_TIME_FONT: QFont | None = None
    _TIMER_LABEL_FONT: QFont | None = None
    NOTE_GAP_PX = 14.0
    PANEL_STACK_GAP_PX = _PANEL_STACK_GAP_PX
    PANEL_FONT_MIN = _PANEL_FONT_MIN
    PANEL_FONT_MAX = _PANEL_FONT_MAX
    PANEL_DEFAULT_FONT_SIZE = _PANEL_DEFAULT_FONT_SIZE
    STREAMING_CURSOR_DOT = "●"
    STREAMING_RING = "○"
    BACKDROP_LUMINANCE_THRESHOLD = _BACKDROP_LUMINANCE_THRESHOLD
    DEFAULT_TTL_SECONDS = DEFAULT_TTL_SECONDS
    ANCHOR_MOVE_TOLERANCE_PX = 12
    REQUIRED_WIN32_EX_STYLE = CLICK_THROUGH_WIN32_EX_STYLE

    _wake_signal = Signal()

    def __init__(
        self,
        runtime: Any,
        parent: QWidget | None = None,
        *,
        window_probe: Callable[[int | None], dict[str, Any] | None] | None = None,
        ignored_hwnds_provider: Callable[[], set[int]] | None = None,
        backdrop_luminance_probe: Callable[[], float | None] | None = None,
        temporal_scheduler: TemporalTickScheduler | None = None,
    ) -> None:
        super().__init__(parent)
        self.runtime = runtime
        if runtime is not None:
            try:
                runtime._guidance_overlay_active = True
            except Exception:
                pass
        self._q: queue.Queue[tuple[str, dict[str, Any]]] = queue.Queue()
        self._annotations: list[dict[str, Any]] = []
        self._goal = ""
        self._source_window_title = ""
        self._anchor_hwnd: int | None = None
        self._anchor_rect: dict[str, int] | None = None
        self._monitor_index: int | None = None
        self._monitor_bounds: dict[str, int] | None = None
        self._dpi_scale: float | None = None
        self._timing_ms: dict[str, Any] = {}
        self._last_clear_reason = ""
        self._last_render_ms = 0.0
        self._window_probe = window_probe
        self._ignored_hwnds: set[int] = set()
        self._ignored_hwnds_provider = ignored_hwnds_provider
        self._backdrop_luminance_probe = backdrop_luminance_probe
        self._note_adaptive_theme = "dark"
        self._last_note_rect = QRectF()
        self._last_note_display_text = ""
        self._last_note_streaming = False
        self._last_note_kind = "note"
        self._last_note_surface = "pill"
        self._backdrop_probe_accepts_rect = self._probe_accepts_rect(backdrop_luminance_probe)
        self._preferred_anchor_pos: tuple[int, int] | None = None
        self._preferred_anchor_monitor_bounds: dict[str, int] | None = None
        self._preferred_anchor_dpi_scale: float | None = None
        self._cursor_timer: dict[str, Any] | None = None
        self._last_timer_rect = QRectF()
        self._last_timer_close_rect = QRectF()
        self._named_panels: dict[str, dict[str, Any]] = {}
        self._panel_seq = 0
        self._last_panel_rects: dict[str, QRectF] = {}
        self._walkthrough_steps: list[dict[str, Any]] = []
        self._last_walkthrough_rects: list[dict[str, Any]] = []
        self._checklists: dict[str, dict[str, Any]] = {}
        self._checklist_seq = 0
        self._last_checklist_rects: dict[str, QRectF] = {}
        self._scoreboards: dict[str, dict[str, Any]] = {}
        self._scoreboard_seq = 0
        self._last_scoreboard_rects: dict[str, QRectF] = {}
        self._widget_layer_rev = 0
        self._wt_layer_cache: tuple[Any, ...] | None = None
        self._panel_layer_cache: tuple[Any, ...] | None = None
        self._cl_layer_cache: tuple[Any, ...] | None = None
        self._sb_layer_cache: tuple[Any, ...] | None = None
        self._timer_layer_cache: tuple[Any, ...] | None = None
        self._paused_suppressed = False
        self._phase = 0.0
        self._closed = False
        self._prev_left_down = False
        self._pressed_step: int | None = None
        self._hovered_step: int | None = None
        self._completed_hold_s = 0.65
        self._last_reposition_check_ts = 0.0
        self.temporal_scheduler = (
            temporal_scheduler
            if temporal_scheduler is not None
            else TemporalTickScheduler(interval_seconds=1.0)
        )
        self._temporal_callbacks: list[Callable[[int], Any]] = []
        self._last_temporal_tick: int | None = None

        self.setWindowTitle("Nova Agent — Guía visual")
        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.Tool
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.WindowTransparentForInput
            | Qt.WindowType.WindowDoesNotAcceptFocus
            | Qt.WindowType.NoDropShadowWindowHint
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)

        self._sync_screen_geometry()

        self._timer = QTimer(self)
        self._timer.setInterval(self.TICK_MS)
        self._timer.timeout.connect(self._tick)

        self._wake_signal.connect(self._on_wake, Qt.ConnectionType.QueuedConnection)
        self._guidance_sub_id: str | None = None
        self._floating_widget_sub_id: str | None = None
        self._stop_sub_id: str | None = None
        self._paused_sub_id: str | None = None
        self._voice_state_sub_id: str | None = None
        bus = getattr(runtime, "event_bus", None)
        if bus is not None and hasattr(bus, "subscribe"):
            self._guidance_sub_id = bus.subscribe("agent.guidance", self._on_bus_event)
            self._floating_widget_sub_id = bus.subscribe("agent.floating_widget", self._on_bus_event)
            self._stop_sub_id = bus.subscribe("agent.safety_stop", self._on_bus_event)
            self._paused_sub_id = bus.subscribe("agent.paused", self._on_bus_event)
            self._voice_state_sub_id = bus.subscribe("agent.voice_state", self._on_bus_event)

    # ------------------------------------------------------------------ properties & click-through
    @property
    def is_click_through(self) -> bool:
        flags = self.windowFlags()
        return bool(
            (flags & Qt.WindowType.WindowTransparentForInput)
            and (flags & Qt.WindowType.WindowDoesNotAcceptFocus)
            and self.testAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
            and self.testAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
            and self.focusPolicy() == Qt.FocusPolicy.NoFocus
        )

    @property
    def active_annotations_count(self) -> int:
        return len(self._annotations)

    @property
    def has_active_annotations(self) -> bool:
        return bool(self._annotations)

    @property
    def anchor_hwnd(self) -> int | None:
        return self._anchor_hwnd

    @property
    def anchor_rect(self) -> dict[str, int] | None:
        return dict(self._anchor_rect) if self._anchor_rect is not None else None

    @property
    def monitor_bounds(self) -> dict[str, int] | None:
        return dict(self._monitor_bounds) if self._monitor_bounds is not None else None

    @property
    def dpi_scale(self) -> float | None:
        return self._dpi_scale

    @property
    def last_clear_reason(self) -> str:
        return self._last_clear_reason

    @property
    def last_render_ms(self) -> float:
        return self._last_render_ms

    @property
    def note_adaptive_theme(self) -> str:
        if self._backdrop_luminance_probe is not None:
            return self._resolve_note_theme(None, refresh=True)
        return self._note_adaptive_theme

    @property
    def last_note_rect(self) -> QRectF:
        return QRectF(self._last_note_rect)

    @property
    def last_note_display_text(self) -> str:
        return self._last_note_display_text

    @property
    def last_note_streaming(self) -> bool:
        return self._last_note_streaming

    @property
    def last_note_kind(self) -> str:
        return self._last_note_kind

    @property
    def last_note_surface(self) -> str:
        return self._last_note_surface

    @property
    def preferred_anchor_pos(self) -> tuple[int, int] | None:
        return self._preferred_anchor_pos

    @property
    def has_active_floating_widgets(self) -> bool:
        return bool(
            (
                self._named_panels
                or self._walkthrough_steps
                or self._checklists
                or self._scoreboards
                or self._cursor_timer_active()
            )
            and not self._paused_suppressed
        )

    @property
    def last_timer_rect(self) -> QRectF:
        return QRectF(self._last_timer_rect)

    @property
    def last_timer_close_rect(self) -> QRectF:
        return QRectF(self._last_timer_close_rect)

    @property
    def last_panel_rects(self) -> dict[str, QRectF]:
        return {k: QRectF(v) for k, v in self._last_panel_rects.items()}

    @property
    def last_walkthrough_rects(self) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for entry in self._last_walkthrough_rects:
            out.append(
                {
                    "step_number": int(entry["step_number"]),
                    "label": str(entry.get("label") or ""),
                    "pill_rect": QRectF(entry["pill_rect"]),
                    "badge_rect": QRectF(entry["badge_rect"]),
                    "target_point": QPointF(entry["target_point"]),
                    "arrow_start": QPointF(entry["arrow_start"]),
                    "arrow_end": QPointF(entry["arrow_end"]),
                }
            )
        return out

    @property
    def last_checklist_rects(self) -> dict[str, QRectF]:
        return {k: QRectF(v) for k, v in self._last_checklist_rects.items()}

    @property
    def last_scoreboard_rects(self) -> dict[str, QRectF]:
        return {k: QRectF(v) for k, v in self._last_scoreboard_rects.items()}

    @property
    def last_temporal_tick(self) -> int | None:
        return self._last_temporal_tick

    def register_temporal_callback(self, callback: Callable[[int], Any]) -> None:
        """Registers a callback invoked with the tick index on each aligned temporal tick."""
        if self._closed or not callable(callback):
            return
        if callback not in self._temporal_callbacks:
            self._temporal_callbacks.append(callback)

    def unregister_temporal_callback(self, callback: Callable[[int], Any]) -> bool:
        """Removes a previously registered temporal callback."""
        try:
            self._temporal_callbacks.remove(callback)
            return True
        except ValueError:
            return False

    def advance_temporal_ticks(self, now: float | None = None) -> int | None:
        """Polls TemporalTickScheduler and executes registered callbacks once per aligned tick."""
        if self._closed:
            return None
        tick_index = self.temporal_scheduler.poll_due_tick(now=now)
        if tick_index is None:
            return None
        self._last_temporal_tick = tick_index
        for cb in tuple(self._temporal_callbacks):
            try:
                cb(tick_index)
            except Exception:
                pass
        return tick_index

    def _cursor_timer_active(self) -> bool:
        return isinstance(self._cursor_timer, dict) and bool(self._cursor_timer.get("active", False))

    def _has_any_visual_content(self) -> bool:
        if self._paused_suppressed:
            return False
        return bool(
            self._annotations
            or self._walkthrough_steps
            or self._checklists
            or self._scoreboards
            or self._named_panels
            or self._cursor_timer_active()
        )

    def _get_cursor_pos(self) -> tuple[int, int]:
        """Returns current cursor (x, y); delegates to module-level patchable _get_cursor_pos()."""
        return _get_cursor_pos()

    @staticmethod
    def format_timer_elapsed(elapsed_s: float) -> str:
        return _format_stopwatch_elapsed(elapsed_s)

    @staticmethod
    def _probe_accepts_rect(probe: Callable[..., float | None] | None) -> bool:
        if probe is None:
            return False
        try:
            sig = inspect.signature(probe)
            params = list(sig.parameters.values())
            if not params:
                return False
            return any(
                param.kind in (
                    inspect.Parameter.POSITIONAL_ONLY,
                    inspect.Parameter.POSITIONAL_OR_KEYWORD,
                    inspect.Parameter.VAR_POSITIONAL,
                )
                for param in params
            )
        except (TypeError, ValueError):
            return False

    @staticmethod
    def _resolve_size_delta(raw_delta: Any = None, raw_action: Any = None) -> float | None:
        if raw_delta is not None and not isinstance(raw_delta, str):
            val = _safe_float(raw_delta, float("nan"))
            return val if math.isfinite(val) else None
        token = str(raw_delta if isinstance(raw_delta, str) else (raw_action or "")).strip().lower()
        if not token:
            return None
        try:
            val = float(token)
            if math.isfinite(val):
                return val
        except ValueError:
            pass
        if token in (
            "way_larger", "way_bigger", "much_larger", "much_bigger", "huge",
            "enorme", "gigante", "bien_grande", "bien grande", "mucho mas grande", "mucho más grande",
        ):
            return 14.0
        if token in ("larger", "bigger", "grande", "increase", "up", "mas grande", "más grande"):
            return 4.0
        if token in ("way_smaller", "much_smaller", "tiny", "diminuto", "mucho mas pequeno", "mucho más pequeño"):
            return -10.0
        if token in ("smaller", "pequeno", "pequeño", "decrease", "down", "mas pequeno", "más pequeño"):
            return -3.0
        return None

    @staticmethod
    def _panel_raw_body(panel: dict[str, Any]) -> str:
        return str(panel.get("text") if panel.get("text") is not None else "").strip()[:400]

    def panel_display_text(self, panel: dict[str, Any]) -> str:
        body = self._panel_raw_body(panel)
        if bool(panel.get("streaming", False)):
            return f"{body} {self.STREAMING_CURSOR_DOT}" if body else self.STREAMING_RING
        return body

    def floating_panels_snapshot(self) -> dict[str, dict[str, Any]]:
        out: dict[str, dict[str, Any]] = {}
        for pid, panel in self._named_panels.items():
            snap = dict(panel)
            snap["display_text"] = self.panel_display_text(panel)
            out[pid] = snap
        return out

    def _note_raw_body(self, ann: dict[str, Any]) -> str:
        raw = ann.get("text")
        if raw is None:
            raw = ann.get("note") or ann.get("label") or ""
        body = str(raw).strip()[:220]
        if not body and not bool(ann.get("streaming", False)) and not ann.get("note_id"):
            body = str(ann.get("note") or ann.get("label") or self._goal or "Nota").strip()[:220]
        return body

    def note_display_text(self, ann: dict[str, Any]) -> str:
        body_text = self._note_raw_body(ann)
        if bool(ann.get("streaming", False)):
            return f"{body_text} {self.STREAMING_CURSOR_DOT}" if body_text else self.STREAMING_RING
        return body_text

    def _invalidate_widget_layer_caches(self) -> None:
        self._widget_layer_rev += 1
        self._wt_layer_cache = None
        self._panel_layer_cache = None
        self._cl_layer_cache = None
        self._sb_layer_cache = None
        self._timer_layer_cache = None

    def set_backdrop_luminance_probe(self, probe: Callable[..., float | None] | None) -> None:
        self._backdrop_luminance_probe = probe
        self._backdrop_probe_accepts_rect = self._probe_accepts_rect(probe)
        self._invalidate_widget_layer_caches()
        for ann in self._annotations:
            if ann.get("kind") == "note":
                ann["resolved_theme"] = None
        if isinstance(self._cursor_timer, dict):
            self._cursor_timer["resolved_theme"] = None
        for panel in self._named_panels.values():
            panel["resolved_theme"] = None
        for step in self._walkthrough_steps:
            step["resolved_theme"] = None
        for card in self._checklists.values():
            card["resolved_theme"] = None
        for board in self._scoreboards.values():
            board["resolved_theme"] = None

    def _sample_note_backdrop_luminance(self, ann: dict[str, Any] | None = None) -> float | None:
        if isinstance(ann, dict) and ann.get("backdrop_luminance") is not None:
            val = _safe_float(ann.get("backdrop_luminance"), float("nan"))
            if math.isfinite(val):
                return _clamp(val, 0.0, 255.0)
        layout_rect = ann.get("layout_rect") if isinstance(ann, dict) else None
        has_layout = isinstance(layout_rect, QRectF) and not layout_rect.isEmpty()
        if self._backdrop_luminance_probe is not None:
            try:
                if self._backdrop_probe_accepts_rect:
                    raw = self._backdrop_luminance_probe(QRectF(layout_rect) if has_layout else None)
                else:
                    raw = self._backdrop_luminance_probe()
            except Exception:
                return None
            if raw is None:
                return None
            val = _safe_float(raw, float("nan"))
            return _clamp(val, 0.0, 255.0) if math.isfinite(val) else None
        if os.name != "nt" or os.environ.get("QT_QPA_PLATFORM") == "offscreen":
            return None
        if has_layout:
            scale = _safe_float(self._dpi_scale, self._get_dpr())
            origin_left = float(self._monitor_bounds["left"]) if self._monitor_bounds else float(self.x()) * scale
            origin_top = float(self._monitor_bounds["top"]) if self._monitor_bounds else float(self.y()) * scale
            l_px = origin_left + layout_rect.left() * scale
            t_px = origin_top + layout_rect.top() * scale
            r_px = origin_left + layout_rect.right() * scale
            b_px = origin_top + layout_rect.bottom() * scale
            inset_x = min(12.0 * scale, max(2.0, (r_px - l_px) * 0.2))
            inset_y = min(8.0 * scale, max(2.0, (b_px - t_px) * 0.25))
            pts = [
                (int(round((l_px + r_px) * 0.5)), int(round((t_px + b_px) * 0.5))),
                (int(round(l_px + inset_x)), int(round(t_px + inset_y))),
                (int(round(r_px - inset_x)), int(round(t_px + inset_y))),
                (int(round(l_px + inset_x)), int(round(b_px - inset_y))),
                (int(round(r_px - inset_x)), int(round(b_px - inset_y))),
            ]
            return _sample_win32_backdrop_luminance(pts)
        if isinstance(ann, dict):
            px = int(round(_safe_float(ann.get("x"), 960.0)))
            py = int(round(_safe_float(ann.get("y"), 280.0)))
        else:
            px, py = 960, 280
        pts = [
            (px, py),
            (px - 80, py - 18),
            (px + 80, py - 18),
            (px - 80, py + 18),
            (px + 80, py + 18),
        ]
        return _sample_win32_backdrop_luminance(pts)

    def _resolve_note_theme(self, ann: dict[str, Any] | None, *, refresh: bool = False) -> str:
        """Bright backdrop (>=140) -> crisp dark box (#0f172a); dark backdrop (<140) -> crisp white box (#ffffff)."""
        if isinstance(ann, dict):
            explicit = str(ann.get("contrast_theme") or "").strip().lower()
            if explicit in ("dark", "light"):
                ann["resolved_theme"] = explicit
                self._note_adaptive_theme = explicit
                return explicit
            if (
                not refresh
                and self._backdrop_luminance_probe is None
                and ann.get("resolved_theme") in ("dark", "light")
            ):
                theme = str(ann["resolved_theme"])
                self._note_adaptive_theme = theme
                return theme
        lum = self._sample_note_backdrop_luminance(ann)
        if lum is not None:
            theme = "dark" if lum >= self.BACKDROP_LUMINANCE_THRESHOLD else "light"
        else:
            theme = "dark"
        if isinstance(ann, dict):
            ann["resolved_theme"] = theme
        self._note_adaptive_theme = theme
        return theme

    def set_window_probe(
        self,
        probe: Callable[[int | None], dict[str, Any] | None] | None,
    ) -> None:
        self._window_probe = probe

    def set_ignored_hwnds(self, hwnds: Iterable[int]) -> None:
        cleaned: set[int] = set()
        for h in hwnds:
            try:
                val = int(h)
            except (TypeError, ValueError):
                continue
            if val > 0:
                cleaned.add(val)
        self._ignored_hwnds = cleaned

    def register_ignored_hwnd(self, hwnd: int) -> None:
        try:
            val = int(hwnd)
        except (TypeError, ValueError):
            return
        if val > 0:
            self._ignored_hwnds.add(val)

    def _collect_ignored_hwnds(self) -> set[int]:
        out = set(self._ignored_hwnds)
        if self._ignored_hwnds_provider is not None:
            try:
                for h in self._ignored_hwnds_provider() or ():
                    val = int(h)
                    if val > 0:
                        out.add(val)
            except Exception:
                pass
        try:
            own_id = int(self.internalWinId())
            if own_id > 0:
                out.add(own_id)
        except Exception:
            pass
        return out

    def set_interactive(self, enabled: bool) -> bool:
        """Enforces strictly non-blocking click-through regardless of hover tracking."""
        _ = enabled
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        return False

    def _apply_win32_click_through(
        self,
        *,
        user32: Any = None,
        hwnd_override: int | None = None,
    ) -> int | None:
        """Applies WS_EX_TRANSPARENT | WS_EX_LAYERED | WS_EX_NOACTIVATE on Windows."""
        if user32 is None:
            if os.name != "nt" or os.environ.get("QT_QPA_PLATFORM") == "offscreen":
                return None
            try:
                user32 = ctypes.windll.user32
            except Exception:
                return None
        try:
            hwnd = int(hwnd_override) if hwnd_override is not None else int(self.winId())
        except Exception:
            return None
        if hwnd <= 0:
            return None
        try:
            get_fn = getattr(user32, "GetWindowLongPtrW", None) or getattr(user32, "GetWindowLongW", None)
            set_fn = getattr(user32, "SetWindowLongPtrW", None) or getattr(user32, "SetWindowLongW", None)
            if get_fn is None or set_fn is None:
                return None
            cur_style = int(get_fn(hwnd, GWL_EXSTYLE))
            desired = cur_style | CLICK_THROUGH_WIN32_EX_STYLE | WS_EX_TOOLWINDOW
            if desired != cur_style:
                set_fn(hwnd, GWL_EXSTYLE, desired)
                set_pos_fn = getattr(user32, "SetWindowPos", None)
                if callable(set_pos_fn):
                    # SWP_NOSIZE(1) | SWP_NOMOVE(2) | SWP_NOZORDER(4) | SWP_NOACTIVATE(0x10) | SWP_FRAMECHANGED(0x20)
                    set_pos_fn(hwnd, 0, 0, 0, 0, 0, 0x0001 | 0x0002 | 0x0004 | 0x0010 | 0x0020)
            return desired
        except Exception:
            return None

    # ------------------------------------------------------------------ DPI & geometry
    @staticmethod
    def _valid_dpr(raw: Any) -> float:
        dpr = _safe_float(raw, 1.0)
        return dpr if math.isfinite(dpr) and dpr >= 1.0 else 1.0

    @staticmethod
    def _optional_dpi_scale(raw: Any) -> float | None:
        if raw is None:
            return None
        val = _safe_float(raw, float("nan"))
        return val if math.isfinite(val) and val >= 1.0 else None

    def _get_dpr(self) -> float:
        screen = QGuiApplication.primaryScreen()
        return self._valid_dpr(screen.devicePixelRatio() if screen is not None else 1.0)

    def _dpr_for_point(self, x: float, y: float, *, logical: bool = False) -> float:
        screens = QGuiApplication.screens() if hasattr(QGuiApplication, "screens") else []
        if len(screens) <= 1:
            return self._get_dpr()
        fx = _safe_float(x, 0.0)
        fy = _safe_float(y, 0.0)
        for scr in screens:
            if scr is None:
                continue
            geo = scr.geometry() if hasattr(scr, "geometry") else None
            if geo is None or not geo.isValid():
                continue
            dpr = self._valid_dpr(scr.devicePixelRatio() if hasattr(scr, "devicePixelRatio") else 1.0)
            if logical:
                x0, y0 = float(geo.left()), float(geo.top())
                x1, y1 = x0 + float(geo.width()), y0 + float(geo.height())
            else:
                x0, y0 = float(geo.left()) * dpr, float(geo.top()) * dpr
                x1, y1 = x0 + float(geo.width()) * dpr, y0 + float(geo.height()) * dpr
            if x0 <= fx < x1 and y0 <= fy < y1:
                return dpr
        if not logical:
            for scr in screens:
                if scr is None:
                    continue
                geo = scr.geometry() if hasattr(scr, "geometry") else None
                if geo is None or not geo.isValid():
                    continue
                x0, y0 = float(geo.left()), float(geo.top())
                if x0 <= fx < x0 + float(geo.width()) and y0 <= fy < y0 + float(geo.height()):
                    return self._valid_dpr(scr.devicePixelRatio() if hasattr(scr, "devicePixelRatio") else 1.0)
        return self._get_dpr()

    def physical_to_logical(
        self,
        x: float,
        y: float,
        width: float = 0.0,
        height: float = 0.0,
        *,
        dpr: float | None = None,
        monitor_bounds: dict[str, Any] | None = None,
    ) -> tuple[float, float, float, float]:
        if (
            isinstance(monitor_bounds, dict)
            and type(monitor_bounds.get("left")) is int
            and type(monitor_bounds.get("top")) is int
        ):
            mb: dict[str, int] | None = monitor_bounds
        elif monitor_bounds is not None:
            mb = _parse_monitor_bounds(monitor_bounds)
        else:
            mb = None
        if dpr is not None:
            scale = max(1.0, _safe_float(dpr, 1.0))
        elif self._dpi_scale is not None:
            scale = self._dpi_scale
        else:
            scale = self._dpr_for_point(x, y)
        if mb is not None:
            return (
                (float(x) - float(mb["left"])) / scale,
                (float(y) - float(mb["top"])) / scale,
                max(0.0, float(width)) / scale,
                max(0.0, float(height)) / scale,
            )
        return (float(x) / scale, float(y) / scale, max(0.0, float(width)) / scale, max(0.0, float(height)) / scale)

    def _find_matching_screen(
        self,
        mb: dict[str, int],
        *,
        monitor_index: int | None,
        scale: float | None,
    ) -> Any | None:
        screens = QGuiApplication.screens() if hasattr(QGuiApplication, "screens") else []
        if not screens:
            return None
        eff_scale = scale if scale is not None else 1.0
        exp_log_w = int(round(float(mb["width"]) / eff_scale))
        exp_log_h = int(round(float(mb["height"]) / eff_scale))

        def _screen_matches_bounds(scr: Any) -> bool:
            if scr is None or not hasattr(scr, "geometry"):
                return False
            g = scr.geometry()
            if g is None or not g.isValid():
                return False
            scr_dpr = self._valid_dpr(scr.devicePixelRatio() if hasattr(scr, "devicePixelRatio") else 1.0)
            use_scale = scale if scale is not None else scr_dpr
            phys_left = int(round(float(g.left()) * use_scale))
            phys_top = int(round(float(g.top()) * use_scale))
            phys_w = int(round(float(g.width()) * use_scale))
            phys_h = int(round(float(g.height()) * use_scale))
            if (
                abs(phys_left - mb["left"]) <= 4
                and abs(phys_top - mb["top"]) <= 4
                and abs(phys_w - mb["width"]) <= 4
                and abs(phys_h - mb["height"]) <= 4
            ):
                return True
            cand_w = int(round(float(mb["width"]) / use_scale))
            cand_h = int(round(float(mb["height"]) / use_scale))
            return (
                abs(g.left() - mb["left"]) <= 4
                and abs(g.top() - mb["top"]) <= 4
                and abs(g.width() - cand_w) <= 4
                and abs(g.height() - cand_h) <= 4
            )

        if monitor_index is not None:
            for idx in (monitor_index, monitor_index - 1):
                if 0 <= idx < len(screens) and _screen_matches_bounds(screens[idx]):
                    return screens[idx]

        for scr in screens:
            if _screen_matches_bounds(scr):
                return scr
        _ = (exp_log_w, exp_log_h)
        return None

    def _compute_target_monitor_geometry(self) -> QRect | None:
        mb = self._monitor_bounds
        if mb is None:
            return None
        matched = self._find_matching_screen(
            mb,
            monitor_index=self._monitor_index,
            scale=self._dpi_scale,
        )
        if matched is not None:
            g = matched.geometry()
            if g is not None and g.isValid() and g.width() > 0 and g.height() > 0:
                if self._dpi_scale is None and hasattr(matched, "devicePixelRatio"):
                    self._dpi_scale = self._valid_dpr(matched.devicePixelRatio())
                return QRect(g)
        scale = self._dpi_scale if self._dpi_scale is not None else self._get_dpr()
        log_left = int(round(float(mb["left"]) / scale))
        log_top = int(round(float(mb["top"]) / scale))
        log_w = max(1, int(round(float(mb["width"]) / scale)))
        log_h = max(1, int(round(float(mb["height"]) / scale)))
        return QRect(log_left, log_top, log_w, log_h)

    def _sync_screen_geometry(self) -> None:
        self._invalidate_widget_layer_caches()
        target_geo = self._compute_target_monitor_geometry()
        if target_geo is not None and target_geo.isValid() and target_geo.width() > 0 and target_geo.height() > 0:
            self.setGeometry(target_geo)
            return
        screens = QGuiApplication.screens() if hasattr(QGuiApplication, "screens") else []
        screen = QGuiApplication.primaryScreen()
        if len(screens) > 1:
            if screen is not None and hasattr(screen, "virtualGeometry"):
                vgeo = screen.virtualGeometry()
                if vgeo is not None and vgeo.isValid() and vgeo.width() > 0 and vgeo.height() > 0:
                    self.setGeometry(vgeo)
                    return
            union_geo: QRect | None = None
            for scr in screens:
                if scr is None or not hasattr(scr, "geometry"):
                    continue
                g = scr.geometry()
                if g is not None and g.isValid() and g.width() > 0 and g.height() > 0:
                    union_geo = g if union_geo is None else union_geo.united(g)
            if union_geo is not None and union_geo.isValid():
                self.setGeometry(union_geo)
                return
        if screen is not None:
            geo = screen.geometry()
            if geo is not None and geo.isValid() and geo.width() > 0 and geo.height() > 0:
                self.setGeometry(geo)
                return
        self.resize(1280, 720)

    # ------------------------------------------------------------------ event bus plumbing
    def _on_bus_event(self, topic: str, payload: dict[str, Any]) -> None:
        if self._closed:
            return
        safe_payload = dict(payload) if isinstance(payload, dict) else {}
        if topic in ("agent.guidance", "agent.floating_widget") and safe_payload.get("source") == "guidance_overlay":
            return
        # Keep cancellation state in the private Qt queue, never in logs or IPC.
        safe_payload["_origin_turn"] = current_turn()
        self._q.put((str(topic), safe_payload))
        try:
            self._wake_signal.emit()
        except RuntimeError:
            pass

    def _on_wake(self) -> None:
        if not self._closed:
            self.process_pending_events()

    def _normalize_annotation(
        self,
        item: dict[str, Any],
        *,
        index: int,
        default_ttl: float,
        now: float,
        monitor_bounds: dict[str, int] | None = None,
        dpi_scale: float | None = None,
        anchor_rect: dict[str, int] | None = None,
        localization_source: str = "",
        is_live_reply: bool = False,
        synthetic_clock: bool = False,
    ) -> dict[str, Any] | None:
        if not isinstance(item, dict):
            return None
        raw_shape = str(item.get("shape") or "").strip().lower()
        raw_item_kind = str(item.get("kind") or "").strip().lower()
        raw_kind = raw_shape or raw_item_kind or "circle"
        kind = _KIND_ALIASES.get(raw_kind, raw_kind)
        if kind not in _VALID_KINDS:
            kind = "circle"
        raw_note_kind = str(
            item.get("note_kind")
            or (raw_item_kind if raw_item_kind in _VALID_NOTE_KINDS else "")
        ).strip().lower()
        note_kind = raw_note_kind if raw_note_kind in _VALID_NOTE_KINDS else "note"
        raw_placement = str(item.get("placement") or "").strip().lower()
        placement = raw_placement if raw_placement in _VALID_NOTE_PLACEMENTS else "auto"
        streaming = bool(item.get("streaming", False))

        mb = monitor_bounds if monitor_bounds is not None else (
            _parse_monitor_bounds(item.get("monitor_bounds")) or self._monitor_bounds
        )
        item_scale = self._optional_dpi_scale(item.get("dpi_scale"))
        eff_scale = (
            dpi_scale
            if dpi_scale is not None
            else (item_scale if item_scale is not None else (self._dpi_scale if self._dpi_scale is not None else self._get_dpr()))
        )
        ref_left = float(mb["left"]) if mb is not None else 0.0
        ref_top = float(mb["top"]) if mb is not None else 0.0
        ref_w = float(mb["width"]) if mb is not None else float(max(1, self.width())) * eff_scale
        ref_h = float(mb["height"]) if mb is not None else float(max(1, self.height())) * eff_scale

        coord_space = str(item.get("coord_space") or "").strip().lower()
        item_avoid_rect = _parse_rect_any(item.get("avoid_rect"))
        item_anchor_rect = _parse_rect_any(item.get("anchor_rect"))
        if coord_space == "logical":
            if item_avoid_rect is not None:
                item_avoid_rect = {
                    "x": int(round(ref_left + float(item_avoid_rect["x"]) * eff_scale)),
                    "y": int(round(ref_top + float(item_avoid_rect["y"]) * eff_scale)),
                    "w": max(1, int(round(float(item_avoid_rect["w"]) * eff_scale))),
                    "h": max(1, int(round(float(item_avoid_rect["h"]) * eff_scale))),
                }
            if item_anchor_rect is not None:
                item_anchor_rect = {
                    "x": int(round(ref_left + float(item_anchor_rect["x"]) * eff_scale)),
                    "y": int(round(ref_top + float(item_anchor_rect["y"]) * eff_scale)),
                    "w": max(1, int(round(float(item_anchor_rect["w"]) * eff_scale))),
                    "h": max(1, int(round(float(item_anchor_rect["h"]) * eff_scale))),
                }

        raw_x = item.get("x") if item.get("x") is not None else item.get("px")
        raw_y = item.get("y") if item.get("y") is not None else item.get("py")
        has_explicit_coords = bool(raw_x is not None and raw_y is not None)
        raw_w = item.get("width") if item.get("width") is not None else item.get("w")
        raw_h = item.get("height") if item.get("height") is not None else item.get("h")
        raw_tx = (
            item.get("target_x")
            if item.get("target_x") is not None
            else (item.get("tx") if item.get("tx") is not None else item.get("to_x"))
        )
        raw_ty = (
            item.get("target_y")
            if item.get("target_y") is not None
            else (item.get("ty") if item.get("ty") is not None else item.get("to_y"))
        )
        target_x_val: float | None = None
        target_y_val: float | None = None
        if raw_tx is not None and raw_ty is not None:
            tx_f = _safe_float(raw_tx, float("nan"))
            ty_f = _safe_float(raw_ty, float("nan"))
            if math.isfinite(tx_f) and math.isfinite(ty_f):
                if coord_space == "logical":
                    tx_f = ref_left + tx_f * eff_scale
                    ty_f = ref_top + ty_f * eff_scale
                target_x_val = tx_f
                target_y_val = ty_f
        elif item.get("target_x_norm") is not None and item.get("target_y_norm") is not None:
            txn = _safe_float(item.get("target_x_norm"), float("nan"))
            tyn = _safe_float(item.get("target_y_norm"), float("nan"))
            if math.isfinite(txn) and math.isfinite(tyn):
                t_div = 1000.0 if (coord_space == "norm_1000" or abs(txn) > 1.0 or abs(tyn) > 1.0) else 1.0
                target_x_val = ref_left + _clamp(txn / t_div, 0.0, 1.0) * ref_w
                target_y_val = ref_top + _clamp(tyn / t_div, 0.0, 1.0) * ref_h
        if raw_x is None and target_x_val is not None:
            raw_x = target_x_val
        if raw_y is None and target_y_val is not None:
            raw_y = target_y_val

        if (
            (raw_x is None or raw_y is None or raw_w is None or raw_h is None)
            and isinstance(item.get("bbox"), (list, tuple))
            and len(item["bbox"]) == 4
        ):
            bx1 = _safe_float(item["bbox"][0], float("nan"))
            by1 = _safe_float(item["bbox"][1], float("nan"))
            bx2 = _safe_float(item["bbox"][2], float("nan"))
            by2 = _safe_float(item["bbox"][3], float("nan"))
            if all(math.isfinite(v) for v in (bx1, by1, bx2, by2)):
                if raw_x is None:
                    raw_x = (bx1 + bx2) * 0.5
                if raw_y is None:
                    raw_y = (by1 + by2) * 0.5
                if raw_w is None:
                    raw_w = abs(bx2 - bx1)
                if raw_h is None:
                    raw_h = abs(by2 - by1)

        if (
            (raw_x is None or raw_y is None or raw_w is None or raw_h is None)
            and isinstance(item.get("rect"), dict)
        ):
            parsed_rect = _parse_anchor_rect(item["rect"])
            if parsed_rect is not None:
                if raw_x is None:
                    raw_x = float(parsed_rect["x"]) + float(parsed_rect["w"]) * 0.5
                if raw_y is None:
                    raw_y = float(parsed_rect["y"]) + float(parsed_rect["h"]) * 0.5
                if raw_w is None:
                    raw_w = float(parsed_rect["w"])
                if raw_h is None:
                    raw_h = float(parsed_rect["h"])

        if raw_w is None and raw_h is None:
            raw_r = item.get("radius") if item.get("radius") is not None else item.get("r")
            if raw_r is not None:
                r_val = _safe_float(raw_r, float("nan"))
                if math.isfinite(r_val) and r_val > 0.0:
                    raw_w = r_val * 2.0
                    raw_h = r_val * 2.0

        use_preferred_zone = bool(item.get("use_preferred_zone", False))
        is_1000_hint = coord_space == "norm_1000"
        if (
            kind == "note"
            and use_preferred_zone
            and self._preferred_anchor_pos is not None
            and raw_x is None
            and raw_y is None
        ):
            raw_x = float(self._preferred_anchor_pos[0])
            raw_y = float(self._preferred_anchor_pos[1])
        if raw_x is None or raw_y is None:
            # Support normalized coordinates in BOTH 0..1 and 0..1000 grids relative to target monitor.
            x_norm = _safe_float(item.get("x_norm"), float("nan"))
            y_norm = _safe_float(item.get("y_norm"), float("nan"))
            if math.isfinite(x_norm) and math.isfinite(y_norm):
                is_1000 = is_1000_hint or abs(x_norm) > 1.0 or abs(y_norm) > 1.0
                is_1000_hint = is_1000
                div = 1000.0 if is_1000 else 1.0
                fx = _clamp(x_norm / div, 0.0, 1.0)
                fy = _clamp(y_norm / div, 0.0, 1.0)
                raw_x = ref_left + fx * ref_w
                raw_y = ref_top + fy * ref_h
            elif kind == "note":
                ref_box = (
                    item_avoid_rect
                    or item_anchor_rect
                    or (anchor_rect if placement in ("below_anchor", "above_anchor") else None)
                )
                if ref_box is not None:
                    raw_x = float(ref_box["x"]) + float(ref_box["w"]) * 0.5
                    raw_y = float(ref_box["y"]) + float(ref_box["h"]) * 0.5
                elif self._preferred_anchor_pos is not None:
                    raw_x = float(self._preferred_anchor_pos[0])
                    raw_y = float(self._preferred_anchor_pos[1])
                    use_preferred_zone = True
                else:
                    if placement == "auto" and note_kind == "note" and not streaming:
                        placement = "clear_space"
                    raw_x = ref_left + ref_w * 0.5
                    raw_y = ref_top + ref_h * 0.25
            else:
                return None

        if raw_w is None and item.get("w_norm") is not None:
            wn = _safe_float(item.get("w_norm"), float("nan"))
            if math.isfinite(wn) and wn >= 0.0:
                w_div = 1000.0 if (is_1000_hint or wn > 1.0) else 1.0
                raw_w = _clamp(wn / w_div, 0.0, 1.0) * ref_w
        if raw_h is None and item.get("h_norm") is not None:
            hn = _safe_float(item.get("h_norm"), float("nan"))
            if math.isfinite(hn) and hn >= 0.0:
                h_div = 1000.0 if (is_1000_hint or hn > 1.0) else 1.0
                raw_h = _clamp(hn / h_div, 0.0, 1.0) * ref_h

        x = _safe_float(raw_x, float("nan"))
        y = _safe_float(raw_y, float("nan"))
        if not (math.isfinite(x) and math.isfinite(y)):
            return None

        width = max(0.0, _safe_float(raw_w, 0.0))
        height = max(0.0, _safe_float(raw_h, 0.0))
        if coord_space == "logical" and (item.get("x") is not None or item.get("px") is not None):
            x = ref_left + x * eff_scale
            y = ref_top + y * eff_scale
            width *= eff_scale
            height *= eff_scale

        label = str(item.get("label") or "").strip()[:80]
        raw_text_val = item.get("text")
        if raw_text_val is not None:
            raw_text = str(raw_text_val).strip()[:220]
        elif streaming and item.get("note_id"):
            raw_text = ""
        else:
            raw_text = ""
        note = str(item.get("note") or raw_text or "").strip()[:220]
        if kind == "note":
            if not raw_text and not (streaming and item.get("note_id")):
                raw_text = note or label
            if not label and raw_text:
                label = raw_text[:80]
        explicit_step_num: int | None = None
        if item.get("step_number") is not None:
            try:
                parsed_step = int(item.get("step_number"))
            except (TypeError, ValueError):
                parsed_step = 0
            if parsed_step > 0:
                explicit_step_num = parsed_step
                step_num = parsed_step
            else:
                step_num = index + 1
        else:
            step_num = index + 1

        col_hex = _safe_color(item.get("color")).name()
        ttl_raw = item.get("ttl_seconds")
        ttl_s = default_ttl if ttl_raw is None else _safe_float(ttl_raw, default_ttl)
        ttl_s = _clamp(ttl_s, 0.01, 300.0)
        conf_val = _safe_float(item.get("confidence"), float("nan"))
        loc_src = str(item.get("localization_source") or localization_source or "").strip()[:48]
        raw_contrast = str(item.get("contrast_theme") or "").strip().lower()
        contrast_theme = raw_contrast if raw_contrast in ("dark", "light") else ""
        raw_bl = item.get("backdrop_luminance")
        bl_val = _safe_float(raw_bl, float("nan")) if raw_bl is not None else float("nan")
        note_id = str(item.get("note_id") or item.get("id") or "").strip()[:48]
        is_live_reply_val = bool(
            is_live_reply
            or item.get("is_live_reply")
            or loc_src == "skydive_live_reply"
            or note_id.startswith("skydive_reply_")
        )
        is_direct_note = bool(
            item.get("direct_note", False)
            or loc_src in ("direct_screen_note", "skydive_live_reply")
            or is_live_reply_val
            or (kind == "note" and note_kind in ("handoff", "confirm", "reply"))
        )
        raw_surface = str(item.get("surface") or "").strip().lower()
        surface = raw_surface if raw_surface in _VALID_NOTE_SURFACES else "auto"
        raw_side = str(item.get("anchor_side") or "").strip().lower()
        anchor_side = raw_side if raw_side in _VALID_ANCHOR_SIDES else ""
        raw_title = str(item.get("title") or "").strip()[:60]
        raw_source_label = str(item.get("source_label") or "").strip()[:48]
        caption_mode = bool(item.get("caption_mode", False))
        raw_bg_str = str(item.get("bg_color") if item.get("bg_color") is not None else (item.get("background_color") or "")).strip()
        bg_col_obj = _resolve_optional_color(raw_bg_str) if raw_bg_str else None
        raw_fg_str = str(item.get("text_color") if item.get("text_color") is not None else (item.get("fg_color") or "")).strip()
        fg_col_obj = _resolve_optional_color(raw_fg_str) if raw_fg_str else None
        raw_fs = item.get("font_size")
        eff_fs: int | None = None
        if raw_fs is not None:
            eff_fs = self._clamp_panel_font_size(raw_fs, 13)
        prefer_bare = bool(item.get("prefer_bare", False))
        keep_visible = bool(item.get("keep_visible", False))
        raw_anchor_mode = str(item.get("anchor_mode") or "").strip().lower()
        if raw_anchor_mode not in ("top_left", "center_x"):
            raw_anchor_mode = "center_x" if anchor_side == "center" else "top_left"

        auto_note = (
            kind == "note" and note_kind == "note" and placement in ("clear_space", "auto")
            and not use_preferred_zone and not item_avoid_rect and not item_anchor_rect
            and (
                placement == "clear_space"
                or bool(note_id)
                or loc_src == "skydive_live_reply"
                or is_live_reply_val
                or raw_bg_str
                or raw_fg_str
                or raw_surface in ("pill", "bare", "bubbles")
            )
        )
        if keep_visible:
            expires_at = math.inf
        elif streaming:
            expires_at = now + max(15.0, ttl_s)
        else:
            expires_at = now + ttl_s
        return {
            "kind": kind,
            "shape": kind,
            "auto_note": auto_note,
            "note_id": note_id,
            "note_kind": note_kind,
            "placement": placement,
            "streaming": streaming,
            "surface": surface,
            "prefer_bare": prefer_bare,
            "anchor_side": anchor_side,
            "anchor_mode": raw_anchor_mode,
            "bg_color": bg_col_obj.name() if bg_col_obj is not None else None,
            "text_color": fg_col_obj.name() if fg_col_obj is not None else None,
            "font_size": eff_fs,
            "title": raw_title,
            "source_label": raw_source_label,
            "caption_mode": caption_mode,
            "keep_visible": keep_visible,
            "is_live_reply": is_live_reply_val,
            "show_connector": bool(item.get("show_connector", False)),
            "prefer_near": item.get("prefer_near"),
            "explicit_coords": has_explicit_coords,
            "avoid_rect": item_avoid_rect,
            "anchor_rect": item_anchor_rect,
            "x": x,
            "y": y,
            "target_x": target_x_val,
            "target_y": target_y_val,
            "width": width,
            "height": height,
            "label": label,
            "note": note,
            "text": raw_text,
            "direct_note": is_direct_note or auto_note,
            "use_preferred_zone": use_preferred_zone,
            "contrast_theme": contrast_theme,
            "backdrop_luminance": _clamp(bl_val, 0.0, 255.0) if math.isfinite(bl_val) else None,
            "resolved_theme": None,
            "_region_flat": None,
            "step_number": step_num,
            "explicit_step_number": explicit_step_num,
            "color": col_hex,
            "ttl_seconds": ttl_s,
            "confidence": conf_val if math.isfinite(conf_val) else None,
            "localization_source": loc_src,
            "created_at": now,
            "expires_at": expires_at,
            "_synthetic_clock": bool(synthetic_clock),
            "hovered": False,
            "completed": False,
            "completed_at": 0.0,
        }

    def _note_obstacles(self) -> list[QRectF]:
        """All rectangles are local to this overlay, including on a secondary HiDPI monitor."""
        from jarvis.tools.visual_agent import cached_control_bounds

        rects = [self._last_timer_rect, *self._last_panel_rects.values(),
                 *self._last_checklist_rects.values(), *self._last_scoreboard_rects.values()]
        for step in self._last_walkthrough_rects:
            rects.extend((step["pill_rect"], step["badge_rect"]))
        if QGuiApplication.instance() is not None and os.environ.get("QT_QPA_PLATFORM") != "offscreen":
            try:
                own_handle = self.windowHandle()
                own_top_left = self.geometry().topLeft()
                windows = list(QGuiApplication.topLevelWindows())
            except RuntimeError:
                own_handle = None
                own_top_left = None
                windows = []
            for window in windows:
                try:
                    if window is None or window is own_handle or not window.isVisible():
                        continue
                    box = window.geometry().translated(-own_top_left)
                except (RuntimeError, AttributeError):
                    # A transient Qt menu or dialog may have been destroyed since enumeration.
                    continue
                if box.width() * box.height() < self.width() * self.height() * 0.5:
                    rects.append(QRectF(box))
        for rect in cached_control_bounds(self._anchor_hwnd):
            rects.append(self._physical_rect_to_logical(rect))
        return rects

    def _overlay_work_area(self) -> tuple[QRectF, QRectF]:
        viewport = QRectF(self.rect())
        if viewport.isEmpty():
            viewport = QRectF(0.0, 0.0, float(max(1, self.width())), float(max(1, self.height())))
        work = QRectF(viewport)
        if self._monitor_bounds:
            screen = self._find_matching_screen(
                self._monitor_bounds, monitor_index=self._monitor_index, scale=self._dpi_scale
            )
            if screen is not None:
                area = screen.availableGeometry().translated(-screen.geometry().topLeft())
                work = work.intersected(QRectF(area))
        if work.isEmpty():
            work = QRectF(viewport)
        return viewport, work

    def _apply_note_stack_push_down(
        self,
        changed_note: dict[str, Any],
        *,
        view_w: float,
        view_h: float,
    ) -> None:
        """Keep sibling notes aligned on the same left rail cleanly stacked with constant gap."""
        base_rect = changed_note.get("layout_rect")
        if not isinstance(base_rect, QRectF) or base_rect.isEmpty():
            return
        margin = min(self.NOTE_GAP_PX, view_w * 0.1, view_h * 0.1)
        safe_bottom = max(margin, view_h - margin)
        gap = self.PANEL_STACK_GAP_PX
        siblings = [
            ann for ann in self._annotations
            if ann.get("kind") == "note"
            and isinstance(ann.get("layout_rect"), QRectF)
            and not ann["layout_rect"].isEmpty()
            and abs(ann["layout_rect"].left() - base_rect.left()) <= 24.0
        ]
        siblings.sort(key=lambda a: (a["layout_rect"].top(), int(a.get("step_number", 0))))
        if len(siblings) < 2:
            return
        try:
            start_idx = siblings.index(changed_note)
        except ValueError:
            return
        prev_bottom = siblings[start_idx]["layout_rect"].bottom()
        scale = self._dpi_scale or self._get_dpr()
        origin = self._monitor_bounds or {}
        for sib in siblings[start_idx + 1:]:
            sr = sib["layout_rect"]
            if sr.top() < prev_bottom + gap - 0.5:
                new_top = min(prev_bottom + gap, max(margin, safe_bottom - sr.height()))
                new_rect = QRectF(sr.left(), new_top, sr.width(), sr.height())
                if math.hypot(new_rect.left() - sr.left(), new_rect.top() - sr.top()) > 2.0:
                    sib["_anim_from_rect"] = QRectF(sr)
                    sib["_anim_start_ts"] = float(changed_note.get("_last_update_ts") or time.monotonic())
                    sib["_anim_synthetic_clock"] = bool(sib.get("_synthetic_clock", False))
                sib["layout_rect"] = new_rect
                sib["x"] = origin.get("left", self.x() * scale) + new_rect.center().x() * scale
                sib["y"] = origin.get("top", self.y() * scale) + new_rect.center().y() * scale
            prev_bottom = sib["layout_rect"].bottom()

    def _reflow_note_in_place(self, ann: dict[str, Any]) -> None:
        """Re-measures an existing note while keeping its locked anchor (top-left or center-x)."""
        prev_rect = ann.get("layout_rect")
        if not isinstance(prev_rect, QRectF) or prev_rect.isEmpty():
            return
        _viewport, work = self._overlay_work_area()
        w, h, margin = self._measure_note_size(ann, view_w=work.width(), view_h=work.height())
        available = work.adjusted(margin, margin, -margin, -margin)
        if available.isEmpty():
            available = work
        w, h = min(w, available.width()), min(h, available.height())
        mode = str(ann.get("anchor_mode") or "top_left")
        if mode == "center_x":
            cx = float(ann.get("locked_center_x", prev_rect.center().x()))
            top = float(ann.get("locked_top", prev_rect.top()))
            left = _clamp(cx - w * 0.5, available.left(), max(available.left(), available.right() - w))
            top = _clamp(top, available.top(), max(available.top(), available.bottom() - h))
        else:
            left = float(ann.get("locked_left", prev_rect.left()))
            top = float(ann.get("locked_top", prev_rect.top()))
            left = _clamp(left, available.left(), max(available.left(), available.right() - w))
            top = _clamp(top, available.top(), max(available.top(), available.bottom() - h))
        new_rect = QRectF(left, top, w, h)
        ann["layout_rect"] = new_rect
        scale = self._dpi_scale or self._get_dpr()
        origin = self._monitor_bounds or {}
        ann["x"] = origin.get("left", self.x() * scale) + new_rect.center().x() * scale
        ann["y"] = origin.get("top", self.y() * scale) + new_rect.center().y() * scale
        self._apply_note_stack_push_down(ann, view_w=work.width(), view_h=work.height())

    def _merge_note_in_place(self, existing: dict[str, Any], incoming: dict[str, Any], *, now: float) -> None:
        """Updates an active note matched by ``note_id`` without re-running placement."""
        existing["text"] = incoming["text"]
        existing["note"] = incoming["note"]
        if incoming.get("label"):
            existing["label"] = incoming["label"]
        is_streaming = bool(incoming.get("streaming", False))
        existing["streaming"] = is_streaming
        if incoming.get("is_live_reply"):
            existing["is_live_reply"] = True
        if incoming.get("localization_source"):
            existing["localization_source"] = incoming["localization_source"]
        if incoming.get("bg_color") is not None:
            existing["bg_color"] = incoming["bg_color"]
        if incoming.get("text_color") is not None:
            existing["text_color"] = incoming["text_color"]
        if incoming.get("font_size") is not None:
            existing["font_size"] = incoming["font_size"]
        if incoming.get("surface") and incoming.get("surface") != "auto":
            existing["surface"] = incoming["surface"]
        if incoming.get("title"):
            existing["title"] = incoming["title"]
        if "source_label" in incoming:
            existing["source_label"] = str(incoming.get("source_label") or "").strip()[:48]
        if "caption_mode" in incoming:
            existing["caption_mode"] = bool(incoming.get("caption_mode", False))
        ttl_s = _clamp(
            _safe_float(
                incoming.get("ttl_seconds", existing.get("ttl_seconds", self.DEFAULT_TTL_SECONDS)),
                self.DEFAULT_TTL_SECONDS,
            ),
            0.01,
            300.0,
        )
        existing["ttl_seconds"] = ttl_s
        if incoming.get("keep_visible"):
            existing["keep_visible"] = True
            existing["expires_at"] = math.inf
            existing["_synthetic_clock"] = bool(incoming.get("_synthetic_clock", False))
        elif is_streaming:
            existing["keep_visible"] = False
            prev_exp = float(existing.get("expires_at", 0.0))
            same_clock = bool(existing.get("_synthetic_clock", False)) == bool(incoming.get("_synthetic_clock", False))
            base_exp = prev_exp if (math.isfinite(prev_exp) and same_clock) else 0.0
            existing["expires_at"] = max(base_exp, now + max(15.0, ttl_s))
            existing["_synthetic_clock"] = bool(incoming.get("_synthetic_clock", False))
        else:
            existing["keep_visible"] = False
            existing["expires_at"] = now + ttl_s
            existing["_synthetic_clock"] = bool(incoming.get("_synthetic_clock", False))
        if incoming.get("anchor_side"):
            existing["anchor_side"] = incoming["anchor_side"]
            existing["anchor_mode"] = "center_x" if incoming["anchor_side"] == "center" else "top_left"
        existing["_last_update_ts"] = now
        self._reflow_note_in_place(existing)

    def _parse_prefer_near(self, ann: dict[str, Any]) -> QPointF | QRectF | None:
        raw_pn = ann.get("prefer_near")
        if isinstance(raw_pn, (QPointF, QRectF)):
            return raw_pn
        if isinstance(raw_pn, dict):
            rect_dict = _parse_rect_any(raw_pn)
            if rect_dict is not None:
                return self._physical_rect_to_logical(rect_dict)
            if raw_pn.get("x") is not None and raw_pn.get("y") is not None:
                scale = self._dpi_scale or self._get_dpr()
                origin = self._monitor_bounds or {}
                px = (_safe_float(raw_pn["x"], 0.0) - origin.get("left", self.x() * scale)) / max(0.25, scale)
                py = (_safe_float(raw_pn["y"], 0.0) - origin.get("top", self.y() * scale)) / max(0.25, scale)
                return QPointF(px, py)
        if isinstance(raw_pn, (tuple, list)) and len(raw_pn) == 2:
            return QPointF(_safe_float(raw_pn[0], 0.0), _safe_float(raw_pn[1], 0.0))
        if ann.get("anchor_rect"):
            return self._physical_rect_to_logical(ann["anchor_rect"])
        if self._anchor_rect:
            return self._physical_rect_to_logical(self._anchor_rect)
        return None

    def _place_screen_notes(self, previous: list[dict[str, Any]]) -> None:
        """Choose positions once on arrival, never by recapturing or rescoring every paint."""
        viewport, work = self._overlay_work_area()
        window = self._physical_rect_to_logical(self._anchor_rect) if self._anchor_rect else None
        obstacles = self._note_obstacles()
        detail = None
        detail_loaded = False
        placed = previous[:]
        existing_by_id = {str(old.get("note_id")): old for old in placed if old.get("note_id")}
        for ann in self._annotations:
            nid = str(ann.get("note_id") or "")
            if nid and nid in existing_by_id:
                self._merge_note_in_place(existing_by_id[nid], ann, now=float(ann.get("created_at", time.monotonic())))
                continue
            if not detail_loaded:
                detail = recent_detail_map(self.runtime, self._monitor_index, self._source_window_title)
                detail_loaded = True
            # A repeated voice transcript without a distinct note_id refreshes a note instead of duplicating.
            if not nid and ann["text"]:
                placed = [old for old in placed if old.get("note_id") or old["text"] != ann["text"]]
            w, h, margin = self._measure_note_size(ann, view_w=work.width(), view_h=work.height())
            available = work.adjusted(margin, margin, -margin, -margin)
            if available.isEmpty():
                available = work
            w, h = min(w, available.width()), min(h, available.height())
            side = str(ann.get("anchor_side") or "") or None
            if bool(ann.get("caption_mode", False)) and not side:
                cx = available.left() + (available.width() - w) * 0.5
                cy = max(available.top(), available.bottom() - h - 18.0)
                rect = QRectF(cx, cy, w, h)
                ann["anchor_mode"] = "center_x"
            else:
                prefer_near = self._parse_prefer_near(ann)
                while True:
                    rect = choose_note_rect(
                        viewport, available, (w, h), obstacles=obstacles,
                        occupied=[old["layout_rect"] for old in placed], window=window, detail=detail,
                        anchor_side=side, prefer_near=prefer_near,
                    )
                    if rect is not None:
                        break
                    # If the monitor is full, retire the oldest note instead of covering it.
                    if not placed:
                        rect = QRectF(available.left(), available.top(), w, h)
                        break
                    placed.pop(0)
            ann["layout_rect"] = rect
            ann["locked_left"] = float(rect.left())
            ann["locked_top"] = float(rect.top())
            ann["locked_center_x"] = float(rect.center().x())
            if not ann.get("anchor_mode"):
                ann["anchor_mode"] = "center_x" if side == "center" else "top_left"
            scale = self._dpi_scale or self._get_dpr()
            origin = self._monitor_bounds or {}
            ann["x"] = origin.get("left", self.x() * scale) + rect.center().x() * scale
            ann["y"] = origin.get("top", self.y() * scale) + rect.center().y() * scale
            ann["_region_flat"] = is_region_flat(detail, rect, viewport=viewport)
            # Re-sample local luminance at the exact chosen free-zone rect.
            self._resolve_note_theme(ann, refresh=True)
            placed.append(ann)
            if nid:
                existing_by_id[nid] = ann
        self._annotations = placed[-self.MAX_ANNOTATIONS:]
        for index, note in enumerate(self._annotations, 1):
            note["step_number"] = index

    def reposition_obstructed_notes(self, *, now: float | None = None, force: bool = False) -> int:
        """Dynamically glide active auto-placed notes away from newly obstructed or busy areas (0 captures)."""
        if self._closed or self._paused_suppressed or not self._annotations:
            return 0
        ctx = getattr(getattr(self.runtime, "perception", None), "context_store", None)
        if ctx is not None and bool(getattr(ctx, "paused", False)):
            return 0
        eff_now = time.monotonic() if now is None else _safe_float(now, time.monotonic())
        if not force and (eff_now - self._last_reposition_check_ts) < REPOSITION_CHECK_INTERVAL_S:
            return 0
        self._last_reposition_check_ts = eff_now

        candidates = [
            ann for ann in self._annotations
            if ann.get("auto_note")
            and not ann.get("streaming")
            and not ann.get("explicit_coords")
            and isinstance(ann.get("layout_rect"), QRectF)
            and not ann["layout_rect"].isEmpty()
        ]
        if not candidates:
            return 0

        viewport, work = self._overlay_work_area()
        window = self._physical_rect_to_logical(self._anchor_rect) if self._anchor_rect else None
        obstacles = self._note_obstacles()
        detail = recent_detail_map(self.runtime, self._monitor_index, self._source_window_title)
        moved = 0
        scale = self._dpi_scale or self._get_dpr()
        origin = self._monitor_bounds or {}
        for ann in candidates:
            old_rect = ann["layout_rect"]
            hits_obstacle = any(
                not ob.isEmpty() and ob.intersects(old_rect) for ob in obstacles
            )
            old_density = region_edge_density(detail, old_rect, viewport=viewport)
            is_busy = old_density is not None and old_density > OBSTRUCTED_EDGE_DENSITY_THRESHOLD
            if not hits_obstacle and not is_busy:
                continue
            w, h, margin = self._measure_note_size(ann, view_w=work.width(), view_h=work.height())
            available = work.adjusted(margin, margin, -margin, -margin)
            if available.isEmpty():
                available = work
            w, h = min(w, available.width()), min(h, available.height())
            occupied = [
                other["layout_rect"] for other in self._annotations
                if other is not ann and isinstance(other.get("layout_rect"), QRectF) and not other["layout_rect"].isEmpty()
            ]
            side = str(ann.get("anchor_side") or "") or None
            new_rect = choose_note_rect(
                viewport, available, (w, h), obstacles=obstacles,
                occupied=occupied, window=window, detail=detail,
                anchor_side=side, prefer_near=old_rect.center(),
            )
            if new_rect is None:
                continue
            if math.hypot(new_rect.left() - old_rect.left(), new_rect.top() - old_rect.top()) <= 2.0:
                if is_busy:
                    ann["_region_flat"] = False
                continue
            new_hits = any(not ob.isEmpty() and ob.intersects(new_rect) for ob in obstacles)
            new_density = region_edge_density(detail, new_rect, viewport=viewport)
            improved = (hits_obstacle and not new_hits) or (
                is_busy
                and not new_hits
                and old_density is not None
                and new_density is not None
                and new_density < old_density * 0.4
            )
            if not improved:
                continue
            # Keep current interpolated rect when already mid-glide to avoid snapping backwards.
            if ann.get("_anim_from_rect") is not None and ann.get("_anim_start_ts") is not None:
                a_age = eff_now - _safe_float(ann.get("_anim_start_ts"), eff_now)
                if 0.0 <= a_age < GLIDE_ANIM_SECONDS:
                    a_t = _ease_out_cubic(a_age / GLIDE_ANIM_SECONDS)
                    fr = ann["_anim_from_rect"]
                    ann["_anim_from_rect"] = QRectF(
                        fr.left() + (old_rect.left() - fr.left()) * a_t,
                        fr.top() + (old_rect.top() - fr.top()) * a_t,
                        fr.width() + (old_rect.width() - fr.width()) * a_t,
                        fr.height() + (old_rect.height() - fr.height()) * a_t,
                    )
                else:
                    ann["_anim_from_rect"] = QRectF(old_rect)
            else:
                ann["_anim_from_rect"] = QRectF(old_rect)
            ann["_anim_start_ts"] = eff_now
            ann["_anim_synthetic_clock"] = (now is not None) or bool(ann.get("_synthetic_clock", False))
            ann["reveal_underneath"] = False
            ann["layout_rect"] = new_rect
            ann["locked_left"] = float(new_rect.left())
            ann["locked_top"] = float(new_rect.top())
            ann["locked_center_x"] = float(new_rect.center().x())
            ann["x"] = origin.get("left", self.x() * scale) + new_rect.center().x() * scale
            ann["y"] = origin.get("top", self.y() * scale) + new_rect.center().y() * scale
            ann["_region_flat"] = is_region_flat(detail, new_rect, viewport=viewport)
            self._resolve_note_theme(ann, refresh=True)
            moved += 1
        if moved > 0:
            self.update()
        return moved

    def show_annotations(
        self,
        annotations: list[dict[str, Any]],
        *,
        ttl_seconds: float | None = None,
        goal: str = "",
        source_window_title: str = "",
        anchor_hwnd: int | None = None,
        anchor_title: str = "",
        anchor_rect: dict[str, Any] | None = None,
        monitor_index: int | None = None,
        monitor_bounds: dict[str, Any] | None = None,
        dpi_scale: float | None = None,
        timing_ms: dict[str, Any] | None = None,
        localization_source: str = "",
        replace_live_replies: bool = False,
        is_live_reply: bool = False,
        now: float | None = None,
    ) -> int:
        if self._closed:
            return 0
        ts = time.monotonic() if now is None else _safe_float(now, time.monotonic())
        default_ttl = _clamp(
            self.DEFAULT_TTL_SECONDS if ttl_seconds is None else _safe_float(ttl_seconds, self.DEFAULT_TTL_SECONDS),
            0.01,
            300.0,
        )
        parsed_mb = _parse_monitor_bounds(monitor_bounds)
        parsed_scale = self._optional_dpi_scale(dpi_scale)
        parsed_rect = _parse_anchor_rect(anchor_rect)
        if parsed_mb is None and self._preferred_anchor_pos is not None and self._preferred_anchor_monitor_bounds is not None:
            if any(
                isinstance(raw, dict)
                and (
                    bool(raw.get("use_preferred_zone", False))
                    or (
                        str(raw.get("shape") or raw.get("kind") or "").strip().lower() in ("note", "handoff", "confirm", "reply")
                        and raw.get("x") is None
                        and raw.get("y") is None
                        and raw.get("avoid_rect") is None
                        and raw.get("anchor_rect") is None
                    )
                )
                for raw in annotations[: self.MAX_ANNOTATIONS]
            ):
                parsed_mb = dict(self._preferred_anchor_monitor_bounds)
                if parsed_scale is None and self._preferred_anchor_dpi_scale is not None:
                    parsed_scale = self._preferred_anchor_dpi_scale
        parsed_hwnd: int | None = None
        if anchor_hwnd is not None:
            try:
                val = int(anchor_hwnd)
                if val > 0:
                    parsed_hwnd = val
            except (TypeError, ValueError):
                parsed_hwnd = None
        parsed_mon_idx: int | None = None
        if monitor_index is not None:
            try:
                parsed_mon_idx = int(monitor_index)
            except (TypeError, ValueError):
                parsed_mon_idx = None

        normalized: list[dict[str, Any]] = []
        for idx, raw in enumerate(annotations[: self.MAX_ANNOTATIONS]):
            ann = self._normalize_annotation(
                raw,
                index=idx,
                default_ttl=default_ttl,
                now=ts,
                monitor_bounds=parsed_mb,
                dpi_scale=parsed_scale,
                anchor_rect=parsed_rect,
                localization_source=localization_source,
                is_live_reply=is_live_reply,
                synthetic_clock=now is not None,
            )
            if ann is not None:
                normalized.append(ann)

        if not normalized:
            self.clear_guidance(reason="empty_annotations")
            return 0

        previous = []
        automatic = all(ann["auto_note"] for ann in normalized)
        has_live_replies = bool(
            replace_live_replies or any(_is_live_reply_note(ann) for ann in normalized)
        )
        incoming_ids = {str(ann["note_id"]) for ann in normalized if ann.get("note_id")}
        if automatic:
            if parsed_mon_idx is None:
                parsed_mon_idx = self._monitor_index if self._monitor_index is not None else 1
            if parsed_mb is None and self._monitor_bounds is not None:
                parsed_mb = dict(self._monitor_bounds)
            if parsed_scale is None and self._dpi_scale is not None:
                parsed_scale = self._dpi_scale
            if parsed_hwnd is None and self._anchor_hwnd is not None:
                parsed_hwnd = self._anchor_hwnd
            if parsed_rect is None and self._anchor_rect is not None:
                parsed_rect = dict(self._anchor_rect)
        all_existing_ids = {str(a.get("note_id")) for a in self._annotations if a.get("note_id") and a.get("layout_rect") and a["expires_at"] > ts}
        is_pure_inplace_update = (
            automatic
            and bool(normalized)
            and all(bool(ann.get("note_id")) and str(ann["note_id"]) in all_existing_ids for ann in normalized)
        )
        if (automatic and parsed_mb == self._monitor_bounds and parsed_mon_idx == self._monitor_index
                and parsed_hwnd == self._anchor_hwnd and parsed_scale == self._dpi_scale):
            previous = [a for a in self._annotations if a.get("layout_rect") and a["expires_at"] > ts]
        elif is_pure_inplace_update:
            previous = [a for a in self._annotations if a.get("layout_rect") and a["expires_at"] > ts]
        if has_live_replies and previous:
            previous = [
                a for a in previous
                if not _is_live_reply_note(a) or str(a.get("note_id") or "") in incoming_ids
            ]
        self._paused_suppressed = False
        if is_pure_inplace_update:
            existing_map = {str(a["note_id"]): a for a in previous if a.get("note_id")}
            for ann in normalized:
                self._merge_note_in_place(existing_map[str(ann["note_id"])], ann, now=ts)
            self._annotations = previous[-self.MAX_ANNOTATIONS:]
            for index, note in enumerate(self._annotations, 1):
                note["step_number"] = index
        else:
            self._annotations = normalized
            self._goal = str(goal or "").strip()[:120]
            eff_title = str(anchor_title or source_window_title or "").strip()
            self._source_window_title = eff_title
            self._anchor_hwnd = parsed_hwnd
            self._anchor_rect = parsed_rect
            self._monitor_index = parsed_mon_idx
            self._monitor_bounds = parsed_mb
            self._dpi_scale = parsed_scale
            self._sync_screen_geometry()
            if automatic:
                self._place_screen_notes(previous)
            else:
                for ann in self._annotations:
                    if ann.get("kind") == "note":
                        self._resolve_note_theme(ann, refresh=True)
        self._timing_ms = dict(timing_ms) if isinstance(timing_ms, dict) else {}
        self._last_clear_reason = ""
        if not is_pure_inplace_update:
            self._hovered_step = None
            self._pressed_step = None
            is_down, _was_pressed = self._poll_primary_button_state()
            self._prev_left_down = is_down
        if not self.isVisible():
            self.show()
        self.raise_()
        if not self._closed and not self._timer.isActive():
            self._timer.start(self.TICK_MS)
        self.update()
        return len(normalized)

    def show_guidance(
        self,
        annotations: list[dict[str, Any]],
        *,
        ttl_seconds: float | None = None,
        goal: str = "",
        source_window_title: str = "",
        anchor_hwnd: int | None = None,
        anchor_title: str = "",
        anchor_rect: dict[str, Any] | None = None,
        monitor_index: int | None = None,
        monitor_bounds: dict[str, Any] | None = None,
        dpi_scale: float | None = None,
        timing_ms: dict[str, Any] | None = None,
        localization_source: str = "",
        replace_live_replies: bool = False,
        is_live_reply: bool = False,
        now: float | None = None,
    ) -> int:
        """Alias for show_annotations supporting full v104 whiteboard anchor & monitor metadata."""
        return self.show_annotations(
            annotations,
            ttl_seconds=ttl_seconds,
            goal=goal,
            source_window_title=source_window_title,
            anchor_hwnd=anchor_hwnd,
            anchor_title=anchor_title,
            anchor_rect=anchor_rect,
            monitor_index=monitor_index,
            monitor_bounds=monitor_bounds,
            dpi_scale=dpi_scale,
            timing_ms=timing_ms,
            localization_source=localization_source,
            replace_live_replies=replace_live_replies,
            is_live_reply=is_live_reply,
            now=now,
        )

    def show_checklist(
        self,
        checklist: OverlayChecklist,
        *,
        note_id: str = "skydive_checklist",
        ttl_seconds: float | None = None,
        keep_visible: bool = True,
        anchor_side: str | None = None,
        now: float | None = None,
    ) -> int:
        """Shows or updates an OverlayChecklist in-place inside a single floating note."""
        eff_note_id = str(note_id or "").strip()[:48] or "skydive_checklist"
        item: dict[str, Any] = {
            "kind": "note",
            "note_id": eff_note_id,
            "text": format_overlay_checklist(checklist),
            "placement": "clear_space",
            "keep_visible": bool(keep_visible),
            "localization_source": "skydive_checklist",
        }
        if anchor_side:
            item["anchor_side"] = anchor_side
        return self.show_annotations(
            [item],
            ttl_seconds=ttl_seconds,
            localization_source="skydive_checklist",
            now=now,
        )

    def move_annotation(
        self,
        step_number: int,
        x: float,
        y: float,
        *,
        now: float | None = None,
    ) -> bool:
        """Dynamically repositions an active annotation by step_number."""
        if self._closed or not self._annotations:
            return False
        nx = _safe_float(x, float("nan"))
        ny = _safe_float(y, float("nan"))
        if not (math.isfinite(nx) and math.isfinite(ny)):
            return False
        try:
            target_step = int(step_number)
        except (TypeError, ValueError):
            return False
        ts = time.monotonic() if now is None else _safe_float(now, time.monotonic())
        moved = False
        for ann in self._annotations:
            if int(ann["step_number"]) == target_step:
                ann["x"] = nx
                ann["y"] = ny
                ann.pop("layout_rect", None)
                ann.pop("reveal_underneath", None)
                ttl_s = _safe_float(ann.get("ttl_seconds"), self.DEFAULT_TTL_SECONDS)
                ann["expires_at"] = max(float(ann["expires_at"]), ts + ttl_s)
                moved = True
                break
        if moved:
            self.update()
        return moved

    def resize_annotation(
        self,
        step_number: int,
        width: float,
        height: float,
        *,
        now: float | None = None,
    ) -> bool:
        """Dynamically resizes an active annotation by step_number."""
        if self._closed or not self._annotations:
            return False
        nw = _safe_float(width, float("nan"))
        nh = _safe_float(height, float("nan"))
        if not (math.isfinite(nw) and math.isfinite(nh)):
            return False
        try:
            target_step = int(step_number)
        except (TypeError, ValueError):
            return False
        ts = time.monotonic() if now is None else _safe_float(now, time.monotonic())
        resized = False
        for ann in self._annotations:
            if int(ann["step_number"]) == target_step:
                ann["width"] = max(0.0, nw)
                ann["height"] = max(0.0, nh)
                ttl_s = _safe_float(ann.get("ttl_seconds"), self.DEFAULT_TTL_SECONDS)
                ann["expires_at"] = max(float(ann["expires_at"]), ts + ttl_s)
                resized = True
                break
        if resized:
            self.update()
        return resized

    def _overlay_physical_bounds(self) -> tuple[float, float, float, float, float]:
        """Return (min_x, min_y, max_x, max_y, scale) in physical pixels for clamping."""
        scale = max(1.0, float(self._dpi_scale if self._dpi_scale is not None else self._get_dpr()))
        mb = self._monitor_bounds
        if mb is not None:
            min_x = float(mb["left"])
            min_y = float(mb["top"])
            max_x = min_x + max(1.0, float(mb["width"]))
            max_y = min_y + max(1.0, float(mb["height"]))
        else:
            min_x = 0.0
            min_y = 0.0
            max_x = max(1.0, float(self.width()) * scale)
            max_y = max(1.0, float(self.height()) * scale)
        return min_x, min_y, max_x, max_y, scale

    def _translate_annotations_by_delta(self, dx: float, dy: float) -> None:
        """Translate active annotations by physical (dx, dy), clamped to overlay monitor bounds."""
        if not self._annotations or (dx == 0.0 and dy == 0.0):
            return
        min_x, min_y, max_x, max_y, scale = self._overlay_physical_bounds()
        ldx = float(dx) / scale
        ldy = float(dy) / scale
        _viewport, work = self._overlay_work_area()
        for ann in self._annotations:
            ann["x"] = _clamp(float(ann["x"]) + float(dx), min_x, max_x)
            ann["y"] = _clamp(float(ann["y"]) + float(dy), min_y, max_y)
            for tx_k, ty_k in (("target_x", "target_y"),):
                raw_tx = ann.get(tx_k)
                raw_ty = ann.get(ty_k)
                if raw_tx is not None and math.isfinite(_safe_float(raw_tx, float("nan"))):
                    ann[tx_k] = _clamp(float(raw_tx) + float(dx), min_x, max_x)
                if raw_ty is not None and math.isfinite(_safe_float(raw_ty, float("nan"))):
                    ann[ty_k] = _clamp(float(raw_ty) + float(dy), min_y, max_y)
            for rect_key in ("avoid_rect", "anchor_rect"):
                rc = ann.get(rect_key)
                if isinstance(rc, dict) and "x" in rc and "y" in rc:
                    updated_rc = dict(rc)
                    updated_rc["x"] = int(round(float(rc["x"]) + float(dx)))
                    updated_rc["y"] = int(round(float(rc["y"]) + float(dy)))
                    ann[rect_key] = updated_rc
            lr = ann.get("layout_rect")
            if isinstance(lr, QRectF) and not lr.isEmpty():
                new_left = _clamp(lr.left() + ldx, work.left(), max(work.left(), work.right() - lr.width()))
                new_top = _clamp(lr.top() + ldy, work.top(), max(work.top(), work.bottom() - lr.height()))
                actual_ldx = new_left - lr.left()
                actual_ldy = new_top - lr.top()
                moved_lr = QRectF(new_left, new_top, lr.width(), lr.height())
                ann["layout_rect"] = moved_lr
                ann["locked_left"] = float(moved_lr.left())
                ann["locked_top"] = float(moved_lr.top())
                ann["locked_center_x"] = float(moved_lr.center().x())
                afr = ann.get("_anim_from_rect")
                if isinstance(afr, QRectF) and not afr.isEmpty():
                    ann["_anim_from_rect"] = afr.translated(actual_ldx, actual_ldy)
            else:
                if ann.get("locked_left") is not None:
                    ann["locked_left"] = _clamp(float(ann["locked_left"]) + ldx, work.left(), work.right())
                if ann.get("locked_top") is not None:
                    ann["locked_top"] = _clamp(float(ann["locked_top"]) + ldy, work.top(), work.bottom())
                if ann.get("locked_center_x") is not None:
                    ann["locked_center_x"] = _clamp(float(ann["locked_center_x"]) + ldx, work.left(), work.right())

    def copy_annotation(
        self,
        identifier: str | int,
        *,
        dx: float = 24.0,
        dy: float = 24.0,
        now: float | None = None,
    ) -> str | None:
        """Duplicates an existing annotation by note_id or step_number with a fresh unique note_id."""
        if self._closed or not self._annotations or len(self._annotations) >= self.MAX_ANNOTATIONS:
            return None
        off_x = _safe_float(dx, float("nan"))
        off_y = _safe_float(dy, float("nan"))
        if not (math.isfinite(off_x) and math.isfinite(off_y)):
            return None
        src: dict[str, Any] | None = None
        if isinstance(identifier, int) and not isinstance(identifier, bool):
            for ann in self._annotations:
                if int(ann.get("step_number", -1)) == identifier:
                    src = ann
                    break
        else:
            t_str = str(identifier if identifier is not None else "").strip()
            if not t_str:
                return None
            for ann in self._annotations:
                if str(ann.get("note_id") or "") == t_str:
                    src = ann
                    break
            if src is None and t_str.isdigit():
                step_i = int(t_str)
                for ann in self._annotations:
                    if int(ann.get("step_number", -1)) == step_i:
                        src = ann
                        break
        if src is None:
            return None

        ts = time.monotonic() if now is None else _safe_float(now, time.monotonic())
        existing_ids = {str(a.get("note_id") or "") for a in self._annotations if a.get("note_id")}
        base_raw = str(src.get("note_id") or f"ann_{src.get('step_number', 1)}").strip() or "ann"
        base_id = base_raw[:36]
        candidate = f"{base_id}_copy"[:48]
        suffix = 2
        while candidate in existing_ids:
            tail = f"_copy_{suffix}"
            candidate = f"{base_raw[: max(1, 48 - len(tail))]}{tail}"
            suffix += 1

        copied = dict(src)
        copied["note_id"] = candidate
        copied["step_number"] = max((int(a.get("step_number", 0)) for a in self._annotations), default=0) + 1
        copied["explicit_step_number"] = None
        copied["explicit_coords"] = True
        copied["created_at"] = ts
        ttl_s = _safe_float(src.get("ttl_seconds"), self.DEFAULT_TTL_SECONDS)
        if not math.isinf(float(src.get("expires_at", 0.0))):
            copied["expires_at"] = max(float(src.get("expires_at", ts)), ts + ttl_s)
        copied.pop("_anim_from_rect", None)
        copied.pop("_anim_start_ts", None)
        copied.pop("_anim_synthetic_clock", None)
        copied.pop("reveal_underneath", None)
        for rect_key in ("avoid_rect", "anchor_rect"):
            if isinstance(src.get(rect_key), dict):
                copied[rect_key] = dict(src[rect_key])
        min_x, min_y, max_x, max_y, scale = self._overlay_physical_bounds()
        ldx = off_x / scale
        ldy = off_y / scale
        _viewport, work = self._overlay_work_area()
        copied["x"] = _clamp(float(src["x"]) + off_x, min_x, max_x)
        copied["y"] = _clamp(float(src["y"]) + off_y, min_y, max_y)
        for tk in ("target_x", "target_y"):
            raw_t = src.get(tk)
            if raw_t is not None and math.isfinite(_safe_float(raw_t, float("nan"))):
                lo, hi, off = (min_x, max_x, off_x) if tk == "target_x" else (min_y, max_y, off_y)
                copied[tk] = _clamp(float(raw_t) + off, lo, hi)
        src_lr = src.get("layout_rect")
        if isinstance(src_lr, QRectF) and not src_lr.isEmpty():
            new_left = _clamp(src_lr.left() + ldx, work.left(), max(work.left(), work.right() - src_lr.width()))
            new_top = _clamp(src_lr.top() + ldy, work.top(), max(work.top(), work.bottom() - src_lr.height()))
            new_lr = QRectF(new_left, new_top, src_lr.width(), src_lr.height())
            copied["layout_rect"] = new_lr
            copied["locked_left"] = float(new_lr.left())
            copied["locked_top"] = float(new_lr.top())
            copied["locked_center_x"] = float(new_lr.center().x())
        else:
            if src.get("locked_left") is not None:
                copied["locked_left"] = _clamp(float(src["locked_left"]) + ldx, work.left(), work.right())
            if src.get("locked_top") is not None:
                copied["locked_top"] = _clamp(float(src["locked_top"]) + ldy, work.top(), work.bottom())
            if src.get("locked_center_x") is not None:
                copied["locked_center_x"] = _clamp(float(src["locked_center_x"]) + ldx, work.left(), work.right())
        self._annotations.append(copied)
        self.update()
        return candidate

    def delete_annotation(self, step_number: int) -> bool:
        """Removes a single active annotation by step_number, hiding overlay if empty."""
        if self._closed or not self._annotations:
            return False
        try:
            target_step = int(step_number)
        except (TypeError, ValueError):
            return False
        kept = [ann for ann in self._annotations if int(ann["step_number"]) != target_step]
        if len(kept) == len(self._annotations):
            return False
        self._annotations = kept
        if self._hovered_step == target_step:
            self._hovered_step = None
        if self._pressed_step == target_step:
            self._pressed_step = None
        if not self._annotations:
            self.clear_guidance()
        else:
            self.update()
        return True

    def restyle_annotations(
        self,
        target: str | int | None = None,
        *,
        bg_color: str | None = None,
        text_color: str | None = None,
        font_size: int | float | None = None,
        font_size_delta: int | float | None = None,
        surface: str | None = None,
        title: str | None = None,
        x: float | None = None,
        y: float | None = None,
        move_to_cursor: bool = False,
        anchor_side: str | None = None,
        coord_space: str = "physical",
        now: float | None = None,
    ) -> int:
        """Restyle, resize, or move active auto_note/direct_note annotations without erasing text."""
        if self._closed or not self._annotations:
            return 0
        ts = time.monotonic() if now is None else _safe_float(now, time.monotonic())
        targets: list[dict[str, Any]] = []
        if isinstance(target, int):
            targets = [a for a in self._annotations if int(a.get("step_number", -1)) == target]
        else:
            t_str = str(target or "").strip()
            t_low = t_str.lower()
            if t_str and t_low not in ("all", "*", "default"):
                targets = [a for a in self._annotations if str(a.get("note_id") or "") == t_str]
                if not targets and t_str.isdigit():
                    step_i = int(t_str)
                    targets = [a for a in self._annotations if int(a.get("step_number", -1)) == step_i]
            else:
                targets = [
                    a for a in self._annotations
                    if a.get("kind") == "note" and (a.get("auto_note") or a.get("direct_note"))
                ]
                if not targets:
                    targets = [a for a in self._annotations if a.get("kind") == "note"]
        if not targets:
            return 0

        if move_to_cursor and x is None and y is None:
            cx, cy = self._get_cursor_pos()
            x, y = float(cx), float(cy)

        _viewport, work = self._overlay_work_area()
        updated = 0
        for ann in targets:
            if bg_color is not None:
                raw_bg = str(bg_color).strip()
                if raw_bg.lower() in _RESET_COLOR_TOKENS:
                    ann["bg_color"] = None
                    ann["resolved_theme"] = None
                else:
                    col_bg = _resolve_optional_color(raw_bg)
                    if col_bg is not None:
                        ann["bg_color"] = col_bg.name()
            if text_color is not None:
                raw_fg = str(text_color).strip()
                if raw_fg.lower() in _RESET_COLOR_TOKENS:
                    ann["text_color"] = None
                    ann["resolved_theme"] = None
                else:
                    col_fg = _resolve_optional_color(raw_fg)
                    if col_fg is not None:
                        ann["text_color"] = col_fg.name()
            if font_size is not None:
                ann["font_size"] = self._clamp_panel_font_size(font_size, 13)
            elif font_size_delta is not None:
                cur_sz = int(ann.get("font_size") or (13 if ann.get("auto_note") else 11))
                ann["font_size"] = self._clamp_panel_font_size(float(cur_sz) + _safe_float(font_size_delta, 0.0), 13)
            if surface is not None:
                s_clean = str(surface).strip().lower()
                if s_clean in _VALID_NOTE_SURFACES:
                    ann["surface"] = s_clean
            if title is not None:
                ann["title"] = str(title).strip()[:60]
            if anchor_side is not None:
                side_clean = str(anchor_side).strip().lower()
                if side_clean in _VALID_ANCHOR_SIDES:
                    ann["anchor_side"] = side_clean
                    ann["anchor_mode"] = "center_x" if side_clean == "center" else "top_left"
            if x is not None or y is not None:
                nx, ny = self._resolve_physical_point(
                    x,
                    y,
                    fallback_pos=(float(ann["x"]), float(ann["y"])),
                    coord_space=coord_space,
                    monitor_bounds=self._monitor_bounds,
                    dpi_scale=self._dpi_scale,
                )
                ann["x"] = nx
                ann["y"] = ny
                lx, ly = self._point_to_logical(nx, ny, view_w=work.width(), view_h=work.height(), dpr=self._dpi_scale)
                w, h, margin = self._measure_note_size(ann, view_w=work.width(), view_h=work.height())
                avail = work.adjusted(margin, margin, -margin, -margin)
                if avail.isEmpty():
                    avail = work
                new_left = _clamp(lx, avail.left(), max(avail.left(), avail.right() - min(w, avail.width())))
                new_top = _clamp(ly, avail.top(), max(avail.top(), avail.bottom() - min(h, avail.height())))
                ann["locked_left"] = new_left
                ann["locked_top"] = new_top
                ann["locked_center_x"] = new_left + min(w, avail.width()) * 0.5
                ann["layout_rect"] = QRectF(new_left, new_top, min(w, avail.width()), min(h, avail.height()))
                ann.pop("reveal_underneath", None)
            elif isinstance(ann.get("layout_rect"), QRectF) and not ann["layout_rect"].isEmpty():
                self._reflow_note_in_place(ann)
            if not math.isinf(float(ann.get("expires_at", 0.0))):
                ttl_s = _safe_float(ann.get("ttl_seconds"), self.DEFAULT_TTL_SECONDS)
                ann["expires_at"] = max(float(ann["expires_at"]), ts + ttl_s)
            updated += 1
        if updated:
            self.update()
        return updated

    def clear_live_reply_notes(self, *, reason: str = "new_query") -> int:
        """Removes only ephemeral Skydive live reply notes, leaving manual/pinned notes intact."""
        if not self._annotations:
            return 0
        kept = [a for a in self._annotations if not _is_live_reply_note(a)]
        removed = len(self._annotations) - len(kept)
        if not removed:
            return 0
        self._annotations = kept
        if reason:
            self._last_clear_reason = str(reason).strip()
        if not self._annotations:
            self._last_note_rect = QRectF()
            self._last_note_display_text = ""
            self._last_note_streaming = False
            self._last_note_kind = "note"
            bus = getattr(self.runtime, "event_bus", None)
            if not self.has_active_floating_widgets and bus is not None and hasattr(bus, "publish"):
                bus.publish(
                    "agent.guidance",
                    {
                        "action": "clear",
                        "reason": self._last_clear_reason or "new_query",
                        "source": "guidance_overlay",
                    },
                )
            if not self._has_any_visual_content():
                self._timer.stop()
                if self.isVisible():
                    self.hide()
                else:
                    self.update()
            else:
                self.update()
        else:
            for index, note in enumerate(self._annotations, 1):
                note["step_number"] = index
            self.update()
        return removed

    def clear_screen_notes(
        self,
        target: str | int | None = None,
        *,
        reason: str = "cleared",
    ) -> int:
        """Removes matching note_id/step_number or all auto_note/direct_note notes."""
        if not self._annotations:
            return 0
        if isinstance(target, int):
            kept = [a for a in self._annotations if int(a.get("step_number", -1)) != target]
        else:
            t_str = str(target or "").strip()
            t_low = t_str.lower()
            if not t_str or t_low in ("all", "*", "default"):
                kept = [
                    a for a in self._annotations
                    if not (a.get("kind") == "note" and (a.get("auto_note") or a.get("direct_note")))
                ]
                if len(kept) == len(self._annotations):
                    kept = [a for a in self._annotations if a.get("kind") != "note"]
            else:
                kept = [a for a in self._annotations if str(a.get("note_id") or "") != t_str]
        removed = len(self._annotations) - len(kept)
        if not removed:
            return 0
        self._annotations = kept
        if reason:
            self._last_clear_reason = str(reason).strip()
        if not self._annotations:
            self._last_note_rect = QRectF()
            self._last_note_display_text = ""
            self._last_note_streaming = False
            self._last_note_kind = "note"
            if not self._has_any_visual_content():
                self._timer.stop()
                if self.isVisible():
                    self.hide()
                else:
                    self.update()
            else:
                self.update()
        else:
            self.update()
        return removed

    def clear_guidance(
        self,
        reason: str = "",
        *,
        notify_bus: bool = False,
        clear_widgets: bool = False,
    ) -> None:
        had_marks = bool(self._annotations)
        self._annotations.clear()
        self._goal = ""
        self._source_window_title = ""
        self._anchor_hwnd = None
        self._anchor_rect = None
        self._timing_ms = {}
        self._hovered_step = None
        self._pressed_step = None
        self._prev_left_down = False
        self._last_note_rect = QRectF()
        self._last_note_display_text = ""
        self._last_note_streaming = False
        self._last_note_kind = "note"
        self._last_note_surface = "pill"
        reason_clean = str(reason or "").strip()
        if reason_clean:
            self._last_clear_reason = reason_clean
        if clear_widgets or reason_clean.lower() in ("safety_stop", "stop"):
            self._cursor_timer = None
            self._last_timer_rect = QRectF()
            self._last_timer_close_rect = QRectF()
            self._named_panels.clear()
            self._last_panel_rects.clear()
            self._walkthrough_steps.clear()
            self._last_walkthrough_rects.clear()
            self._checklists.clear()
            self._last_checklist_rects.clear()
            self._scoreboards.clear()
            self._last_scoreboard_rects.clear()
            self._invalidate_widget_layer_caches()
            if reason_clean.lower() in ("safety_stop", "stop"):
                self._paused_suppressed = False
        if not self._has_any_visual_content():
            self._monitor_index = None
            self._monitor_bounds = None
            self._dpi_scale = None
            self._timer.stop()
            if self.isVisible():
                self.hide()
            else:
                self.update()
        else:
            self.update()
        if notify_bus and had_marks:
            bus = getattr(self.runtime, "event_bus", None)
            if bus is not None and hasattr(bus, "publish"):
                bus.publish(
                    "agent.guidance",
                    {
                        "action": "clear",
                        "reason": self._last_clear_reason or "cleared",
                        "source": "guidance_overlay",
                    },
                )

    # ------------------------------------------------------------------ floating cursor timer & multi-panel overlays
    def _ensure_overlay_visible_for_widgets(
        self,
        *,
        monitor_bounds: dict[str, int] | None = None,
        dpi_scale: float | None = None,
        monitor_index: int | None = None,
    ) -> None:
        if self._closed:
            return
        self._invalidate_widget_layer_caches()
        geo_changed = False
        if monitor_bounds is not None:
            self._monitor_bounds = dict(monitor_bounds)
            geo_changed = True
        if dpi_scale is not None:
            self._dpi_scale = dpi_scale
            geo_changed = True
        if monitor_index is not None:
            self._monitor_index = monitor_index
            geo_changed = True
        if geo_changed or not self.isVisible():
            self._sync_screen_geometry()
        if not self.isVisible():
            self.show()
        self.raise_()
        if not self._closed and not self._timer.isActive():
            self._timer.start(self.TICK_MS)
        self.update()

    def _point_to_logical(
        self,
        x: float,
        y: float,
        *,
        view_w: float,
        view_h: float,
        dpr: float | None = None,
        monitor_bounds: dict[str, int] | None = None,
        dpi_scale: float | None = None,
    ) -> tuple[float, float]:
        eff_mb = (
            monitor_bounds
            if monitor_bounds is not None
            else (self._monitor_bounds if self._monitor_bounds is not None else self._preferred_anchor_monitor_bounds)
        )
        eff_dpr = (
            dpr
            if dpr is not None
            else (dpi_scale if dpi_scale is not None else (self._dpi_scale if self._dpi_scale is not None else self._preferred_anchor_dpi_scale))
        )
        if eff_mb is not None:
            lx, ly, _lw, _lh = self.physical_to_logical(
                float(x),
                float(y),
                0.0,
                0.0,
                dpr=eff_dpr,
                monitor_bounds=eff_mb,
            )
        else:
            lx, ly, _lw, _lh = self.physical_to_logical(
                float(x),
                float(y),
                0.0,
                0.0,
                dpr=eff_dpr,
            )
            geo = self.geometry()
            if geo.isValid() and (geo.left() != 0 or geo.top() != 0):
                lx -= float(geo.left())
                ly -= float(geo.top())
        return (_clamp(lx, 0.0, max(0.0, view_w)), _clamp(ly, 0.0, max(0.0, view_h)))

    def _resolve_physical_point(
        self,
        x: float | None,
        y: float | None,
        *,
        fallback_pos: tuple[float, float] | None = None,
        coord_space: str = "physical",
        monitor_bounds: dict[str, int] | None = None,
        dpi_scale: float | None = None,
    ) -> tuple[float, float]:
        if x is None or y is None:
            if fallback_pos is not None:
                fx, fy = float(fallback_pos[0]), float(fallback_pos[1])
            else:
                cx, cy = self._get_cursor_pos()
                fx, fy = float(cx), float(cy)
            px = fx if x is None else _safe_float(x, fx)
            py = fy if y is None else _safe_float(y, fy)
        else:
            px = _safe_float(x, 640.0)
            py = _safe_float(y, 360.0)
        if str(coord_space or "").strip().lower() == "logical":
            eff_mb = monitor_bounds or self._monitor_bounds or self._preferred_anchor_monitor_bounds
            eff_scale = dpi_scale or self._dpi_scale or self._preferred_anchor_dpi_scale or self._get_dpr()
            ref_left = float(eff_mb["left"]) if eff_mb is not None else 0.0
            ref_top = float(eff_mb["top"]) if eff_mb is not None else 0.0
            px = ref_left + px * eff_scale
            py = ref_top + py * eff_scale
        return (px, py)

    def start_cursor_timer(
        self,
        x: float | None = None,
        y: float | None = None,
        *,
        label: str = "",
        reset: bool = True,
        now: float | None = None,
        monitor_bounds: dict[str, Any] | None = None,
        dpi_scale: float | None = None,
        monitor_index: int | None = None,
        coord_space: str = "physical",
    ) -> dict[str, Any]:
        """Spawns or restarts a live floating stopwatch pill anchored at (x, y) or current cursor."""
        ts = time.monotonic() if now is None else _safe_float(now, time.monotonic())
        if self._closed:
            return self.timer_state(now=ts)
        self._paused_suppressed = False
        parsed_mb = _parse_monitor_bounds(monitor_bounds)
        parsed_scale = self._optional_dpi_scale(dpi_scale)
        parsed_mon_idx: int | None = None
        if monitor_index is not None:
            try:
                parsed_mon_idx = int(monitor_index)
            except (TypeError, ValueError):
                parsed_mon_idx = None

        prev = self._cursor_timer if isinstance(self._cursor_timer, dict) else None
        prev_acc = 0.0
        if prev is not None and not reset:
            prev_acc = float(prev.get("accumulated_s", 0.0))
            if prev.get("running") and prev.get("started_at") is not None:
                prev_acc += max(0.0, ts - float(prev["started_at"]))

        fallback = (float(prev["x"]), float(prev["y"])) if (prev is not None and x is None and y is None and not reset) else None
        px, py = self._resolve_physical_point(
            x,
            y,
            fallback_pos=fallback,
            coord_space=coord_space,
            monitor_bounds=parsed_mb,
            dpi_scale=parsed_scale,
        )
        eff_mb = parsed_mb if parsed_mb is not None else (prev.get("monitor_bounds") if prev is not None else self._monitor_bounds)
        eff_scale = parsed_scale if parsed_scale is not None else (prev.get("dpi_scale") if prev is not None else self._dpi_scale)

        self._cursor_timer = {
            "active": True,
            "running": True,
            "paused": False,
            "x": px,
            "y": py,
            "label": str(label or "").strip()[:48],
            "started_at": ts,
            "accumulated_s": max(0.0, prev_acc),
            "last_now": ts,
            "monitor_bounds": dict(eff_mb) if isinstance(eff_mb, dict) else None,
            "dpi_scale": eff_scale,
            "resolved_theme": None,
            "hovered": False,
        }
        self._resolve_note_theme(self._cursor_timer, refresh=True)
        self._last_clear_reason = ""
        self._ensure_overlay_visible_for_widgets(
            monitor_bounds=parsed_mb,
            dpi_scale=parsed_scale,
            monitor_index=parsed_mon_idx,
        )
        return self.timer_state(now=ts)

    def pause_cursor_timer(self, *, now: float | None = None) -> dict[str, Any]:
        """Pauses the live floating cursor stopwatch without losing elapsed time."""
        ts = time.monotonic() if now is None else _safe_float(now, time.monotonic())
        if isinstance(self._cursor_timer, dict) and self._cursor_timer.get("active"):
            if self._cursor_timer.get("running") and self._cursor_timer.get("started_at") is not None:
                delta = max(0.0, ts - float(self._cursor_timer["started_at"]))
                self._cursor_timer["accumulated_s"] = float(self._cursor_timer.get("accumulated_s", 0.0)) + delta
            self._cursor_timer["running"] = False
            self._cursor_timer["paused"] = True
            self._cursor_timer["started_at"] = None
            self._cursor_timer["last_now"] = ts
            self._invalidate_widget_layer_caches()
            self.update()
        return self.timer_state(now=ts)

    def resume_cursor_timer(self, *, now: float | None = None) -> dict[str, Any]:
        """Resumes a paused floating cursor stopwatch from its accumulated elapsed time."""
        ts = time.monotonic() if now is None else _safe_float(now, time.monotonic())
        if isinstance(self._cursor_timer, dict) and self._cursor_timer.get("active"):
            self._paused_suppressed = False
            if not self._cursor_timer.get("running"):
                self._cursor_timer["running"] = True
                self._cursor_timer["paused"] = False
                self._cursor_timer["started_at"] = ts
                self._cursor_timer["last_now"] = ts
            self._ensure_overlay_visible_for_widgets()
        return self.timer_state(now=ts)

    def reset_cursor_timer(self, *, now: float | None = None, keep_running: bool | None = None) -> dict[str, Any]:
        """Resets the floating cursor stopwatch elapsed counter back to 00:00."""
        ts = time.monotonic() if now is None else _safe_float(now, time.monotonic())
        if isinstance(self._cursor_timer, dict) and self._cursor_timer.get("active"):
            should_run = bool(self._cursor_timer.get("running", True)) if keep_running is None else bool(keep_running)
            self._cursor_timer["accumulated_s"] = 0.0
            self._cursor_timer["running"] = should_run
            self._cursor_timer["paused"] = not should_run
            self._cursor_timer["started_at"] = ts if should_run else None
            self._cursor_timer["last_now"] = ts
            self._invalidate_widget_layer_caches()
            self.update()
        return self.timer_state(now=ts)

    def close_cursor_timer(self) -> dict[str, Any]:
        """Closes and removes the live floating cursor stopwatch cleanly."""
        self._cursor_timer = None
        self._last_timer_rect = QRectF()
        self._last_timer_close_rect = QRectF()
        self._invalidate_widget_layer_caches()
        if not self._has_any_visual_content():
            self._timer.stop()
            if self.isVisible():
                self.hide()
            else:
                self.update()
        else:
            self.update()
        return self.timer_state()

    def timer_state(self, *, now: float | None = None) -> dict[str, Any]:
        """Returns deterministic snapshot of the cursor stopwatch state & formatted time."""
        t = self._cursor_timer
        if not isinstance(t, dict) or not t.get("active"):
            return {
                "active": False,
                "running": False,
                "paused": False,
                "elapsed_s": 0.0,
                "formatted": "00:00",
                "x": None,
                "y": None,
                "label": "",
            }
        elapsed = float(t.get("accumulated_s", 0.0))
        if t.get("running") and t.get("started_at") is not None:
            ts = time.monotonic() if now is None else _safe_float(now, time.monotonic())
            elapsed += max(0.0, ts - float(t["started_at"]))
        elapsed = max(0.0, elapsed)
        return {
            "active": True,
            "running": bool(t.get("running", False)),
            "paused": bool(t.get("paused", False)),
            "elapsed_s": round(elapsed, 4),
            "formatted": _format_stopwatch_elapsed(elapsed),
            "x": float(t["x"]),
            "y": float(t["y"]),
            "label": str(t.get("label") or ""),
        }

    def pin_overlay_zone(
        self,
        x: int | None = None,
        y: int | None = None,
        *,
        monitor_bounds: dict[str, Any] | None = None,
        dpi_scale: float | None = None,
        monitor_index: int | None = None,
    ) -> tuple[int, int]:
        """Pins the user's preferred overlay anchor coordinates (defaults to current cursor)."""
        if x is None or y is None:
            cx, cy = self._get_cursor_pos()
            px = int(cx) if x is None else int(round(_safe_float(x, float(cx))))
            py = int(cy) if y is None else int(round(_safe_float(y, float(cy))))
        else:
            px = int(round(_safe_float(x, 640.0)))
            py = int(round(_safe_float(y, 360.0)))
        self._preferred_anchor_pos = (px, py)
        parsed_mb = _parse_monitor_bounds(monitor_bounds)
        parsed_scale = self._optional_dpi_scale(dpi_scale)
        if parsed_mb is not None:
            self._preferred_anchor_monitor_bounds = parsed_mb
            self._monitor_bounds = dict(parsed_mb)
        if parsed_scale is not None:
            self._preferred_anchor_dpi_scale = parsed_scale
            self._dpi_scale = parsed_scale
        if monitor_index is not None:
            try:
                self._monitor_index = int(monitor_index)
            except (TypeError, ValueError):
                pass
        if parsed_mb is not None or parsed_scale is not None:
            self._sync_screen_geometry()
        return (px, py)

    def unpin_overlay_zone(self) -> None:
        """Clears the user's pinned preferred overlay anchor coordinates."""
        self._preferred_anchor_pos = None
        self._preferred_anchor_monitor_bounds = None
        self._preferred_anchor_dpi_scale = None

    @staticmethod
    def _clamp_panel_font_size(raw: Any, default: int = _PANEL_DEFAULT_FONT_SIZE) -> int:
        val = _safe_float(raw, float(default))
        return int(round(_clamp(val, float(_PANEL_FONT_MIN), float(_PANEL_FONT_MAX))))

    def upsert_floating_panel(
        self,
        panel_id: str,
        text: str,
        *,
        streaming: bool = False,
        x: float | None = None,
        y: float | None = None,
        bg_color: str | None = None,
        text_color: str | None = None,
        font_size: int | float | None = None,
        title: str = "",
        stack_order: int | None = None,
        surface: str | None = None,
        anchor_side: str | None = None,
        anchor_mode: str | None = None,
        use_preferred_zone: bool = False,
        auto_place: bool = False,
        monitor_bounds: dict[str, Any] | None = None,
        dpi_scale: float | None = None,
        monitor_index: int | None = None,
        coord_space: str = "physical",
        now: float | None = None,
    ) -> dict[str, Any]:
        """Creates or updates a named floating streaming panel with optional custom style & stacking."""
        pid = str(panel_id or "default").strip()[:48] or "default"
        ts = time.monotonic() if now is None else _safe_float(now, time.monotonic())
        if self._closed:
            return {"panel_id": pid, "text": str(text or ""), "streaming": bool(streaming)}
        self._paused_suppressed = False

        parsed_mb = _parse_monitor_bounds(monitor_bounds)
        parsed_scale = self._optional_dpi_scale(dpi_scale)
        parsed_mon_idx: int | None = None
        if monitor_index is not None:
            try:
                parsed_mon_idx = int(monitor_index)
            except (TypeError, ValueError):
                parsed_mon_idx = None

        existing = self._named_panels.get(pid)
        if existing is None and len(self._named_panels) >= _MAX_NAMED_PANELS:
            oldest_key = min(self._named_panels.keys(), key=lambda k: int(self._named_panels[k].get("seq", 0)))
            self._named_panels.pop(oldest_key, None)
            self._last_panel_rects.pop(oldest_key, None)

        used_pref_zone = False
        used_free_zone = False
        if x is not None or y is not None:
            fallback = (float(existing["x"]), float(existing["y"])) if existing is not None else (
                (float(self._preferred_anchor_pos[0]), float(self._preferred_anchor_pos[1]))
                if self._preferred_anchor_pos is not None
                else None
            )
            px, py = self._resolve_physical_point(
                x,
                y,
                fallback_pos=fallback,
                coord_space=coord_space,
                monitor_bounds=parsed_mb,
                dpi_scale=parsed_scale,
            )
        elif use_preferred_zone and self._preferred_anchor_pos is not None:
            px, py = float(self._preferred_anchor_pos[0]), float(self._preferred_anchor_pos[1])
            used_pref_zone = True
        elif existing is not None:
            px, py = float(existing["x"]), float(existing["y"])
        elif self._preferred_anchor_pos is not None:
            px, py = float(self._preferred_anchor_pos[0]), float(self._preferred_anchor_pos[1])
            used_pref_zone = True
        else:
            cx, cy = self._get_cursor_pos()
            px, py = float(cx), float(cy)
            used_free_zone = bool(auto_place) or (cx, cy) == (640, 360)

        if parsed_mb is None and used_pref_zone and self._preferred_anchor_monitor_bounds is not None:
            parsed_mb = dict(self._preferred_anchor_monitor_bounds)
            if parsed_scale is None and self._preferred_anchor_dpi_scale is not None:
                parsed_scale = self._preferred_anchor_dpi_scale

        eff_mb = parsed_mb if parsed_mb is not None else (
            existing.get("monitor_bounds") if existing is not None else self._monitor_bounds
        )
        eff_scale = parsed_scale if parsed_scale is not None else (
            existing.get("dpi_scale") if existing is not None else self._dpi_scale
        )

        # Resolve colors (None preserves existing or defaults to adaptive contrast; "auto"/"reset" clears custom color)
        if bg_color is not None:
            raw_bg = str(bg_color).strip()
            if raw_bg.lower() in _RESET_COLOR_TOKENS:
                resolved_bg: str | None = None
            else:
                col_bg = _resolve_optional_color(raw_bg)
                resolved_bg = col_bg.name() if col_bg is not None else (existing.get("bg_color") if existing else None)
        else:
            resolved_bg = existing.get("bg_color") if existing is not None else None

        if text_color is not None:
            raw_fg = str(text_color).strip()
            if raw_fg.lower() in _RESET_COLOR_TOKENS:
                resolved_fg: str | None = None
            else:
                col_fg = _resolve_optional_color(raw_fg)
                resolved_fg = col_fg.name() if col_fg is not None else (existing.get("text_color") if existing else None)
        else:
            resolved_fg = existing.get("text_color") if existing is not None else None

        if font_size is not None:
            eff_font_size = self._clamp_panel_font_size(font_size)
        elif existing is not None:
            eff_font_size = int(existing.get("font_size", _PANEL_DEFAULT_FONT_SIZE))
        else:
            eff_font_size = _PANEL_DEFAULT_FONT_SIZE

        clean_title = str(title or "").strip()[:60]
        if not clean_title and existing is not None:
            clean_title = str(existing.get("title") or "")

        if stack_order is not None:
            try:
                eff_order = int(stack_order)
            except (TypeError, ValueError):
                eff_order = int(existing.get("stack_order", 0)) if existing is not None else 0
        elif existing is not None:
            eff_order = int(existing.get("stack_order", 0))
        else:
            eff_order = 0

        eff_surface = str(surface or (existing.get("surface") if existing is not None else "auto")).strip().lower()
        if eff_surface not in _VALID_NOTE_SURFACES:
            eff_surface = "auto"
        eff_side = str(anchor_side or (existing.get("anchor_side") if existing is not None else "")).strip().lower()
        if eff_side not in _VALID_ANCHOR_SIDES:
            eff_side = ""
        eff_mode = str(anchor_mode or (existing.get("anchor_mode") if existing is not None else "")).strip().lower()
        if eff_mode not in ("top_left", "center_x"):
            eff_mode = "center_x" if eff_side == "center" else "top_left"

        if existing is None:
            self._panel_seq += 1
            seq = self._panel_seq
        else:
            seq = int(existing.get("seq", 0))

        panel: dict[str, Any] = {
            "panel_id": pid,
            "text": str(text or "").strip()[:400],
            "streaming": bool(streaming),
            "x": px,
            "y": py,
            "bg_color": resolved_bg,
            "text_color": resolved_fg,
            "font_size": eff_font_size,
            "title": clean_title,
            "surface": eff_surface,
            "anchor_side": eff_side,
            "anchor_mode": eff_mode,
            "stack_order": eff_order,
            "seq": seq,
            "updated_at": ts,
            "monitor_bounds": dict(eff_mb) if isinstance(eff_mb, dict) else None,
            "dpi_scale": eff_scale,
            "resolved_theme": None,
            "_region_flat": existing.get("_region_flat") if existing is not None else None,
        }

        if used_free_zone:
            viewport, work = self._overlay_work_area()
            pw, ph, margin = self._measure_floating_panel_size(panel, view_w=work.width(), view_h=work.height())
            available = work.adjusted(margin, margin, -margin, -margin)
            if available.isEmpty():
                available = work
            occupied = [
                r for r in (
                    *[a.get("layout_rect") for a in self._annotations if isinstance(a.get("layout_rect"), QRectF)],
                    *self._last_panel_rects.values(),
                )
                if isinstance(r, QRectF) and not r.isEmpty()
            ]
            obstacles = self._note_obstacles()
            window = self._physical_rect_to_logical(self._anchor_rect) if self._anchor_rect else None
            detail = recent_detail_map(self.runtime, parsed_mon_idx if parsed_mon_idx is not None else self._monitor_index, self._source_window_title)
            chosen = choose_note_rect(
                viewport,
                available,
                (min(pw, available.width()), min(ph, available.height())),
                obstacles=obstacles,
                occupied=occupied,
                window=window,
                detail=detail,
                anchor_side=eff_side or None,
            )
            if chosen is not None:
                scale = eff_scale if eff_scale is not None else self._get_dpr()
                origin = eff_mb if isinstance(eff_mb, dict) else {}
                panel["x"] = float(origin.get("left", self.x() * scale)) + chosen.left() * scale
                panel["y"] = float(origin.get("top", self.y() * scale)) + chosen.top() * scale
                panel["layout_rect"] = chosen
                panel["_region_flat"] = is_region_flat(detail, chosen, viewport=viewport)

        self._resolve_note_theme(panel, refresh=True)
        self._named_panels[pid] = panel
        self._last_clear_reason = ""
        self._invalidate_widget_layer_caches()
        self._ensure_overlay_visible_for_widgets(
            monitor_bounds=parsed_mb,
            dpi_scale=parsed_scale,
            monitor_index=parsed_mon_idx,
        )
        snap = dict(panel)
        snap["display_text"] = self.panel_display_text(panel)
        return snap

    def restyle_floating_panel(
        self,
        panel_id: str = "default",
        *,
        bg_color: str | None = None,
        text_color: str | None = None,
        font_size: int | float | None = None,
        font_size_delta: int | float | None = None,
        x: float | None = None,
        y: float | None = None,
        move_to_cursor: bool = False,
        title: str | None = None,
        surface: str | None = None,
        anchor_side: str | None = None,
        stack_order: int | None = None,
        monitor_bounds: dict[str, Any] | None = None,
        dpi_scale: float | None = None,
        coord_space: str = "physical",
    ) -> dict[str, Any] | None:
        """Restyles/moves an existing floating panel (or all active panels & screen notes for 'default'/'all') without erasing text."""
        if self._closed:
            return None
        pid = str(panel_id or "default").strip()[:48] or "default"
        is_broadcast = pid.lower() in ("all", "*") or (pid == "default" and "default" not in self._named_panels)
        if not self._named_panels and not self._annotations:
            return None
        if pid in self._named_panels:
            targets = [self._named_panels[pid]]
            note_targets: list[str | int | None] = []
        elif is_broadcast:
            targets = list(self._named_panels.values())
            note_targets = ["all"]
        else:
            targets = []
            note_targets = [pid]

        if move_to_cursor and x is None and y is None:
            cx, cy = self._get_cursor_pos()
            x, y = float(cx), float(cy)

        parsed_mb = _parse_monitor_bounds(monitor_bounds)
        parsed_scale = self._optional_dpi_scale(dpi_scale)
        last_snap: dict[str, Any] | None = None
        for panel in targets:
            if bg_color is not None:
                raw_bg = str(bg_color).strip()
                if raw_bg.lower() in _RESET_COLOR_TOKENS:
                    panel["bg_color"] = None
                    panel["resolved_theme"] = None
                else:
                    col_bg = _resolve_optional_color(raw_bg)
                    if col_bg is not None:
                        panel["bg_color"] = col_bg.name()
            if text_color is not None:
                raw_fg = str(text_color).strip()
                if raw_fg.lower() in _RESET_COLOR_TOKENS:
                    panel["text_color"] = None
                    panel["resolved_theme"] = None
                else:
                    col_fg = _resolve_optional_color(raw_fg)
                    if col_fg is not None:
                        panel["text_color"] = col_fg.name()
            if font_size is not None:
                panel["font_size"] = self._clamp_panel_font_size(font_size)
            elif font_size_delta is not None:
                cur_sz = int(panel.get("font_size", _PANEL_DEFAULT_FONT_SIZE))
                delta = _safe_float(font_size_delta, 0.0)
                panel["font_size"] = self._clamp_panel_font_size(float(cur_sz) + delta)
            if x is not None or y is not None:
                nx, ny = self._resolve_physical_point(
                    x,
                    y,
                    fallback_pos=(float(panel["x"]), float(panel["y"])),
                    coord_space=coord_space,
                    monitor_bounds=parsed_mb or panel.get("monitor_bounds"),
                    dpi_scale=parsed_scale or panel.get("dpi_scale"),
                )
                panel["x"] = nx
                panel["y"] = ny
            if title is not None:
                panel["title"] = str(title).strip()[:60]
            if surface is not None:
                s_clean = str(surface).strip().lower()
                if s_clean in _VALID_NOTE_SURFACES:
                    panel["surface"] = s_clean
            if anchor_side is not None:
                side_clean = str(anchor_side).strip().lower()
                if side_clean in _VALID_ANCHOR_SIDES:
                    panel["anchor_side"] = side_clean
                    panel["anchor_mode"] = "center_x" if side_clean == "center" else "top_left"
            if stack_order is not None:
                try:
                    panel["stack_order"] = int(stack_order)
                except (TypeError, ValueError):
                    pass
            if parsed_mb is not None:
                panel["monitor_bounds"] = dict(parsed_mb)
            if parsed_scale is not None:
                panel["dpi_scale"] = parsed_scale
            snap = dict(panel)
            snap["display_text"] = self.panel_display_text(panel)
            last_snap = snap

        notes_updated = 0
        for nt in note_targets:
            notes_updated += self.restyle_annotations(
                nt,
                bg_color=bg_color,
                text_color=text_color,
                font_size=font_size,
                font_size_delta=font_size_delta,
                surface=surface,
                title=title,
                x=x,
                y=y,
                anchor_side=anchor_side,
                coord_space=coord_space,
            )

        if not targets and not notes_updated:
            return None

        if targets:
            self._invalidate_widget_layer_caches()
            self._ensure_overlay_visible_for_widgets(
                monitor_bounds=parsed_mb,
                dpi_scale=parsed_scale,
            )
        if last_snap is None and notes_updated:
            return {"notes_updated": notes_updated, "target": pid}
        return last_snap

    def clear_floating_panels(self, panel_id: str | None = None) -> int:
        """Removes one named floating panel (or matching note_id) or all panels + screen notes."""
        pid_clean = "" if panel_id is None else str(panel_id).strip()[:48]
        if not pid_clean or pid_clean.lower() in ("all", "*"):
            removed = len(self._named_panels)
            self._named_panels.clear()
            self._last_panel_rects.clear()
            removed += self.clear_screen_notes("all", reason="panel_clear")
        else:
            removed = 1 if self._named_panels.pop(pid_clean, None) is not None else 0
            self._last_panel_rects.pop(pid_clean, None)
            removed += self.clear_screen_notes(pid_clean, reason="panel_clear")
        self._invalidate_widget_layer_caches()
        if not self._has_any_visual_content():
            self._timer.stop()
            if self.isVisible():
                self.hide()
            else:
                self.update()
        else:
            self.update()
        return removed

    # ------------------------------------------------------------------ v114 walkthroughs, checklists & scoreboards
    @staticmethod
    def _normalize_checklist_items(items: list[dict[str, Any] | str] | None) -> list[dict[str, Any]]:
        if not isinstance(items, (list, tuple)):
            return []
        out: list[dict[str, Any]] = []
        for idx, raw in enumerate(items[:_MAX_CHECKLIST_ITEMS]):
            if isinstance(raw, dict):
                label = str(
                    raw.get("label")
                    or raw.get("text")
                    or raw.get("title")
                    or raw.get("name")
                    or ""
                ).strip()[:140]
                if not label:
                    continue
                checked = bool(raw.get("checked", raw.get("done", raw.get("completed", False))))
                item_id = str(raw.get("id") or f"item_{idx + 1}").strip()[:48] or f"item_{idx + 1}"
            else:
                label = str(raw or "").strip()[:140]
                if not label:
                    continue
                checked = False
                if label.startswith(("[x]", "[X]", "☑", "✓", "✔")):
                    checked = True
                    label = label.lstrip("[xX]☑✓✔ ").strip()
                elif label.startswith(("[ ]", "☐")):
                    label = label.lstrip("[ ]☐ ").strip()
                if not label:
                    continue
                item_id = f"item_{idx + 1}"
            out.append({"id": item_id, "label": label, "checked": checked})
        return out

    @staticmethod
    def _normalize_scoreboard_entries(
        scores: dict[str, Any] | list[dict[str, Any]] | list[str] | None,
    ) -> list[dict[str, Any]]:
        entries: list[dict[str, Any]] = []
        seen_idx: dict[str, int] = {}

        def _add_entry(raw_name: Any, raw_val: Any) -> None:
            name = str(raw_name or "").strip()[:40]
            if not name:
                return
            val = int(round(_safe_float(raw_val, 0.0)))
            key = _fold_lookup_text(name)
            if not key:
                return
            if key in seen_idx:
                entries[seen_idx[key]] = {"player": name, "score": val}
            elif len(entries) < _MAX_SCOREBOARD_PLAYERS:
                seen_idx[key] = len(entries)
                entries.append({"player": name, "score": val})

        if isinstance(scores, dict):
            for k, v in scores.items():
                _add_entry(k, v)
        elif isinstance(scores, (list, tuple)):
            for item in scores:
                if isinstance(item, dict):
                    raw_name = item.get("player") or item.get("name") or item.get("label") or ""
                    raw_val = (
                        item.get("score")
                        if item.get("score") is not None
                        else (
                            item.get("value")
                            if item.get("value") is not None
                            else (
                                item.get("points")
                                if item.get("points") is not None
                                else item.get("count", 0)
                            )
                        )
                    )
                    _add_entry(raw_name, raw_val)
                else:
                    _add_entry(item, 0)
        return entries

    def show_walkthrough(
        self,
        steps: list[dict[str, Any] | str],
        *,
        monitor_bounds: dict[str, Any] | None = None,
        dpi_scale: float | None = None,
        monitor_index: int | None = None,
        coord_space: str = "physical",
        ttl_seconds: float | None = None,
        now: float | None = None,
    ) -> list[dict[str, Any]]:
        """Displays a click-through numbered multi-step UI walkthrough with curved cyan arrows."""
        if self._closed:
            return []
        if not isinstance(steps, (list, tuple)) or not steps:
            self.clear_walkthrough()
            return []

        ts = time.monotonic() if now is None else _safe_float(now, time.monotonic())
        parsed_mb = _parse_monitor_bounds(monitor_bounds)
        parsed_scale = self._optional_dpi_scale(dpi_scale)
        parsed_mon_idx: int | None = None
        if monitor_index is not None:
            try:
                parsed_mon_idx = int(monitor_index)
            except (TypeError, ValueError):
                parsed_mon_idx = None

        eff_mb = parsed_mb if parsed_mb is not None else (self._monitor_bounds or self._preferred_anchor_monitor_bounds)
        eff_scale = (
            parsed_scale
            if parsed_scale is not None
            else (self._dpi_scale if self._dpi_scale is not None else (self._preferred_anchor_dpi_scale or self._get_dpr()))
        )
        ref_left = float(eff_mb["left"]) if eff_mb is not None else 0.0
        ref_top = float(eff_mb["top"]) if eff_mb is not None else 0.0
        ref_w = float(eff_mb["width"]) if eff_mb is not None else float(max(1, self.width())) * eff_scale
        ref_h = float(eff_mb["height"]) if eff_mb is not None else float(max(1, self.height())) * eff_scale

        expires_at: float | None = None
        if ttl_seconds is not None:
            ttl_val = _safe_float(ttl_seconds, float("nan"))
            if math.isfinite(ttl_val) and ttl_val > 0.0:
                expires_at = ts + _clamp(ttl_val, 0.05, 600.0)

        normalized: list[dict[str, Any]] = []
        for idx, raw_item in enumerate(steps[:_MAX_WALKTHROUGH_STEPS]):
            item: dict[str, Any] = dict(raw_item) if isinstance(raw_item, dict) else {"label": str(raw_item or "")}
            try:
                step_num = int(item.get("step_number") if item.get("step_number") is not None else idx + 1)
            except (TypeError, ValueError):
                step_num = idx + 1
            if step_num <= 0:
                step_num = idx + 1

            label = str(item.get("label") or item.get("text") or item.get("title") or f"Paso {step_num}").strip()[:96]
            if not label:
                label = f"Paso {step_num}"
            note = str(item.get("note") or "").strip()[:120]
            col_hex = _safe_color(item.get("color"), DEFAULT_GUIDE_COLOR).name()
            step_cs = str(item.get("coord_space") or coord_space or "physical").strip().lower()
            step_mb = _parse_monitor_bounds(item.get("monitor_bounds")) or eff_mb
            step_scale = self._optional_dpi_scale(item.get("dpi_scale")) or eff_scale
            s_left = float(step_mb["left"]) if step_mb is not None else ref_left
            s_top = float(step_mb["top"]) if step_mb is not None else ref_top
            s_w = float(step_mb["width"]) if step_mb is not None else ref_w
            s_h = float(step_mb["height"]) if step_mb is not None else ref_h

            def _parse_coord_pair(
                kx: Any,
                ky: Any,
                knx: Any,
                kny: Any,
                *,
                _cs: str = step_cs,
                _sl: float = s_left,
                _st: float = s_top,
                _sw: float = s_w,
                _sh: float = s_h,
                _sc: float = step_scale,
            ) -> tuple[float | None, float | None]:
                if kx is not None and ky is not None:
                    vx = _safe_float(kx, float("nan"))
                    vy = _safe_float(ky, float("nan"))
                    if math.isfinite(vx) and math.isfinite(vy):
                        if _cs == "logical":
                            return (_sl + vx * _sc, _st + vy * _sc)
                        return (vx, vy)
                if knx is not None and kny is not None:
                    nx = _safe_float(knx, float("nan"))
                    ny = _safe_float(kny, float("nan"))
                    if math.isfinite(nx) and math.isfinite(ny):
                        div = 1000.0 if (_cs == "norm_1000" or abs(nx) > 1.0 or abs(ny) > 1.0) else 1.0
                        return (_sl + _clamp(nx / div, 0.0, 1.0) * _sw, _st + _clamp(ny / div, 0.0, 1.0) * _sh)
                return (None, None)

            px, py = _parse_coord_pair(
                item.get("x") if item.get("x") is not None else item.get("px"),
                item.get("y") if item.get("y") is not None else item.get("py"),
                item.get("x_norm"),
                item.get("y_norm"),
            )
            tx, ty = _parse_coord_pair(
                item.get("target_x") if item.get("target_x") is not None else (item.get("tx") if item.get("tx") is not None else item.get("to_x")),
                item.get("target_y") if item.get("target_y") is not None else (item.get("ty") if item.get("ty") is not None else item.get("to_y")),
                item.get("target_x_norm"),
                item.get("target_y_norm"),
            )

            auto_offset_pill = False
            if px is None or py is None:
                if tx is not None and ty is not None:
                    px, py = tx, ty
                    auto_offset_pill = True
                else:
                    if self._preferred_anchor_pos is not None:
                        base_x, base_y = float(self._preferred_anchor_pos[0]), float(self._preferred_anchor_pos[1])
                    else:
                        base_x = s_left + s_w * 0.35
                        base_y = s_top + s_h * 0.22
                    px = base_x
                    py = base_y + float(idx) * 64.0 * step_scale
                    tx = px - 110.0 * step_scale
                    ty = py
            elif tx is None or ty is None:
                tx, ty = px, py
                auto_offset_pill = True
            elif math.hypot(px - tx, py - ty) < 18.0:
                auto_offset_pill = True

            step_rec: dict[str, Any] = {
                "step_number": step_num,
                "label": label,
                "note": note,
                "x": float(px),
                "y": float(py),
                "target_x": float(tx),
                "target_y": float(ty),
                "auto_offset_pill": auto_offset_pill,
                "color": col_hex,
                "monitor_bounds": dict(step_mb) if isinstance(step_mb, dict) else None,
                "dpi_scale": step_scale if (parsed_scale is not None or item.get("dpi_scale") is not None or self._dpi_scale is not None) else None,
                "created_at": ts,
                "expires_at": expires_at,
                "resolved_theme": None,
            }
            self._resolve_note_theme(step_rec, refresh=True)
            normalized.append(step_rec)

        if not normalized:
            self.clear_walkthrough()
            return []

        self._paused_suppressed = False
        self._walkthrough_steps = normalized
        self._last_clear_reason = ""
        self._ensure_overlay_visible_for_widgets(
            monitor_bounds=parsed_mb,
            dpi_scale=parsed_scale,
            monitor_index=parsed_mon_idx,
        )
        return self.walkthrough_steps()

    def walkthrough_steps(self) -> list[dict[str, Any]]:
        """Returns read-only snapshots of active numbered walkthrough steps."""
        if self._walkthrough_steps:
            return [
                {
                    "step_number": int(s["step_number"]),
                    "label": str(s["label"]),
                    "note": str(s.get("note") or ""),
                    "x": float(s["x"]),
                    "y": float(s["y"]),
                    "target_x": float(s["target_x"]),
                    "target_y": float(s["target_y"]),
                    "color": str(s["color"]),
                }
                for s in self._walkthrough_steps
            ]
        out: list[dict[str, Any]] = []
        for ann in self._annotations:
            if ann.get("explicit_step_number") is not None:
                out.append(
                    {
                        "step_number": int(ann["explicit_step_number"]),
                        "label": str(ann.get("label") or ""),
                        "note": str(ann.get("note") or ""),
                        "x": float(ann["x"]),
                        "y": float(ann["y"]),
                        "target_x": float(ann["target_x"]) if ann.get("target_x") is not None else float(ann["x"]),
                        "target_y": float(ann["target_y"]) if ann.get("target_y") is not None else float(ann["y"]),
                        "color": str(ann.get("color") or DEFAULT_GUIDE_COLOR),
                    }
                )
        return out

    def clear_walkthrough(self) -> int:
        """Clears active numbered walkthrough steps (and explicit walkthrough annotations)."""
        removed = len(self._walkthrough_steps)
        self._walkthrough_steps.clear()
        self._last_walkthrough_rects.clear()
        self._invalidate_widget_layer_caches()
        if self._annotations:
            kept = [ann for ann in self._annotations if ann.get("explicit_step_number") is None]
            removed += len(self._annotations) - len(kept)
            self._annotations = kept
        if not self._has_any_visual_content():
            self._timer.stop()
            if self.isVisible():
                self.hide()
            else:
                self.update()
        else:
            self.update()
        return removed

    def _snapshot_checklist_card(self, card: dict[str, Any]) -> dict[str, Any]:
        items_snap = [
            {
                "id": str(it["id"]),
                "label": str(it["label"]),
                "checked": bool(it["checked"]),
                "glyph": "☑" if it["checked"] else "☐",
            }
            for it in card.get("items", [])
        ]
        checked_cnt = sum(1 for it in items_snap if it["checked"])
        streaming = bool(card.get("streaming", False))
        return {
            "card_id": str(card["card_id"]),
            "title": str(card.get("title") or ""),
            "items": items_snap,
            "checked_count": checked_cnt,
            "total_count": len(items_snap),
            "x": float(card["x"]),
            "y": float(card["y"]),
            "bg_color": card.get("bg_color"),
            "text_color": card.get("text_color"),
            "streaming": streaming,
            "display_cursor": self.STREAMING_CURSOR_DOT if streaming else "",
        }

    def upsert_checklist_card(
        self,
        card_id: str,
        title: str,
        items: list[dict[str, Any] | str],
        *,
        x: int | None = None,
        y: int | None = None,
        bg_color: str | None = None,
        text_color: str | None = None,
        streaming: bool = False,
        monitor_bounds: dict[str, Any] | None = None,
        dpi_scale: float | None = None,
        monitor_index: int | None = None,
        coord_space: str = "physical",
        now: float | None = None,
    ) -> dict[str, Any]:
        """Creates or updates a floating translucent/adaptive checklist card."""
        cid = str(card_id or "default").strip()[:48] or "default"
        ts = time.monotonic() if now is None else _safe_float(now, time.monotonic())
        clean_title = str(title or "").strip()[:96]
        norm_items = self._normalize_checklist_items(items)
        if self._closed:
            return {"card_id": cid, "title": clean_title, "items": norm_items, "streaming": bool(streaming)}
        self._paused_suppressed = False

        parsed_mb = _parse_monitor_bounds(monitor_bounds)
        parsed_scale = self._optional_dpi_scale(dpi_scale)
        parsed_mon_idx: int | None = None
        if monitor_index is not None:
            try:
                parsed_mon_idx = int(monitor_index)
            except (TypeError, ValueError):
                parsed_mon_idx = None

        existing = self._checklists.get(cid)
        if existing is None and len(self._checklists) >= _MAX_CHECKLIST_CARDS:
            oldest_key = min(self._checklists.keys(), key=lambda k: int(self._checklists[k].get("seq", 0)))
            self._checklists.pop(oldest_key, None)
            self._last_checklist_rects.pop(oldest_key, None)

        used_pref_zone = False
        if x is not None or y is not None:
            fallback = (float(existing["x"]), float(existing["y"])) if existing is not None else (
                (float(self._preferred_anchor_pos[0]), float(self._preferred_anchor_pos[1]))
                if self._preferred_anchor_pos is not None
                else None
            )
            px, py = self._resolve_physical_point(
                x,
                y,
                fallback_pos=fallback,
                coord_space=coord_space,
                monitor_bounds=parsed_mb,
                dpi_scale=parsed_scale,
            )
        elif existing is not None:
            px, py = float(existing["x"]), float(existing["y"])
        elif self._preferred_anchor_pos is not None:
            px, py = float(self._preferred_anchor_pos[0]), float(self._preferred_anchor_pos[1])
            used_pref_zone = True
        else:
            cx, cy = self._get_cursor_pos()
            px, py = float(cx), float(cy)

        if parsed_mb is None and used_pref_zone and self._preferred_anchor_monitor_bounds is not None:
            parsed_mb = dict(self._preferred_anchor_monitor_bounds)
            if parsed_scale is None and self._preferred_anchor_dpi_scale is not None:
                parsed_scale = self._preferred_anchor_dpi_scale

        eff_mb = parsed_mb if parsed_mb is not None else (
            existing.get("monitor_bounds") if existing is not None else self._monitor_bounds
        )
        eff_scale = parsed_scale if parsed_scale is not None else (
            existing.get("dpi_scale") if existing is not None else self._dpi_scale
        )

        if bg_color is not None:
            raw_bg = str(bg_color).strip()
            if raw_bg.lower() in _RESET_COLOR_TOKENS:
                resolved_bg: str | None = None
            else:
                col_bg = _resolve_optional_color(raw_bg)
                resolved_bg = col_bg.name() if col_bg is not None else (existing.get("bg_color") if existing else None)
        else:
            resolved_bg = existing.get("bg_color") if existing is not None else None

        if text_color is not None:
            raw_fg = str(text_color).strip()
            if raw_fg.lower() in _RESET_COLOR_TOKENS:
                resolved_fg: str | None = None
            else:
                col_fg = _resolve_optional_color(raw_fg)
                resolved_fg = col_fg.name() if col_fg is not None else (existing.get("text_color") if existing else None)
        else:
            resolved_fg = existing.get("text_color") if existing is not None else None

        if not clean_title and existing is not None:
            clean_title = str(existing.get("title") or "")

        if existing is None:
            self._checklist_seq += 1
            seq = self._checklist_seq
        else:
            seq = int(existing.get("seq", 0))

        card: dict[str, Any] = {
            "card_id": cid,
            "title": clean_title or "Checklist",
            "items": norm_items,
            "x": px,
            "y": py,
            "bg_color": resolved_bg,
            "text_color": resolved_fg,
            "streaming": bool(streaming),
            "seq": seq,
            "updated_at": ts,
            "monitor_bounds": dict(eff_mb) if isinstance(eff_mb, dict) else None,
            "dpi_scale": eff_scale,
            "resolved_theme": None,
        }
        self._resolve_note_theme(card, refresh=True)
        self._checklists[cid] = card
        self._last_clear_reason = ""
        self._ensure_overlay_visible_for_widgets(
            monitor_bounds=parsed_mb,
            dpi_scale=parsed_scale,
            monitor_index=parsed_mon_idx,
        )
        return self._snapshot_checklist_card(card)

    def toggle_checklist_item(
        self,
        card_id: str,
        item_ref: int | str,
        checked: bool = True,
        *,
        one_based: bool = False,
    ) -> bool:
        """Marks or unmarks a checklist item by 0-based index (or 1-based when one_based=True) or label/id."""
        if self._closed or not self._checklists:
            return False
        cid = str(card_id or "default").strip()[:48] or "default"
        card = self._checklists.get(cid)
        if card is None and cid == "default" and self._checklists:
            card = max(
                self._checklists.values(),
                key=lambda c: (float(c.get("updated_at", 0.0)), int(c.get("seq", 0))),
            )
        if card is None:
            return False
        items: list[dict[str, Any]] = card.get("items", [])
        if not items:
            return False

        target_idx: int | None = None
        if isinstance(item_ref, int) and not isinstance(item_ref, bool):
            idx = (item_ref - 1) if one_based else item_ref
            if 0 <= idx < len(items):
                target_idx = idx
        elif isinstance(item_ref, str):
            raw_ref = item_ref.strip()
            if not raw_ref:
                return False
            folded_ref = _fold_lookup_text(raw_ref)
            # 1) Exact id match
            for i, it in enumerate(items):
                if _fold_lookup_text(it.get("id")) == folded_ref:
                    target_idx = i
                    break
            # 2) Exact label match
            if target_idx is None:
                for i, it in enumerate(items):
                    if _fold_lookup_text(it.get("label")) == folded_ref:
                        target_idx = i
                        break
            # 3) Substring label match (accent- & case-insensitive)
            if target_idx is None and folded_ref:
                for i, it in enumerate(items):
                    folded_lbl = _fold_lookup_text(it.get("label"))
                    if folded_ref in folded_lbl or (len(folded_lbl) >= 3 and folded_lbl in folded_ref):
                        target_idx = i
                        break
            # 4) Explicit ordinal string ("#1", "punto 2", "paso 1", "item 3", "step 2") or digits
            if target_idx is None:
                cleaned_ord = folded_ref.lstrip("#").strip()
                explicit_1_based = raw_ref.startswith("#")
                for prefix in ("punto ", "paso ", "item ", "step "):
                    if cleaned_ord.startswith(prefix):
                        cleaned_ord = cleaned_ord[len(prefix) :].strip()
                        explicit_1_based = True
                        break
                if cleaned_ord.isdigit():
                    num = int(cleaned_ord)
                    idx = (num - 1) if (explicit_1_based or one_based) else num
                    if 0 <= idx < len(items):
                        target_idx = idx

        if target_idx is None:
            return False
        items[target_idx]["checked"] = bool(checked)
        card["updated_at"] = time.monotonic()
        self._invalidate_widget_layer_caches()
        self.update()
        return True

    def clear_checklists(self, card_id: str | None = None) -> int:
        """Removes one checklist card or all checklist cards, hiding overlay if nothing else is active."""
        if card_id is None or str(card_id).strip().lower() in ("", "all", "*"):
            removed = len(self._checklists)
            self._checklists.clear()
            self._last_checklist_rects.clear()
        else:
            cid = str(card_id).strip()[:48]
            removed = 1 if self._checklists.pop(cid, None) is not None else 0
            self._last_checklist_rects.pop(cid, None)
        self._invalidate_widget_layer_caches()
        if not self._has_any_visual_content():
            self._timer.stop()
            if self.isVisible():
                self.hide()
            else:
                self.update()
        else:
            self.update()
        return removed

    def checklist_cards(self) -> dict[str, dict[str, Any]]:
        """Returns read-only snapshots of all active floating checklist cards."""
        return {cid: self._snapshot_checklist_card(card) for cid, card in self._checklists.items()}

    def _snapshot_scoreboard(self, board: dict[str, Any]) -> dict[str, Any]:
        entries_snap = [
            {"player": str(e["player"]), "score": int(e["score"])}
            for e in board.get("entries", [])
        ]
        return {
            "board_id": str(board["board_id"]),
            "title": str(board.get("title") or ""),
            "scores": {e["player"]: e["score"] for e in entries_snap},
            "entries": entries_snap,
            "x": float(board["x"]),
            "y": float(board["y"]),
            "bg_color": board.get("bg_color"),
            "text_color": board.get("text_color"),
        }

    def upsert_scoreboard(
        self,
        board_id: str,
        scores: dict[str, int] | list[dict[str, Any]],
        *,
        title: str = "",
        x: int | None = None,
        y: int | None = None,
        bg_color: str | None = None,
        text_color: str | None = None,
        monitor_bounds: dict[str, Any] | None = None,
        dpi_scale: float | None = None,
        monitor_index: int | None = None,
        coord_space: str = "physical",
        now: float | None = None,
    ) -> dict[str, Any]:
        """Creates or updates a live floating scoreboard / counter chip group."""
        bid = str(board_id or "default").strip()[:48] or "default"
        ts = time.monotonic() if now is None else _safe_float(now, time.monotonic())
        clean_title = str(title or "").strip()[:64]
        norm_entries = self._normalize_scoreboard_entries(scores)
        if self._closed:
            return {
                "board_id": bid,
                "title": clean_title,
                "scores": {e["player"]: e["score"] for e in norm_entries},
                "entries": norm_entries,
            }
        self._paused_suppressed = False

        parsed_mb = _parse_monitor_bounds(monitor_bounds)
        parsed_scale = self._optional_dpi_scale(dpi_scale)
        parsed_mon_idx: int | None = None
        if monitor_index is not None:
            try:
                parsed_mon_idx = int(monitor_index)
            except (TypeError, ValueError):
                parsed_mon_idx = None

        existing = self._scoreboards.get(bid)
        if existing is None and len(self._scoreboards) >= _MAX_SCOREBOARDS:
            oldest_key = min(self._scoreboards.keys(), key=lambda k: int(self._scoreboards[k].get("seq", 0)))
            self._scoreboards.pop(oldest_key, None)
            self._last_scoreboard_rects.pop(oldest_key, None)

        used_pref_zone = False
        if x is not None or y is not None:
            fallback = (float(existing["x"]), float(existing["y"])) if existing is not None else (
                (float(self._preferred_anchor_pos[0]), float(self._preferred_anchor_pos[1]))
                if self._preferred_anchor_pos is not None
                else None
            )
            px, py = self._resolve_physical_point(
                x,
                y,
                fallback_pos=fallback,
                coord_space=coord_space,
                monitor_bounds=parsed_mb,
                dpi_scale=parsed_scale,
            )
        elif existing is not None:
            px, py = float(existing["x"]), float(existing["y"])
        elif self._preferred_anchor_pos is not None:
            px, py = float(self._preferred_anchor_pos[0]), float(self._preferred_anchor_pos[1])
            used_pref_zone = True
        else:
            cx, cy = self._get_cursor_pos()
            px, py = float(cx), float(cy)

        if parsed_mb is None and used_pref_zone and self._preferred_anchor_monitor_bounds is not None:
            parsed_mb = dict(self._preferred_anchor_monitor_bounds)
            if parsed_scale is None and self._preferred_anchor_dpi_scale is not None:
                parsed_scale = self._preferred_anchor_dpi_scale

        eff_mb = parsed_mb if parsed_mb is not None else (
            existing.get("monitor_bounds") if existing is not None else self._monitor_bounds
        )
        eff_scale = parsed_scale if parsed_scale is not None else (
            existing.get("dpi_scale") if existing is not None else self._dpi_scale
        )

        if bg_color is not None:
            raw_bg = str(bg_color).strip()
            if raw_bg.lower() in _RESET_COLOR_TOKENS:
                resolved_bg: str | None = None
            else:
                col_bg = _resolve_optional_color(raw_bg)
                resolved_bg = col_bg.name() if col_bg is not None else (existing.get("bg_color") if existing else None)
        else:
            resolved_bg = existing.get("bg_color") if existing is not None else None

        if text_color is not None:
            raw_fg = str(text_color).strip()
            if raw_fg.lower() in _RESET_COLOR_TOKENS:
                resolved_fg: str | None = None
            else:
                col_fg = _resolve_optional_color(raw_fg)
                resolved_fg = col_fg.name() if col_fg is not None else (existing.get("text_color") if existing else None)
        else:
            resolved_fg = existing.get("text_color") if existing is not None else None

        if not clean_title and existing is not None:
            clean_title = str(existing.get("title") or "")

        if existing is None:
            self._scoreboard_seq += 1
            seq = self._scoreboard_seq
        else:
            seq = int(existing.get("seq", 0))

        board: dict[str, Any] = {
            "board_id": bid,
            "title": clean_title,
            "entries": norm_entries,
            "x": px,
            "y": py,
            "bg_color": resolved_bg,
            "text_color": resolved_fg,
            "seq": seq,
            "updated_at": ts,
            "monitor_bounds": dict(eff_mb) if isinstance(eff_mb, dict) else None,
            "dpi_scale": eff_scale,
            "resolved_theme": None,
        }
        self._resolve_note_theme(board, refresh=True)
        self._scoreboards[bid] = board
        self._last_clear_reason = ""
        self._ensure_overlay_visible_for_widgets(
            monitor_bounds=parsed_mb,
            dpi_scale=parsed_scale,
            monitor_index=parsed_mon_idx,
        )
        return self._snapshot_scoreboard(board)

    def increment_scoreboard(self, board_id: str, player: str, delta: int = 1) -> int | None:
        """Increments (or decrements) a player's score on an active floating scoreboard."""
        if self._closed or not self._scoreboards:
            return None
        bid = str(board_id or "default").strip()[:48] or "default"
        board = self._scoreboards.get(bid)
        if board is None and bid == "default" and self._scoreboards:
            board = max(
                self._scoreboards.values(),
                key=lambda b: (float(b.get("updated_at", 0.0)), int(b.get("seq", 0))),
            )
        if board is None:
            return None
        target_fold = _fold_lookup_text(player)
        if not target_fold:
            return None
        try:
            d_val = int(delta)
        except (TypeError, ValueError):
            d_val = 1

        for entry in board.get("entries", []):
            if _fold_lookup_text(entry.get("player")) == target_fold:
                entry["score"] = int(entry.get("score", 0)) + d_val
                board["updated_at"] = time.monotonic()
                self._invalidate_widget_layer_caches()
                self.update()
                return int(entry["score"])
        return None

    def clear_scoreboards(self, board_id: str | None = None) -> int:
        """Removes one scoreboard or all scoreboards, hiding overlay if nothing else is active."""
        if board_id is None or str(board_id).strip().lower() in ("", "all", "*"):
            removed = len(self._scoreboards)
            self._scoreboards.clear()
            self._last_scoreboard_rects.clear()
        else:
            bid = str(board_id).strip()[:48]
            removed = 1 if self._scoreboards.pop(bid, None) is not None else 0
            self._last_scoreboard_rects.pop(bid, None)
        self._invalidate_widget_layer_caches()
        if not self._has_any_visual_content():
            self._timer.stop()
            if self.isVisible():
                self.hide()
            else:
                self.update()
        else:
            self.update()
        return removed

    def scoreboards(self) -> dict[str, dict[str, Any]]:
        """Returns read-only snapshots of all active floating scoreboards."""
        return {bid: self._snapshot_scoreboard(board) for bid, board in self._scoreboards.items()}

    def _handle_floating_widget_event(self, ev: dict[str, Any], *, now: float | None = None) -> None:
        action = str(ev.get("action") or "").strip().lower()
        if not action:
            return
        if self._paused_suppressed and action not in (
            "timer_close",
            "close_timer",
            "timer_stop",
            "stop_timer",
            "timer_pause",
            "pause_timer",
            "panel_clear",
            "clear_panel",
            "clear_panels",
            "panels_clear",
            "walkthrough_clear",
            "clear_walkthrough",
            "checklist_clear",
            "clear_checklist",
            "clear_checklists",
            "scoreboard_clear",
            "clear_scoreboard",
            "clear_scoreboards",
            "clear_all",
            "clear",
            "close_all",
            "unpin_zone",
            "unpin_overlay_zone",
            "clear_preferred_zone",
        ):
            return

        eff_now = ev.get("now") if ev.get("now") is not None else now
        raw_x = ev.get("x") if ev.get("x") is not None else ev.get("px")
        raw_y = ev.get("y") if ev.get("y") is not None else ev.get("py")
        mb = ev.get("monitor_bounds")
        scale = ev.get("dpi_scale")
        mon_idx = ev.get("monitor_index")
        cspace = str(ev.get("coord_space") or "physical")

        if action in ("timer_start", "start_timer", "stopwatch_start"):
            self.start_cursor_timer(
                x=raw_x,
                y=raw_y,
                label=str(ev.get("label") or ev.get("title") or ""),
                reset=bool(ev.get("reset", True)),
                now=eff_now,
                monitor_bounds=mb,
                dpi_scale=scale,
                monitor_index=mon_idx,
                coord_space=cspace,
            )
        elif action in ("timer_pause", "pause_timer"):
            self.pause_cursor_timer(now=eff_now)
        elif action in ("timer_resume", "resume_timer"):
            self.resume_cursor_timer(now=eff_now)
        elif action in ("timer_reset", "reset_timer"):
            self.reset_cursor_timer(now=eff_now, keep_running=ev.get("keep_running"))
        elif action in ("timer_close", "close_timer", "timer_stop", "stop_timer"):
            self.close_cursor_timer()
        elif action in ("pin_zone", "pin_overlay_zone", "set_preferred_zone"):
            self.pin_overlay_zone(
                x=raw_x,
                y=raw_y,
                monitor_bounds=mb,
                dpi_scale=scale,
                monitor_index=mon_idx,
            )
        elif action in ("unpin_zone", "unpin_overlay_zone", "clear_preferred_zone"):
            self.unpin_overlay_zone()
        elif action in ("panel_upsert", "upsert_panel", "panel_update", "panel_show"):
            batch = ev.get("panels")
            if isinstance(batch, list) and batch:
                for idx, item in enumerate(batch[:_MAX_NAMED_PANELS]):
                    if not isinstance(item, dict):
                        continue
                    self.upsert_floating_panel(
                        str(item.get("panel_id") or item.get("id") or f"panel_{idx}"),
                        str(item.get("text") if item.get("text") is not None else (item.get("content") or "")),
                        streaming=bool(item.get("streaming", ev.get("streaming", False))),
                        x=item.get("x") if item.get("x") is not None else raw_x,
                        y=item.get("y") if item.get("y") is not None else raw_y,
                        bg_color=item.get("bg_color") if item.get("bg_color") is not None else item.get("background_color"),
                        text_color=item.get("text_color") if item.get("text_color") is not None else item.get("fg_color"),
                        font_size=item.get("font_size"),
                        title=str(item.get("title") or item.get("label") or ""),
                        surface=item.get("surface"),
                        anchor_side=item.get("anchor_side"),
                        anchor_mode=item.get("anchor_mode"),
                        stack_order=item.get("stack_order") if item.get("stack_order") is not None else idx,
                        use_preferred_zone=bool(item.get("use_preferred_zone", ev.get("use_preferred_zone", False))),
                        auto_place=bool(item.get("auto_place", ev.get("auto_place", False))),
                        monitor_bounds=item.get("monitor_bounds") or mb,
                        dpi_scale=item.get("dpi_scale") if item.get("dpi_scale") is not None else scale,
                        monitor_index=item.get("monitor_index") if item.get("monitor_index") is not None else mon_idx,
                        coord_space=str(item.get("coord_space") or cspace),
                        now=eff_now,
                    )
            else:
                self.upsert_floating_panel(
                    str(ev.get("panel_id") or ev.get("id") or "default"),
                    str(ev.get("text") if ev.get("text") is not None else (ev.get("content") or "")),
                    streaming=bool(ev.get("streaming", False)),
                    x=raw_x,
                    y=raw_y,
                    bg_color=ev.get("bg_color") if ev.get("bg_color") is not None else ev.get("background_color"),
                    text_color=ev.get("text_color") if ev.get("text_color") is not None else ev.get("fg_color"),
                    font_size=ev.get("font_size"),
                    title=str(ev.get("title") or ev.get("label") or ""),
                    surface=ev.get("surface"),
                    anchor_side=ev.get("anchor_side"),
                    anchor_mode=ev.get("anchor_mode"),
                    stack_order=ev.get("stack_order"),
                    use_preferred_zone=bool(ev.get("use_preferred_zone", False)),
                    auto_place=bool(ev.get("auto_place", False)),
                    monitor_bounds=mb,
                    dpi_scale=scale,
                    monitor_index=mon_idx,
                    coord_space=cspace,
                    now=eff_now,
                )
        elif action in (
            "panel_style", "restyle_panel", "style_panel",
            "panel_resize", "resize_panel",
            "panel_move", "move_panel",
        ):
            delta = self._resolve_size_delta(
                ev.get("font_size_delta") if ev.get("font_size_delta") is not None else ev.get("size_delta"),
                ev.get("size_action"),
            )
            target_id = str(ev.get("target") or ev.get("panel_id") or ev.get("id") or "default")
            self.restyle_floating_panel(
                target_id,
                bg_color=ev.get("bg_color") if ev.get("bg_color") is not None else ev.get("background_color"),
                text_color=ev.get("text_color") if ev.get("text_color") is not None else ev.get("fg_color"),
                font_size=ev.get("font_size"),
                font_size_delta=delta,
                x=raw_x,
                y=raw_y,
                move_to_cursor=bool(ev.get("move_to_cursor", False)),
                title=ev.get("title"),
                surface=ev.get("surface"),
                anchor_side=ev.get("anchor_side"),
                stack_order=ev.get("stack_order"),
                monitor_bounds=mb,
                dpi_scale=scale,
                coord_space=cspace,
            )
        elif action in ("panel_clear", "clear_panel", "clear_panels", "panels_clear"):
            self.clear_floating_panels(ev.get("panel_id") if ev.get("panel_id") is not None else ev.get("id"))
        elif action in ("walkthrough", "walkthrough_show", "show_walkthrough", "steps_show"):
            raw_steps = ev.get("steps")
            if isinstance(raw_steps, list):
                self.show_walkthrough(
                    raw_steps,
                    monitor_bounds=mb,
                    dpi_scale=scale,
                    monitor_index=mon_idx,
                    coord_space=cspace,
                    ttl_seconds=ev.get("ttl_seconds"),
                    now=eff_now,
                )
            else:
                self.clear_walkthrough()
        elif action in ("walkthrough_clear", "clear_walkthrough"):
            self.clear_walkthrough()
        elif action in ("checklist_upsert", "upsert_checklist", "checklist_show", "checklist_create"):
            raw_items = ev.get("items")
            if raw_items is None:
                raw_items = ev.get("steps") if ev.get("steps") is not None else (ev.get("tasks") or [])
            self.upsert_checklist_card(
                str(ev.get("card_id") or ev.get("id") or "default"),
                str(ev.get("title") or ev.get("label") or ""),
                list(raw_items) if isinstance(raw_items, (list, tuple)) else [],
                x=raw_x,
                y=raw_y,
                bg_color=ev.get("bg_color") if ev.get("bg_color") is not None else ev.get("background_color"),
                text_color=ev.get("text_color") if ev.get("text_color") is not None else ev.get("fg_color"),
                streaming=bool(ev.get("streaming", False)),
                monitor_bounds=mb,
                dpi_scale=scale,
                monitor_index=mon_idx,
                coord_space=cspace,
                now=eff_now,
            )
        elif action in ("checklist_check", "checklist_toggle", "check_checklist_item", "checklist_item_check"):
            cid = str(ev.get("card_id") or ev.get("id") or "default")
            one_based_flag = bool(ev.get("one_based", False))
            if ev.get("item_ref") is not None:
                ref = ev.get("item_ref")
            elif ev.get("item_number") is not None:
                ref = ev.get("item_number")
                one_based_flag = True
            elif ev.get("item") is not None:
                ref = ev.get("item")
            elif ev.get("index") is not None:
                ref = ev.get("index")
            else:
                ref = ev.get("label")
            if ref is not None:
                checked_val = bool(ev.get("checked", ev.get("done", True)))
                self.toggle_checklist_item(cid, ref, checked=checked_val, one_based=one_based_flag)
        elif action in ("checklist_clear", "clear_checklist", "clear_checklists"):
            self.clear_checklists(ev.get("card_id") if ev.get("card_id") is not None else ev.get("id"))
        elif action in ("scoreboard_upsert", "upsert_scoreboard", "scoreboard_show", "scoreboard_create"):
            raw_scores = ev.get("scores")
            if raw_scores is None:
                raw_scores = ev.get("players") if ev.get("players") is not None else (ev.get("items") or {})
            self.upsert_scoreboard(
                str(ev.get("board_id") or ev.get("id") or "default"),
                raw_scores,
                title=str(ev.get("title") or ev.get("label") or ""),
                x=raw_x,
                y=raw_y,
                bg_color=ev.get("bg_color") if ev.get("bg_color") is not None else ev.get("background_color"),
                text_color=ev.get("text_color") if ev.get("text_color") is not None else ev.get("fg_color"),
                monitor_bounds=mb,
                dpi_scale=scale,
                monitor_index=mon_idx,
                coord_space=cspace,
                now=eff_now,
            )
        elif action in ("scoreboard_increment", "increment_scoreboard", "scoreboard_add", "score_increment"):
            bid = str(ev.get("board_id") or ev.get("id") or "default")
            player_name = str(ev.get("player") or ev.get("name") or ev.get("label") or "").strip()
            raw_delta = ev.get("delta")
            if raw_delta is None:
                raw_delta = ev.get("points") if ev.get("points") is not None else ev.get("amount", 1)
            if player_name:
                self.increment_scoreboard(bid, player_name, delta=int(round(_safe_float(raw_delta, 1.0))))
        elif action in ("scoreboard_clear", "clear_scoreboard", "clear_scoreboards"):
            self.clear_scoreboards(ev.get("board_id") if ev.get("board_id") is not None else ev.get("id"))
        elif action in ("clear_all", "clear", "close_all"):
            self.close_cursor_timer()
            self.clear_floating_panels(None)
            self.clear_walkthrough()
            self.clear_checklists(None)
            self.clear_scoreboards(None)

    # ------------------------------------------------------------------ interactive click-through tracking
    def _poll_physical_cursor_logical(self) -> tuple[float, float] | None:
        if os.name != "nt" or os.environ.get("QT_QPA_PLATFORM") == "offscreen":
            return None
        try:
            pt = wintypes.POINT()
            if not ctypes.windll.user32.GetCursorPos(ctypes.byref(pt)):
                return None
            if self._monitor_bounds is not None:
                scale = self._dpi_scale if self._dpi_scale is not None else self._dpr_for_point(float(pt.x), float(pt.y))
                lx = (float(pt.x) - float(self._monitor_bounds["left"])) / scale
                ly = (float(pt.y) - float(self._monitor_bounds["top"])) / scale
                return (lx, ly)
            dpr = self._dpi_scale if self._dpi_scale is not None else self._dpr_for_point(float(pt.x), float(pt.y))
            geo = self.geometry()
            lx = (float(pt.x) / dpr) - float(geo.left())
            ly = (float(pt.y) / dpr) - float(geo.top())
            return (lx, ly)
        except Exception:
            return None

    @staticmethod
    def _primary_mouse_vk() -> int:
        try:
            if os.name == "nt" and ctypes.windll.user32.GetSystemMetrics(23):
                return 0x02  # VK_RBUTTON when SM_SWAPBUTTON (left-handed mouse) is active
        except Exception:
            pass
        return 0x01  # VK_LBUTTON

    def _poll_primary_button_state(self) -> tuple[bool, bool]:
        if os.name != "nt" or os.environ.get("QT_QPA_PLATFORM") == "offscreen":
            return (False, False)
        try:
            vk = self._primary_mouse_vk()
            raw = int(ctypes.windll.user32.GetAsyncKeyState(vk))
            return (bool(raw & 0x8000), bool(raw & 0x0001))
        except Exception:
            return (False, False)

    def _poll_left_button_down(self) -> bool:
        if os.name != "nt" or os.environ.get("QT_QPA_PLATFORM") == "offscreen":
            return False
        try:
            vk = self._primary_mouse_vk()
            raw = int(ctypes.windll.user32.GetAsyncKeyState(vk))
            return bool(raw & (0x8000 | 0x0001))
        except Exception:
            return False

    @staticmethod
    def _window_title_for_hwnd(u32: Any, hwnd: int) -> str:
        if not hwnd:
            return ""
        try:
            ln = int(u32.GetWindowTextLengthW(hwnd))
            if ln <= 0:
                return ""
            buf = ctypes.create_unicode_buffer(ln + 1)
            u32.GetWindowTextW(hwnd, buf, ln + 1)
            return buf.value.strip()
        except Exception:
            return ""

    def _poll_foreground_title(self) -> str:
        if os.name != "nt" or os.environ.get("QT_QPA_PLATFORM") == "offscreen":
            return ""
        try:
            u32 = ctypes.windll.user32
            hwnd = int(u32.GetForegroundWindow() or 0)
            return self._window_title_for_hwnd(u32, hwnd)
        except Exception:
            return ""

    def _default_window_probe(self, anchor_hwnd: int | None) -> dict[str, Any] | None:
        if os.name != "nt" or os.environ.get("QT_QPA_PLATFORM") == "offscreen":
            return None
        try:
            u32 = ctypes.windll.user32
            fg_hwnd = int(u32.GetForegroundWindow() or 0)
            fg_title = self._window_title_for_hwnd(u32, fg_hwnd) if fg_hwnd else ""
            anchor_exists = True
            anchor_minimized = False
            cur_rect: dict[str, int] | None = None
            if anchor_hwnd:
                anchor_exists = bool(u32.IsWindow(anchor_hwnd))
                if anchor_exists:
                    anchor_minimized = bool(u32.IsIconic(anchor_hwnd))
                    if not anchor_minimized:
                        rc = wintypes.RECT()
                        if u32.GetWindowRect(anchor_hwnd, ctypes.byref(rc)):
                            w = int(rc.right - rc.left)
                            h = int(rc.bottom - rc.top)
                            if w > 0 and h > 0:
                                cur_rect = {"x": int(rc.left), "y": int(rc.top), "w": w, "h": h}
            return {
                "foreground_hwnd": fg_hwnd,
                "foreground_title": fg_title,
                "anchor_exists": anchor_exists,
                "anchor_minimized": anchor_minimized,
                "anchor_rect": cur_rect,
            }
        except Exception:
            return None

    def check_anchor_validity(self, probe_override: dict[str, Any] | None = None) -> str | None:
        """Clears marks on window close/minimize/change/off-screen; delta-reanchors when same window moves/resizes."""
        if not self._annotations:
            return None
        probe_data: dict[str, Any] | None = probe_override
        if probe_data is None:
            probe_fn = self._window_probe or self._default_window_probe
            try:
                probe_data = probe_fn(self._anchor_hwnd)
            except Exception:
                probe_data = None

        if probe_data is None:
            if self.check_active_window_changed():
                return "window_changed"
            return None

        if self._anchor_hwnd is not None:
            if probe_data.get("anchor_exists") is False:
                self.clear_guidance(reason="window_closed", notify_bus=True)
                return "window_closed"
            if probe_data.get("anchor_minimized") is True:
                self.clear_guidance(reason="window_closed", notify_bus=True)
                return "window_closed"

            ignored = self._collect_ignored_hwnds()
            fg_raw = probe_data.get("foreground_hwnd")
            fg_title = str(probe_data.get("foreground_title") or "").strip()
            try:
                fg_hwnd = int(fg_raw) if fg_raw is not None else 0
            except (TypeError, ValueError):
                fg_hwnd = 0

            if fg_hwnd > 0 and fg_hwnd != self._anchor_hwnd:
                if fg_hwnd not in ignored and not _is_nova_window_title(fg_title):
                    self.clear_guidance(reason="window_changed", notify_bus=True)
                    return "window_changed"

            cur_rect = _parse_anchor_rect(probe_data.get("anchor_rect"))
            if self._anchor_rect is not None and cur_rect is not None:
                tol = self.ANCHOR_MOVE_TOLERANCE_PX
                dx = cur_rect["x"] - self._anchor_rect["x"]
                dy = cur_rect["y"] - self._anchor_rect["y"]
                dw = cur_rect["w"] - self._anchor_rect["w"]
                dh = cur_rect["h"] - self._anchor_rect["h"]
                if (
                    abs(dx) > tol
                    or abs(dy) > tol
                    or abs(dw) > tol
                    or abs(dh) > tol
                ):
                    if self._monitor_bounds is not None:
                        mb_l = int(self._monitor_bounds["left"])
                        mb_t = int(self._monitor_bounds["top"])
                        mb_r = mb_l + max(1, int(self._monitor_bounds["width"]))
                        mb_b = mb_t + max(1, int(self._monitor_bounds["height"]))
                        w_l = int(cur_rect["x"])
                        w_t = int(cur_rect["y"])
                        w_r = w_l + int(cur_rect["w"])
                        w_b = w_t + int(cur_rect["h"])
                        if w_r <= mb_l or w_l >= mb_r or w_b <= mb_t or w_t >= mb_b:
                            self.clear_guidance(reason="window_moved", notify_bus=True)
                            return "window_moved"
                    if abs(dx) > tol or abs(dy) > tol:
                        self._translate_annotations_by_delta(float(dx), float(dy))
                    self._anchor_rect = dict(cur_rect)
                    self.update()

            if fg_title and (fg_hwnd == 0 or fg_hwnd == self._anchor_hwnd):
                if self.check_active_window_changed(current_title=fg_title):
                    return "window_changed"
            return None

        fg_title = str(probe_data.get("foreground_title") or "").strip()
        if self.check_active_window_changed(current_title=fg_title or None):
            return "window_changed"
        return None

    @staticmethod
    def _app_family_token(window_title: str) -> str:
        raw = str(window_title or "").strip().lower()
        if not raw:
            return ""
        parts = [p.strip() for p in raw.split(" - ") if p.strip()]
        return parts[-1] if parts else raw

    @staticmethod
    def _is_browser_family(family_token: str) -> bool:
        low = str(family_token or "").strip().lower()
        return any(tok in low for tok in _BROWSER_FAMILY_TOKENS)

    def check_active_window_changed(self, current_title: str | None = None) -> bool:
        """Clears stale page annotations if the user switches app window or unrelated browser site/tab."""
        if not self._annotations or not self._source_window_title:
            return False
        fg = self._poll_foreground_title() if current_title is None else str(current_title or "").strip()
        if not fg:
            return False
        low = fg.lower()
        if "nova" in low or "jarvis" in low or "skydive" in low:
            return False
        src_low = self._source_window_title.lower()
        if low == src_low:
            return False
        src_fam = self._app_family_token(self._source_window_title)
        fg_fam = self._app_family_token(fg)
        if src_fam and fg_fam and src_fam != fg_fam and src_fam not in low and fg_fam not in src_low:
            self.clear_guidance(reason="window_changed", notify_bus=True)
            return True
        if src_fam and fg_fam and src_fam == fg_fam and self._is_browser_family(src_fam):
            src_parts = [p.strip().lower() for p in self._source_window_title.split(" - ") if p.strip()]
            fg_parts = [p.strip().lower() for p in fg.split(" - ") if p.strip()]
            if len(src_parts) >= 3:
                src_site = src_parts[-2]
                if src_site and src_site not in low:
                    self.clear_guidance(reason="window_changed", notify_bus=True)
                    return True
            if len(fg_parts) >= 3:
                fg_site = fg_parts[-2]
                if fg_site and fg_site not in src_low:
                    self.clear_guidance(reason="window_changed", notify_bus=True)
                    return True
            if len(src_parts) == 2 and len(fg_parts) == 2:
                src_page, fg_page = src_parts[0], fg_parts[0]
                if (
                    src_page != fg_page
                    and fg_page not in _BROWSER_SUBPAGE_TOKENS
                    and src_page not in fg_page
                    and fg_page not in src_page
                ):
                    self.clear_guidance(reason="window_changed", notify_bus=True)
                    return True
        return False

    def _annotation_logical_center(
        self,
        ann: dict[str, Any],
        *,
        view_w: float,
        view_h: float,
        dpr: float | None = None,
    ) -> tuple[float, float, float, float]:
        eff_dpr = dpr if dpr is not None else self._dpi_scale
        if self._monitor_bounds is not None:
            lx, ly, lw, lh = self.physical_to_logical(
                ann["x"],
                ann["y"],
                ann["width"],
                ann["height"],
                dpr=eff_dpr,
                monitor_bounds=self._monitor_bounds,
            )
        else:
            lx, ly, lw, lh = self.physical_to_logical(
                ann["x"],
                ann["y"],
                ann["width"],
                ann["height"],
                dpr=eff_dpr,
            )
            geo = self.geometry()
            if geo.isValid() and (geo.left() != 0 or geo.top() != 0):
                lx -= float(geo.left())
                ly -= float(geo.top())
        lx = _clamp(lx, 0.0, max(0.0, view_w))
        ly = _clamp(ly, 0.0, max(0.0, view_h))
        return lx, ly, lw, lh

    def update_cursor_interaction(
        self,
        cursor_lx: float,
        cursor_ly: float,
        left_down: bool,
        *,
        dpr: float | None = None,
        now: float | None = None,
        was_pressed: bool = False,
        complete_on_release: bool = False,
    ) -> dict[str, Any]:
        """Interactive click-through tracking: highlights target on hover and completes step on click."""
        if not self._annotations:
            self._prev_left_down = bool(left_down)
            self._pressed_step = None
            return {"hovered": None, "completed": None}
        ts = time.monotonic() if now is None else _safe_float(now, time.monotonic())
        prev_down = self._prev_left_down
        cur_down = bool(left_down)
        press_edge = cur_down and not prev_down
        release_edge = (not cur_down) and prev_down
        fast_tap = (not cur_down) and (not prev_down) and bool(was_pressed)
        self._prev_left_down = cur_down

        pt = QPointF(float(cursor_lx), float(cursor_ly))
        view_w = float(max(1, self.width()))
        view_h = float(max(1, self.height()))
        hovered_step: int | None = None
        hovered_ann: dict[str, Any] | None = None
        completed_ann: dict[str, Any] | None = None
        bus = getattr(self.runtime, "event_bus", None)

        for ann in self._annotations:
            if ann.get("layout_rect") is not None:
                # Skydive-style persistence: overlay is WS_EX_TRANSPARENT click-through,
                # so moving the mouse over written text must never hide or flicker it.
                ann["reveal_underneath"] = False
            if ann.get("completed") or ann.get("direct_note"):
                ann["hovered"] = False
                continue
            if ann["kind"] == "circle":
                cx, cy, rx, ry, _sw = self._compute_oval_geometry(
                    ann,
                    view_w=view_w,
                    view_h=view_h,
                    dpr=dpr,
                    pulse=0.0,
                )
                t_rect = QRectF(cx - rx, cy - ry, rx * 2.0, ry * 2.0).adjusted(-8.0, -8.0, 8.0, 8.0)
            else:
                lx, ly, lw, lh = self._annotation_logical_center(
                    ann,
                    view_w=view_w,
                    view_h=view_h,
                    dpr=dpr,
                )
                t_rect = self._compute_target_rect(ann["kind"], lx, ly, lw, lh, pulse=0.0).adjusted(-8.0, -8.0, 8.0, 8.0)
            inside = t_rect.contains(pt)
            ann["hovered"] = inside
            if inside and hovered_ann is None:
                hovered_step = int(ann["step_number"])
                hovered_ann = ann

        if complete_on_release:
            if press_edge:
                self._pressed_step = hovered_step
            elif release_edge:
                if (
                    self._pressed_step is not None
                    and hovered_ann is not None
                    and hovered_step == self._pressed_step
                ):
                    completed_ann = hovered_ann
                self._pressed_step = None
            elif fast_tap and hovered_ann is not None:
                completed_ann = hovered_ann
                self._pressed_step = None
        else:
            if (press_edge or fast_tap) and hovered_ann is not None:
                completed_ann = hovered_ann

        if completed_ann is not None:
            completed_ann["completed"] = True
            completed_ann["completed_at"] = ts
            completed_ann["expires_at"] = min(float(completed_ann["expires_at"]), ts + self._completed_hold_s)

        if hovered_step != self._hovered_step:
            self._hovered_step = hovered_step
            if hovered_step is not None and bus is not None and hasattr(bus, "publish"):
                bus.publish("agent.guidance_interaction", {"action": "hovered", "step_number": hovered_step})

        if completed_ann is not None and bus is not None and hasattr(bus, "publish"):
            remaining = sum(1 for a in self._annotations if not a.get("completed"))
            bus.publish(
                "agent.guidance_interaction",
                {
                    "action": "completed",
                    "step_number": int(completed_ann["step_number"]),
                    "label": str(completed_ann.get("label") or ""),
                    "remaining": remaining,
                },
            )

        return {"hovered": hovered_step, "completed": int(completed_ann["step_number"]) if completed_ann else None}

    def prune_expired(self, now: float | None = None) -> bool:
        ts = time.monotonic() if now is None else _safe_float(now, time.monotonic())
        expired_any = False
        if self._walkthrough_steps:
            kept_wt = [s for s in self._walkthrough_steps if s.get("expires_at") is None or ts < float(s["expires_at"])]
            if len(kept_wt) != len(self._walkthrough_steps):
                self._walkthrough_steps = kept_wt
                if not self._walkthrough_steps:
                    self._last_walkthrough_rects.clear()
                self._invalidate_widget_layer_caches()
                expired_any = True
        if self._annotations:
            kept = [ann for ann in self._annotations if ts < ann["expires_at"]]
            if len(kept) != len(self._annotations):
                expired_any = True
            if not kept:
                # Keep self._annotations non-empty until clear_guidance() runs so
                # notify_bus=True sees had_marks=True and emits ttl_expired.
                self.clear_guidance(
                    reason="ttl_expired",
                    notify_bus=not self.has_active_floating_widgets,
                )
                return True
            self._annotations = kept
        if expired_any and not self._has_any_visual_content():
            self._timer.stop()
            if self.isVisible():
                self.hide()
            else:
                self.update()
        return expired_any

    def process_pending_events(self, *, now: float | None = None) -> bool:
        changed = False
        try:
            while True:
                topic, ev = self._q.get_nowait()
                origin = ev.pop("_origin_turn", None)
                act_low = str(ev.get("action") or "").strip().lower()
                if origin and origin.cancelled() and topic in (
                    "agent.guidance",
                    "agent.floating_widget",
                    "agent.task_pill",
                    "agent.thinking",
                    "agent.skydive_bar",
                    "agent.acting",
                ) and act_low not in (
                    "clear",
                    "timer_close",
                    "panel_clear",
                    "walkthrough_clear",
                    "clear_walkthrough",
                    "checklist_clear",
                    "clear_checklist",
                    "clear_checklists",
                    "scoreboard_clear",
                    "clear_scoreboard",
                    "clear_scoreboards",
                    "clear_all",
                    "unpin_zone",
                ):
                    continue
                changed = True
                if topic == "agent.safety_stop":
                    self.clear_guidance(reason="safety_stop", notify_bus=True, clear_widgets=True)
                    continue
                if topic == "agent.paused":
                    if bool(ev.get("paused", True)):
                        self._paused_suppressed = True
                        if self._cursor_timer_active():
                            self.pause_cursor_timer(now=now)
                        self._named_panels.clear()
                        self._last_panel_rects.clear()
                        self._walkthrough_steps.clear()
                        self._last_walkthrough_rects.clear()
                        self._checklists.clear()
                        self._last_checklist_rects.clear()
                        self._scoreboards.clear()
                        self._last_scoreboard_rects.clear()
                        self._invalidate_widget_layer_caches()
                        self.clear_guidance(reason="paused", notify_bus=True)
                    else:
                        self._paused_suppressed = False
                        if self._has_any_visual_content():
                            self._ensure_overlay_visible_for_widgets()
                    continue
                if topic == "agent.voice_state":
                    v_state = str(ev.get("state") or "").strip().lower()
                    if v_state == "stopped":
                        self.clear_guidance(reason="safety_stop", notify_bus=True, clear_widgets=True)
                    elif v_state == "paused":
                        self._paused_suppressed = True
                        if self._cursor_timer_active():
                            self.pause_cursor_timer(now=now)
                        self._named_panels.clear()
                        self._last_panel_rects.clear()
                        self._walkthrough_steps.clear()
                        self._last_walkthrough_rects.clear()
                        self._checklists.clear()
                        self._last_checklist_rects.clear()
                        self._scoreboards.clear()
                        self._last_scoreboard_rects.clear()
                        self._invalidate_widget_layer_caches()
                        self.clear_guidance(reason="paused", notify_bus=True)
                    elif v_state in ("listening", "idle", "speaking", "thinking", "acting"):
                        self._paused_suppressed = False
                    continue
                if topic == "agent.floating_widget":
                    self._handle_floating_widget_event(ev, now=now)
                    continue
                if topic != "agent.guidance":
                    continue
                action = act_low or "show"
                if action in ("clear", "hide", "stop"):
                    clear_id = ev.get("note_id") if ev.get("note_id") is not None else ev.get("id")
                    if clear_id is not None and str(clear_id).strip():
                        self.clear_screen_notes(str(clear_id).strip(), reason=str(ev.get("reason") or "cleared"))
                    else:
                        self.clear_guidance(reason=str(ev.get("reason") or "cleared"))
                elif action in ("show", "upsert", "note_upsert", "note_update"):
                    raw_anns = ev.get("annotations")
                    if not isinstance(raw_anns, list):
                        if action in ("upsert", "note_upsert", "note_update") or ev.get("note_id") is not None:
                            raw_anns = [
                                {
                                    "shape": "note",
                                    "note_id": ev.get("note_id") or ev.get("id"),
                                    "text": ev.get("text") if ev.get("text") is not None else "",
                                    "streaming": bool(ev.get("streaming", False)),
                                    "keep_visible": bool(ev.get("keep_visible", False)),
                                    "surface": ev.get("surface"),
                                    "anchor_side": ev.get("anchor_side"),
                                    "bg_color": ev.get("bg_color") if ev.get("bg_color") is not None else ev.get("background_color"),
                                    "text_color": ev.get("text_color") if ev.get("text_color") is not None else ev.get("fg_color"),
                                    "font_size": ev.get("font_size"),
                                    "title": ev.get("title"),
                                    "prefer_bare": bool(ev.get("prefer_bare", False)),
                                    "localization_source": ev.get("localization_source") or "",
                                    "is_live_reply": bool(ev.get("is_live_reply", False)),
                                }
                            ]
                        else:
                            self.clear_guidance(reason="empty_annotations")
                            continue
                    enriched_anns: list[dict[str, Any]] = []
                    for item in raw_anns:
                        if not isinstance(item, dict):
                            continue
                        copied = dict(item)
                        for shared_key in (
                            "note_id", "streaming", "keep_visible", "localization_source",
                            "is_live_reply", "surface", "anchor_side", "bg_color",
                            "text_color", "font_size", "title", "prefer_bare",
                        ):
                            if copied.get(shared_key) is None and ev.get(shared_key) is not None:
                                copied[shared_key] = ev[shared_key]
                        enriched_anns.append(copied)
                    self.show_annotations(
                        enriched_anns,
                        ttl_seconds=ev.get("ttl_seconds"),
                        goal=str(ev.get("goal") or ""),
                        source_window_title=str(ev.get("source_window_title") or ""),
                        anchor_hwnd=ev.get("anchor_hwnd"),
                        anchor_title=str(ev.get("anchor_title") or ""),
                        anchor_rect=ev.get("anchor_rect"),
                        monitor_index=ev.get("monitor_index"),
                        monitor_bounds=ev.get("monitor_bounds"),
                        dpi_scale=ev.get("dpi_scale"),
                        timing_ms=ev.get("timing_ms"),
                        localization_source=str(ev.get("localization_source") or ""),
                        replace_live_replies=bool(ev.get("replace_live_replies", False)),
                        is_live_reply=bool(ev.get("is_live_reply", False)),
                        now=now,
                    )
                elif action in ("note_restyle", "restyle", "style", "note_style"):
                    delta = self._resolve_size_delta(
                        ev.get("font_size_delta") if ev.get("font_size_delta") is not None else ev.get("size_delta"),
                        ev.get("size_action"),
                    )
                    target = ev.get("note_id") if ev.get("note_id") is not None else (
                        ev.get("step_number") if ev.get("step_number") is not None else ev.get("id")
                    )
                    raw_x = ev.get("x") if ev.get("x") is not None else ev.get("px")
                    raw_y = ev.get("y") if ev.get("y") is not None else ev.get("py")
                    self.restyle_annotations(
                        target,
                        bg_color=ev.get("bg_color") if ev.get("bg_color") is not None else ev.get("background_color"),
                        text_color=ev.get("text_color") if ev.get("text_color") is not None else ev.get("fg_color"),
                        font_size=ev.get("font_size"),
                        font_size_delta=delta,
                        surface=ev.get("surface"),
                        title=ev.get("title"),
                        x=raw_x,
                        y=raw_y,
                        move_to_cursor=bool(ev.get("move_to_cursor", False)),
                        anchor_side=ev.get("anchor_side"),
                        coord_space=str(ev.get("coord_space") or "physical"),
                        now=now,
                    )
                elif action == "move":
                    raw_x = ev.get("x") if ev.get("x") is not None else ev.get("px")
                    raw_y = ev.get("y") if ev.get("y") is not None else ev.get("py")
                    if ev.get("step_number") is not None and raw_x is not None and raw_y is not None:
                        self.move_annotation(ev["step_number"], raw_x, raw_y, now=now)
                    elif raw_x is not None or raw_y is not None or ev.get("move_to_cursor"):
                        self.restyle_annotations(
                            ev.get("note_id") or ev.get("id"),
                            x=raw_x,
                            y=raw_y,
                            move_to_cursor=bool(ev.get("move_to_cursor", False)),
                            now=now,
                        )
                elif action == "resize":
                    raw_w = ev.get("width") if ev.get("width") is not None else ev.get("w")
                    raw_h = ev.get("height") if ev.get("height") is not None else ev.get("h")
                    if ev.get("step_number") is not None and raw_w is not None and raw_h is not None:
                        self.resize_annotation(ev["step_number"], raw_w, raw_h, now=now)
                    else:
                        delta = self._resolve_size_delta(
                            ev.get("font_size_delta") if ev.get("font_size_delta") is not None else ev.get("size_delta"),
                            ev.get("size_action"),
                        )
                        self.restyle_annotations(
                            ev.get("note_id") or ev.get("id"),
                            font_size=ev.get("font_size"),
                            font_size_delta=delta,
                            now=now,
                        )
                elif action in ("copy", "duplicate"):
                    target = (
                        ev.get("note_id")
                        if ev.get("note_id") is not None
                        else (ev.get("step_number") if ev.get("step_number") is not None else ev.get("id"))
                    )
                    if target is not None:
                        raw_dx = _safe_float(ev.get("dx"), 24.0) if ev.get("dx") is not None else 24.0
                        raw_dy = _safe_float(ev.get("dy"), 24.0) if ev.get("dy") is not None else 24.0
                        if self.copy_annotation(target, dx=raw_dx, dy=raw_dy, now=now) is not None:
                            changed = True
                elif action in ("delete", "remove"):
                    if ev.get("step_number") is not None:
                        self.delete_annotation(ev["step_number"])
                    elif ev.get("note_id") is not None:
                        self.clear_screen_notes(str(ev["note_id"]), reason="deleted")
        except queue.Empty:
            pass
        return changed

    # ------------------------------------------------------------------ Qt lifecycle
    def showEvent(self, event) -> None:  # noqa: N802 - Qt API
        super().showEvent(event)
        self._apply_win32_click_through()
        if not self._closed and not self._timer.isActive():
            self._timer.start(self.TICK_MS)

    def hideEvent(self, event) -> None:  # noqa: N802 - Qt API
        self._timer.stop()
        super().hideEvent(event)

    def _has_active_animation(self, now: float) -> bool:
        if self._cursor_timer_active():
            t = self._cursor_timer or {}
            if not bool(t.get("paused", False)):
                return True
        for ann in self._annotations:
            if bool(ann.get("streaming", False)):
                return True
            if ann.get("kind") in ("circle", "arrow", "box", "highlight"):
                return True
            if ann.get("_anim_from_rect") is not None and ann.get("_anim_start_ts") is not None:
                if (now - _safe_float(ann.get("_anim_start_ts"), now)) < GLIDE_ANIM_SECONDS + 0.08:
                    return True
            created_at = _safe_float(ann.get("created_at"), -1.0)
            if created_at >= 0.0 and not bool(ann.get("_synthetic_clock", False)):
                if 0.0 <= (now - created_at) < max(ENTRANCE_ANIM_SECONDS, self.DRAW_DURATION_S) + 0.08:
                    return True
            exp_at = _safe_float(ann.get("expires_at"), math.inf)
            if math.isfinite(exp_at) and not bool(ann.get("_synthetic_clock", False)):
                if (exp_at - now) <= 0.75:
                    return True
        return False

    def _tick(self) -> None:
        self._phase = (self._phase + 0.18) % (math.tau * 100.0)
        dirty = bool(self.process_pending_events())
        if self._closed or not self.isVisible():
            self._timer.stop()
            return
        if self.advance_temporal_ticks():
            dirty = True
        if not self._has_any_visual_content():
            self.clear_guidance()
            return
        if self._annotations:
            if self.check_anchor_validity() is not None and not self._has_any_visual_content():
                return
            cur_pt = self._poll_physical_cursor_logical()
            if cur_pt is not None and self._annotations:
                is_down, was_pressed = self._poll_primary_button_state()
                prev_hov = self._hovered_step
                res_i = self.update_cursor_interaction(
                    cur_pt[0],
                    cur_pt[1],
                    is_down,
                    was_pressed=was_pressed,
                    complete_on_release=True,
                )
                if res_i.get("hovered") != prev_hov or res_i.get("completed") is not None:
                    dirty = True
            if self.prune_expired():
                dirty = True
            if self._annotations and self.reposition_obstructed_notes():
                dirty = True
        elif self._walkthrough_steps:
            if self.prune_expired():
                dirty = True
        if self.isVisible() and self._has_any_visual_content():
            if dirty or self._has_active_animation(time.monotonic()):
                self.update()

    def closeEvent(self, event) -> None:  # noqa: N802 - Qt API
        if not self._closed:
            self._closed = True
            if self.runtime is not None:
                try:
                    self.runtime._guidance_overlay_active = False
                except Exception:
                    pass
            self._annotations.clear()
            self._cursor_timer = None
            self._named_panels.clear()
            self._last_panel_rects.clear()
            self._walkthrough_steps.clear()
            self._last_walkthrough_rects.clear()
            self._checklists.clear()
            self._last_checklist_rects.clear()
            self._scoreboards.clear()
            self._last_scoreboard_rects.clear()
            self._temporal_callbacks.clear()
            self._preferred_anchor_pos = None
            self._goal = ""
            self._timer.stop()
            bus = getattr(self.runtime, "event_bus", None)
            if bus is not None and hasattr(bus, "unsubscribe"):
                for attr in (
                    "_guidance_sub_id",
                    "_floating_widget_sub_id",
                    "_stop_sub_id",
                    "_paused_sub_id",
                    "_voice_state_sub_id",
                ):
                    sub_id = getattr(self, attr, None)
                    if sub_id is not None:
                        try:
                            bus.unsubscribe(sub_id)
                        except Exception:
                            pass
                        setattr(self, attr, None)
        super().closeEvent(event)

    # ------------------------------------------------------------------ rendering
    def paintEvent(self, _event) -> None:  # noqa: N802 - Qt API
        p = QPainter(self)
        self._in_paint_event = True
        try:
            if not self._has_any_visual_content():
                p.setCompositionMode(QPainter.CompositionMode.CompositionMode_Clear)
                p.fillRect(self.rect(), Qt.GlobalColor.transparent)
                return
            self.render_annotations(
                p,
                self.width(),
                self.height(),
                dpr=None,
                phase=None,
                now=time.monotonic(),
            )
        finally:
            self._in_paint_event = False
            p.end()

    def render_annotations(
        self,
        p: QPainter,
        view_w: float,
        view_h: float,
        *,
        dpr: float | None = None,
        phase: float | None = None,
        draw_progress: float | None = None,
        now: float | None = None,
    ) -> None:
        """Draws all active Skydive annotations, floating panels, and cursor stopwatch onto any QPainter."""
        if not self._has_any_visual_content() or view_w <= 0 or view_h <= 0:
            return
        t0 = time.perf_counter()
        p.save()
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        p.setRenderHint(QPainter.RenderHint.TextAntialiasing, True)

        cur_phase = self._phase if phase is None else phase
        pulse = 0.5 + 0.5 * math.sin(cur_phase)
        scale = None if dpr is None else max(1.0, _safe_float(dpr, 1.0))
        eff_now = time.monotonic() if now is None else _safe_float(now, time.monotonic())
        vw = float(view_w)
        vh = float(view_h)
        dev_dpr = self._painter_device_dpr(p)
        frame_theme: str | None = (
            self._resolve_note_theme(None, refresh=False) if self._backdrop_luminance_probe is not None else None
        )
        self._last_walkthrough_rects.clear()
        placed_walkthrough_pills: list[QRectF] = []

        if self._annotations:
            multi_step = len(self._annotations) > 1
            for ann in self._annotations:
                if draw_progress is not None:
                    prog = _clamp(_safe_float(draw_progress, 1.0), 0.05, 1.0)
                elif phase is not None:
                    prog = 1.0
                else:
                    created_at = _safe_float(ann.get("created_at"), eff_now - self.DRAW_DURATION_S)
                    t = _clamp((eff_now - created_at) / self.DRAW_DURATION_S, 0.08, 1.0)
                    prog = 1.0 - (1.0 - t) ** 3

                self._paint_single_annotation(
                    p,
                    ann,
                    view_w=vw,
                    view_h=vh,
                    dpr=scale,
                    pulse=pulse,
                    progress=prog,
                    multi_step=multi_step,
                    placed_walkthrough_pills=placed_walkthrough_pills,
                    now=now,
                )

        if self._walkthrough_steps:
            self._paint_walkthrough_steps(
                p,
                view_w=vw,
                view_h=vh,
                dpr=scale,
                pulse=pulse,
                draw_progress=draw_progress,
                phase=phase,
                now=eff_now,
                placed_pills=placed_walkthrough_pills,
                dev_dpr=dev_dpr,
                frame_theme=frame_theme,
            )

        if self._named_panels:
            self._paint_floating_panels(
                p,
                view_w=vw,
                view_h=vh,
                dpr=scale,
                pulse=pulse,
                dev_dpr=dev_dpr,
                frame_theme=frame_theme,
            )
        else:
            self._last_panel_rects.clear()

        if self._checklists:
            self._paint_checklists(
                p,
                view_w=vw,
                view_h=vh,
                dpr=scale,
                pulse=pulse,
                dev_dpr=dev_dpr,
                frame_theme=frame_theme,
            )
        else:
            self._last_checklist_rects.clear()

        if self._scoreboards:
            self._paint_scoreboards(
                p,
                view_w=vw,
                view_h=vh,
                dpr=scale,
                pulse=pulse,
                dev_dpr=dev_dpr,
                frame_theme=frame_theme,
            )
        else:
            self._last_scoreboard_rects.clear()

        if self._cursor_timer_active():
            self._paint_cursor_timer(
                p,
                view_w=vw,
                view_h=vh,
                dpr=scale,
                pulse=pulse,
                now=eff_now,
                dev_dpr=dev_dpr,
                frame_theme=frame_theme,
            )

        p.restore()
        self._last_render_ms = round((time.perf_counter() - t0) * 1000.0, 3)

    def _paint_single_annotation(
        self,
        p: QPainter,
        ann: dict[str, Any],
        *,
        view_w: float,
        view_h: float,
        dpr: float | None,
        pulse: float,
        progress: float,
        multi_step: bool,
        placed_walkthrough_pills: list[QRectF] | None = None,
        now: float | None = None,
    ) -> None:
        kind = ann["kind"]
        if (
            ann.get("explicit_step_number") is not None
            and ann.get("target_x") is not None
            and ann.get("target_y") is not None
            and kind != "note"
        ):
            self._paint_single_walkthrough_step(
                p,
                {
                    "step_number": int(ann["explicit_step_number"]),
                    "label": str(ann.get("label") or self._goal or f"Paso {ann['explicit_step_number']}"),
                    "note": str(ann.get("note") or ""),
                    "x": float(ann["x"]),
                    "y": float(ann["y"]),
                    "target_x": float(ann["target_x"]),
                    "target_y": float(ann["target_y"]),
                    "auto_offset_pill": math.hypot(
                        float(ann["x"]) - float(ann["target_x"]),
                        float(ann["y"]) - float(ann["target_y"]),
                    )
                    < 18.0,
                    "color": str(ann.get("color") or DEFAULT_GUIDE_COLOR),
                    "monitor_bounds": self._monitor_bounds,
                    "dpi_scale": self._dpi_scale,
                    "resolved_theme": ann.get("resolved_theme"),
                },
                view_w=view_w,
                view_h=view_h,
                dpr=dpr,
                pulse=pulse,
                progress=progress,
                placed_pills=placed_walkthrough_pills if placed_walkthrough_pills is not None else [],
            )
            return

        eff_multi_step = multi_step or (ann.get("explicit_step_number") is not None and kind != "note")
        is_hovered = bool(ann.get("hovered", False))
        is_completed = bool(ann.get("completed", False))
        color = QColor("#10b981") if is_completed else _safe_color(ann.get("color"))
        lx, ly, lw, lh = self._annotation_logical_center(
            ann,
            view_w=view_w,
            view_h=view_h,
            dpr=dpr,
        )
        seed = int(ann["step_number"]) * 73 + int(round(lx)) * 13 + int(round(ly)) * 29

        if kind == "note":
            is_plain_note = bool(ann.get("auto_note") or ann.get("direct_note"))
            if is_plain_note:
                multi_step = False
            note_rect = ann.get("layout_rect") or self._compute_contextual_note_rect(
                ann,
                lx,
                ly,
                view_w=view_w,
                view_h=view_h,
                dpr=dpr,
                multi_step=multi_step,
            )
            if ann.get("layout_rect") and not QRectF(0, 0, view_w, view_h).contains(note_rect):
                note_rect = self._compute_note_rect(ann, lx, ly, view_w=view_w, view_h=view_h)
            self._last_note_rect = QRectF(note_rect)
            self._last_note_streaming = bool(ann.get("streaming", False))
            self._last_note_kind = str(ann.get("note_kind") or "note")
            self._last_note_display_text = self.note_display_text(ann)
            if ann.get("reveal_underneath"):
                return
            self._draw_whiteboard_note(
                p,
                note_rect,
                ann=ann,
                color=color,
                progress=progress,
                pulse=pulse,
                multi_step=multi_step,
                now=now,
            )
            return

        oval_stroke_w = float(self.OVAL_STROKE_WIDTH)
        if kind == "circle":
            cx, cy, rx, ry, oval_stroke_w = self._compute_oval_geometry(
                ann,
                view_w=view_w,
                view_h=view_h,
                dpr=dpr,
                pulse=pulse,
            )
            target_rect = QRectF(cx - rx, cy - ry, rx * 2.0, ry * 2.0)
        else:
            target_rect = self._compute_target_rect(kind, lx, ly, lw, lh, pulse=pulse)
        pill_rect = self._measure_pill_rect(
            ann,
            target_rect,
            view_w=view_w,
            view_h=view_h,
            multi_step=eff_multi_step,
        )

        # Interactive luminous hover fill when user's cursor enters the highlighted control
        if (is_hovered or is_completed) and kind in ("circle", "box", "arrow", "highlight"):
            p.setPen(Qt.PenStyle.NoPen)
            glow_a = 38 if is_completed else 28
            p.setBrush(QColor(color.red(), color.green(), color.blue(), glow_a))
            if kind in ("box", "highlight"):
                p.drawRoundedRect(target_rect, 9.0, 9.0)
            else:
                p.drawEllipse(target_rect)

        # Draw organic hand-drawn ink highlight tightly around target
        if kind == "circle":
            edge_pad = min(oval_stroke_w * 0.5 + 1.5, view_w * 0.25, view_h * 0.25)
            clip_rect = QRectF(
                edge_pad,
                edge_pad,
                max(1.0, view_w - 2.0 * edge_pad),
                max(1.0, view_h - 2.0 * edge_pad),
            )
            self._draw_hand_drawn_loop(
                p,
                target_rect.center(),
                target_rect.width() / 2.0,
                color,
                ry=target_rect.height() / 2.0,
                pulse=min(1.0, pulse + (0.45 if is_hovered else 0.0)),
                progress=progress,
                seed=seed,
                stroke_w=oval_stroke_w,
                clip_rect=clip_rect,
            )
        elif kind in ("box", "highlight"):
            self._draw_hand_drawn_box(
                p,
                target_rect,
                color,
                pulse=min(1.0, pulse + (0.45 if is_hovered else 0.0)),
                progress=progress,
                seed=seed,
            )
        elif kind == "underline":
            y_u = target_rect.bottom() - 2.0
            pts = [
                QPointF(target_rect.left(), y_u),
                QPointF(target_rect.center().x(), y_u + 2.2),
                QPointF(target_rect.right(), y_u - 1.0),
            ]
            u_path = self._smooth_polyline_path(pts)
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.setPen(QPen(QColor(color.red(), color.green(), color.blue(), 110), 6.0, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
            p.drawPath(u_path)
            p.setPen(QPen(QColor(color.red(), color.green(), color.blue(), 252), 3.2, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
            p.drawPath(u_path)
        elif kind == "arrow":
            # Keep target text unobscured: draw subtle outer halo ring + bold curved pointer arrow
            halo_ring = QColor(color.red(), color.green(), color.blue(), int(78 + pulse * 36))
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.setPen(QPen(halo_ring, 2.2, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
            p.drawEllipse(target_rect)
        elif kind == "label":
            # Crisp subtle target bracket/beacon that leaves element text 100% readable
            edge_pt = self._label_anchor_point(pill_rect, target_rect, QPointF(lx, ly))
            self._draw_anchor_beacon(p, edge_pt, color, pulse)
        else:
            # 'note': crisp soft ink dot beacon
            self._draw_anchor_beacon(p, QPointF(lx, ly), color, pulse)

        if is_completed:
            # Crisp emerald checkmark completion badge right on the target
            chk_c = QPointF(target_rect.right() - 2.0, target_rect.top() + 2.0)
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(QColor("#10b981"))
            p.drawEllipse(chk_c, 10.0, 10.0)
            p.setPen(QPen(QColor("#ffffff"), 2.2, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin))
            chk = QPainterPath()
            chk.moveTo(chk_c.x() - 4.2, chk_c.y() + 0.4)
            chk.lineTo(chk_c.x() - 1.2, chk_c.y() + 3.4)
            chk.lineTo(chk_c.x() + 4.4, chk_c.y() - 3.2)
            p.drawPath(chk)

        # Draw fluid curved hand-drawn swoop arrow + compact floating pill
        if pill_rect is not None:
            start_pt, end_pt = self._connector_points(pill_rect, target_rect, kind=kind, anchor=QPointF(lx, ly))
            if kind in ("arrow", "circle", "box"):
                self._draw_curved_hand_arrow(
                    p,
                    start_pt,
                    end_pt,
                    color,
                    bold=(kind == "arrow"),
                    progress=progress,
                    seed=seed,
                    view_h=view_h,
                )
            elif kind == "label":
                self._draw_label_pointer(p, start_pt, end_pt, color, progress=progress)
            else:
                self._draw_soft_dotted_curve(p, start_pt, end_pt, color, progress=progress)

            if progress > 0.12:
                pill_opacity = _clamp((progress - 0.12) / 0.55, 0.25, 1.0)
                p.save()
                p.setOpacity(pill_opacity)
                self._draw_floating_pill(
                    p,
                    pill_rect,
                    ann=ann,
                    color=color,
                    multi_step=eff_multi_step,
                )
                p.restore()

        # Draw corner numbered badge only for standalone notes (multi-step numbers sit inside the pill)
        if kind == "note":
            badge_center = QPointF(
                _clamp((pill_rect.left() + 4.0) if pill_rect is not None else lx, 18.0, view_w - 18.0),
                _clamp((pill_rect.top() + 4.0) if pill_rect is not None else ly, 18.0, view_h - 18.0),
            )
            self._draw_step_badge(p, badge_center, int(ann["step_number"]), color)

    @classmethod
    def _compute_circle_radii(
        cls,
        lw: float,
        lh: float,
        *,
        pulse: float = 0.0,
    ) -> tuple[float, float]:
        """Computes tight, aspect-preserving logical (rx, ry) closely hugging target (lw, lh)."""
        p_bump = max(0.0, float(pulse)) * 0.35
        if lw > 0.0 and lh > 0.0:
            ratio = max(lw, lh) / max(1e-6, min(lw, lh))
            if ratio <= 1.25:
                pad = _clamp(3.0 - max(0.0, max(lw, lh) - 14.0) * 0.1, 1.5, 3.5)
                rx = _clamp(lw * 0.5 + pad, 7.0, 64.0) + p_bump
                ry = _clamp(lh * 0.5 + pad, 7.0, 64.0) + p_bump
                return (rx, ry)
            if lw > lh:
                pad_x = _clamp(3.0 + lw * 0.015, 3.0, 5.0)
                pad_y = _clamp(2.0 + lh * 0.04, 2.5, 3.5)
                ry_cap = min(38.0, max(16.0, lh * 0.85))
                rx = _clamp(lw * 0.5 + pad_x, 9.0, 220.0) + p_bump
                ry = _clamp(lh * 0.5 + pad_y, 7.0, ry_cap) + p_bump * 0.65
                return (rx, ry)
            pad_x = _clamp(2.0 + lw * 0.04, 2.5, 3.5)
            pad_y = _clamp(3.0 + lh * 0.015, 3.0, 5.0)
            rx_cap = min(38.0, max(16.0, lw * 0.85))
            rx = _clamp(lw * 0.5 + pad_x, 7.0, rx_cap) + p_bump * 0.65
            ry = _clamp(lh * 0.5 + pad_y, 9.0, 110.0) + p_bump
            return (rx, ry)
        if lw > 0.0 or lh > 0.0:
            dim = max(lw, lh)
            pad = _clamp(3.0 - max(0.0, dim - 14.0) * 0.1, 1.5, 3.5)
            r = _clamp(dim * 0.5 + pad, 7.0, 64.0) + p_bump
            return (r, r)
        r = cls.DEFAULT_CIRCLE_RADIUS + p_bump
        return (r, r)

    @classmethod
    def _clamp_oval_rect_to_viewport(
        cls,
        rect: QRectF,
        view_w: float,
        view_h: float,
        *,
        stroke_w: float | None = None,
    ) -> QRectF:
        """Clamps oval outer bounds cleanly inside viewport without pushing opposite edges onto neighbors."""
        if view_w <= 0.0 or view_h <= 0.0:
            return QRectF(rect)
        sw = cls.OVAL_STROKE_WIDTH if stroke_w is None else max(1.0, float(stroke_w))
        pad = min(sw * 0.5 + 1.5, view_w * 0.25, view_h * 0.25)
        min_span = min(8.0, max(2.0, view_w - 2.0 * pad), max(2.0, view_h - 2.0 * pad))

        left = max(pad, rect.left())
        right = min(view_w - pad, rect.right())
        if right - left < min_span:
            if rect.center().x() <= view_w * 0.5:
                left = pad
                right = min(view_w - pad, left + min_span)
            else:
                right = view_w - pad
                left = max(pad, right - min_span)

        top = max(pad, rect.top())
        bottom = min(view_h - pad, rect.bottom())
        if bottom - top < min_span:
            if rect.center().y() <= view_h * 0.5:
                top = pad
                bottom = min(view_h - pad, top + min_span)
            else:
                bottom = view_h - pad
                top = max(pad, bottom - min_span)

        return QRectF(left, top, max(1.0, right - left), max(1.0, bottom - top))

    def _compute_oval_geometry(
        self,
        ann: dict[str, Any],
        *,
        view_w: float | None = None,
        view_h: float | None = None,
        dpr: float | None = None,
        pulse: float = 0.0,
    ) -> tuple[float, float, float, float, float]:
        """Returns deterministic tight, edge-clamped (cx, cy, rx, ry, stroke_w) in logical overlay px."""
        item = ann
        if (
            not isinstance(item, dict)
            or "x" not in item
            or "y" not in item
            or "width" not in item
            or "height" not in item
        ):
            norm = self._normalize_annotation(
                item if isinstance(item, dict) else {},
                index=0,
                default_ttl=self.DEFAULT_TTL_SECONDS,
                now=0.0,
            )
            if norm is not None:
                item = norm
        vw = float(max(1, self.width())) if view_w is None else float(view_w)
        vh = float(max(1, self.height())) if view_h is None else float(view_h)
        lx, ly, lw, lh = self._annotation_logical_center(
            item,
            view_w=vw,
            view_h=vh,
            dpr=dpr,
        )
        raw_rect = self._compute_target_rect("circle", lx, ly, lw, lh, pulse=pulse)
        stroke_w = float(self.OVAL_STROKE_WIDTH)
        clamped = self._clamp_oval_rect_to_viewport(raw_rect, vw, vh, stroke_w=stroke_w)
        return (
            clamped.center().x(),
            clamped.center().y(),
            clamped.width() * 0.5,
            clamped.height() * 0.5,
            stroke_w,
        )

    def _compute_target_rect(
        self,
        kind: str,
        lx: float,
        ly: float,
        lw: float,
        lh: float,
        *,
        pulse: float,
    ) -> QRectF:
        if kind in ("box", "highlight", "underline"):
            bw = _clamp(lw + (4.0 if lw < 16.0 else 0.0), 16.0, 420.0) if lw >= 4.0 else self.DEFAULT_BOX_W
            bh = _clamp(lh + (4.0 if lh < 16.0 else 0.0), 16.0, 220.0) if lh >= 4.0 else self.DEFAULT_BOX_H
            return QRectF(lx - bw / 2.0, ly - bh / 2.0, bw, bh)
        if kind == "circle":
            rx, ry = self._compute_circle_radii(lw, lh, pulse=pulse)
            return QRectF(lx - rx, ly - ry, rx * 2.0, ry * 2.0)
        if kind == "arrow":
            if lw > 0.0 and lh > 0.0:
                rx = _clamp(lw * 0.52, 16.0, 120.0) + pulse * 0.9
                ry = _clamp(lh * 0.54, 14.0, 48.0) + pulse * 0.7
                return QRectF(lx - rx, ly - ry, rx * 2.0, ry * 2.0)
            max_dim = max(lw, lh)
            r = (_clamp(max_dim * 0.50, 16.0, 32.0) if max_dim > 0.0 else 19.0) + pulse * 1.1
            return QRectF(lx - r, ly - r, r * 2.0, r * 2.0)
        if kind == "label":
            bw = _clamp(lw, 24.0, 320.0) if lw >= 12.0 else 28.0
            bh = _clamp(lh, 18.0, 140.0) if lh >= 12.0 else 24.0
            return QRectF(lx - bw / 2.0, ly - bh / 2.0, bw, bh)
        return QRectF(lx - 8.0, ly - 8.0, 16.0, 16.0)

    @staticmethod
    def _label_anchor_point(pill_rect: QRectF | None, target_rect: QRectF, fallback: QPointF) -> QPointF:
        if pill_rect is None:
            return fallback
        if pill_rect.left() >= target_rect.right() - 4.0:
            return QPointF(target_rect.right() + 3.0, target_rect.center().y())
        if pill_rect.right() <= target_rect.left() + 4.0:
            return QPointF(target_rect.left() - 3.0, target_rect.center().y())
        if pill_rect.top() >= target_rect.bottom() - 4.0:
            return QPointF(target_rect.center().x(), target_rect.bottom() + 3.0)
        return QPointF(target_rect.center().x(), target_rect.top() - 3.0)

    @staticmethod
    def _draw_label_pointer(
        p: QPainter,
        start: QPointF,
        end: QPointF,
        color: QColor,
        *,
        progress: float,
    ) -> None:
        t_max = _clamp(progress, 0.15, 1.0)
        cur_end = QPointF(
            start.x() + (end.x() - start.x()) * t_max,
            start.y() + (end.y() - start.y()) * t_max,
        )
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.setPen(QPen(QColor(15, 23, 42, 75), 3.2, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
        p.drawLine(start, cur_end)
        p.setPen(QPen(QColor(color.red(), color.green(), color.blue(), 245), 2.1, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
        p.drawLine(start, cur_end)

    @classmethod
    def _note_fonts(cls, *, annotation: bool = False) -> tuple[QFont, QFont]:
        if cls._NOTE_BODY_FONT is None:
            cls._NOTE_BODY_FONT = QFont("Segoe UI", 11, QFont.Weight.Medium)
        if cls._ANNOTATION_FONT is None:
            cls._ANNOTATION_FONT = QFont("Segoe UI", 13, QFont.Weight.DemiBold)
        if cls._NOTE_EYEBROW_FONT is None:
            cls._NOTE_EYEBROW_FONT = QFont("Segoe UI", 8, QFont.Weight.DemiBold)
        return (cls._ANNOTATION_FONT if annotation else cls._NOTE_BODY_FONT), cls._NOTE_EYEBROW_FONT

    def _physical_rect_to_logical(
        self,
        rect: dict[str, int],
        *,
        dpr: float | None = None,
    ) -> QRectF:
        eff_dpr = dpr if dpr is not None else self._dpi_scale
        if self._monitor_bounds is not None:
            lx, ly, lw, lh = self.physical_to_logical(
                float(rect["x"]),
                float(rect["y"]),
                float(rect["w"]),
                float(rect["h"]),
                dpr=eff_dpr,
                monitor_bounds=self._monitor_bounds,
            )
        else:
            lx, ly, lw, lh = self.physical_to_logical(
                float(rect["x"]),
                float(rect["y"]),
                float(rect["w"]),
                float(rect["h"]),
                dpr=eff_dpr,
            )
            geo = self.geometry()
            if geo.isValid() and (geo.left() != 0 or geo.top() != 0):
                lx -= float(geo.left())
                ly -= float(geo.top())
        return QRectF(lx, ly, max(0.0, lw), max(0.0, lh))

    @staticmethod
    def _rect_intersection_area(a: QRectF, b: QRectF) -> float:
        inter = a.intersected(b)
        if inter.isEmpty():
            return 0.0
        return float(max(0.0, inter.width()) * max(0.0, inter.height()))

    @classmethod
    def _layout_wrapped_lines(
        cls,
        font: QFont,
        text: str,
        max_w: float,
    ) -> list[tuple[str, float, float]]:
        """Returns exact ``[(line_text, line_width, line_height), ...]`` via QTextLayout."""
        if not text:
            return []
        fm = QFontMetricsF(font)
        line_h = max(14.0, float(fm.height()))
        opt = QTextOption()
        opt.setWrapMode(QTextOption.WrapMode.WrapAtWordBoundaryOrAnywhere)
        eff_max_w = max(24.0, float(max_w))
        lines: list[tuple[str, float, float]] = []
        for para in str(text).split("\n"):
            if not para:
                lines.append(("", 0.0, line_h))
                continue
            layout = QTextLayout(para, font)
            layout.setTextOption(opt)
            layout.beginLayout()
            while True:
                line = layout.createLine()
                if not line.isValid():
                    break
                line.setLineWidth(eff_max_w)
                start = line.textStart()
                length = line.textLength()
                seg = para[start : start + length].rstrip()
                seg_w = max(float(line.naturalTextWidth()), float(fm.horizontalAdvance(seg))) if seg else 0.0
                lines.append((seg, min(seg_w, eff_max_w + 4.0), max(line_h, float(line.height()))))
            layout.endLayout()
        return lines

    @staticmethod
    def _build_fused_per_line_path(
        line_rects: list[QRectF],
        *,
        outer_r: float = 12.0,
        inner_r: float = 9.0,
    ) -> QPainterPath:
        """Builds a single Skydive fused per-line hugging bubble path (flat left rail, stepped right edge)."""
        path = QPainterPath()
        valid = [r for r in line_rects if not r.isEmpty() and r.width() > 0.0 and r.height() > 0.0]
        if not valid:
            return path
        if len(valid) == 1:
            r = valid[0]
            rad = r.height() * 0.5
            path.addRoundedRect(r, rad, rad)
            return path

        # Build contiguous bands aligned to the flat left rail & merge near-equal right edges.
        left = min(r.left() for r in valid)
        bands: list[list[float]] = []  # [top, bottom, right]
        for idx, r in enumerate(valid):
            top = r.top() if idx == 0 else bands[-1][1]
            bot = r.bottom() if idx == len(valid) - 1 else (r.bottom() + valid[idx + 1].top()) * 0.5
            right = r.right()
            if bands and abs(bands[-1][2] - right) < 5.0:
                bands[-1][1] = bot
                bands[-1][2] = max(bands[-1][2], right)
            else:
                bands.append([top, bot, right])

        if len(bands) == 1:
            top, bot, right = bands[0]
            r = QRectF(left, top, right - left, bot - top)
            rad = min(outer_r, r.height() * 0.48)
            path.addRoundedRect(r, rad, rad)
            return path

        # Orthogonal clockwise vertices around the fused shape.
        verts: list[tuple[float, float, float]] = []  # (x, y, corner_radius)
        verts.append((left, bands[0][0], outer_r))
        verts.append((bands[0][2], bands[0][0], outer_r))
        for idx in range(len(bands) - 1):
            cur_r = bands[idx][2]
            nxt_r = bands[idx + 1][2]
            seam_y = bands[idx][1]
            if nxt_r > cur_r:
                # Step outward: concave fillet at top-inside, convex outer at bottom-step
                verts.append((cur_r, seam_y, inner_r))
                verts.append((nxt_r, seam_y, outer_r))
            else:
                # Step inward: convex outer at top-step, concave fillet at bottom-inside
                verts.append((cur_r, seam_y, outer_r))
                verts.append((nxt_r, seam_y, inner_r))
        verts.append((bands[-1][2], bands[-1][1], outer_r))
        verts.append((left, bands[-1][1], outer_r))

        n = len(verts)
        started = False
        for i in range(n):
            px, py = verts[(i - 1) % n][0], verts[(i - 1) % n][1]
            vx, vy, req_r = verts[i]
            nx, ny = verts[(i + 1) % n][0], verts[(i + 1) % n][1]
            in_dx, in_dy = vx - px, vy - py
            out_dx, out_dy = nx - vx, ny - vy
            in_len = math.hypot(in_dx, in_dy)
            out_len = math.hypot(out_dx, out_dy)
            if in_len < 1e-3 or out_len < 1e-3:
                continue
            r_eff = min(float(req_r), in_len * 0.48, out_len * 0.48)
            sx = vx - (in_dx / in_len) * r_eff
            sy = vy - (in_dy / in_len) * r_eff
            ex = vx + (out_dx / out_len) * r_eff
            ey = vy + (out_dy / out_len) * r_eff
            if not started:
                path.moveTo(sx, sy)
                started = True
            else:
                path.lineTo(sx, sy)
            path.quadTo(vx, vy, ex, ey)
        path.closeSubpath()
        return path

    @staticmethod
    def _resolve_note_surface_mode(
        obj: dict[str, Any],
        line_count: int,
        *,
        has_header: bool = False,
    ) -> str:
        """Selects ``bare`` / ``pill`` / ``bubbles`` with automatic busy-region fallback to opaque pill/bubbles."""
        requested = str(obj.get("surface") or "auto").strip().lower()
        if requested not in _VALID_NOTE_SURFACES:
            requested = "auto"
        region_flat = obj.get("_region_flat")
        has_custom_bg = _resolve_optional_color(obj.get("bg_color")) is not None
        is_multi = line_count > 1 or has_header

        if requested == "bare":
            if region_flat is True and not has_custom_bg:
                return "bare"
            # Automatic fallback to opaque surface when underlying edge energy is busy/unknown.
            return "bubbles" if is_multi else "pill"
        if requested == "bubbles":
            return "bubbles" if is_multi else "pill"
        if requested == "pill":
            return "bubbles" if is_multi else "pill"
        # "auto": clean flat margin bare text only when caller opted in; else crisp Skydive pill / fused bubbles.
        if obj.get("prefer_bare") and region_flat is True and not has_custom_bg:
            return "bare"
        return "bubbles" if is_multi else "pill"

    @staticmethod
    def _draw_streaming_ring(p: QPainter, center: QPointF, color: QColor, *, radius: float = 6.5) -> None:
        p.save()
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.setPen(QPen(color, 1.9, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
        p.drawEllipse(center, radius, radius)
        p.restore()

    @staticmethod
    def _draw_streaming_dot(p: QPainter, center: QPointF, color: QColor, *, radius: float = 4.6) -> None:
        p.save()
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(color)
        p.drawEllipse(center, radius, radius)
        p.restore()

    def _measure_note_size(
        self,
        ann: dict[str, Any],
        *,
        view_w: float,
        view_h: float,
        multi_step: bool = False,
    ) -> tuple[float, float, float]:
        """Returns cached (note_w, note_h, margin) for a contextual Skydive note pill/bubbles/bare note."""
        raw_body = self._note_raw_body(ann)
        streaming = bool(ann.get("streaming", False))
        if streaming and not raw_body:
            margin = min(self.NOTE_GAP_PX, view_w * 0.1, view_h * 0.1)
            return 28.0, 28.0, margin

        is_plain_note = bool(ann.get("auto_note") or ann.get("direct_note"))
        if is_plain_note:
            multi_step = False
        label_text = str(ann.get("label") or "").strip()[:80]
        title_text = str(ann.get("title") or "").strip()[:60]
        show_subtitle = bool(not is_plain_note and label_text and raw_body and label_text.lower() != raw_body.lower())
        show_title = bool(title_text and title_text.lower() != raw_body.lower())
        show_eyebrow = bool(multi_step or show_subtitle)
        eye_text = (
            (f"{int(ann.get('step_number', 1))}. {label_text}" if show_subtitle else f"Paso {int(ann.get('step_number', 1))}")
            if multi_step
            else (label_text if show_subtitle else "")
        )

        explicit_fs = ann.get("font_size")
        eff_fs = self._clamp_panel_font_size(explicit_fs, 13 if ann.get("auto_note") else 11) if explicit_fs is not None else (13 if ann.get("auto_note") else 11)
        pad_x = max(16.0, float(eff_fs) * 0.72)
        pad_y = max(8.0, float(eff_fs) * 0.42)
        margin = min(self.NOTE_GAP_PX, view_w * 0.1, view_h * 0.1)
        base_max_w = 460.0 if eff_fs <= 18 else max(460.0, float(eff_fs) * 20.0)
        max_w = min(base_max_w, max(140.0, view_w - 2.0 * margin - 18.0))
        base_max_h = 240.0 if eff_fs <= 18 else max(240.0, float(eff_fs) * 6.0)
        max_h = min(base_max_h, max(44.0, view_h - 2.0 * margin))
        inner_max_w = max(84.0, max_w - pad_x * 2.0)

        m_key = (raw_body, eye_text + "|" + title_text, int(round(inner_max_w)), bool(ann.get("auto_note")), eff_fs)
        cached = self._NOTE_METRICS_CACHE.get(m_key)
        if cached is not None:
            body_w, body_h, eye_w = cached
        else:
            if explicit_fs is not None:
                body_font = self._cached_font("Segoe UI", eff_fs, QFont.Weight.DemiBold if ann.get("auto_note") else QFont.Weight.Medium)
            else:
                body_font, _ = self._note_fonts(annotation=bool(ann.get("auto_note")))
            _b, eye_font = self._note_fonts(annotation=bool(ann.get("auto_note")))
            lines = self._layout_wrapped_lines(body_font, raw_body, inner_max_w)
            body_w = max((lw for _t, lw, _lh in lines), default=40.0)
            body_h = sum(lh for _t, _lw, lh in lines) if lines else float(QFontMetricsF(body_font).height())
            header_w = 0.0
            if eye_text:
                header_w = max(header_w, float(QFontMetricsF(eye_font).horizontalAdvance(eye_text)) + 14.0)
            if show_title:
                title_font = self._cached_font("Segoe UI", max(9, min(20, eff_fs)), QFont.Weight.DemiBold)
                header_w = max(header_w, float(QFontMetricsF(title_font).horizontalAdvance(title_text)))
            eye_w = header_w
            if len(self._NOTE_METRICS_CACHE) >= self._NOTE_METRICS_CACHE_MAX:
                self._NOTE_METRICS_CACHE.clear()
            self._NOTE_METRICS_CACHE[m_key] = (body_w, body_h, eye_w)

        content_w = max(body_w, eye_w)
        # Reserve tiny inline dot clearance on multi-line cards only when needed, without wrapping body text.
        note_w = _clamp(content_w + pad_x * 2.0 + 4.0, min(64.0, max_w), max_w)
        header_extra = (18.0 if show_eyebrow else 0.0) + ((max(16.0, eff_fs * 1.15) + 4.0) if show_title else 0.0)
        note_h = _clamp(pad_y * 2.0 + header_extra + body_h, min(36.0, max_h), max_h)
        return note_w, note_h, margin

    def _compute_contextual_note_rect(
        self,
        ann: dict[str, Any],
        lx: float,
        ly: float,
        *,
        view_w: float,
        view_h: float,
        dpr: float | None = None,
        avoid_rect: dict[str, Any] | list[Any] | tuple[Any, ...] | QRectF | None = None,
        placement: str | None = None,
        multi_step: bool = False,
    ) -> QRectF:
        """Places a contextual floating pill 14px below (or above/side of) an avoid/anchor rect
        with zero overlap and strict multi-monitor / DPI viewport clamping."""
        note_w, note_h, margin = self._measure_note_size(
            ann,
            view_w=view_w,
            view_h=view_h,
            multi_step=multi_step,
        )
        eff_placement = str(placement or ann.get("placement") or "auto").strip().lower()
        if eff_placement not in _VALID_NOTE_PLACEMENTS:
            eff_placement = "auto"

        avoid_qrect: QRectF | None = None
        if isinstance(avoid_rect, QRectF):
            if not avoid_rect.isEmpty():
                avoid_qrect = QRectF(avoid_rect)
        elif avoid_rect is not None:
            parsed = _parse_rect_any(avoid_rect)
            if parsed is not None:
                avoid_qrect = self._physical_rect_to_logical(parsed, dpr=dpr)
        else:
            raw_box = ann.get("avoid_rect") or ann.get("anchor_rect")
            if raw_box is None and not ann.get("use_preferred_zone") and eff_placement in ("below_anchor", "above_anchor"):
                raw_box = self._anchor_rect
            if isinstance(raw_box, dict):
                parsed = _parse_anchor_rect(raw_box)
                if parsed is not None:
                    avoid_qrect = self._physical_rect_to_logical(parsed, dpr=dpr)

        safe_left = margin
        safe_top = margin
        safe_right = max(margin, view_w - margin)
        safe_bottom = max(margin, view_h - margin)

        if avoid_qrect is None or avoid_qrect.isEmpty():
            left = _clamp(lx - note_w * 0.5, safe_left, max(safe_left, safe_right - note_w))
            top = _clamp(ly - note_h * 0.5, safe_top, max(safe_top, safe_bottom - note_h))
            return QRectF(left, top, note_w, note_h)

        cx = avoid_qrect.center().x()
        cy = avoid_qrect.center().y()
        x_centered = _clamp(cx - note_w * 0.5, safe_left, max(safe_left, safe_right - note_w))
        y_centered = _clamp(cy - note_h * 0.5, safe_top, max(safe_top, safe_bottom - note_h))

        def _candidate_for(side: str, gap_px: float) -> QRectF:
            if side == "below":
                return QRectF(x_centered, avoid_qrect.bottom() + gap_px, note_w, note_h)
            if side == "above":
                return QRectF(x_centered, avoid_qrect.top() - gap_px - note_h, note_w, note_h)
            if side == "right":
                return QRectF(avoid_qrect.right() + gap_px, y_centered, note_w, note_h)
            return QRectF(avoid_qrect.left() - gap_px - note_w, y_centered, note_w, note_h)

        def _fits_cleanly(cand: QRectF) -> bool:
            return (
                cand.left() >= safe_left - 0.01
                and cand.top() >= safe_top - 0.01
                and cand.right() <= safe_right + 0.01
                and cand.bottom() <= safe_bottom + 0.01
                and not cand.intersects(avoid_qrect)
            )

        if eff_placement == "above_anchor":
            order: list[str] = ["above", "below", "right", "left"]
        elif eff_placement == "clear_space":
            spaces = {
                "below": (safe_bottom - (avoid_qrect.bottom() + self.NOTE_GAP_PX)) / max(1.0, note_h),
                "above": ((avoid_qrect.top() - self.NOTE_GAP_PX) - safe_top) / max(1.0, note_h),
                "right": (safe_right - (avoid_qrect.right() + self.NOTE_GAP_PX)) / max(1.0, note_w),
                "left": ((avoid_qrect.left() - self.NOTE_GAP_PX) - safe_left) / max(1.0, note_w),
            }
            order = sorted(("below", "above", "right", "left"), key=lambda s: spaces[s], reverse=True)
        else:
            order = ["below", "above", "right", "left"]

        # Pass 1 & 2: strict 14px gap first, then graceful tighter gaps still preserving zero overlap
        for gap_px in (self.NOTE_GAP_PX, 6.0, 2.0):
            for side in order:
                cand = _candidate_for(side, gap_px)
                if _fits_cleanly(cand):
                    return cand

        # Pass 3: try viewport corners in case avoid_rect spans one axis tightly
        corners = (
            QRectF(safe_left, safe_bottom - note_h, note_w, note_h),
            QRectF(safe_right - note_w, safe_bottom - note_h, note_w, note_h),
            QRectF(safe_left, safe_top, note_w, note_h),
            QRectF(safe_right - note_w, safe_top, note_w, note_h),
        )
        for cand in corners:
            if _fits_cleanly(cand):
                return cand

        # Final clamped fallback choosing minimum possible overlap inside viewport
        clamped_cands: list[QRectF] = []
        for side in order:
            raw_c = _candidate_for(side, self.NOTE_GAP_PX)
            cl = _clamp(raw_c.left(), safe_left, max(safe_left, safe_right - note_w))
            ct = _clamp(raw_c.top(), safe_top, max(safe_top, safe_bottom - note_h))
            clamped_cands.append(QRectF(cl, ct, note_w, note_h))
        return min(clamped_cands, key=lambda r: self._rect_intersection_area(r, avoid_qrect))

    def _compute_note_rect(
        self,
        ann: dict[str, Any],
        lx: float,
        ly: float,
        *,
        view_w: float,
        view_h: float,
    ) -> QRectF:
        """Computes a crisp, viewport-clamped logical rectangle for a floating whiteboard note."""
        return self._compute_contextual_note_rect(
            ann,
            lx,
            ly,
            view_w=view_w,
            view_h=view_h,
        )

    def _paint_skydive_text_surface(
        self,
        p: QPainter,
        rect: QRectF,
        *,
        obj: dict[str, Any],
        raw_body: str,
        body_font: QFont,
        eff_fs: int,
        title_text: str,
        eyebrow_text: str,
        eye_color: QColor,
        dot_accent: QColor,
        streaming: bool,
        backdrop_theme: str,
        is_panel: bool = False,
    ) -> str:
        """Shared Skydive borderless renderer: stadium pill, fused per-line bubbles, bare text, hollow ○ & ● dot."""
        is_dark_backdrop = backdrop_theme == "dark"  # True => light desktop behind note
        custom_bg = _resolve_optional_color(obj.get("bg_color"))
        custom_fg = _resolve_optional_color(obj.get("text_color"))

        # Pre-stream hollow ring ○ (no placeholder text box)
        if streaming and not raw_body:
            ring_col = custom_fg if custom_fg is not None else (QColor("#0A0A0C") if is_dark_backdrop else QColor("#FFFFFF"))
            ring_r = _clamp(float(eff_fs) * 0.42, 5.5, 9.0)
            self._draw_streaming_ring(p, QPointF(rect.left() + ring_r + 2.0, rect.center().y()), ring_col, radius=ring_r)
            return "ring"

        pad_x = max(16.0, float(eff_fs) * 0.72)
        pad_y = max(8.0, float(eff_fs) * 0.42)
        inner_max_w = max(48.0, rect.width() - pad_x * 2.0)
        lines = self._layout_wrapped_lines(body_font, raw_body, inner_max_w)
        if not lines:
            lines = [(raw_body, inner_max_w, float(QFontMetricsF(body_font).height()))]

        has_title = bool(title_text and title_text.lower() != raw_body.lower())
        has_eyebrow = bool(eyebrow_text)
        surface_mode = self._resolve_note_surface_mode(obj, len(lines), has_header=(has_title or has_eyebrow))

        if custom_bg is not None:
            bg_col = QColor(custom_bg.red(), custom_bg.green(), custom_bg.blue(), 252)
            dark_surface = _color_luminance(custom_bg) < 145.0
        elif surface_mode == "bare":
            bg_col = QColor(0, 0, 0, 0)
            dark_surface = not is_dark_backdrop  # dark desktop -> light ink
        elif is_dark_backdrop:
            # Light screen -> pure near-black #0A0A0C pill with white ink
            bg_col = QColor(10, 10, 12, 252)
            dark_surface = True
        else:
            # Dark screen -> pure white #FFFFFF pill with dark ink
            bg_col = QColor(255, 255, 255, 252)
            dark_surface = False

        if custom_fg is not None:
            fg_col = custom_fg
        elif surface_mode == "bare":
            fg_col = QColor("#0A0A0C") if is_dark_backdrop else QColor("#FFFFFF")
        else:
            fg_col = QColor("#FFFFFF") if dark_surface else QColor("#0F172A")

        title_col = (
            custom_fg
            if (custom_fg is not None and custom_bg is not None)
            else QColor(_CYAN_HEADER_COLOR)
        )

        # Build visual line rects (flat left rail, right edge hugging each line's advance width)
        text_x = rect.left() + pad_x
        cur_y = rect.top() + pad_y
        eye_font = self._cached_font("Segoe UI", 8, QFont.Weight.DemiBold)
        title_font = self._cached_font("Segoe UI", max(9, min(20, eff_fs)), QFont.Weight.DemiBold)
        title_h = max(16.0, float(QFontMetricsF(title_font).height())) if has_title else 0.0

        line_entries: list[tuple[str, float, float, QRectF]] = []
        if has_eyebrow:
            ew = min(inner_max_w, float(QFontMetricsF(eye_font).horizontalAdvance(eyebrow_text)) + 14.0)
            line_entries.append(("__eyebrow__", ew, 15.0, QRectF(rect.left(), cur_y - 2.0, min(rect.width(), ew + pad_x * 2.0), 18.0)))
            cur_y += 18.0
        if has_title:
            tw = min(inner_max_w, float(QFontMetricsF(title_font).horizontalAdvance(title_text)))
            line_entries.append(("__title__", tw, title_h, QRectF(rect.left(), cur_y - 2.0, min(rect.width(), tw + pad_x * 2.0), title_h + 4.0)))
            cur_y += title_h + 3.0

        total_body_h = sum(lh for _t, _lw, lh in lines)
        if not has_eyebrow and not has_title and len(lines) == 1:
            # Vertically center single line inside stadium capsule
            ly = rect.top() + (rect.height() - lines[0][2]) * 0.5
            seg, lw, lh = lines[0]
            line_entries.append((seg, lw, lh, QRectF(rect.left(), rect.top(), rect.width(), rect.height())))
            single_text_y = ly
        else:
            single_text_y = cur_y
            extra_pad = max(0.0, (rect.bottom() - pad_y - (cur_y + total_body_h)) * 0.5)
            cur_y += extra_pad
            for idx, (seg, lw, lh) in enumerate(lines):
                band_top = rect.top() if (idx == 0 and not has_eyebrow and not has_title) else (cur_y - pad_y * 0.35)
                band_bot = rect.bottom() if idx == len(lines) - 1 else (cur_y + lh + pad_y * 0.35)
                band_w = _clamp(lw + pad_x * 2.0 + 4.0, min(42.0, rect.width()), rect.width())
                line_entries.append((seg, lw, lh, QRectF(rect.left(), band_top, band_w, max(16.0, band_bot - band_top))))
                cur_y += lh

        # Draw borderless surface (zero border, minimal/no shadow!)
        if surface_mode == "pill":
            rad = rect.height() * 0.5
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(bg_col)
            p.drawRoundedRect(rect, rad, rad)
        elif surface_mode == "bubbles":
            bands = [entry[3] for entry in line_entries]
            outer_r = min(16.0, max(10.0, float(eff_fs) * 0.72))
            inner_r = min(10.0, outer_r * 0.68)
            bubble_path = self._build_fused_per_line_path(bands, outer_r=outer_r, inner_r=inner_r)
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(bg_col)
            p.drawPath(bubble_path)
        # else "bare": zero background fill, zero border, zero shadow!

        # Draw text lines
        body_y_cursor = single_text_y
        last_body_right = text_x
        last_body_cy = rect.center().y()
        body_line_idx = 0
        for tag, lw, lh, band_r in line_entries:
            if tag == "__eyebrow__":
                p.setPen(Qt.PenStyle.NoPen)
                p.setBrush(QColor(dot_accent.red(), dot_accent.green(), dot_accent.blue(), 245))
                p.drawEllipse(QPointF(text_x + 3.0, band_r.center().y()), 2.8, 2.8)
                p.setFont(eye_font)
                p.setPen(eye_color)
                p.drawText(
                    QRectF(text_x + 10.0, band_r.top(), max(32.0, inner_max_w - 10.0), band_r.height()),
                    _ALIGN_LEFT_VCENTER,
                    QFontMetricsF(eye_font).elidedText(eyebrow_text, Qt.TextElideMode.ElideRight, max(32.0, inner_max_w - 10.0)),
                )
            elif tag == "__title__":
                p.setFont(title_font)
                p.setPen(title_col)
                p.drawText(
                    QRectF(text_x, band_r.top(), max(32.0, inner_max_w), band_r.height()),
                    _ALIGN_LEFT_VCENTER,
                    QFontMetricsF(title_font).elidedText(title_text, Qt.TextElideMode.ElideRight, max(32.0, inner_max_w)),
                )
                body_y_cursor = band_r.bottom() + 1.0
            else:
                draw_y = single_text_y if (len(lines) == 1 and not has_eyebrow and not has_title) else (
                    band_r.top() + (band_r.height() - lh) * 0.5
                )
                line_rect = QRectF(text_x, draw_y, max(24.0, inner_max_w + 4.0), lh + 2.0)
                if tag.startswith("✔ "):
                    p.setFont(body_font)
                    p.setPen(QColor("#10B981"))
                    check_w = float(QFontMetricsF(body_font).horizontalAdvance("✔ "))
                    p.drawText(line_rect, _ALIGN_LEFT_VCENTER, "✔ ")
                    strike_font = QFont(body_font)
                    strike_font.setStrikeOut(True)
                    p.setFont(strike_font)
                    muted_fg = QColor(fg_col.red(), fg_col.green(), fg_col.blue(), 175)
                    p.setPen(muted_fg)
                    p.drawText(
                        QRectF(text_x + check_w, draw_y, max(16.0, inner_max_w + 4.0 - check_w), lh + 2.0),
                        _ALIGN_LEFT_VCENTER,
                        tag[2:],
                    )
                else:
                    p.setFont(body_font)
                    p.setPen(fg_col)
                    p.drawText(line_rect, _ALIGN_LEFT_VCENTER, tag)
                last_body_right = min(rect.right() - 6.0, text_x + lw)
                last_body_cy = draw_y + lh * 0.5
                body_y_cursor = draw_y + lh
                body_line_idx += 1

        _ = (body_y_cursor, is_panel)
        if streaming:
            dot_r = _clamp(float(eff_fs) * 0.27, 3.8, 7.2)
            if len(lines) == 1 and not has_eyebrow and not has_title:
                # Single-line stadium pill OR bare text -> dot sits cleanly OUTSIDE the right edge!
                if custom_fg is not None:
                    dot_col = custom_fg
                else:
                    # Contrast with the actual desktop pixels behind the external dot.
                    dot_col = QColor("#0A0A0C") if is_dark_backdrop else QColor("#FFFFFF")
                dot_cx = rect.right() + dot_r + 7.0
                self._draw_streaming_dot(p, QPointF(dot_cx, rect.center().y()), dot_col, radius=dot_r)
            else:
                # Multi-line card / fused bubbles -> dot inline at end of final line (zero wrap jitter!).
                dot_col = fg_col
                dot_cx = min(rect.right() - dot_r - 4.0, last_body_right + dot_r + 4.0)
                self._draw_streaming_dot(p, QPointF(dot_cx, last_body_cy), dot_col, radius=dot_r)

        return surface_mode

    def _draw_whiteboard_note(
        self,
        p: QPainter,
        rect: QRectF,
        *,
        ann: dict[str, Any],
        color: QColor,
        progress: float,
        pulse: float,
        multi_step: bool,
        now: float | None = None,
    ) -> None:
        """Draws a crisp Skydive borderless stadium pill, fused per-line bubbles, or bare text note."""
        _ = pulse
        theme = self._resolve_note_theme(ann, refresh=False)
        is_dark_backdrop = theme == "dark"
        fade_scale = 1.0
        entrance_scale = 1.0
        entrance_dy = 0.0
        draw_rect = QRectF(rect)
        anim_from = ann.get("_anim_from_rect")
        anim_start = _safe_float(ann.get("_anim_start_ts"), -1.0)
        can_animate_glide = isinstance(anim_from, QRectF) and not anim_from.isEmpty() and anim_start >= 0.0
        if can_animate_glide and now is not None:
            t_now = _safe_float(now, time.monotonic())
            g_prog = (t_now - anim_start) / GLIDE_ANIM_SECONDS
            if g_prog >= 1.0:
                ann.pop("_anim_from_rect", None)
                ann.pop("_anim_start_ts", None)
            elif g_prog >= 0.0:
                ge = _ease_out_cubic(g_prog)
                draw_rect = QRectF(
                    anim_from.left() + (rect.left() - anim_from.left()) * ge,
                    anim_from.top() + (rect.top() - anim_from.top()) * ge,
                    anim_from.width() + (rect.width() - anim_from.width()) * ge,
                    anim_from.height() + (rect.height() - anim_from.height()) * ge,
                )
        created_at = _safe_float(ann.get("created_at"), -1.0)
        if created_at >= 0.0 and now is not None:
            t_now = _safe_float(now, time.monotonic())
            age = t_now - created_at
            if 0.0 <= age < ENTRANCE_ANIM_SECONDS:
                ee = _ease_out_cubic(age / ENTRANCE_ANIM_SECONDS)
                entrance_scale = 0.25 + 0.75 * ee
                entrance_dy = (1.0 - ee) * 6.0
        if abs(entrance_dy) > 0.01:
            draw_rect.translate(0.0, entrance_dy)
        exp_at = float(ann.get("expires_at", math.inf))
        skip_synth_fade = bool(ann.get("_synthetic_clock", False)) and (
            now is None or bool(getattr(self, "_in_paint_event", False))
        )
        if math.isfinite(exp_at) and not bool(ann.get("streaming", False)) and not skip_synth_fade:
            t_exp = _safe_float(now, time.monotonic()) if now is not None else time.monotonic()
            remaining = exp_at - t_exp
            if remaining < 0.6:
                fade_scale = _clamp(remaining / 0.6, 0.0, 1.0)
        opacity = _clamp(progress / 0.65, 0.30, 1.0) * entrance_scale * fade_scale
        is_plain_note = bool(ann.get("auto_note") or ann.get("direct_note"))
        if is_plain_note:
            multi_step = False
        raw_body = self._note_raw_body(ann)
        label_text = str(ann.get("label") or "").strip()[:80]
        title_text = str(ann.get("title") or "").strip()[:60]
        show_subtitle = bool(not is_plain_note and label_text and raw_body and label_text.lower() != raw_body.lower())
        show_eyebrow = bool(multi_step or show_subtitle)
        eyebrow = (
            (f"{int(ann['step_number'])}. {label_text}" if show_subtitle else f"Paso {int(ann['step_number'])}")
            if multi_step
            else (label_text if show_subtitle else "")
        ) if show_eyebrow else ""
        explicit_fs = ann.get("font_size")
        eff_fs = (
            self._clamp_panel_font_size(explicit_fs, 13 if ann.get("auto_note") else 11)
            if explicit_fs is not None
            else (13 if ann.get("auto_note") else 11)
        )
        if explicit_fs is not None:
            body_font = self._cached_font("Segoe UI", eff_fs, QFont.Weight.DemiBold if ann.get("auto_note") else QFont.Weight.Medium)
        else:
            body_font, _ = self._note_fonts(annotation=bool(ann.get("auto_note")))
        eye_col = QColor("#cbd5e1") if is_dark_backdrop else QColor("#475569")

        p.save()
        p.setOpacity(opacity)
        if bool(ann.get("show_connector", False)):
            conn_pt: QPointF | None = None
            if ann.get("target_x") is not None and ann.get("target_y") is not None:
                sc = self._dpi_scale or self._get_dpr()
                orig = self._monitor_bounds or {}
                conn_pt = QPointF(
                    (_safe_float(ann["target_x"], 0.0) - orig.get("left", self.x() * sc)) / max(0.25, sc),
                    (_safe_float(ann["target_y"], 0.0) - orig.get("top", self.y() * sc)) / max(0.25, sc),
                )
            elif ann.get("anchor_rect"):
                conn_pt = self._physical_rect_to_logical(ann["anchor_rect"]).center()
            if conn_pt is not None and not draw_rect.contains(conn_pt):
                if conn_pt.x() < draw_rect.left():
                    start_pt = QPointF(draw_rect.left(), draw_rect.center().y())
                elif conn_pt.x() > draw_rect.right():
                    start_pt = QPointF(draw_rect.right(), draw_rect.center().y())
                elif conn_pt.y() < draw_rect.top():
                    start_pt = QPointF(draw_rect.center().x(), draw_rect.top())
                else:
                    start_pt = QPointF(draw_rect.center().x(), draw_rect.bottom())
                mid_x = (start_pt.x() + conn_pt.x()) * 0.5
                c_path = QPainterPath(start_pt)
                c_path.cubicTo(QPointF(mid_x, start_pt.y()), QPointF(mid_x, conn_pt.y()), conn_pt)
                p.setBrush(Qt.BrushStyle.NoBrush)
                p.setPen(QPen(QColor(_CYAN_HEADER_COLOR), 1.5, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
                p.drawPath(c_path)
        rendered_mode = self._paint_skydive_text_surface(
            p,
            draw_rect,
            obj=ann,
            raw_body=raw_body,
            body_font=body_font,
            eff_fs=eff_fs,
            title_text=title_text,
            eyebrow_text=eyebrow,
            eye_color=eye_col,
            dot_accent=color,
            streaming=bool(ann.get("streaming", False)),
            backdrop_theme=theme,
            is_panel=False,
        )
        source_label = str(ann.get("source_label") or "").strip()[:48]
        if source_label:
            src_font = self._cached_font("Segoe UI", max(8, eff_fs - 4), QFont.Weight.DemiBold)
            p.setFont(src_font)
            p.setPen(QColor(_CYAN_HEADER_COLOR))
            # Draw source label cleanly beneath single-line capsules so it never overlaps body text.
            src_y = (draw_rect.bottom() - 16.0) if draw_rect.height() >= 54.0 else (draw_rect.bottom() + 2.0)
            src_rect = QRectF(draw_rect.left() + 10.0, src_y, max(20.0, draw_rect.width() - 20.0), 14.0)
            p.drawText(src_rect, _ALIGN_LEFT_VCENTER, source_label)
        p.restore()
        ann["rendered_surface"] = rendered_mode
        self._last_note_surface = rendered_mode

    @classmethod
    def _pill_fonts(cls) -> tuple[QFont, QFont]:
        if cls._PILL_TITLE_FONT is None:
            cls._PILL_TITLE_FONT = QFont("Segoe UI", 9, QFont.Weight.DemiBold)
        if cls._PILL_NOTE_FONT is None:
            cls._PILL_NOTE_FONT = QFont("Segoe UI", 8, QFont.Weight.Normal)
        return cls._PILL_TITLE_FONT, cls._PILL_NOTE_FONT

    def _measure_pill_rect(
        self,
        ann: dict[str, Any],
        target_rect: QRectF,
        *,
        view_w: float,
        view_h: float,
        multi_step: bool,
    ) -> QRectF | None:
        kind = str(ann.get("kind") or "circle").strip().lower()
        label = (ann["label"] or self._goal or "Aquí").strip()
        raw_note = (ann["note"] or "").strip()
        note = raw_note[:90] if (raw_note and raw_note.lower() != label.lower()) else ""
        # v140 Skydive parity: for standalone circle/box/highlight marks without a distinct instructional
        # note or multi-step tutorial, draw ONLY the clean tight mark (no redundant card + arrow).
        if kind in ("circle", "box", "highlight", "underline") and not multi_step and not note:
            return None
        if not label and not note:
            return None

        max_pill_w = min(210.0, max(110.0, view_w - 36.0))
        dot_reserve = 22.0 if multi_step else 13.0
        pad_x = 12.0
        pad_y = 7.0
        inner_w = max(64.0, max_pill_w - pad_x * 2.0 - dot_reserve)

        title_font, note_font = self._pill_fonts()
        m_key = (label, note, int(round(inner_w)))
        cached_m = self._PILL_METRICS_CACHE.get(m_key)
        if cached_m is not None:
            content_w, title_h, note_h = cached_m
        else:
            title_rect = QFontMetricsF(title_font).boundingRect(
                QRectF(0.0, 0.0, inner_w, 84.0),
                int(Qt.TextFlag.TextWordWrap),
                label,
            )
            title_h = title_rect.height()
            note_h = 0.0
            note_w = 0.0
            if note:
                n_rect = QFontMetricsF(note_font).boundingRect(
                    QRectF(0.0, 0.0, inner_w, 84.0),
                    int(Qt.TextFlag.TextWordWrap),
                    note,
                )
                note_h = n_rect.height() + 2.0
                note_w = n_rect.width()
            content_w = max(title_rect.width(), note_w)
            if len(self._PILL_METRICS_CACHE) >= self._PILL_METRICS_CACHE_MAX:
                self._PILL_METRICS_CACHE.clear()
            self._PILL_METRICS_CACHE[m_key] = (content_w, title_h, note_h)

        pill_w = _clamp(content_w + pad_x * 2.0 + dot_reserve + 6.0, 80.0, max_pill_w)
        pill_h = max(30.0, pad_y * 2.0 + title_h + note_h)

        gap = 24.0
        margin = 14.0
        cx_right = target_rect.right() + gap
        cx_left = target_rect.left() - gap - pill_w

        if cx_right + pill_w + margin <= view_w:
            cx = cx_right
            cy = target_rect.center().y() - pill_h * 0.52
        elif cx_left >= margin:
            cx = cx_left
            cy = target_rect.center().y() - pill_h * 0.52
        else:
            cx = target_rect.center().x() - pill_w / 2.0
            if target_rect.bottom() + gap + pill_h + margin <= view_h:
                cy = target_rect.bottom() + gap
            else:
                cy = target_rect.top() - gap - pill_h

        cx = _clamp(cx, margin, max(margin, view_w - pill_w - margin))
        cy = _clamp(cy, margin, max(margin, view_h - pill_h - margin))
        return QRectF(cx, cy, pill_w, pill_h)

    @staticmethod
    def _connector_points(
        pill_rect: QRectF,
        target_rect: QRectF,
        *,
        kind: str,
        anchor: QPointF,
    ) -> tuple[QPointF, QPointF]:
        tc = anchor if kind == "note" else target_rect.center()
        cc = pill_rect.center()
        if pill_rect.left() >= target_rect.right() - 4.0:
            start = QPointF(pill_rect.left() - 2.0, _clamp(tc.y(), pill_rect.top() + 10.0, pill_rect.bottom() - 10.0))
        elif pill_rect.right() <= target_rect.left() + 4.0:
            start = QPointF(pill_rect.right() + 2.0, _clamp(tc.y(), pill_rect.top() + 10.0, pill_rect.bottom() - 10.0))
        elif pill_rect.top() >= target_rect.bottom() - 4.0:
            start = QPointF(_clamp(tc.x(), pill_rect.left() + 16.0, pill_rect.right() - 16.0), pill_rect.top() - 2.0)
        else:
            start = QPointF(_clamp(tc.x(), pill_rect.left() + 16.0, pill_rect.right() - 16.0), pill_rect.bottom() + 2.0)

        dx = tc.x() - start.x()
        dy = tc.y() - start.y()
        dist = math.hypot(dx, dy)
        if dist < 1.0:
            return cc, tc

        ux, uy = dx / dist, dy / dist
        if kind in ("box", "label"):
            half_w = max(12.0, target_rect.width() / 2.0)
            half_h = max(12.0, target_rect.height() / 2.0)
            tx = half_w / abs(ux) if abs(ux) > 1e-4 else float("inf")
            ty = half_h / abs(uy) if abs(uy) > 1e-4 else float("inf")
            inset = min(tx, ty) + 4.5
        elif kind == "note":
            inset = 10.0
        else:
            rx = max(12.0, target_rect.width() / 2.0)
            ry = max(12.0, target_rect.height() / 2.0)
            denom = math.hypot(ux / rx, uy / ry)
            edge_dist = (1.0 / denom) if denom > 1e-5 else rx
            inset = edge_dist + min(6.0, edge_dist * 0.025) + 4.0

        inset = min(inset, max(0.0, dist - 10.0))
        end = QPointF(tc.x() - ux * inset, tc.y() - uy * inset)
        if math.hypot(end.x() - start.x(), end.y() - start.y()) < 6.0:
            return start, tc
        return start, end

    @staticmethod
    def _smooth_polyline_path(points: list[QPointF]) -> QPainterPath:
        path = QPainterPath()
        if not points:
            return path
        path.moveTo(points[0])
        if len(points) == 2:
            path.lineTo(points[1])
            return path
        for i in range(1, len(points) - 1):
            mid = QPointF(
                (points[i].x() + points[i + 1].x()) * 0.5,
                (points[i].y() + points[i + 1].y()) * 0.5,
            )
            path.quadTo(points[i], mid)
        path.lineTo(points[-1])
        return path

    @classmethod
    def _build_hand_drawn_loop_path(
        cls,
        center: QPointF,
        base_r: float,
        *,
        ry: float | None = None,
        progress: float = 1.0,
        seed: int = 1,
        clip_rect: QRectF | None = None,
    ) -> QPainterPath:
        """Builds a crisp, tight hand-sketched oval/circle loop with minimal wobble (<=1.5%)."""
        n_total = 32
        prog = 0.08 if progress < 0.08 else (1.0 if progress > 1.0 else float(progress))
        count = max(4, int(round(n_total * prog)))
        cx = float(center.x())
        cy = float(center.y())
        rx_base = max(4.0, float(base_r))
        ry_base = max(4.0, float(base_r if ry is None else ry))

        if clip_rect is not None:
            cl = float(clip_rect.left())
            ct = float(clip_rect.top())
            cr = float(clip_rect.right())
            cb = float(clip_rect.bottom())
            clip_key: tuple[int, int, int, int] | None = (
                int(round(cl * 2.0)),
                int(round(ct * 2.0)),
                int(round(cr * 2.0)),
                int(round(cb * 2.0)),
            )
        else:
            cl = ct = cr = cb = 0.0
            clip_key = None

        cache_key = (
            int(round(cx * 2.0)),
            int(round(cy * 2.0)),
            int(round(rx_base * 2.0)),
            int(round(ry_base * 2.0)),
            count,
            int(seed),
            clip_key,
        )
        cached = cls._LOOP_PATH_CACHE.get(cache_key)
        if cached is not None:
            return cached

        start_angle = -0.45 + (seed % 7) * 0.11
        phi = (seed % 19) * 0.37
        step_ang = (math.tau * 1.05) / float(n_total - 1)
        inv_n = 1.0 / float(n_total - 1)
        cos = math.cos
        sin = math.sin
        has_clip = clip_rect is not None

        xs: list[float] = []
        ys: list[float] = []
        for i in range(count):
            frac = i * inv_n
            ang = start_angle + step_ang * i
            wobble = (
                1.0
                + 0.008 * sin(2.0 * ang + phi)
                + 0.004 * cos(3.0 * ang - 1.3 * phi)
                + 0.002 * sin(5.0 * ang + 0.7 * phi)
            )
            r_mult = wobble * (1.0 + 0.005 * (frac - 0.90) * 10.0) if frac > 0.90 else wobble
            px = cx + cos(ang) * rx_base * r_mult
            py = cy + sin(ang) * ry_base * r_mult
            if has_clip:
                if px < cl:
                    px = cl
                elif px > cr:
                    px = cr
                if py < ct:
                    py = ct
                elif py > cb:
                    py = cb
            xs.append(px)
            ys.append(py)

        path = QPainterPath()
        path.moveTo(xs[0], ys[0])
        for i in range(1, count - 1):
            xi = xs[i]
            yi = ys[i]
            path.quadTo(xi, yi, (xi + xs[i + 1]) * 0.5, (yi + ys[i + 1]) * 0.5)
        path.lineTo(xs[-1], ys[-1])

        if len(cls._LOOP_PATH_CACHE) >= cls._LOOP_PATH_CACHE_MAX:
            cls._LOOP_PATH_CACHE.clear()
        cls._LOOP_PATH_CACHE[cache_key] = path
        return path

    @classmethod
    def _draw_hand_drawn_loop(
        cls,
        p: QPainter,
        center: QPointF,
        radius: float,
        color: QColor,
        *,
        ry: float | None = None,
        pulse: float,
        progress: float,
        seed: int,
        stroke_w: float | None = None,
        clip_rect: QRectF | None = None,
    ) -> None:
        path = cls._build_hand_drawn_loop_path(
            center,
            radius,
            ry=ry,
            progress=progress,
            seed=seed,
            clip_rect=clip_rect,
        )
        sw = float(cls.OVAL_STROKE_WIDTH) if stroke_w is None else max(1.4, float(stroke_w))
        cap = Qt.PenCapStyle.RoundCap
        join = Qt.PenJoinStyle.RoundJoin
        p.setBrush(Qt.BrushStyle.NoBrush)

        # Pass 1: subtle low-alpha luminous halo (sleek, never bulky)
        halo = QColor(color.red(), color.green(), color.blue(), int(56 + pulse * 18))
        p.setPen(QPen(halo, sw + 1.5 + pulse * 0.2, Qt.PenStyle.SolidLine, cap, join))
        p.drawPath(path)

        # Pass 2: fine, crisp primary stroke (~2.2 px logical)
        core = QColor(color.red(), color.green(), color.blue(), 250)
        p.setPen(QPen(core, sw, Qt.PenStyle.SolidLine, cap, join))
        p.drawPath(path)

    @classmethod
    def _build_hand_drawn_box_path(
        cls,
        rect: QRectF,
        *,
        progress: float = 1.0,
        seed: int = 1,
    ) -> QPainterPath:
        """Builds an organic hand-sketched rounded rectangle with slight bow and corner overlap."""
        left, top, right, bottom = rect.left(), rect.top(), rect.right(), rect.bottom()
        w = max(12.0, rect.width())
        h = max(12.0, rect.height())
        bow_h = _clamp(w * 0.009, 0.7, 1.6)
        bow_v = _clamp(h * 0.015, 0.6, 1.3)
        s1 = 1.0 if (seed % 2 == 0) else -1.0
        s2 = 1.0 if ((seed // 3) % 2 == 0) else -1.0
        cr = min(10.0, w * 0.14, h * 0.22)

        # Gentle hand-sketched rounded rectangle with natural ~6% pen overlap past start
        anchors = [
            QPointF(left + cr, top - s1 * 0.6),
            QPointF(left + w * 0.50, top - bow_h * s1),
            QPointF(right - cr, top + s2 * 0.4),
            QPointF(right - cr * 0.25, top + cr * 0.25),
            QPointF(right + bow_v * s2, top + h * 0.50),
            QPointF(right - cr * 0.25, bottom - cr * 0.25),
            QPointF(right - cr, bottom + s1 * 0.4),
            QPointF(left + w * 0.50, bottom + bow_h * s1),
            QPointF(left + cr, bottom - s2 * 0.5),
            QPointF(left + cr * 0.25, bottom - cr * 0.25),
            QPointF(left - bow_v * s2, top + h * 0.50),
            QPointF(left + cr * 0.25, top + cr * 0.25),
            QPointF(left + cr * 1.15, top + s1 * 1.0),
            QPointF(left + cr + w * 0.09, top - s1 * 0.3),
        ]
        # Subdivide each segment for smooth progressive draw-in trimming
        pts: list[QPointF] = []
        sub = 4
        for i in range(len(anchors) - 1):
            a, b = anchors[i], anchors[i + 1]
            for j in range(sub):
                t = j / float(sub)
                pts.append(QPointF(a.x() + (b.x() - a.x()) * t, a.y() + (b.y() - a.y()) * t))
        pts.append(anchors[-1])
        keep = max(3, int(round(len(pts) * _clamp(progress, 0.08, 1.0))))
        return cls._smooth_polyline_path(pts[:keep])

    @classmethod
    def _draw_hand_drawn_box(
        cls,
        p: QPainter,
        rect: QRectF,
        color: QColor,
        *,
        pulse: float,
        progress: float,
        seed: int,
    ) -> None:
        if progress > 0.6:
            fill_alpha = int(10 * _clamp((progress - 0.6) / 0.4, 0.0, 1.0))
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(QColor(color.red(), color.green(), color.blue(), fill_alpha))
            p.drawRoundedRect(rect, 9.0, 9.0)

        path = cls._build_hand_drawn_box_path(rect, progress=progress, seed=seed)
        cap = Qt.PenCapStyle.RoundCap
        join = Qt.PenJoinStyle.RoundJoin
        p.setBrush(Qt.BrushStyle.NoBrush)

        outer = QColor(color.red(), color.green(), color.blue(), int(86 + pulse * 28))
        p.setPen(QPen(outer, 5.4 + pulse * 0.7, Qt.PenStyle.SolidLine, cap, join))
        p.drawPath(path)

        p.setPen(QPen(QColor(15, 23, 42, 84), 3.8, Qt.PenStyle.SolidLine, cap, join))
        p.drawPath(path)

        p.setPen(QPen(QColor(color.red(), color.green(), color.blue(), 252), 3.0, Qt.PenStyle.SolidLine, cap, join))
        p.drawPath(path)

    @staticmethod
    def _draw_anchor_beacon(p: QPainter, center: QPointF, color: QColor, pulse: float) -> None:
        halo = QColor(color.red(), color.green(), color.blue(), int(72 + pulse * 54))
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(halo)
        p.drawEllipse(center, 11.0 + pulse * 3.5, 11.0 + pulse * 3.5)
        p.setBrush(QColor(15, 23, 42, 235))
        p.setPen(QPen(color, 2.4))
        p.drawEllipse(center, 5.5, 5.5)

    @staticmethod
    def _quad_point(p0: QPointF, ctrl: QPointF, p1: QPointF, t: float) -> QPointF:
        u = 1.0 - t
        return QPointF(
            u * u * p0.x() + 2.0 * u * t * ctrl.x() + t * t * p1.x(),
            u * u * p0.y() + 2.0 * u * t * ctrl.y() + t * t * p1.y(),
        )

    @staticmethod
    def _painter_device_dpr(p: QPainter) -> float:
        dev = p.device()
        if dev is not None and hasattr(dev, "devicePixelRatio"):
            val = _safe_float(dev.devicePixelRatio(), 1.0)
            if val >= 1.0:
                return val
        return 1.0

    @classmethod
    def _get_or_render_surface(
        cls,
        key: tuple[Any, ...],
        logical_w: float,
        logical_h: float,
        dev_dpr: float,
        draw_fn: Callable[[QPainter], None],
        *,
        offset_x: float = 0.0,
        offset_y: float = 0.0,
    ) -> tuple[QPixmap, float, float]:
        cached = cls._SURFACE_PIXMAP_CACHE.get(key)
        if cached is not None:
            return cached
        scale = max(1.0, float(dev_dpr))
        pw = max(1, int(math.ceil(logical_w * scale)))
        ph = max(1, int(math.ceil(logical_h * scale)))
        pm = QPixmap(pw, ph)
        pm.setDevicePixelRatio(scale)
        pm.fill(Qt.GlobalColor.transparent)
        sp = QPainter(pm)
        try:
            sp.setRenderHint(QPainter.RenderHint.Antialiasing, True)
            sp.setRenderHint(QPainter.RenderHint.TextAntialiasing, True)
            draw_fn(sp)
        finally:
            sp.end()
        if len(cls._SURFACE_PIXMAP_CACHE) >= cls._SURFACE_PIXMAP_CACHE_MAX:
            cls._SURFACE_PIXMAP_CACHE.clear()
        entry = (pm, float(offset_x), float(offset_y))
        cls._SURFACE_PIXMAP_CACHE[key] = entry
        return entry

    @classmethod
    def _build_curved_hand_arrow_path(
        cls,
        start: QPointF,
        end: QPointF,
        *,
        bold: bool = False,
        progress: float = 1.0,
        seed: int = 1,
        view_h: float = 720.0,
    ) -> QPainterPath | None:
        dx = end.x() - start.x()
        dy = end.y() - start.y()
        dist = math.hypot(dx, dy)
        if dist < 10.0:
            return None
        t_max = _clamp(progress, 0.12, 1.0)
        p_key = (
            int(round(start.x() * 2.0)),
            int(round(start.y() * 2.0)),
            int(round(end.x() * 2.0)),
            int(round(end.y() * 2.0)),
            bool(bold),
            int(round(t_max * 50.0)),
            int(seed),
            int(round(view_h)),
        )
        cached = cls._ARROW_PATH_CACHE.get(p_key)
        if cached is not None:
            return cached

        mid = QPointF((start.x() + end.x()) * 0.5, (start.y() + end.y()) * 0.5)
        nx, ny = -dy / dist, dx / dist
        # Prefer curving subtly upward/outward into open space
        if ny > 0.25 or (mid.y() > view_h * 0.72 and ny > 0):
            nx, ny = -nx, -ny
        elif abs(ny) <= 0.25 and seed % 2 == 1:
            nx, ny = -nx, -ny
        bend = _clamp(dist * 0.20, 3.0, 32.0)
        ctrl = QPointF(mid.x() + nx * bend, mid.y() + ny * bend)

        # Exact quadratic Bezier sub-curve via De Casteljau (1 quadTo instead of 18-point polyline)
        sub_ctrl = QPointF(
            start.x() + (ctrl.x() - start.x()) * t_max,
            start.y() + (ctrl.y() - start.y()) * t_max,
        )
        tip = cls._quad_point(start, ctrl, end, t_max)
        arrow_path = QPainterPath()
        arrow_path.moveTo(start)
        arrow_path.quadTo(sub_ctrl, tip)

        # Open hand-drawn chevron arrowhead aligned with exact Bezier end tangent
        if t_max >= 0.72:
            tx = tip.x() - sub_ctrl.x()
            ty = tip.y() - sub_ctrl.y()
            tlen = math.hypot(tx, ty)
            if tlen > 1e-4:
                tx, ty = tx / tlen, ty / tlen
            else:
                tx, ty = dx / dist, dy / dist
            head_len = min(10.0 if bold else 8.5, max(5.5, dist * 0.42))
            wing_angle = math.radians(28.0)
            ca, sa_base = math.cos(wing_angle), math.sin(wing_angle)
            for sign in (1.0, -1.0):
                sa = sa_base * sign
                wx = -(tx * ca - ty * sa) * head_len
                wy = -(tx * sa + ty * ca) * head_len
                wing_end = QPointF(tip.x() + wx, tip.y() + wy)
                wing_mid = QPointF(
                    tip.x() + wx * 0.5 + (-wy * 0.08 * sign),
                    tip.y() + wy * 0.5 + (wx * 0.08 * sign),
                )
                arrow_path.moveTo(tip)
                arrow_path.quadTo(wing_mid, wing_end)

        if len(cls._ARROW_PATH_CACHE) >= cls._ARROW_PATH_CACHE_MAX:
            cls._ARROW_PATH_CACHE.clear()
        cls._ARROW_PATH_CACHE[p_key] = arrow_path
        return arrow_path

    @classmethod
    def _draw_curved_hand_arrow(
        cls,
        p: QPainter,
        start: QPointF,
        end: QPointF,
        color: QColor,
        *,
        bold: bool = False,
        progress: float = 1.0,
        seed: int = 1,
        view_h: float = 720.0,
    ) -> None:
        arrow_path = cls._build_curved_hand_arrow_path(
            start,
            end,
            bold=bold,
            progress=progress,
            seed=seed,
            view_h=view_h,
        )
        if arrow_path is None:
            return

        if progress >= 0.999:
            dev_dpr = cls._painter_device_dpr(p)
            br = arrow_path.boundingRect()
            pad = 6.0
            ox = br.left() - pad
            oy = br.top() - pad
            bw = max(4.0, br.width() + pad * 2.0)
            bh = max(4.0, br.height() + pad * 2.0)
            a_key = (
                "arrow",
                int(round(start.x() * 2.0)),
                int(round(start.y() * 2.0)),
                int(round(end.x() * 2.0)),
                int(round(end.y() * 2.0)),
                color.name(),
                bool(bold),
                int(seed),
                int(round(view_h)),
                int(round(dev_dpr * 100.0)),
            )

            def _paint_arrow(sp: QPainter) -> None:
                sp.translate(-ox, -oy)
                cap = Qt.PenCapStyle.RoundCap
                join = Qt.PenJoinStyle.RoundJoin
                sp.setBrush(Qt.BrushStyle.NoBrush)
                sp.setPen(
                    QPen(
                        QColor(color.red(), color.green(), color.blue(), 72),
                        4.4 if bold else 3.8,
                        Qt.PenStyle.SolidLine,
                        cap,
                        join,
                    )
                )
                sp.drawPath(arrow_path)
                sp.setPen(
                    QPen(
                        QColor(color.red(), color.green(), color.blue(), 250),
                        2.6 if bold else 2.2,
                        Qt.PenStyle.SolidLine,
                        cap,
                        join,
                    )
                )
                sp.drawPath(arrow_path)

            pm, px_off, py_off = cls._get_or_render_surface(
                a_key,
                bw,
                bh,
                dev_dpr,
                _paint_arrow,
                offset_x=ox,
                offset_y=oy,
            )
            p.drawPixmap(int(round(px_off)), int(round(py_off)), pm)
            return

        cap = Qt.PenCapStyle.RoundCap
        join = Qt.PenJoinStyle.RoundJoin
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.setPen(QPen(QColor(color.red(), color.green(), color.blue(), 72), 4.4 if bold else 3.8, Qt.PenStyle.SolidLine, cap, join))
        p.drawPath(arrow_path)
        p.setPen(QPen(QColor(color.red(), color.green(), color.blue(), 250), 2.6 if bold else 2.2, Qt.PenStyle.SolidLine, cap, join))
        p.drawPath(arrow_path)

    @classmethod
    def _draw_soft_dotted_curve(
        cls,
        p: QPainter,
        start: QPointF,
        end: QPointF,
        color: QColor,
        *,
        progress: float,
    ) -> None:
        mid = QPointF((start.x() + end.x()) * 0.5, (start.y() + end.y()) * 0.5 - 12.0)
        t_max = _clamp(progress, 0.15, 1.0)
        pts = [cls._quad_point(start, mid, end, (i / 14.0) * t_max) for i in range(15)]
        path = cls._smooth_polyline_path(pts)
        pen = QPen(QColor(color.red(), color.green(), color.blue(), 205), 2.2, Qt.PenStyle.DashLine, Qt.PenCapStyle.RoundCap)
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.setPen(pen)
        p.drawPath(path)

    @classmethod
    def _draw_step_badge(cls, p: QPainter, center: QPointF, step_number: int, color: QColor) -> None:
        r = 11.5
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QColor(0, 0, 0, 120))
        p.drawEllipse(QPointF(center.x(), center.y() + 1.5), r + 2.0, r + 2.0)
        p.setBrush(QColor(color.red(), color.green(), color.blue(), 250))
        p.setPen(QPen(QColor(10, 15, 28, 235), 2.0))
        p.drawEllipse(center, r, r)
        p.setFont(cls._cached_font("Segoe UI", 8, QFont.Weight.Black))
        p.setPen(QColor("#04111f"))
        p.drawText(QRectF(center.x() - r, center.y() - r, r * 2.0, r * 2.0), int(Qt.AlignmentFlag.AlignCenter), str(step_number))

    def _draw_floating_pill(
        self,
        p: QPainter,
        rect: QRectF,
        *,
        ann: dict[str, Any],
        color: QColor,
        multi_step: bool,
    ) -> None:
        rad = min(16.0, rect.height() * 0.5)
        # Soft floating drop shadow
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QColor(15, 23, 42, 26))
        p.drawRoundedRect(rect.adjusted(-1.0, 1.5, 1.0, 3.0), rad, rad)

        # Compact frosted white callout pill with slim colored accent rim
        p.setBrush(QColor(255, 255, 255, 236))
        p.setPen(QPen(QColor(color.red(), color.green(), color.blue(), 196), 1.35))
        p.drawRoundedRect(rect, rad, rad)

        if multi_step:
            dot_r = 8.0
            dot_c = QPointF(rect.left() + 16.0, rect.center().y())
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(QColor(color.red(), color.green(), color.blue(), 245))
            p.drawEllipse(dot_c, dot_r, dot_r)
            p.setFont(self._cached_font("Segoe UI", 8, QFont.Weight.Bold))
            lum = 0.299 * color.red() + 0.587 * color.green() + 0.114 * color.blue()
            p.setPen(QColor("#0f172a") if lum > 155.0 else QColor("#ffffff"))
            p.drawText(
                QRectF(dot_c.x() - dot_r, dot_c.y() - dot_r, dot_r * 2.0, dot_r * 2.0),
                int(Qt.AlignmentFlag.AlignCenter),
                str(ann["step_number"]),
            )
            text_x = rect.left() + 30.0
        else:
            dot_c = QPointF(rect.left() + 12.5, rect.center().y())
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(QColor(color.red(), color.green(), color.blue(), 245))
            p.drawEllipse(dot_c, 3.6, 3.6)
            text_x = rect.left() + 21.0

        text_w = max(52.0, rect.right() - text_x - 11.0)
        label = (ann["label"] or self._goal or "Aquí").strip()
        raw_note = (ann["note"] or "").strip()
        note = raw_note[:90] if (raw_note and raw_note.lower() != label.lower()) else ""

        title_font, note_font = self._pill_fonts()
        if not note:
            p.setFont(title_font)
            p.setPen(QColor("#0f172a"))
            p.drawText(
                QRectF(text_x, rect.top(), text_w, rect.height()),
                int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter | Qt.TextFlag.TextWordWrap),
                label,
            )
            return

        t_rect = QFontMetricsF(title_font).boundingRect(
            QRectF(text_x, rect.top() + 7.0, text_w, 84.0),
            int(Qt.TextFlag.TextWordWrap),
            label,
        )

        y = rect.top() + 7.0
        p.setFont(title_font)
        p.setPen(QColor("#0f172a"))
        p.drawText(
            QRectF(text_x, y, text_w, t_rect.height() + 2.0),
            int(Qt.AlignmentFlag.AlignLeft | Qt.TextFlag.TextWordWrap),
            label,
        )
        y += t_rect.height() + 2.0
        p.setFont(note_font)
        p.setPen(QColor("#475569"))
        p.drawText(
            QRectF(text_x, y, text_w, max(14.0, rect.bottom() - y - 5.0)),
            int(Qt.AlignmentFlag.AlignLeft | Qt.TextFlag.TextWordWrap),
            note,
        )

    @classmethod
    def _cached_font(cls, family: str, point_size: int, weight: QFont.Weight) -> QFont:
        key = (family, int(point_size), int(weight))
        font = cls._FONT_CACHE.get(key)
        if font is None:
            if len(cls._FONT_CACHE) >= cls._FONT_CACHE_MAX:
                cls._FONT_CACHE.clear()
            font = QFont(family, int(point_size), weight)
            cls._FONT_CACHE[key] = font
        return font

    @classmethod
    def _cached_strike_font(cls, family: str, point_size: int, weight: QFont.Weight) -> QFont:
        key = (family, int(point_size), int(weight))
        font = cls._STRIKE_FONT_CACHE.get(key)
        if font is None:
            if len(cls._STRIKE_FONT_CACHE) >= cls._STRIKE_FONT_CACHE_MAX:
                cls._STRIKE_FONT_CACHE.clear()
            font = QFont(family, int(point_size), weight)
            font.setStrikeOut(True)
            cls._STRIKE_FONT_CACHE[key] = font
        return font

    @classmethod
    def _timer_fonts(cls) -> tuple[QFont, QFont]:
        if cls._TIMER_TIME_FONT is None:
            cls._TIMER_TIME_FONT = QFont("Segoe UI", 18, QFont.Weight.DemiBold)
        if cls._TIMER_LABEL_FONT is None:
            cls._TIMER_LABEL_FONT = QFont("Segoe UI", 8, QFont.Weight.DemiBold)
        return cls._TIMER_TIME_FONT, cls._TIMER_LABEL_FONT

    def _paint_cursor_timer(
        self,
        p: QPainter,
        *,
        view_w: float,
        view_h: float,
        dpr: float | None,
        pulse: float,
        now: float,
        dev_dpr: float | None = None,
        frame_theme: str | None = None,
    ) -> None:
        """Draws clean minimalist Skydive stopwatch typography directly over the screen (no heavy box or × button)."""
        _ = pulse
        t = self._cursor_timer
        if not isinstance(t, dict) or not t.get("active"):
            self._last_timer_rect = QRectF()
            self._last_timer_close_rect = QRectF()
            return

        running = bool(t.get("running", False))
        elapsed = float(t.get("accumulated_s", 0.0))
        if running and t.get("started_at") is not None:
            elapsed += max(0.0, now - float(t["started_at"]))
        formatted = _format_stopwatch_elapsed(max(0.0, elapsed))
        label = str(t.get("label") or "")
        eff_dev_dpr = self._painter_device_dpr(p) if dev_dpr is None else dev_dpr
        theme = frame_theme if frame_theme is not None else self._resolve_note_theme(t, refresh=False)
        bright_screen = theme == "dark"

        layer_key = (
            self._widget_layer_rev,
            int(round(view_w)),
            int(round(view_h)),
            dpr,
            int(round(eff_dev_dpr * 100.0)),
            bright_screen,
            formatted,
            running,
        )
        cached_layer = self._timer_layer_cache
        if cached_layer is not None and cached_layer[0] == layer_key:
            c_rect, c_ix, c_iy, c_pm = cached_layer[1]
            self._last_timer_rect = QRectF(c_rect)
            self._last_timer_close_rect = QRectF()
            p.drawPixmap(c_ix, c_iy, c_pm)
            return

        time_font, label_font = self._timer_fonts()
        m_key = (formatted, label)
        cached = self._TIMER_METRICS_CACHE.get(m_key)
        if cached is not None:
            time_w, time_h, label_w = cached
        else:
            t_fm = QFontMetricsF(time_font)
            time_w = float(t_fm.horizontalAdvance(formatted))
            time_h = float(t_fm.height())
            label_w = float(QFontMetricsF(label_font).horizontalAdvance(label)) if label else 0.0
            if len(self._TIMER_METRICS_CACHE) >= self._TIMER_METRICS_CACHE_MAX:
                self._TIMER_METRICS_CACHE.clear()
            self._TIMER_METRICS_CACHE[m_key] = (time_w, time_h, label_w)

        pad_x = 8.0
        pad_y = 4.0
        content_w = max(time_w, label_w)
        margin = min(self.NOTE_GAP_PX, view_w * 0.1, view_h * 0.1)
        max_w = max(64.0, view_w - 2.0 * margin)
        max_h = max(28.0, view_h - 2.0 * margin)
        box_w = _clamp(content_w + pad_x * 2.0, min(72.0, max_w), max_w)
        box_h = _clamp(time_h + (13.0 if label else 0.0) + pad_y * 2.0, min(30.0, max_h), max_h)

        lx, ly = self._point_to_logical(
            float(t["x"]),
            float(t["y"]),
            view_w=view_w,
            view_h=view_h,
            dpr=dpr,
            monitor_bounds=t.get("monitor_bounds"),
            dpi_scale=t.get("dpi_scale"),
        )
        left = _clamp(lx - box_w * 0.5, margin, max(margin, view_w - margin - box_w))
        top = _clamp(ly - box_h * 0.5, margin, max(margin, view_h - margin - box_h))
        rect = QRectF(left, top, box_w, box_h)
        self._last_timer_rect = QRectF(rect)
        self._last_timer_close_rect = QRectF()

        # Adaptive direct-on-screen typography: dark ink + soft light lift on bright screens;
        # crisp white ink + soft dark shadow on dark screens (zero heavy box or visible ×).
        t_key = (
            "timer",
            int(round(box_w * 2.0)),
            int(round(box_h * 2.0)),
            formatted,
            label,
            bright_screen,
            running,
            int(round(eff_dev_dpr * 100.0)),
        )

        def _paint_timer_surface(sp: QPainter) -> None:
            force_pill = bool(t.get("force_pill")) or (str(t.get("surface") or "").lower() == "pill") or (t.get("_region_flat") is False)
            if force_pill:
                pill_bg = QColor(10, 10, 12, 250) if bright_screen else QColor(255, 255, 255, 252)
                text_col = QColor("#FFFFFF") if bright_screen else QColor("#0A0A0C")
                label_col = QColor("#cbd5e1") if bright_screen else QColor("#475569")
                sp.setPen(Qt.PenStyle.NoPen)
                sp.setBrush(pill_bg)
                sp.drawRoundedRect(QRectF(0.0, 0.0, box_w, box_h), box_h * 0.5, box_h * 0.5)
                shadow_col = None
                shadow_dy = 0.0
            elif bright_screen:
                text_col = QColor("#0A0A0C")
                label_col = QColor("#334155")
                shadow_col = QColor(255, 255, 255, 185)
                shadow_dy = 1.0
            else:
                text_col = QColor("#FFFFFF")
                label_col = QColor("#E2E8F0")
                shadow_col = QColor(0, 0, 0, 165)
                shadow_dy = 1.5
            if not running:
                sp.setOpacity(0.72)
            text_x = pad_x
            text_w = max(36.0, box_w - pad_x * 2.0)
            if label:
                lbl_r = QRectF(text_x, pad_y, text_w, 12.0)
                sp.setFont(label_font)
                if shadow_col is not None:
                    sp.setPen(shadow_col)
                    sp.drawText(lbl_r.translated(0.0, shadow_dy), _ALIGN_CENTER, label)
                sp.setPen(label_col)
                sp.drawText(lbl_r, _ALIGN_CENTER, label)
                time_r = QRectF(text_x, pad_y + 12.0, text_w, max(18.0, box_h - pad_y * 2.0 - 12.0))
            else:
                time_r = QRectF(text_x, pad_y, text_w, max(18.0, box_h - pad_y * 2.0))
            sp.setFont(time_font)
            if shadow_col is not None:
                sp.setPen(shadow_col)
                sp.drawText(time_r.translated(0.0, shadow_dy), _ALIGN_CENTER, formatted)
            sp.setPen(text_col)
            sp.drawText(time_r, _ALIGN_CENTER, formatted)

        pm, _ox, _oy = self._get_or_render_surface(
            t_key,
            box_w,
            box_h,
            eff_dev_dpr,
            _paint_timer_surface,
        )
        ix = int(round(rect.left()))
        iy = int(round(rect.top()))
        self._timer_layer_cache = (layer_key, (QRectF(rect), ix, iy, pm))
        p.drawPixmap(ix, iy, pm)

    def _measure_floating_panel_size(
        self,
        panel: dict[str, Any],
        *,
        view_w: float,
        view_h: float,
    ) -> tuple[float, float, float]:
        """Returns cached (panel_w, panel_h, margin) for a customizable Skydive floating panel."""
        raw_body = self._panel_raw_body(panel)
        streaming = bool(panel.get("streaming", False))
        title = str(panel.get("title") or "").strip()[:60]
        font_size = self._clamp_panel_font_size(panel.get("font_size"), _PANEL_DEFAULT_FONT_SIZE)
        if streaming and not raw_body and not title:
            margin = min(self.NOTE_GAP_PX, view_w * 0.1, view_h * 0.1)
            return 28.0, 28.0, margin

        pad_x = max(16.0, float(font_size) * 0.72)
        pad_y = max(8.0, float(font_size) * 0.42)
        margin = min(self.NOTE_GAP_PX, view_w * 0.1, view_h * 0.1)
        base_max_w = 520.0 if font_size <= 18 else max(520.0, float(font_size) * 20.0)
        max_w = min(base_max_w, max(150.0, view_w - 2.0 * margin - 18.0))
        base_max_h = 340.0 if font_size <= 18 else max(340.0, float(font_size) * 7.0)
        max_h = min(base_max_h, max(44.0, view_h - 2.0 * margin))
        inner_max_w = max(84.0, max_w - pad_x * 2.0)

        m_key = (raw_body, title, font_size, int(round(inner_max_w)))
        cached = self._PANEL_METRICS_CACHE.get(m_key)
        if cached is not None:
            body_w, body_h, title_w = cached
        else:
            body_font = self._cached_font("Segoe UI", font_size, QFont.Weight.Medium)
            if raw_body:
                lines = self._layout_wrapped_lines(body_font, raw_body, inner_max_w)
                body_w = max((lw for _t, lw, _lh in lines), default=48.0)
                body_h = sum(lh for _t, _lw, lh in lines) if lines else float(QFontMetricsF(body_font).height())
            else:
                body_w = 48.0
                body_h = float(QFontMetricsF(body_font).height())
            if title:
                title_font = self._cached_font("Segoe UI", max(9, min(20, font_size)), QFont.Weight.DemiBold)
                title_w = float(QFontMetricsF(title_font).horizontalAdvance(title)) + 6.0
            else:
                title_w = 0.0
            if len(self._PANEL_METRICS_CACHE) >= self._PANEL_METRICS_CACHE_MAX:
                self._PANEL_METRICS_CACHE.clear()
            self._PANEL_METRICS_CACHE[m_key] = (body_w, body_h, title_w)

        content_w = max(body_w, title_w)
        panel_w = _clamp(content_w + pad_x * 2.0 + 4.0, min(90.0, max_w), max_w)
        title_extra = (max(16.0, float(font_size) * 1.15) + 4.0) if title else 0.0
        panel_h = _clamp(pad_y * 2.0 + title_extra + body_h, min(38.0, max_h), max_h)
        return panel_w, panel_h, margin

    def _compute_floating_panel_rects(
        self,
        panels: list[dict[str, Any]],
        *,
        view_w: float,
        view_h: float,
        dpr: float | None,
    ) -> dict[str, QRectF]:
        """Top-left anchor locked stacked rects: EN expands down and pushes ZH down on same left rail."""
        ordered = sorted(panels, key=lambda item: (int(item.get("stack_order", 0)), int(item.get("seq", 0))))
        if not ordered:
            return {}

        margin = min(self.NOTE_GAP_PX, view_w * 0.1, view_h * 0.1)
        safe_left = margin
        safe_top = margin
        safe_right = max(margin, view_w - margin)
        safe_bottom = max(margin, view_h - margin)
        gap = self.PANEL_STACK_GAP_PX

        # Measure each panel & compute its desired logical anchor
        measured: list[tuple[dict[str, Any], float, float, float, float]] = []
        for panel in ordered:
            pw, ph, _m = self._measure_floating_panel_size(panel, view_w=view_w, view_h=view_h)
            lx, ly = self._point_to_logical(
                float(panel["x"]),
                float(panel["y"]),
                view_w=view_w,
                view_h=view_h,
                dpr=dpr,
                monitor_bounds=panel.get("monitor_bounds"),
                dpi_scale=panel.get("dpi_scale"),
            )
            measured.append((panel, lx, ly, pw, ph))

        # Group panels sharing nearby anchor points (<=24px) into vertical stacks
        groups: list[list[tuple[dict[str, Any], float, float, float, float]]] = []
        for entry in measured:
            _p, lx, ly, _pw, _ph = entry
            placed_in_group = False
            for grp in groups:
                _gp, glx, gly, _gpw, _gph = grp[0]
                if abs(lx - glx) <= 24.0 and abs(ly - gly) <= 24.0:
                    grp.append(entry)
                    placed_in_group = True
                    break
            if not placed_in_group:
                groups.append([entry])

        rects: dict[str, QRectF] = {}
        placed_rects: list[QRectF] = []

        for grp in groups:
            avail_h = max(24.0, safe_bottom - safe_top)
            n = len(grp)
            sum_h = sum(e[4] for e in grp)
            eff_gap = gap
            if n > 1 and sum_h + eff_gap * (n - 1) > avail_h:
                eff_gap = max(2.0, (avail_h - sum_h) / float(n - 1)) if avail_h > sum_h else 2.0
            total_h = sum_h + eff_gap * max(0, n - 1)
            base_lx = grp[0][1]
            base_ly = grp[0][2]
            group_left = _clamp(base_lx, safe_left, max(safe_left, safe_right - grp[0][3]))
            cur_top = _clamp(base_ly, safe_top, max(safe_top, safe_bottom - total_h))

            for panel, lx, _ly, pw, ph in grp:
                mode = str(panel.get("anchor_mode") or "top_left")
                if mode == "center_x" and len(grp) == 1:
                    left = _clamp(lx - pw * 0.5, safe_left, max(safe_left, safe_right - pw))
                else:
                    left = _clamp(group_left, safe_left, max(safe_left, safe_right - pw))
                cand = QRectF(left, cur_top, pw, ph)
                # Guard against accidental overlap with previously placed independent groups
                for prev_r in placed_rects:
                    if cand.intersects(prev_r):
                        below_top = prev_r.bottom() + eff_gap
                        above_top = prev_r.top() - eff_gap - ph
                        if below_top + ph <= safe_bottom + 0.01:
                            cand = QRectF(left, below_top, pw, ph)
                        elif above_top >= safe_top - 0.01:
                            cand = QRectF(left, above_top, pw, ph)
                rects[str(panel["panel_id"])] = cand
                placed_rects.append(cand)
                cur_top = cand.bottom() + eff_gap

        return rects

    def _paint_floating_panels(
        self,
        p: QPainter,
        *,
        view_w: float,
        view_h: float,
        dpr: float | None,
        pulse: float,
        dev_dpr: float | None = None,
        frame_theme: str | None = None,
    ) -> None:
        """Draws all active customizable multi-panel overlays with Skydive borderless stadium/bubble styling."""
        _ = pulse
        if not self._named_panels:
            self._last_panel_rects.clear()
            return
        eff_dev_dpr = self._painter_device_dpr(p) if dev_dpr is None else dev_dpr
        layer_key = (
            self._widget_layer_rev,
            int(round(view_w)),
            int(round(view_h)),
            dpr,
            int(round(eff_dev_dpr * 100.0)),
            frame_theme,
        )
        cached_layer = self._panel_layer_cache
        if cached_layer is not None and cached_layer[0] == layer_key:
            c_rects, c_blits = cached_layer[1]
            self._last_panel_rects = {k: QRectF(v) for k, v in c_rects.items()}
            for ix, iy, pm in c_blits:
                p.drawPixmap(ix, iy, pm)
            return

        ordered = sorted(
            self._named_panels.values(),
            key=lambda item: (int(item.get("stack_order", 0)), int(item.get("seq", 0))),
        )
        rects = self._compute_floating_panel_rects(ordered, view_w=view_w, view_h=view_h, dpr=dpr)
        self._last_panel_rects = {k: QRectF(v) for k, v in rects.items()}
        blits: list[tuple[int, int, QPixmap]] = []

        for panel in ordered:
            pid = str(panel["panel_id"])
            rect = rects.get(pid)
            if rect is None or rect.isEmpty():
                continue
            theme = frame_theme if frame_theme is not None else self._resolve_note_theme(panel, refresh=False)
            font_size = self._clamp_panel_font_size(panel.get("font_size"), _PANEL_DEFAULT_FONT_SIZE)
            raw_body = self._panel_raw_body(panel)
            streaming = bool(panel.get("streaming", False))
            title = str(panel.get("title") or "").strip()[:60]
            body_font = self._cached_font("Segoe UI", font_size, QFont.Weight.Medium)
            dot_reserve = 22.0 if streaming else 4.0
            pad_l = 2.0
            pad_t = 2.0
            pad_b = 4.0
            surf_w = rect.width() + pad_l + dot_reserve
            surf_h = rect.height() + pad_t + pad_b
            p_key = (
                "panel_v117",
                int(round(rect.width() * 2.0)),
                int(round(rect.height() * 2.0)),
                title,
                raw_body,
                streaming,
                str(panel.get("surface") or "auto"),
                bool(panel.get("_region_flat")),
                font_size,
                str(panel.get("bg_color") or ""),
                str(panel.get("text_color") or ""),
                theme,
                int(round(eff_dev_dpr * 100.0)),
            )

            def _paint_panel_surface(
                sp: QPainter,
                _w: float = rect.width(),
                _h: float = rect.height(),
                _panel: dict[str, Any] = panel,
                _rb: str = raw_body,
                _bf: QFont = body_font,
                _fs: int = font_size,
                _ti: str = title,
                _st: bool = streaming,
                _th: str = theme,
            ) -> None:
                local_r = QRectF(pad_l, pad_t, _w, _h)
                mode = self._paint_skydive_text_surface(
                    sp,
                    local_r,
                    obj=_panel,
                    raw_body=_rb,
                    body_font=_bf,
                    eff_fs=_fs,
                    title_text=_ti,
                    eyebrow_text="",
                    eye_color=QColor("#cbd5e1") if _th == "dark" else QColor("#475569"),
                    dot_accent=QColor(_CYAN_HEADER_COLOR),
                    streaming=_st,
                    backdrop_theme=_th,
                    is_panel=True,
                )
                _panel["rendered_surface"] = mode

            pm, ox, oy = self._get_or_render_surface(
                p_key,
                surf_w,
                surf_h,
                eff_dev_dpr,
                _paint_panel_surface,
                offset_x=pad_l,
                offset_y=pad_t,
            )
            ix = int(round(rect.left() - ox))
            iy = int(round(rect.top() - oy))
            blits.append((ix, iy, pm))
            p.drawPixmap(ix, iy, pm)

        self._panel_layer_cache = (layer_key, ({k: QRectF(v) for k, v in rects.items()}, blits))

    # ------------------------------------------------------------------ v114 walkthrough, checklist & scoreboard painters
    def _measure_walkthrough_pill_size(
        self,
        label: str,
        note: str,
        *,
        view_w: float,
    ) -> tuple[float, float]:
        max_pill_w = min(260.0, max(116.0, view_w - 28.0))
        badge_reserve = 34.0
        pad_right = 12.0
        pad_y = 7.0
        inner_w = max(56.0, max_pill_w - badge_reserve - pad_right)

        m_key = (label, note, int(round(inner_w)))
        cached = self._WALKTHROUGH_METRICS_CACHE.get(m_key)
        if cached is not None:
            content_w, title_h, note_h = cached
        else:
            title_font = self._cached_font("Segoe UI", 10, QFont.Weight.DemiBold)
            t_br = QFontMetricsF(title_font).boundingRect(
                QRectF(0.0, 0.0, inner_w, 64.0),
                int(Qt.TextFlag.TextWordWrap),
                label,
            )
            title_h = float(t_br.height())
            note_w = 0.0
            note_h = 0.0
            if note:
                note_font = self._cached_font("Segoe UI", 8, QFont.Weight.Normal)
                n_br = QFontMetricsF(note_font).boundingRect(
                    QRectF(0.0, 0.0, inner_w, 56.0),
                    int(Qt.TextFlag.TextWordWrap),
                    note,
                )
                note_w = float(n_br.width())
                note_h = float(n_br.height()) + 2.0
            content_w = max(float(t_br.width()), note_w)
            if len(self._WALKTHROUGH_METRICS_CACHE) >= self._WALKTHROUGH_METRICS_CACHE_MAX:
                self._WALKTHROUGH_METRICS_CACHE.clear()
            self._WALKTHROUGH_METRICS_CACHE[m_key] = (content_w, title_h, note_h)

        pill_w = _clamp(badge_reserve + content_w + pad_right + 4.0, min(96.0, max_pill_w), max_pill_w)
        pill_h = max(32.0, pad_y * 2.0 + title_h + note_h)
        return (pill_w, pill_h)

    def _paint_single_walkthrough_step(
        self,
        p: QPainter,
        step: dict[str, Any],
        *,
        view_w: float,
        view_h: float,
        dpr: float | None,
        pulse: float,
        progress: float,
        placed_pills: list[QRectF],
    ) -> None:
        step_num = int(step.get("step_number", 1))
        label = str(step.get("label") or f"Paso {step_num}").strip()[:96]
        raw_note = str(step.get("note") or "").strip()[:120]
        note = raw_note if (raw_note and raw_note.lower() != label.lower()) else ""
        color = _safe_color(step.get("color"), DEFAULT_GUIDE_COLOR)

        step_mb = step.get("monitor_bounds")
        step_scale = step.get("dpi_scale")
        lx, ly = self._point_to_logical(
            float(step["x"]),
            float(step["y"]),
            view_w=view_w,
            view_h=view_h,
            dpr=dpr,
            monitor_bounds=step_mb,
            dpi_scale=step_scale,
        )
        tx, ty = self._point_to_logical(
            float(step["target_x"]),
            float(step["target_y"]),
            view_w=view_w,
            view_h=view_h,
            dpr=dpr,
            monitor_bounds=step_mb,
            dpi_scale=step_scale,
        )
        edge_pad = min(6.0, view_w * 0.1, view_h * 0.1)
        tx = _clamp(tx, edge_pad, max(edge_pad, view_w - edge_pad))
        ty = _clamp(ty, edge_pad, max(edge_pad, view_h - edge_pad))
        target_pt = QPointF(tx, ty)

        pill_w, pill_h = self._measure_walkthrough_pill_size(label, note, view_w=view_w)
        margin = min(self.NOTE_GAP_PX, view_w * 0.1, view_h * 0.1)
        safe_left = margin
        safe_top = margin
        safe_right = max(margin, view_w - margin)
        safe_bottom = max(margin, view_h - margin)

        if bool(step.get("auto_offset_pill", False)) or math.hypot(lx - tx, ly - ty) < 16.0:
            gap = 28.0
            if tx + gap + pill_w <= safe_right:
                px = tx + gap
                py = ty - pill_h * 0.5
            elif tx - gap - pill_w >= safe_left:
                px = tx - gap - pill_w
                py = ty - pill_h * 0.5
            elif ty + gap + pill_h <= safe_bottom:
                px = tx - pill_w * 0.5
                py = ty + gap
            else:
                px = tx - pill_w * 0.5
                py = ty - gap - pill_h
        else:
            px = lx - pill_w * 0.5
            py = ly - pill_h * 0.5

        px = _clamp(px, safe_left, max(safe_left, safe_right - pill_w))
        py = _clamp(py, safe_top, max(safe_top, safe_bottom - pill_h))
        pill_rect = QRectF(px, py, pill_w, pill_h)

        # Avoid accidental overlap with earlier walkthrough pills
        for prev in placed_pills:
            if pill_rect.adjusted(-3.0, -3.0, 3.0, 3.0).intersects(prev):
                below_y = prev.bottom() + 8.0
                above_y = prev.top() - 8.0 - pill_h
                if below_y + pill_h <= safe_bottom + 0.01:
                    pill_rect = QRectF(px, below_y, pill_w, pill_h)
                elif above_y >= safe_top - 0.01:
                    pill_rect = QRectF(px, above_y, pill_w, pill_h)
        placed_pills.append(pill_rect)

        # Connector start point on pill edge facing target_pt
        if target_pt.x() < pill_rect.left():
            start_pt = QPointF(pill_rect.left() - 2.0, _clamp(target_pt.y(), pill_rect.top() + 8.0, pill_rect.bottom() - 8.0))
        elif target_pt.x() > pill_rect.right():
            start_pt = QPointF(pill_rect.right() + 2.0, _clamp(target_pt.y(), pill_rect.top() + 8.0, pill_rect.bottom() - 8.0))
        elif target_pt.y() < pill_rect.top():
            start_pt = QPointF(_clamp(target_pt.x(), pill_rect.left() + 14.0, pill_rect.right() - 14.0), pill_rect.top() - 2.0)
        else:
            start_pt = QPointF(_clamp(target_pt.x(), pill_rect.left() + 14.0, pill_rect.right() - 14.0), pill_rect.bottom() + 2.0)

        dx = target_pt.x() - start_pt.x()
        dy = target_pt.y() - start_pt.y()
        dist = math.hypot(dx, dy)
        if dist > 20.0:
            inset = 6.5
            end_pt = QPointF(target_pt.x() - (dx / dist) * inset, target_pt.y() - (dy / dist) * inset)
        else:
            end_pt = target_pt

        seed = step_num * 89 + int(round(tx)) * 17 + int(round(ty)) * 23

        # 1) Subtle hollow target beacon ring so target element text/icon remains 100% readable
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.setPen(QPen(QColor(color.red(), color.green(), color.blue(), int(96 + pulse * 48)), 3.2))
        p.drawEllipse(target_pt, 6.5 + pulse * 1.1, 6.5 + pulse * 1.1)
        p.setPen(QPen(QColor(color.red(), color.green(), color.blue(), 242), 1.8))
        p.drawEllipse(target_pt, 5.2, 5.2)

        # 2) Hand-drawn curved cyan pointer arrow from pill edge to target_pt
        self._draw_curved_hand_arrow(
            p,
            start_pt,
            end_pt,
            color,
            bold=True,
            progress=progress,
            seed=seed,
            view_h=view_h,
        )

        # 3) Adaptive high-contrast rounded walkthrough pill with circular step badge (pixmap-cached)
        theme = self._resolve_note_theme(step, refresh=False)
        is_dark = theme == "dark"
        badge_r = 10.0
        badge_c = QPointF(pill_rect.left() + 17.0, pill_rect.center().y())
        badge_rect = QRectF(badge_c.x() - badge_r, badge_c.y() - badge_r, badge_r * 2.0, badge_r * 2.0)

        dev_dpr = self._painter_device_dpr(p)
        pad_l = 3.0
        pad_t = 3.0
        pad_b = 5.0
        wt_key = (
            "wt_pill",
            step_num,
            label,
            note,
            color.name(),
            is_dark,
            int(round(pill_w * 2.0)),
            int(round(pill_h * 2.0)),
            int(round(dev_dpr * 100.0)),
        )

        def _paint_wt_pill(sp: QPainter) -> None:
            local_r = QRectF(pad_l, pad_t, pill_w, pill_h)
            rad = min(16.0, pill_h * 0.5)
            sp.setPen(Qt.PenStyle.NoPen)
            sp.setBrush(QColor(0, 0, 0, 46 if is_dark else 26))
            sp.drawRoundedRect(local_r.adjusted(-1.0, 1.5, 1.0, 3.5), rad, rad)

            if is_dark:
                sp.setBrush(QColor(10, 12, 18, 242))
                fg_col = QColor("#FFFFFF")
                note_col = QColor("#CBD5E1")
            else:
                sp.setBrush(QColor(255, 255, 255, 246))
                fg_col = QColor("#0F172A")
                note_col = QColor("#475569")
            sp.setPen(QPen(QColor(color.red(), color.green(), color.blue(), 224), 1.5))
            sp.drawRoundedRect(local_r, rad, rad)

            lb_c = QPointF(local_r.left() + 17.0, local_r.center().y())
            lb_r = QRectF(lb_c.x() - badge_r, lb_c.y() - badge_r, badge_r * 2.0, badge_r * 2.0)
            sp.setPen(Qt.PenStyle.NoPen)
            sp.setBrush(QColor(color.red(), color.green(), color.blue(), 252))
            sp.drawEllipse(lb_c, badge_r, badge_r)

            sp.setFont(self._cached_font("Segoe UI", 9, QFont.Weight.Black))
            sp.setPen(QColor("#04111f") if _color_luminance(color) > 145.0 else QColor("#FFFFFF"))
            sp.drawText(lb_r, _ALIGN_CENTER, str(step_num))

            text_x = local_r.left() + 33.0
            text_w = max(44.0, local_r.right() - text_x - 10.0)
            title_font = self._cached_font("Segoe UI", 10, QFont.Weight.DemiBold)
            if not note:
                sp.setFont(title_font)
                sp.setPen(fg_col)
                sp.drawText(QRectF(text_x, local_r.top(), text_w, pill_h), _ALIGN_LEFT_VCENTER_WRAP, label)
            else:
                sp.setFont(title_font)
                sp.setPen(fg_col)
                sp.drawText(
                    QRectF(text_x, local_r.top() + 6.0, text_w, pill_h * 0.55),
                    _ALIGN_LEFT_TOP_WRAP,
                    label,
                )
                sp.setFont(self._cached_font("Segoe UI", 8, QFont.Weight.Normal))
                sp.setPen(note_col)
                sp.drawText(
                    QRectF(text_x, local_r.top() + pill_h * 0.52, text_w, pill_h * 0.44),
                    _ALIGN_LEFT_TOP_WRAP,
                    note,
                )

        pm, ox, oy = self._get_or_render_surface(
            wt_key,
            pill_w + pad_l * 2.0,
            pill_h + pad_t + pad_b,
            dev_dpr,
            _paint_wt_pill,
            offset_x=pad_l,
            offset_y=pad_t,
        )
        if progress < 1.0:
            p.save()
            p.setOpacity(_clamp((progress - 0.08) / 0.52, 0.30, 1.0))
            p.drawPixmap(int(round(pill_rect.left() - ox)), int(round(pill_rect.top() - oy)), pm)
            p.restore()
        else:
            p.drawPixmap(int(round(pill_rect.left() - ox)), int(round(pill_rect.top() - oy)), pm)

        self._last_walkthrough_rects.append(
            {
                "step_number": step_num,
                "label": label,
                "pill_rect": QRectF(pill_rect),
                "badge_rect": QRectF(badge_rect),
                "target_point": QPointF(target_pt),
                "arrow_start": QPointF(start_pt),
                "arrow_end": QPointF(end_pt),
            }
        )

    def _paint_walkthrough_steps(
        self,
        p: QPainter,
        *,
        view_w: float,
        view_h: float,
        dpr: float | None,
        pulse: float,
        draw_progress: float | None,
        phase: float | None,
        now: float,
        placed_pills: list[QRectF],
        dev_dpr: float | None = None,
        frame_theme: str | None = None,
    ) -> None:
        eff_dev_dpr = self._painter_device_dpr(p) if dev_dpr is None else dev_dpr
        all_full_progress = (draw_progress is not None and _safe_float(draw_progress, 1.0) >= 0.999) or (
            draw_progress is None and phase is not None
        )
        if not all_full_progress:
            all_full_progress = all(
                (now - _safe_float(s.get("created_at"), now - self.DRAW_DURATION_S)) >= self.DRAW_DURATION_S
                for s in self._walkthrough_steps
            )

        if all_full_progress and not placed_pills:
            layer_key = (
                self._widget_layer_rev,
                int(round(view_w)),
                int(round(view_h)),
                dpr,
                int(round(eff_dev_dpr * 100.0)),
                frame_theme,
            )
            cached_layer = self._wt_layer_cache
            if cached_layer is not None and cached_layer[0] == layer_key:
                c_rects, c_beacons, c_pm, c_ix, c_iy = cached_layer[1]
                self._last_walkthrough_rects.extend(c_rects)
                p.drawPixmap(c_ix, c_iy, c_pm)
                p.setBrush(Qt.BrushStyle.NoBrush)
                outer_r = 6.5 + pulse * 1.1
                outer_a = int(96 + pulse * 48)
                for tp, rgb in c_beacons:
                    p.setPen(QPen(QColor(rgb[0], rgb[1], rgb[2], outer_a), 3.2))
                    p.drawEllipse(tp, outer_r, outer_r)
                return

            # Cache miss: compute & paint all walkthrough pills + arrows + inner rings into ONE tight composite pixmap
            start_idx = len(self._last_walkthrough_rects)
            tmp_pm = QPixmap(max(1, int(math.ceil(view_w * eff_dev_dpr))), max(1, int(math.ceil(view_h * eff_dev_dpr))))
            tmp_pm.setDevicePixelRatio(eff_dev_dpr)
            tmp_pm.fill(Qt.GlobalColor.transparent)
            sp = QPainter(tmp_pm)
            beacons: list[tuple[QPointF, tuple[int, int, int]]] = []
            try:
                sp.setRenderHint(QPainter.RenderHint.Antialiasing, True)
                sp.setRenderHint(QPainter.RenderHint.TextAntialiasing, True)
                local_placed: list[QRectF] = []
                for step in self._walkthrough_steps:
                    col = _safe_color(step.get("color"), DEFAULT_GUIDE_COLOR)
                    self._paint_single_walkthrough_step(
                        sp,
                        step,
                        view_w=view_w,
                        view_h=view_h,
                        dpr=dpr,
                        pulse=0.0,
                        progress=1.0,
                        placed_pills=local_placed,
                    )
                    last_rec = self._last_walkthrough_rects[-1]
                    beacons.append((QPointF(last_rec["target_point"]), (col.red(), col.green(), col.blue())))
            finally:
                sp.end()

            new_recs = list(self._last_walkthrough_rects[start_idx:])
            if new_recs:
                union_r = QRectF(new_recs[0]["pill_rect"])
                for rec in new_recs:
                    union_r = union_r.united(rec["pill_rect"])
                    tp = rec["target_point"]
                    union_r = union_r.united(QRectF(tp.x() - 12.0, tp.y() - 12.0, 24.0, 24.0))
                    union_r = union_r.united(QRectF(rec["arrow_start"], rec["arrow_end"]).normalized().adjusted(-36.0, -36.0, 36.0, 36.0))
                pad = 8.0
                cx0 = max(0, int(math.floor(union_r.left() - pad)))
                cy0 = max(0, int(math.floor(union_r.top() - pad)))
                cx1 = min(int(math.ceil(view_w)), int(math.ceil(union_r.right() + pad)))
                cy1 = min(int(math.ceil(view_h)), int(math.ceil(union_r.bottom() + pad)))
                cw = max(1, cx1 - cx0)
                ch = max(1, cy1 - cy0)
                comp_pm = tmp_pm.copy(
                    int(round(cx0 * eff_dev_dpr)),
                    int(round(cy0 * eff_dev_dpr)),
                    max(1, int(round(cw * eff_dev_dpr))),
                    max(1, int(round(ch * eff_dev_dpr))),
                )
                comp_pm.setDevicePixelRatio(eff_dev_dpr)
                self._wt_layer_cache = (layer_key, (new_recs, beacons, comp_pm, cx0, cy0))
                p.drawPixmap(cx0, cy0, comp_pm)
                p.setBrush(Qt.BrushStyle.NoBrush)
                outer_r = 6.5 + pulse * 1.1
                outer_a = int(96 + pulse * 48)
                for tp, rgb in beacons:
                    p.setPen(QPen(QColor(rgb[0], rgb[1], rgb[2], outer_a), 3.2))
                    p.drawEllipse(tp, outer_r, outer_r)
            return

        for step in self._walkthrough_steps:
            if draw_progress is not None:
                prog = _clamp(_safe_float(draw_progress, 1.0), 0.05, 1.0)
            elif phase is not None:
                prog = 1.0
            else:
                created_at = _safe_float(step.get("created_at"), now - self.DRAW_DURATION_S)
                t = _clamp((now - created_at) / self.DRAW_DURATION_S, 0.10, 1.0)
                prog = 1.0 - (1.0 - t) ** 3
            self._paint_single_walkthrough_step(
                p,
                step,
                view_w=view_w,
                view_h=view_h,
                dpr=dpr,
                pulse=pulse,
                progress=prog,
                placed_pills=placed_pills,
            )

    def _measure_checklist_size(
        self,
        card: dict[str, Any],
        *,
        view_w: float,
        view_h: float,
    ) -> tuple[float, float, float, list[float]]:
        title = str(card.get("title") or "Checklist").strip()[:96]
        items: list[dict[str, Any]] = card.get("items", [])
        streaming = bool(card.get("streaming", False))
        checked_cnt = sum(1 for it in items if it.get("checked"))
        counter_txt = f"{checked_cnt}/{len(items)}" if items else ""

        margin = min(self.NOTE_GAP_PX, view_w * 0.1, view_h * 0.1)
        max_w = min(380.0, max(170.0, view_w - 2.0 * margin))
        max_h = min(460.0, max(64.0, view_h - 2.0 * margin))
        pad_x = 16.0
        checkbox_col = 24.0
        inner_text_w = max(90.0, max_w - pad_x * 2.0 - checkbox_col)

        display_labels = tuple(
            (
                f"{str(it['label'])} {self.STREAMING_CURSOR_DOT}"
                if (streaming and idx == len(items) - 1)
                else str(it["label"])
            )
            for idx, it in enumerate(items)
        )
        title_disp = f"{title} {self.STREAMING_CURSOR_DOT}" if (streaming and not items) else title
        m_key = (title_disp, counter_txt, display_labels, int(round(inner_text_w)))
        cached = self._CHECKLIST_METRICS_CACHE.get(m_key)
        if cached is not None:
            card_w, header_h, total_items_h, row_heights = cached
        else:
            title_font = self._cached_font("Segoe UI", 11, QFont.Weight.DemiBold)
            counter_font = self._cached_font("Segoe UI", 9, QFont.Weight.DemiBold)
            item_font = self._cached_font("Segoe UI", 10, QFont.Weight.Medium)
            t_fm = QFontMetricsF(title_font)
            c_fm = QFontMetricsF(counter_font)
            i_fm = QFontMetricsF(item_font)

            title_w = float(t_fm.horizontalAdvance(title_disp))
            counter_w = (float(c_fm.horizontalAdvance(counter_txt)) + 16.0) if counter_txt else 0.0
            header_w = title_w + counter_w + 12.0
            header_h = max(22.0, float(t_fm.height()) + 4.0)

            max_item_w = 0.0
            row_heights = []
            for d_lbl in display_labels:
                br = i_fm.boundingRect(
                    QRectF(0.0, 0.0, inner_text_w, 84.0),
                    int(Qt.TextFlag.TextWordWrap),
                    d_lbl,
                )
                max_item_w = max(max_item_w, float(br.width()))
                row_heights.append(max(20.0, float(br.height()) + 4.0))

            content_w = max(header_w, checkbox_col + max_item_w)
            card_w = _clamp(content_w + pad_x * 2.0 + 4.0, min(180.0, max_w), max_w)
            total_items_h = sum(row_heights) + max(0, len(row_heights) - 1) * 5.0
            if len(self._CHECKLIST_METRICS_CACHE) >= self._CHECKLIST_METRICS_CACHE_MAX:
                self._CHECKLIST_METRICS_CACHE.clear()
            self._CHECKLIST_METRICS_CACHE[m_key] = (card_w, header_h, total_items_h, row_heights)

        divider_h = 10.0 if items else 0.0
        card_h = _clamp(14.0 + header_h + divider_h + total_items_h + 14.0, min(52.0, max_h), max_h)
        return (card_w, card_h, margin, row_heights)

    def _paint_checklists(
        self,
        p: QPainter,
        *,
        view_w: float,
        view_h: float,
        dpr: float | None,
        pulse: float,
        dev_dpr: float | None = None,
        frame_theme: str | None = None,
    ) -> None:
        _ = pulse
        eff_dev_dpr = self._painter_device_dpr(p) if dev_dpr is None else dev_dpr
        layer_key = (
            self._widget_layer_rev,
            int(round(view_w)),
            int(round(view_h)),
            dpr,
            int(round(eff_dev_dpr * 100.0)),
            frame_theme,
        )
        cached_layer = self._cl_layer_cache
        if cached_layer is not None and cached_layer[0] == layer_key:
            c_rects, c_blits = cached_layer[1]
            self._last_checklist_rects = {k: QRectF(v) for k, v in c_rects.items()}
            for ix, iy, pm in c_blits:
                p.drawPixmap(ix, iy, pm)
            return

        ordered = sorted(self._checklists.values(), key=lambda c: int(c.get("seq", 0)))
        self._last_checklist_rects.clear()
        placed: list[QRectF] = []
        blits: list[tuple[int, int, QPixmap]] = []

        for card in ordered:
            cid = str(card["card_id"])
            card_w, card_h, margin, row_heights = self._measure_checklist_size(card, view_w=view_w, view_h=view_h)
            safe_left = margin
            safe_top = margin
            safe_right = max(margin, view_w - margin)
            safe_bottom = max(margin, view_h - margin)

            lx, ly = self._point_to_logical(
                float(card["x"]),
                float(card["y"]),
                view_w=view_w,
                view_h=view_h,
                dpr=dpr,
                monitor_bounds=card.get("monitor_bounds"),
                dpi_scale=card.get("dpi_scale"),
            )
            left = _clamp(lx - card_w * 0.5, safe_left, max(safe_left, safe_right - card_w))
            top = _clamp(ly - card_h * 0.5, safe_top, max(safe_top, safe_bottom - card_h))
            rect = QRectF(left, top, card_w, card_h)
            for prev in placed:
                if rect.intersects(prev):
                    below_t = prev.bottom() + 10.0
                    above_t = prev.top() - 10.0 - card_h
                    if below_t + card_h <= safe_bottom + 0.01:
                        rect = QRectF(left, below_t, card_w, card_h)
                    elif above_t >= safe_top - 0.01:
                        rect = QRectF(left, above_t, card_w, card_h)
            placed.append(rect)
            self._last_checklist_rects[cid] = QRectF(rect)

            custom_bg = _resolve_optional_color(card.get("bg_color"))
            custom_fg = _resolve_optional_color(card.get("text_color"))
            if custom_bg is not None:
                bg_col = QColor(custom_bg.red(), custom_bg.green(), custom_bg.blue(), 244)
                is_dark = _color_luminance(custom_bg) < 145.0
                border_col = QColor(255, 255, 255, 42) if is_dark else QColor(15, 23, 42, 34)
            else:
                theme = frame_theme if frame_theme is not None else self._resolve_note_theme(card, refresh=False)
                is_dark = theme == "dark"
                if is_dark:
                    bg_col = QColor(10, 12, 16, 244)
                    border_col = QColor(255, 255, 255, 28)
                else:
                    bg_col = QColor(255, 255, 255, 250)
                    border_col = QColor(15, 23, 42, 28)

            if custom_fg is not None:
                fg_col = custom_fg
                muted_col = QColor(custom_fg.red(), custom_fg.green(), custom_fg.blue(), 148)
            else:
                fg_col = QColor("#FFFFFF") if is_dark else QColor("#0F172A")
                muted_col = QColor(203, 213, 225, 148) if is_dark else QColor(100, 116, 139, 175)

            items: list[dict[str, Any]] = card.get("items", [])
            streaming = bool(card.get("streaming", False))
            title = str(card.get("title") or "Checklist").strip()[:96]
            pad_l = 2.0
            pad_t = 2.0
            pad_b = 6.0
            items_sig = tuple((str(it.get("label") or ""), bool(it.get("checked", False))) for it in items)
            c_key = (
                "checklist",
                int(round(card_w * 2.0)),
                int(round(card_h * 2.0)),
                title,
                items_sig,
                streaming,
                bg_col.rgba(),
                fg_col.rgba(),
                is_dark,
                int(round(eff_dev_dpr * 100.0)),
            )

            def _paint_checklist_surface(
                sp: QPainter,
                _w: float = card_w,
                _h: float = card_h,
                _bg: QColor = bg_col,
                _bd: QColor = border_col,
                _fg: QColor = fg_col,
                _mu: QColor = muted_col,
                _dark: bool = is_dark,
                _items: list[dict[str, Any]] = items,
                _rh_list: list[float] = row_heights,
                _st: bool = streaming,
                _ti: str = title,
            ) -> None:
                local_r = QRectF(pad_l, pad_t, _w, _h)
                rad = 14.0
                sp.setPen(Qt.PenStyle.NoPen)
                sp.setBrush(QColor(0, 0, 0, 52 if _dark else 28))
                sp.drawRoundedRect(local_r.adjusted(-1.0, 2.0, 1.0, 5.0), rad, rad)
                sp.setBrush(_bg)
                sp.setPen(QPen(_bd, 1.0))
                sp.drawRoundedRect(local_r, rad, rad)

                pad_x = 16.0
                title_disp = f"{_ti} {self.STREAMING_CURSOR_DOT}" if (_st and not _items) else _ti
                checked_cnt = sum(1 for it in _items if it.get("checked"))

                title_font = self._cached_font("Segoe UI", 11, QFont.Weight.DemiBold)
                counter_font = self._cached_font("Segoe UI", 9, QFont.Weight.DemiBold)
                item_font = self._cached_font("Segoe UI", 10, QFont.Weight.Medium)
                strike_font = self._cached_strike_font("Segoe UI", 10, QFont.Weight.Normal)

                hdr_y = local_r.top() + 12.0
                hdr_h = 22.0
                counter_reserve = 42.0 if _items else 0.0
                sp.setFont(title_font)
                sp.setPen(_fg)
                sp.drawText(
                    QRectF(local_r.left() + pad_x, hdr_y, max(60.0, _w - pad_x * 2.0 - counter_reserve), hdr_h),
                    _ALIGN_LEFT_VCENTER,
                    title_disp,
                )

                if _items:
                    sp.setFont(counter_font)
                    sp.setPen(_mu)
                    sp.drawText(
                        QRectF(local_r.right() - pad_x - 42.0, hdr_y, 42.0, hdr_h),
                        _ALIGN_RIGHT_VCENTER,
                        f"{checked_cnt}/{len(_items)}",
                    )

                    div_y = hdr_y + hdr_h + 5.0
                    sp.setPen(QPen(QColor(255, 255, 255, 26) if _dark else QColor(15, 23, 42, 22), 1.0))
                    sp.drawLine(QPointF(local_r.left() + pad_x, div_y), QPointF(local_r.right() - pad_x, div_y))

                    cur_y = div_y + 7.0
                    text_x = local_r.left() + pad_x + 24.0
                    text_w = max(60.0, local_r.right() - text_x - pad_x)
                    chk_pen = QPen(
                        QColor("#FFFFFF"),
                        1.9,
                        Qt.PenStyle.SolidLine,
                        Qt.PenCapStyle.RoundCap,
                        Qt.PenJoinStyle.RoundJoin,
                    )
                    un_pen = QPen(QColor(_fg.red(), _fg.green(), _fg.blue(), 165), 1.4)
                    for idx, it in enumerate(_items):
                        rh = _rh_list[idx] if idx < len(_rh_list) else 22.0
                        if cur_y + 14.0 > local_r.bottom() - 8.0:
                            break
                        is_checked = bool(it.get("checked", False))
                        cb_y = cur_y + max(0.0, (min(rh, 22.0) - 14.0) * 0.5)
                        cb_rect = QRectF(local_r.left() + pad_x, cb_y, 14.0, 14.0)

                        if is_checked:
                            sp.setPen(Qt.PenStyle.NoPen)
                            sp.setBrush(QColor("#10b981"))
                            sp.drawRoundedRect(cb_rect, 3.5, 3.5)
                            sp.setPen(chk_pen)
                            sp.setBrush(Qt.BrushStyle.NoBrush)
                            chk_p = QPainterPath()
                            chk_p.moveTo(cb_rect.left() + 3.2, cb_rect.center().y() + 0.3)
                            chk_p.lineTo(cb_rect.left() + 5.9, cb_rect.bottom() - 3.3)
                            chk_p.lineTo(cb_rect.right() - 2.9, cb_rect.top() + 3.4)
                            sp.drawPath(chk_p)
                        else:
                            sp.setBrush(Qt.BrushStyle.NoBrush)
                            sp.setPen(un_pen)
                            sp.drawRoundedRect(cb_rect, 3.5, 3.5)

                        lbl = str(it.get("label") or "")
                        if _st and idx == len(_items) - 1:
                            lbl = f"{lbl} {self.STREAMING_CURSOR_DOT}"
                        sp.setFont(strike_font if is_checked else item_font)
                        sp.setPen(_mu if is_checked else _fg)
                        sp.drawText(QRectF(text_x, cur_y, text_w, rh), _ALIGN_LEFT_VCENTER_WRAP, lbl)
                        cur_y += rh + 5.0

            pm, ox, oy = self._get_or_render_surface(
                c_key,
                card_w + pad_l * 2.0,
                card_h + pad_t + pad_b,
                eff_dev_dpr,
                _paint_checklist_surface,
                offset_x=pad_l,
                offset_y=pad_t,
            )
            ix = int(round(rect.left() - ox))
            iy = int(round(rect.top() - oy))
            blits.append((ix, iy, pm))
            p.drawPixmap(ix, iy, pm)

        self._cl_layer_cache = (layer_key, ({k: QRectF(v) for k, v in self._last_checklist_rects.items()}, blits))

    def _measure_scoreboard_size(
        self,
        board: dict[str, Any],
        *,
        view_w: float,
        view_h: float,
    ) -> tuple[float, float, float, list[tuple[float, float, float]]]:
        title = str(board.get("title") or "").strip()[:64]
        entries: list[dict[str, Any]] = board.get("entries", [])
        margin = min(self.NOTE_GAP_PX, view_w * 0.1, view_h * 0.1)
        max_w = min(560.0, max(160.0, view_w - 2.0 * margin))
        max_h = min(220.0, max(44.0, view_h - 2.0 * margin))

        key_entries = tuple((str(e["player"]), int(e["score"])) for e in entries)
        m_key = (title, key_entries, int(round(max_w)))
        cached = self._SCOREBOARD_METRICS_CACHE.get(m_key)
        if cached is not None:
            box_w, box_h, title_h, chip_dims = cached
            return (box_w, box_h, margin, chip_dims)

        title_font = self._cached_font("Segoe UI", 8, QFont.Weight.DemiBold)
        name_font = self._cached_font("Segoe UI", 10, QFont.Weight.DemiBold)
        score_font = self._cached_font("Segoe UI", 11, QFont.Weight.Bold)
        n_fm = QFontMetricsF(name_font)
        s_fm = QFontMetricsF(score_font)

        title_w = (float(QFontMetricsF(title_font).horizontalAdvance(title)) + 8.0) if title else 0.0
        title_h = 16.0 if title else 0.0

        chip_dims: list[tuple[float, float, float]] = []
        for entry in entries:
            nw = float(n_fm.horizontalAdvance(str(entry["player"])))
            sw = max(20.0, float(s_fm.horizontalAdvance(str(entry["score"]))) + 14.0)
            cw = nw + 10.0 + sw + 20.0
            chip_dims.append((cw, nw, sw))

        pad_x = 12.0
        pad_y = 10.0
        chip_gap = 8.0
        chip_h = 30.0
        avail_row_w = max(120.0, max_w - pad_x * 2.0)

        rows = 1
        cur_row_w = 0.0
        max_row_w = 0.0
        for cw, _nw, _sw in chip_dims:
            needed = cw if cur_row_w == 0.0 else (cur_row_w + chip_gap + cw)
            if cur_row_w > 0.0 and needed > avail_row_w:
                max_row_w = max(max_row_w, cur_row_w)
                rows += 1
                cur_row_w = cw
            else:
                cur_row_w = needed
        max_row_w = max(max_row_w, cur_row_w, title_w)

        box_w = _clamp(max_row_w + pad_x * 2.0, min(110.0, max_w), max_w)
        chips_h = (rows * chip_h + max(0, rows - 1) * 6.0) if chip_dims else 24.0
        box_h = _clamp(pad_y * 2.0 + title_h + chips_h, min(44.0, max_h), max_h)

        if len(self._SCOREBOARD_METRICS_CACHE) >= self._SCOREBOARD_METRICS_CACHE_MAX:
            self._SCOREBOARD_METRICS_CACHE.clear()
        self._SCOREBOARD_METRICS_CACHE[m_key] = (box_w, box_h, title_h, chip_dims)
        return (box_w, box_h, margin, chip_dims)

    def _paint_scoreboards(
        self,
        p: QPainter,
        *,
        view_w: float,
        view_h: float,
        dpr: float | None,
        pulse: float,
        dev_dpr: float | None = None,
        frame_theme: str | None = None,
    ) -> None:
        _ = pulse
        eff_dev_dpr = self._painter_device_dpr(p) if dev_dpr is None else dev_dpr
        layer_key = (
            self._widget_layer_rev,
            int(round(view_w)),
            int(round(view_h)),
            dpr,
            int(round(eff_dev_dpr * 100.0)),
            frame_theme,
        )
        cached_layer = self._sb_layer_cache
        if cached_layer is not None and cached_layer[0] == layer_key:
            c_rects, c_blits = cached_layer[1]
            self._last_scoreboard_rects = {k: QRectF(v) for k, v in c_rects.items()}
            for ix, iy, pm in c_blits:
                p.drawPixmap(ix, iy, pm)
            return

        ordered = sorted(self._scoreboards.values(), key=lambda b: int(b.get("seq", 0)))
        self._last_scoreboard_rects.clear()
        placed: list[QRectF] = []
        blits: list[tuple[int, int, QPixmap]] = []

        for board in ordered:
            bid = str(board["board_id"])
            box_w, box_h, margin, chip_dims = self._measure_scoreboard_size(board, view_w=view_w, view_h=view_h)
            safe_left = margin
            safe_top = margin
            safe_right = max(margin, view_w - margin)
            safe_bottom = max(margin, view_h - margin)

            lx, ly = self._point_to_logical(
                float(board["x"]),
                float(board["y"]),
                view_w=view_w,
                view_h=view_h,
                dpr=dpr,
                monitor_bounds=board.get("monitor_bounds"),
                dpi_scale=board.get("dpi_scale"),
            )
            left = _clamp(lx - box_w * 0.5, safe_left, max(safe_left, safe_right - box_w))
            top = _clamp(ly - box_h * 0.5, safe_top, max(safe_top, safe_bottom - box_h))
            rect = QRectF(left, top, box_w, box_h)
            for prev in placed:
                if rect.intersects(prev):
                    below_t = prev.bottom() + 8.0
                    above_t = prev.top() - 8.0 - box_h
                    if below_t + box_h <= safe_bottom + 0.01:
                        rect = QRectF(left, below_t, box_w, box_h)
                    elif above_t >= safe_top - 0.01:
                        rect = QRectF(left, above_t, box_w, box_h)
            placed.append(rect)
            self._last_scoreboard_rects[bid] = QRectF(rect)

            custom_bg = _resolve_optional_color(board.get("bg_color"))
            custom_fg = _resolve_optional_color(board.get("text_color"))
            if custom_bg is not None:
                bg_col = QColor(custom_bg.red(), custom_bg.green(), custom_bg.blue(), 246)
                is_dark = _color_luminance(custom_bg) < 145.0
                border_col = QColor(255, 255, 255, 42) if is_dark else QColor(15, 23, 42, 34)
            else:
                theme = frame_theme if frame_theme is not None else self._resolve_note_theme(board, refresh=False)
                is_dark = theme == "dark"
                if is_dark:
                    bg_col = QColor(10, 12, 16, 246)
                    border_col = QColor(255, 255, 255, 28)
                else:
                    bg_col = QColor(255, 255, 255, 250)
                    border_col = QColor(15, 23, 42, 28)

            if custom_fg is not None:
                fg_col = custom_fg
                title_col = QColor(custom_fg.red(), custom_fg.green(), custom_fg.blue(), 200)
            else:
                fg_col = QColor("#FFFFFF") if is_dark else QColor("#0F172A")
                title_col = QColor("#CBD5E1") if is_dark else QColor("#475569")

            title = str(board.get("title") or "").strip()[:64]
            entries: list[dict[str, Any]] = board.get("entries", [])
            pad_l = 2.0
            pad_t = 2.0
            pad_b = 6.0
            entries_sig = tuple((str(e["player"]), int(e["score"])) for e in entries)
            sb_key = (
                "scoreboard",
                int(round(box_w * 2.0)),
                int(round(box_h * 2.0)),
                title,
                entries_sig,
                bg_col.rgba(),
                fg_col.rgba(),
                is_dark,
                int(round(eff_dev_dpr * 100.0)),
            )

            def _paint_scoreboard_surface(
                sp: QPainter,
                _w: float = box_w,
                _h: float = box_h,
                _bg: QColor = bg_col,
                _bd: QColor = border_col,
                _fg: QColor = fg_col,
                _tc: QColor = title_col,
                _dark: bool = is_dark,
                _ti: str = title,
                _ents: list[dict[str, Any]] = entries,
                _cdims: list[tuple[float, float, float]] = chip_dims,
            ) -> None:
                local_r = QRectF(pad_l, pad_t, _w, _h)
                chip_bg = QColor(255, 255, 255, 20) if _dark else QColor(15, 23, 42, 14)
                badge_bg = QColor(56, 189, 248, 235)
                badge_fg = QColor("#04111f")
                rad = min(16.0, _h * 0.42)

                sp.setPen(Qt.PenStyle.NoPen)
                sp.setBrush(QColor(0, 0, 0, 48 if _dark else 26))
                sp.drawRoundedRect(local_r.adjusted(-1.0, 2.0, 1.0, 4.5), rad, rad)
                sp.setBrush(_bg)
                sp.setPen(QPen(_bd, 1.0))
                sp.drawRoundedRect(local_r, rad, rad)

                pad_x = 12.0
                cur_y = local_r.top() + 10.0
                if _ti:
                    sp.setFont(self._cached_font("Segoe UI", 8, QFont.Weight.DemiBold))
                    sp.setPen(_tc)
                    sp.drawText(
                        QRectF(local_r.left() + pad_x, cur_y, max(40.0, _w - pad_x * 2.0), 14.0),
                        _ALIGN_LEFT_VCENTER,
                        _ti,
                    )
                    cur_y += 16.0

                name_font = self._cached_font("Segoe UI", 10, QFont.Weight.DemiBold)
                score_font = self._cached_font("Segoe UI", 11, QFont.Weight.Bold)
                max_score = max((int(e["score"]) for e in _ents), default=0)
                min_score = min((int(e["score"]) for e in _ents), default=0)
                has_leader = len(_ents) >= 2 and max_score > min_score
                leader_badge_bg = QColor("#10b981")
                leader_badge_fg = QColor("#FFFFFF")
                chip_h = 30.0
                chip_gap = 8.0
                cur_x = local_r.left() + pad_x
                row_right_limit = local_r.right() - pad_x + 0.5

                for idx, entry in enumerate(_ents):
                    cw, nw, sw = _cdims[idx] if idx < len(_cdims) else (78.0, 36.0, 24.0)
                    if cur_x > local_r.left() + pad_x and cur_x + cw > row_right_limit:
                        cur_x = local_r.left() + pad_x
                        cur_y += chip_h + 6.0
                    if cur_y + chip_h > local_r.bottom() - 4.0:
                        break
                    chip_w = min(cw, max(48.0, row_right_limit - cur_x))
                    chip_r = QRectF(cur_x, cur_y, chip_w, chip_h)

                    sp.setPen(Qt.PenStyle.NoPen)
                    sp.setBrush(chip_bg)
                    sp.drawRoundedRect(chip_r, 11.0, 11.0)

                    sp.setFont(name_font)
                    sp.setPen(_fg)
                    sp.drawText(
                        QRectF(chip_r.left() + 10.0, chip_r.top(), max(20.0, nw + 4.0), chip_h),
                        _ALIGN_LEFT_VCENTER,
                        str(entry["player"]),
                    )

                    badge_w = min(sw, max(20.0, chip_r.width() - nw - 18.0))
                    badge_r = QRectF(chip_r.right() - badge_w - 5.0, chip_r.top() + 4.0, badge_w, chip_h - 8.0)
                    is_leader = has_leader and int(entry["score"]) == max_score
                    sp.setPen(Qt.PenStyle.NoPen)
                    sp.setBrush(leader_badge_bg if is_leader else badge_bg)
                    sp.drawRoundedRect(badge_r, 8.0, 8.0)

                    sp.setFont(score_font)
                    sp.setPen(leader_badge_fg if is_leader else badge_fg)
                    sp.drawText(badge_r, _ALIGN_CENTER, str(entry["score"]))

                    cur_x += chip_w + chip_gap

            pm, ox, oy = self._get_or_render_surface(
                sb_key,
                box_w + pad_l * 2.0,
                box_h + pad_t + pad_b,
                eff_dev_dpr,
                _paint_scoreboard_surface,
                offset_x=pad_l,
                offset_y=pad_t,
            )
            ix = int(round(rect.left() - ox))
            iy = int(round(rect.top() - oy))
            blits.append((ix, iy, pm))
            p.drawPixmap(ix, iy, pm)

        self._sb_layer_cache = (layer_key, ({k: QRectF(v) for k, v in self._last_scoreboard_rects.items()}, blits))
