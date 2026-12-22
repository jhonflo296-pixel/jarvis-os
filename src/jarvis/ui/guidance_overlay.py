from __future__ import annotations

import ctypes
import math
import os
import queue
import time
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
)
from PySide6.QtWidgets import QWidget

DEFAULT_GUIDE_COLOR = "#38bdf8"
DEFAULT_TTL_SECONDS = 12.0
_VALID_KINDS = frozenset({"circle", "box", "arrow", "note", "highlight", "underline"})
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
    "rosa": "#ec4899",
    "pink": "#ec4899",
    "blanco": "#f8fafc",
    "white": "#f8fafc",
}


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


def _clamp(value: float, low: float, high: float) -> float:
    if high < low:
        return low
    return max(low, min(high, value))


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
    DEFAULT_CIRCLE_RADIUS = 24.0
    DEFAULT_BOX_W = 140.0
    DEFAULT_BOX_H = 44.0
    DEFAULT_TTL_SECONDS = DEFAULT_TTL_SECONDS

    _wake_signal = Signal()

    def __init__(self, runtime: Any, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.runtime = runtime
        self._q: queue.Queue[tuple[str, dict[str, Any]]] = queue.Queue()
        self._annotations: list[dict[str, Any]] = []
        self._goal = ""
        self._source_window_title = ""
        self._phase = 0.0
        self._closed = False
        self._prev_left_down = False
        self._pressed_step: int | None = None
        self._hovered_step: int | None = None
        self._completed_hold_s = 0.65

        self.setWindowTitle("NOVA — Guía Visual en Pantalla")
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
        self._stop_sub_id: str | None = None
        bus = getattr(runtime, "event_bus", None)
        if bus is not None and hasattr(bus, "subscribe"):
            self._guidance_sub_id = bus.subscribe("agent.guidance", self._on_bus_event)
            self._stop_sub_id = bus.subscribe("agent.safety_stop", self._on_bus_event)

    # ------------------------------------------------------------------ DPI & geometry
    @staticmethod
    def _valid_dpr(raw: Any) -> float:
        dpr = _safe_float(raw, 1.0)
        return dpr if math.isfinite(dpr) and dpr >= 1.0 else 1.0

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
    ) -> tuple[float, float, float, float]:
        scale = self._dpr_for_point(x, y) if dpr is None else max(1.0, _safe_float(dpr, 1.0))
        return (x / scale, y / scale, max(0.0, width) / scale, max(0.0, height) / scale)

    def _sync_screen_geometry(self) -> None:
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
    ) -> dict[str, Any] | None:
        if not isinstance(item, dict):
            return None
        kind = str(item.get("kind") or "circle").strip().lower()
        if kind not in _VALID_KINDS:
            kind = "circle"

        raw_x = item.get("x") if item.get("x") is not None else item.get("px")
        raw_y = item.get("y") if item.get("y") is not None else item.get("py")
        if raw_x is None or raw_y is None:
            # Support normalized coordinates if physical coordinates were omitted.
            x_norm = _safe_float(item.get("x_norm"), float("nan"))
            y_norm = _safe_float(item.get("y_norm"), float("nan"))
            if math.isfinite(x_norm) and math.isfinite(y_norm):
                dpr = self._get_dpr()
                raw_x = x_norm * max(1, self.width()) * dpr
                raw_y = y_norm * max(1, self.height()) * dpr
            else:
                return None

        x = _safe_float(raw_x, float("nan"))
        y = _safe_float(raw_y, float("nan"))
        if not (math.isfinite(x) and math.isfinite(y)):
            return None

        width = max(0.0, _safe_float(item.get("width"), 0.0))
        height = max(0.0, _safe_float(item.get("height"), 0.0))
        label = str(item.get("label") or "").strip()[:80]
        note = str(item.get("note") or "").strip()[:220]
        try:
            step_num = int(item.get("step_number") if item.get("step_number") is not None else index + 1)
        except (TypeError, ValueError):
            step_num = index + 1
        if step_num <= 0:
            step_num = index + 1

        col_hex = _safe_color(item.get("color")).name()
        ttl_raw = item.get("ttl_seconds")
        ttl_s = default_ttl if ttl_raw is None else _safe_float(ttl_raw, default_ttl)
        ttl_s = _clamp(ttl_s, 0.01, 300.0)

        return {
            "kind": kind,
            "x": x,
            "y": y,
            "width": width,
            "height": height,
            "label": label,
            "note": note,
            "step_number": step_num,
            "color": col_hex,
            "ttl_seconds": ttl_s,
            "created_at": now,
            "expires_at": now + ttl_s,
            "hovered": False,
            "completed": False,
            "completed_at": 0.0,
        }

    def show_annotations(
        self,
        annotations: list[dict[str, Any]],
        *,
        ttl_seconds: float | None = None,
        goal: str = "",
        source_window_title: str = "",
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
        normalized: list[dict[str, Any]] = []
        for idx, raw in enumerate(annotations[: self.MAX_ANNOTATIONS]):
            ann = self._normalize_annotation(raw, index=idx, default_ttl=default_ttl, now=ts)
            if ann is not None:
                normalized.append(ann)

        if not normalized:
            self.clear_guidance()
            return 0

        self._annotations = normalized
        self._goal = str(goal or "").strip()[:120]
        self._source_window_title = str(source_window_title or "").strip()
        self._hovered_step = None
        self._pressed_step = None
        is_down, _was_pressed = self._poll_primary_button_state()
        self._prev_left_down = is_down
        self._sync_screen_geometry()
        if not self.isVisible():
            self.show()
        self.raise_()
        if not self._closed and not self._timer.isActive():
            self._timer.start(self.TICK_MS)
        self.update()
        return len(normalized)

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

    def clear_guidance(self) -> None:
        self._annotations.clear()
        self._goal = ""
        self._source_window_title = ""
        self._hovered_step = None
        self._pressed_step = None
        self._prev_left_down = False
        self._timer.stop()
        if self.isVisible():
            self.hide()
        else:
            self.update()

    # ------------------------------------------------------------------ interactive click-through tracking
    def _poll_physical_cursor_logical(self) -> tuple[float, float] | None:
        if os.name != "nt" or os.environ.get("QT_QPA_PLATFORM") == "offscreen":
            return None
        try:
            pt = wintypes.POINT()
            if not ctypes.windll.user32.GetCursorPos(ctypes.byref(pt)):
                return None
            dpr = self._dpr_for_point(float(pt.x), float(pt.y))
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

    def _poll_foreground_title(self) -> str:
        if os.name != "nt" or os.environ.get("QT_QPA_PLATFORM") == "offscreen":
            return ""
        try:
            u32 = ctypes.windll.user32
            hwnd = u32.GetForegroundWindow()
            if not hwnd:
                return ""
            ln = u32.GetWindowTextLengthW(hwnd)
            if ln <= 0:
                return ""
            buf = ctypes.create_unicode_buffer(ln + 1)
            u32.GetWindowTextW(hwnd, buf, ln + 1)
            return buf.value.strip()
        except Exception:
            return ""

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
            self.clear_guidance()
            return True
        if src_fam and fg_fam and src_fam == fg_fam and self._is_browser_family(src_fam):
            src_parts = [p.strip().lower() for p in self._source_window_title.split(" - ") if p.strip()]
            fg_parts = [p.strip().lower() for p in fg.split(" - ") if p.strip()]
            if len(src_parts) >= 3:
                src_site = src_parts[-2]
                if src_site and src_site not in low:
                    self.clear_guidance()
                    return True
            if len(fg_parts) >= 3:
                fg_site = fg_parts[-2]
                if fg_site and fg_site not in src_low:
                    self.clear_guidance()
                    return True
            if len(src_parts) == 2 and len(fg_parts) == 2:
                src_page, fg_page = src_parts[0], fg_parts[0]
                if (
                    src_page != fg_page
                    and fg_page not in _BROWSER_SUBPAGE_TOKENS
                    and src_page not in fg_page
                    and fg_page not in src_page
                ):
                    self.clear_guidance()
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
        lx, ly, lw, lh = self.physical_to_logical(
            ann["x"],
            ann["y"],
            ann["width"],
            ann["height"],
            dpr=dpr,
        )
        geo = self.geometry()
        if geo.isValid() and (geo.left() != 0 or geo.top() != 0):
            lx -= float(geo.left())
            ly -= float(geo.top())
        lx = _clamp(lx, 8.0, max(8.0, view_w - 8.0))
        ly = _clamp(ly, 8.0, max(8.0, view_h - 8.0))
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
            if ann.get("completed"):
                ann["hovered"] = False
                continue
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
        if not self._annotations:
            return False
        ts = time.monotonic() if now is None else _safe_float(now, time.monotonic())
        kept = [ann for ann in self._annotations if ts < ann["expires_at"]]
        expired_any = len(kept) != len(self._annotations)
        self._annotations = kept
        if not self._annotations:
            self.clear_guidance()
            return True
        return expired_any

    def process_pending_events(self, *, now: float | None = None) -> bool:
        changed = False
        try:
            while True:
                topic, ev = self._q.get_nowait()
                changed = True
                if topic == "agent.safety_stop":
                    self.clear_guidance()
                    continue
                if topic != "agent.guidance":
                    continue
                action = str(ev.get("action") or "show").strip().lower()
                if action in ("clear", "hide", "stop"):
                    self.clear_guidance()
                elif action == "show":
                    raw_anns = ev.get("annotations")
                    if not isinstance(raw_anns, list):
                        self.clear_guidance()
                        continue
                    self.show_annotations(
                        raw_anns,
                        ttl_seconds=ev.get("ttl_seconds"),
                        goal=str(ev.get("goal") or ""),
                        source_window_title=str(ev.get("source_window_title") or ""),
                        now=now,
                    )
                elif action == "move":
                    raw_x = ev.get("x") if ev.get("x") is not None else ev.get("px")
                    raw_y = ev.get("y") if ev.get("y") is not None else ev.get("py")
                    if ev.get("step_number") is not None and raw_x is not None and raw_y is not None:
                        self.move_annotation(ev["step_number"], raw_x, raw_y, now=now)
                elif action == "resize":
                    raw_w = ev.get("width") if ev.get("width") is not None else ev.get("w")
                    raw_h = ev.get("height") if ev.get("height") is not None else ev.get("h")
                    if ev.get("step_number") is not None and raw_w is not None and raw_h is not None:
                        self.resize_annotation(ev["step_number"], raw_w, raw_h, now=now)
                elif action in ("delete", "remove"):
                    if ev.get("step_number") is not None:
                        self.delete_annotation(ev["step_number"])
        except queue.Empty:
            pass
        return changed

    # ------------------------------------------------------------------ Qt lifecycle
    def showEvent(self, event) -> None:  # noqa: N802 - Qt API
        if not self._closed and not self._timer.isActive():
            self._timer.start(self.TICK_MS)
        super().showEvent(event)

    def hideEvent(self, event) -> None:  # noqa: N802 - Qt API
        self._timer.stop()
        super().hideEvent(event)

    def _tick(self) -> None:
        self._phase = (self._phase + 0.18) % (math.tau * 100.0)
        self.process_pending_events()
        if self._closed or not self.isVisible():
            self._timer.stop()
            return
        if not self._annotations:
            self.clear_guidance()
            return
        if self.check_active_window_changed():
            return
        cur_pt = self._poll_physical_cursor_logical()
        if cur_pt is not None:
            is_down, was_pressed = self._poll_primary_button_state()
            self.update_cursor_interaction(
                cur_pt[0],
                cur_pt[1],
                is_down,
                was_pressed=was_pressed,
                complete_on_release=True,
            )
        self.prune_expired()
        if self.isVisible() and self._annotations:
            self.update()

    def closeEvent(self, event) -> None:  # noqa: N802 - Qt API
        if not self._closed:
            self._closed = True
            self._annotations.clear()
            self._goal = ""
            self._timer.stop()
            bus = getattr(self.runtime, "event_bus", None)
            if bus is not None and hasattr(bus, "unsubscribe"):
                for attr in ("_guidance_sub_id", "_stop_sub_id"):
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
        if not self._annotations:
            return
        p = QPainter(self)
        try:
            self.render_annotations(
                p,
                self.width(),
                self.height(),
                dpr=None,
                phase=None,
            )
        finally:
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
    ) -> None:
        """Draws all active Skydive hand-drawn annotations onto any QPainter surface."""
        if not self._annotations or view_w <= 0 or view_h <= 0:
            return
        p.save()
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        p.setRenderHint(QPainter.RenderHint.TextAntialiasing, True)
        p.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)

        cur_phase = self._phase if phase is None else phase
        pulse = 0.5 + 0.5 * math.sin(cur_phase)
        scale = None if dpr is None else max(1.0, _safe_float(dpr, 1.0))
        now = time.monotonic()
        multi_step = len(self._annotations) > 1

        for ann in self._annotations:
            if draw_progress is not None:
                prog = _clamp(_safe_float(draw_progress, 1.0), 0.05, 1.0)
            elif phase is not None:
                prog = 1.0
            else:
                created_at = _safe_float(ann.get("created_at"), now - self.DRAW_DURATION_S)
                t = _clamp((now - created_at) / self.DRAW_DURATION_S, 0.08, 1.0)
                prog = 1.0 - (1.0 - t) ** 3

            self._paint_single_annotation(
                p,
                ann,
                view_w=float(view_w),
                view_h=float(view_h),
                dpr=scale,
                pulse=pulse,
                progress=prog,
                multi_step=multi_step,
            )
        p.restore()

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
    ) -> None:
        kind = ann["kind"]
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

        target_rect = self._compute_target_rect(kind, lx, ly, lw, lh, pulse=pulse)
        pill_rect = self._measure_pill_rect(
            ann,
            target_rect,
            view_w=view_w,
            view_h=view_h,
            multi_step=multi_step,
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
            self._draw_hand_drawn_loop(
                p,
                target_rect.center(),
                target_rect.width() / 2.0,
                color,
                ry=target_rect.height() / 2.0,
                pulse=min(1.0, pulse + (0.45 if is_hovered else 0.0)),
                progress=progress,
                seed=seed,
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
            self._draw_hand_drawn_loop(
                p,
                target_rect.center(),
                target_rect.width() / 2.0,
                color,
                ry=target_rect.height() / 2.0,
                pulse=min(1.0, pulse + (0.45 if is_hovered else 0.0)),
                progress=progress,
                seed=seed,
            )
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
                    multi_step=multi_step,
                )
                p.restore()

        # Draw corner numbered badge only for standalone notes (multi-step numbers sit inside the pill)
        if kind == "note":
            badge_center = QPointF(
                _clamp((pill_rect.left() + 4.0) if pill_rect is not None else lx, 18.0, view_w - 18.0),
                _clamp((pill_rect.top() + 4.0) if pill_rect is not None else ly, 18.0, view_h - 18.0),
            )
            self._draw_step_badge(p, badge_center, int(ann["step_number"]), color)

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
            bw = _clamp(lw, 28.0, 420.0) if lw >= 16.0 else self.DEFAULT_BOX_W
            bh = _clamp(lh, 20.0, 220.0) if lh >= 16.0 else self.DEFAULT_BOX_H
            return QRectF(lx - bw / 2.0, ly - bh / 2.0, bw, bh)
        if kind == "circle":
            if lw > 0.0 and lh > 0.0 and lw > lh * 1.6:
                rx = _clamp(lw * 0.52, 22.0, 220.0) + pulse * 1.2
                ry = _clamp(lh * 0.56, 14.0, 44.0) + pulse * 0.8
                return QRectF(lx - rx, ly - ry, rx * 2.0, ry * 2.0)
            if lw > 0.0 and lh > 0.0 and lh > lw * 1.6:
                rx = _clamp(lw * 0.56, 14.0, 44.0) + pulse * 0.8
                ry = _clamp(lh * 0.52, 22.0, 140.0) + pulse * 1.2
                return QRectF(lx - rx, ly - ry, rx * 2.0, ry * 2.0)
            max_dim = max(lw, lh)
            if 0.0 < max_dim <= 80.0:
                r = _clamp(max_dim * 0.52, 16.0, 40.0) + pulse * 1.1
                return QRectF(lx - r, ly - r, r * 2.0, r * 2.0)
            if max_dim > 80.0:
                rx = _clamp((lw if lw > 0.0 else lh) * 0.52, 22.0, 110.0) + pulse * 1.1
                ry = _clamp((lh if lh > 0.0 else lw) * 0.52, 22.0, 90.0) + pulse * 1.0
                return QRectF(lx - rx, ly - ry, rx * 2.0, ry * 2.0)
            r = self.DEFAULT_CIRCLE_RADIUS + pulse * 1.1
            return QRectF(lx - r, ly - r, r * 2.0, r * 2.0)
        if kind == "arrow":
            max_dim = max(lw, lh)
            r = (_clamp(max_dim * 0.50, 16.0, 32.0) if max_dim > 0.0 else 19.0) + pulse * 1.1
            return QRectF(lx - r, ly - r, r * 2.0, r * 2.0)
        return QRectF(lx - 8.0, ly - 8.0, 16.0, 16.0)

    def _measure_pill_rect(
        self,
        ann: dict[str, Any],
        target_rect: QRectF,
        *,
        view_w: float,
        view_h: float,
        multi_step: bool,
    ) -> QRectF | None:
        label = (ann["label"] or self._goal or "Aquí").strip()
        raw_note = (ann["note"] or "").strip()
        note = raw_note[:90] if (raw_note and raw_note.lower() != label.lower()) else ""
        if not label and not note:
            return None

        max_pill_w = min(210.0, max(110.0, view_w - 36.0))
        dot_reserve = 22.0 if multi_step else 13.0
        pad_x = 12.0
        pad_y = 7.0
        inner_w = max(64.0, max_pill_w - pad_x * 2.0 - dot_reserve)

        title_font = QFont("Segoe UI", 9, QFont.Weight.DemiBold)
        note_font = QFont("Segoe UI", 8, QFont.Weight.Normal)

        title_rect = QFontMetricsF(title_font).boundingRect(
            QRectF(0.0, 0.0, inner_w, 84.0),
            int(Qt.TextFlag.TextWordWrap),
            label,
        )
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
        pill_w = _clamp(content_w + pad_x * 2.0 + dot_reserve + 6.0, 80.0, max_pill_w)
        pill_h = max(30.0, pad_y * 2.0 + title_rect.height() + note_h)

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
        if kind == "box":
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
    ) -> QPainterPath:
        """Builds an organic hand-sketched marker loop (circular or elliptical) with subtle wobble."""
        n_total = 48
        count = max(4, int(round(n_total * _clamp(progress, 0.08, 1.0))))
        start_angle = -0.45 + (seed % 7) * 0.11
        phi = (seed % 19) * 0.37
        total_sweep = math.tau * 1.08  # ~389 degrees for human pen overlap
        if ry is None:
            rx_base = max(14.0, base_r * 1.04)
            ry_base = max(14.0, base_r * 0.96)
        else:
            rx_base = max(14.0, float(base_r) * 1.03)
            ry_base = max(12.0, float(ry) * 1.03)
        pts: list[QPointF] = []
        for i in range(count):
            frac = i / float(n_total - 1)
            ang = start_angle + total_sweep * frac
            wobble = (
                1.0
                + 0.036 * math.sin(2.0 * ang + phi)
                + 0.022 * math.cos(3.0 * ang - 1.3 * phi)
                + 0.012 * math.sin(5.0 * ang + 0.7 * phi)
            )
            # Slight outward spiral lift on the final 10% pen tail
            tail_lift = 1.0 + 0.055 * max(0.0, (frac - 0.88) / 0.12)
            r_mult = wobble * tail_lift
            pts.append(
                QPointF(
                    center.x() + math.cos(ang) * rx_base * r_mult,
                    center.y() + math.sin(ang) * ry_base * r_mult,
                )
            )
        return cls._smooth_polyline_path(pts)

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
    ) -> None:
        path = cls._build_hand_drawn_loop_path(
            center,
            radius,
            ry=ry,
            progress=progress,
            seed=seed,
        )
        cap = Qt.PenCapStyle.RoundCap
        join = Qt.PenJoinStyle.RoundJoin
        p.setBrush(Qt.BrushStyle.NoBrush)

        # Pass 1: slim luminous marker halo (no bulky blobbing)
        halo = QColor(color.red(), color.green(), color.blue(), int(118 + pulse * 34))
        p.setPen(QPen(halo, 5.4 + pulse * 0.7, Qt.PenStyle.SolidLine, cap, join))
        p.drawPath(path)

        # Pass 2: subtle contrast hairline so ink reads crisply on bright white pages
        p.setPen(QPen(QColor(15, 23, 42, 92), 4.2, Qt.PenStyle.SolidLine, cap, join))
        p.drawPath(path)

        # Pass 3: crisp slim hand-drawn ink core + fine inner sheen
        core = QColor(color.red(), color.green(), color.blue(), 252)
        p.setPen(QPen(core, 3.0, Qt.PenStyle.SolidLine, cap, join))
        p.drawPath(path)

        sheen = QColor(255, 255, 255, 135)
        p.setPen(QPen(sheen, 0.95, Qt.PenStyle.SolidLine, cap, join))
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
        dx = end.x() - start.x()
        dy = end.y() - start.y()
        dist = math.hypot(dx, dy)
        if dist < 10.0:
            return
        mid = QPointF((start.x() + end.x()) * 0.5, (start.y() + end.y()) * 0.5)
        nx, ny = -dy / dist, dx / dist
        # Prefer curving subtly upward/outward into open space
        if ny > 0.25 or (mid.y() > view_h * 0.72 and ny > 0):
            nx, ny = -nx, -ny
        elif abs(ny) <= 0.25 and seed % 2 == 1:
            nx, ny = -nx, -ny
        bend = _clamp(dist * 0.20, 3.0, 32.0)
        ctrl = QPointF(mid.x() + nx * bend, mid.y() + ny * bend)

        t_max = _clamp(progress, 0.12, 1.0)
        n_seg = 18
        pts = [cls._quad_point(start, ctrl, end, (i / float(n_seg)) * t_max) for i in range(n_seg + 1)]
        shaft = cls._smooth_polyline_path(pts)

        cap = Qt.PenCapStyle.RoundCap
        join = Qt.PenJoinStyle.RoundJoin
        p.setBrush(Qt.BrushStyle.NoBrush)

        p.setPen(QPen(QColor(color.red(), color.green(), color.blue(), 82), 5.2 if bold else 4.6, Qt.PenStyle.SolidLine, cap, join))
        p.drawPath(shaft)
        p.setPen(QPen(QColor(15, 23, 42, 84), 3.4 if bold else 3.0, Qt.PenStyle.SolidLine, cap, join))
        p.drawPath(shaft)
        p.setPen(QPen(QColor(color.red(), color.green(), color.blue(), 252), 2.8 if bold else 2.4, Qt.PenStyle.SolidLine, cap, join))
        p.drawPath(shaft)

        # Open hand-drawn chevron arrowhead aligned with true Bezier end tangent
        if t_max >= 0.72:
            tip = pts[-1]
            tx = tip.x() - pts[-2].x()
            ty = tip.y() - pts[-2].y()
            tlen = math.hypot(tx, ty)
            if tlen > 1e-4:
                tx, ty = tx / tlen, ty / tlen
            else:
                tx, ty = dx / dist, dy / dist
            head_len = min(10.0 if bold else 8.5, max(5.5, dist * 0.42))
            wing_angle = math.radians(28.0)
            chev = QPainterPath()
            for sign in (1.0, -1.0):
                ang = wing_angle * sign
                ca, sa = math.cos(ang), math.sin(ang)
                wx = -(tx * ca - ty * sa) * head_len
                wy = -(tx * sa + ty * ca) * head_len
                wing_end = QPointF(tip.x() + wx, tip.y() + wy)
                wing_mid = QPointF(tip.x() + wx * 0.5 + (-wy * 0.08 * sign), tip.y() + wy * 0.5 + (wx * 0.08 * sign))
                chev.moveTo(tip)
                chev.quadTo(wing_mid, wing_end)
            p.setPen(QPen(QColor(15, 23, 42, 84), 3.4 if bold else 3.0, Qt.PenStyle.SolidLine, cap, join))
            p.drawPath(chev)
            p.setPen(QPen(QColor(color.red(), color.green(), color.blue(), 252), 2.8 if bold else 2.4, Qt.PenStyle.SolidLine, cap, join))
            p.drawPath(chev)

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

    @staticmethod
    def _draw_step_badge(p: QPainter, center: QPointF, step_number: int, color: QColor) -> None:
        r = 11.5
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QColor(0, 0, 0, 120))
        p.drawEllipse(QPointF(center.x(), center.y() + 1.5), r + 2.0, r + 2.0)
        p.setBrush(QColor(color.red(), color.green(), color.blue(), 250))
        p.setPen(QPen(QColor(10, 15, 28, 235), 2.0))
        p.drawEllipse(center, r, r)
        p.setFont(QFont("Segoe UI", 8, QFont.Weight.Black))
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
            p.setFont(QFont("Segoe UI", 8, QFont.Weight.Bold))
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

        title_font = QFont("Segoe UI", 9, QFont.Weight.DemiBold)
        t_rect = QFontMetricsF(title_font).boundingRect(
            QRectF(text_x, rect.top() + 7.0, text_w, 84.0),
            int(Qt.TextFlag.TextWordWrap),
            label,
        )
        if not note:
            p.setFont(title_font)
            p.setPen(QColor("#0f172a"))
            p.drawText(
                QRectF(text_x, rect.top(), text_w, rect.height()),
                int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter | Qt.TextFlag.TextWordWrap),
                label,
            )
            return

        y = rect.top() + 7.0
        p.setFont(title_font)
        p.setPen(QColor("#0f172a"))
        p.drawText(
            QRectF(text_x, y, text_w, t_rect.height() + 2.0),
            int(Qt.AlignmentFlag.AlignLeft | Qt.TextFlag.TextWordWrap),
            label,
        )
        y += t_rect.height() + 2.0
        note_font = QFont("Segoe UI", 8, QFont.Weight.Normal)
        p.setFont(note_font)
        p.setPen(QColor("#475569"))
        p.drawText(
            QRectF(text_x, y, text_w, max(14.0, rect.bottom() - y - 5.0)),
            int(Qt.AlignmentFlag.AlignLeft | Qt.TextFlag.TextWordWrap),
            note,
        )
