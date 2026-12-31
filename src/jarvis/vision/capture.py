from __future__ import annotations

import ctypes
import io
import os
import time
from typing import Any

import numpy as np

from jarvis.security.sandbox import PromptInjectionGuard
from jarvis.vision.ocr import recognize_text_windows_ocr

try:
    import mss
except Exception:
    mss = None


CRITICAL_EXCLUDED_WINDOW_TITLES: tuple[str, ...] = (
    "keepass",
    "1password",
    "bitwarden",
    "windows security",
    "credentialuibroker",
    "incógnito",
    "incognito",
    "inprivate",
    "private browsing",
)


def enable_dpi_awareness() -> None:
    if os.name != "nt":
        return
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
    except Exception:
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass


def _foreground_title() -> str:
    if os.name != "nt":
        return ""
    try:
        u = ctypes.windll.user32
        hwnd = u.GetForegroundWindow()
        if not hwnd:
            return ""
        ln = u.GetWindowTextLengthW(hwnd)
        if ln <= 0:
            return ""
        buf = ctypes.create_unicode_buffer(ln + 1)
        u.GetWindowTextW(hwnd, buf, ln + 1)
        return buf.value.strip()
    except Exception:
        return ""


get_foreground_window_title = _foreground_title


def _open_sct():
    # Support mss.MSS (newer mss) cleanly while staying compatible with mss.mss
    factory = getattr(mss, "MSS", None) or getattr(mss, "mss", None)
    return factory()


def crop_jpeg_region(
    jpeg_bytes: bytes,
    x_norm: float,
    y_norm: float,
    w_norm: float,
    h_norm: float,
    *,
    max_dim: int = 1280,
    quality: int = 88,
) -> dict[str, Any]:
    """Produces a crisp native-resolution ROI crop from JPEG bytes using normalized 0..1000 coords."""
    if not jpeg_bytes:
        return {"ok": False, "reason": "Imagen JPEG vacía."}
    try:
        from PIL import Image

        with Image.open(io.BytesIO(jpeg_bytes)) as src:
            img = src.convert("RGB")
        img_w, img_h = img.size
        if img_w <= 0 or img_h <= 0:
            return {"ok": False, "reason": "Dimensiones de imagen inválidas."}

        xn = max(0.0, min(1000.0, float(x_norm)))
        yn = max(0.0, min(1000.0, float(y_norm)))
        wn = max(1.0, min(1000.0, float(w_norm)))
        hn = max(1.0, min(1000.0, float(h_norm)))

        x0 = max(0, min(img_w - 1, int(round((xn / 1000.0) * img_w))))
        y0 = max(0, min(img_h - 1, int(round((yn / 1000.0) * img_h))))
        cw = max(1, int(round((wn / 1000.0) * img_w)))
        ch = max(1, int(round((hn / 1000.0) * img_h)))
        x1 = max(x0 + 1, min(img_w, x0 + cw))
        y1 = max(y0 + 1, min(img_h, y0 + ch))
        crop_w = x1 - x0
        crop_h = y1 - y0

        cropped = img.crop((x0, y0, x1, y1))
        safe_max = int(max_dim or 0)
        if safe_max > 0 and max(cropped.width, cropped.height) > safe_max:
            cropped.thumbnail((safe_max, safe_max), Image.Resampling.LANCZOS)

        safe_q = max(10, min(95, int(quality or 88)))
        out_buf = io.BytesIO()
        cropped.save(out_buf, format="JPEG", quality=safe_q, subsampling=0)
        return {
            "ok": True,
            "jpeg_bytes": out_buf.getvalue(),
            "width": cropped.width,
            "height": cropped.height,
            "source_width": img_w,
            "source_height": img_h,
            "crop_x": x0,
            "crop_y": y0,
            "crop_w": crop_w,
            "crop_h": crop_h,
            "x_norm": round((x0 / img_w) * 1000.0, 2),
            "y_norm": round((y0 / img_h) * 1000.0, 2),
            "w_norm": round((crop_w / img_w) * 1000.0, 2),
            "h_norm": round((crop_h / img_h) * 1000.0, 2),
        }
    except Exception as exc:
        return {"ok": False, "reason": f"Error al recortar ROI: {type(exc).__name__}"}


def mask_sensitive_rects_in_jpeg(
    jpeg_bytes: bytes,
    rects_norm: list[dict[str, Any]],
    *,
    quality: int = 80,
) -> bytes:
    """Draws solid dark privacy masks over normalized 0..1000 rects `{x_norm, y_norm, w_norm, h_norm}`."""
    if not jpeg_bytes or not rects_norm:
        return jpeg_bytes
    try:
        from PIL import Image, ImageDraw

        with Image.open(io.BytesIO(jpeg_bytes)) as src:
            img = src.convert("RGB")
        img_w, img_h = img.size
        if img_w <= 0 or img_h <= 0:
            return jpeg_bytes

        draw = ImageDraw.Draw(img)
        masked_any = False
        for rect in rects_norm:
            if not isinstance(rect, dict):
                continue
            try:
                xn = max(0.0, min(1000.0, float(rect.get("x_norm", 0.0))))
                yn = max(0.0, min(1000.0, float(rect.get("y_norm", 0.0))))
                wn = float(rect.get("w_norm", 0.0))
                hn = float(rect.get("h_norm", 0.0))
            except (TypeError, ValueError):
                continue
            if wn <= 0.0 or hn <= 0.0:
                continue
            x0 = max(0, min(img_w - 1, int(round((xn / 1000.0) * img_w))))
            y0 = max(0, min(img_h - 1, int(round((yn / 1000.0) * img_h))))
            x1 = max(x0 + 1, min(img_w, int(round(((xn + wn) / 1000.0) * img_w))))
            y1 = max(y0 + 1, min(img_h, int(round(((yn + hn) / 1000.0) * img_h))))
            draw.rectangle([x0, y0, max(x0, x1 - 1), max(y0, y1 - 1)], fill=(12, 14, 18))
            masked_any = True

        if not masked_any:
            return jpeg_bytes

        safe_q = max(10, min(95, int(quality or 80)))
        out_buf = io.BytesIO()
        img.save(out_buf, format="JPEG", quality=safe_q)
        return out_buf.getvalue()
    except Exception:
        return jpeg_bytes


class ScreenCaptureService:
    """
    Privacy-gated DPI-aware multi-monitor desktop capture + frame change detection + Windows OCR.
    Never claims screen visibility if `screen_enabled=False` or capture backend fails.
    """

    def __init__(
        self,
        *,
        excluded_titles: list[str] | None = None,
        screen_enabled: bool = True,
        camera_enabled: bool = False,
        enforce_critical_defaults: bool = True,
    ) -> None:
        enable_dpi_awareness()
        merged: list[str] = []
        seen: set[str] = set()
        if enforce_critical_defaults or excluded_titles is None:
            for item in CRITICAL_EXCLUDED_WINDOW_TITLES:
                low = str(item or "").strip().lower()
                if low and low not in seen:
                    seen.add(low)
                    merged.append(low)
        if excluded_titles is not None:
            for item in excluded_titles:
                low = str(item or "").strip().lower()
                if low and low not in seen:
                    seen.add(low)
                    merged.append(low)
        self.excluded_titles = merged
        self.enforce_critical_defaults = bool(enforce_critical_defaults)
        self.screen_enabled = screen_enabled
        self.camera_enabled = camera_enabled
        self._last_thumb: np.ndarray | None = None
        self._last_grid: np.ndarray | None = None
        self.last_capture_ok: bool = False
        self.last_window_title: str = ""

    def list_monitors(self) -> list[dict[str, Any]]:
        if mss is None:
            return []
        try:
            with _open_sct() as sct:
                return [
                    {
                        "index": idx,
                        "left": m.get("left", 0),
                        "top": m.get("top", 0),
                        "width": m.get("width", 0),
                        "height": m.get("height", 0),
                        "is_primary": bool(
                            m["is_primary"]
                            if "is_primary" in m
                            else (
                                idx >= 1
                                and int(m.get("left", 0) or 0) == 0
                                and int(m.get("top", 0) or 0) == 0
                            )
                        ),
                    }
                    for idx, m in enumerate(sct.monitors)
                ]
        except Exception:
            return []

    def is_window_excluded(self, title: str) -> bool:
        low = (title or "").lower()
        return any(ex in low for ex in self.excluded_titles)

    def _any_visible_excluded_window(self) -> str | None:
        """Returns the title of any visible (non-minimized) excluded window via EnumWindows on Windows."""
        if os.name != "nt" or not self.excluded_titles:
            return None
        try:
            u = ctypes.windll.user32
            is_iconic_fn = getattr(u, "IsIconic", None)
            matched: list[str] = []

            @ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)
            def _cb(hwnd: int, _lp: int) -> bool:
                try:
                    if not u.IsWindowVisible(hwnd):
                        return True
                    if callable(is_iconic_fn) and is_iconic_fn(hwnd):
                        return True
                    ln = u.GetWindowTextLengthW(hwnd)
                    if ln <= 0:
                        return True
                    buf = ctypes.create_unicode_buffer(ln + 1)
                    u.GetWindowTextW(hwnd, buf, ln + 1)
                    title = buf.value.strip()
                    if title and self.is_window_excluded(title):
                        matched.append(title)
                        return False
                except Exception:
                    return True
                return True

            u.EnumWindows(_cb, 0)
            return matched[0] if matched else None
        except Exception:
            return None

    def _compute_change_ratio(self, img: Any) -> tuple[bool, float]:
        gray_full = img.convert("L")
        arr_global = np.asarray(gray_full.resize((32, 18)), dtype=np.float32)
        arr_grid = np.asarray(gray_full.resize((64, 36)), dtype=np.float32)
        if (
            self._last_thumb is None
            or self._last_thumb.shape != arr_global.shape
            or self._last_grid is None
            or self._last_grid.shape != arr_grid.shape
        ):
            self._last_thumb = arr_global
            self._last_grid = arr_grid
            return True, 1.0

        mean_diff = float(np.mean(np.abs(arr_global - self._last_thumb)) / 255.0)
        grid_diff = np.abs(arr_grid - self._last_grid) / 255.0
        local_changed_frac = float(np.mean(grid_diff >= 0.06))
        patch_means = grid_diff.reshape(18, 2, 32, 2).mean(axis=(1, 3))
        max_patch_diff = float(np.max(patch_means))

        self._last_thumb = arr_global
        self._last_grid = arr_grid

        local_changed = local_changed_frac >= 0.018 and max_patch_diff >= 0.08
        changed = (mean_diff > 0.012) or local_changed
        score = max(mean_diff, local_changed_frac) if local_changed else mean_diff
        return changed, round(score, 4)

    def capture_screen(
        self,
        *,
        monitor_index: int = 1,
        window_title_override: str | None = None,
        with_local_ocr: bool = False,
        quality: int = 80,
        max_w: int | None = None,
        max_h: int | None = None,
        skip_diff: bool | None = None,
    ) -> dict[str, Any]:
        if not self.screen_enabled:
            self.last_capture_ok = False
            return {"ok": False, "blocked": True, "reason": "Captura de pantalla desactivada por el usuario."}

        title = window_title_override if window_title_override is not None else _foreground_title()
        if self.is_window_excluded(title):
            self.last_capture_ok = False
            return {
                "ok": False,
                "blocked": True,
                "reason": f"Ventana excluida por seguridad crítica: '{title}'",
            }
        if window_title_override is None:
            visible_excluded = self._any_visible_excluded_window()
            if visible_excluded:
                self.last_capture_ok = False
                return {
                    "ok": False,
                    "blocked": True,
                    "reason": f"Ventana excluida visible en pantalla por seguridad crítica: '{visible_excluded}'",
                }

        if mss is None:
            self.last_capture_ok = False
            return {"ok": False, "blocked": False, "reason": "Backend mss no disponible."}

        try:
            mon_req = int(monitor_index)
        except (TypeError, ValueError):
            mon_req = 1
        safe_q = max(10, min(95, int(quality or 80)))
        do_skip_diff = (safe_q >= 90) if skip_diff is None else bool(skip_diff)

        try:
            from PIL import Image

            with _open_sct() as sct:
                monitors = list(sct.monitors or [])
                if not monitors:
                    self.last_capture_ok = False
                    return {"ok": False, "blocked": False, "reason": "No se detectaron monitores activos."}
                idx = mon_req if 0 <= mon_req < len(monitors) else (1 if len(monitors) > 1 else 0)
                mon = monitors[idx]
                raw = sct.grab(mon)
                img = Image.frombytes("RGB", raw.size, raw.bgra, "raw", "BGRX")
                monitors_count = max(1, len(monitors) - 1)

            if do_skip_diff:
                changed, diff_ratio = True, 1.0
            else:
                changed, diff_ratio = self._compute_change_ratio(img)
            if max_w is not None or max_h is not None:
                bound_w = max(64, int(max_w)) if max_w is not None else img.width
                bound_h = max(64, int(max_h)) if max_h is not None else img.height
                if img.width > bound_w or img.height > bound_h:
                    resample = Image.Resampling.LANCZOS if safe_q >= 88 else Image.Resampling.BILINEAR
                    img.thumbnail((bound_w, bound_h), resample)
            buf = io.BytesIO()
            if safe_q >= 88:
                img.save(buf, format="JPEG", quality=safe_q, subsampling=0)
            else:
                img.save(buf, format="JPEG", quality=safe_q)
            jpeg_bytes = buf.getvalue()
            self.last_capture_ok = True
            self.last_window_title = title

            ocr_txt = ""
            if with_local_ocr:
                ocr_res = recognize_text_windows_ocr(jpeg_bytes)
                ocr_txt = str(ocr_res.get("text") or "")

            return {
                "ok": True,
                "blocked": False,
                "monitor_index": idx,
                "monitors_count": monitors_count,
                "monitor_left": int(mon.get("left", 0) or 0),
                "monitor_top": int(mon.get("top", 0) or 0),
                "monitor_width": int(mon.get("width", raw.width) or raw.width),
                "monitor_height": int(mon.get("height", raw.height) or raw.height),
                "window_title": title,
                "width": img.width,
                "height": img.height,
                "screen_changed": changed,
                "change_ratio": diff_ratio,
                "ocr_text": ocr_txt,
                "jpeg_bytes": jpeg_bytes,
                "captured_at": time.time(),
            }
        except Exception as exc:
            self.last_capture_ok = False
            return {"ok": False, "blocked": False, "reason": f"Captura no disponible en sesión actual: {type(exc).__name__}"}

    def capture_stream_jpeg(
        self,
        max_w: int = 1280,
        max_h: int = 720,
        quality: int = 75,
        *,
        monitor_index: int = 1,
        window_title_override: str | None = None,
    ) -> dict[str, Any]:
        """Fast downscaled JPEG capture in RAM for low-latency live WebSocket video streaming."""
        if not self.screen_enabled:
            self.last_capture_ok = False
            return {"ok": False, "blocked": True, "reason": "Captura de pantalla desactivada por el usuario."}

        title = window_title_override if window_title_override is not None else _foreground_title()
        if self.is_window_excluded(title):
            self.last_capture_ok = False
            return {"ok": False, "blocked": True, "reason": f"Ventana excluida por seguridad: '{title}'"}
        if window_title_override is None:
            visible_excluded = self._any_visible_excluded_window()
            if visible_excluded:
                self.last_capture_ok = False
                return {
                    "ok": False,
                    "blocked": True,
                    "reason": f"Ventana excluida visible en pantalla por seguridad: '{visible_excluded}'",
                }

        if mss is None:
            self.last_capture_ok = False
            return {"ok": False, "blocked": False, "reason": "Backend mss no disponible."}

        try:
            mon_req = int(monitor_index)
        except (TypeError, ValueError):
            mon_req = 1
        safe_w = max(64, int(max_w or 1280))
        safe_h = max(64, int(max_h or 720))
        safe_q = max(10, min(95, int(quality or 75)))

        try:
            from PIL import Image

            with _open_sct() as sct:
                monitors = list(sct.monitors or [])
                if not monitors:
                    self.last_capture_ok = False
                    return {"ok": False, "blocked": False, "reason": "No se detectaron monitores activos."}
                idx = mon_req if 0 <= mon_req < len(monitors) else (1 if len(monitors) > 1 else 0)
                mon = monitors[idx]
                raw = sct.grab(mon)
                img = Image.frombytes("RGB", raw.size, raw.bgra, "raw", "BGRX")

            changed, diff_ratio = self._compute_change_ratio(img)
            # Use LANCZOS + 4:4:4 chroma for high-quality text captures (e.g., guide_on_screen)
            # while keeping fast BILINEAR defaults for continuous background previews.
            resample = Image.Resampling.LANCZOS if safe_q >= 88 else Image.Resampling.BILINEAR
            img.thumbnail((safe_w, safe_h), resample)
            buf = io.BytesIO()
            if safe_q >= 88:
                img.save(buf, format="JPEG", quality=safe_q, subsampling=0)
            else:
                img.save(buf, format="JPEG", quality=safe_q)
            self.last_capture_ok = True
            self.last_window_title = title
            return {
                "ok": True,
                "blocked": False,
                "monitor_index": idx,
                "monitor_left": int(mon.get("left", 0) or 0),
                "monitor_top": int(mon.get("top", 0) or 0),
                "monitor_width": int(mon.get("width", raw.width) or raw.width),
                "monitor_height": int(mon.get("height", raw.height) or raw.height),
                "window_title": title,
                "width": img.width,
                "height": img.height,
                "screen_changed": changed,
                "change_ratio": diff_ratio,
                "jpeg_bytes": buf.getvalue(),
                "captured_at": time.time(),
            }
        except Exception as exc:
            self.last_capture_ok = False
            return {"ok": False, "blocked": False, "reason": f"Captura no disponible: {type(exc).__name__}"}

    def capture_region_hd(
        self,
        x_norm: float,
        y_norm: float,
        w_norm: float,
        h_norm: float,
        *,
        monitor_index: int = 1,
        quality: int = 88,
        max_dim: int = 1280,
        window_title_override: str | None = None,
    ) -> dict[str, Any]:
        """Captures full monitor frame and returns a native-resolution HD JPEG crop of the requested ROI."""
        cap = self.capture_screen(
            monitor_index=monitor_index,
            window_title_override=window_title_override,
            with_local_ocr=False,
        )
        if not cap.get("ok"):
            return cap
        cropped = crop_jpeg_region(
            bytes(cap.get("jpeg_bytes") or b""),
            x_norm,
            y_norm,
            w_norm,
            h_norm,
            max_dim=max_dim,
            quality=quality,
        )
        if not cropped.get("ok"):
            return cropped
        mon_left = int(cap.get("monitor_left", 0) or 0)
        mon_top = int(cap.get("monitor_top", 0) or 0)
        return {
            **cropped,
            "blocked": False,
            "monitor_index": int(cap.get("monitor_index", monitor_index)),
            "monitor_left": mon_left,
            "monitor_top": mon_top,
            "monitor_width": int(cap.get("monitor_width", cap.get("width", 0)) or 0),
            "monitor_height": int(cap.get("monitor_height", cap.get("height", 0)) or 0),
            "abs_crop_left": mon_left + int(cropped.get("crop_x", 0)),
            "abs_crop_top": mon_top + int(cropped.get("crop_y", 0)),
            "window_title": str(cap.get("window_title") or ""),
            "captured_at": float(cap.get("captured_at") or time.time()),
        }

    @staticmethod
    def sanitize_ocr_or_screen_text(source: str, text: str) -> dict[str, Any]:
        hits = PromptInjectionGuard.detect(text)
        return {
            "wrapped": PromptInjectionGuard.wrap_untrusted(source, text),
            "injection_detected": len(hits) > 0,
        }
