from __future__ import annotations

import importlib.util
import threading
import time
from collections import deque
from typing import Any

from jarvis.core.state import BoundedEventBus
from jarvis.perception.context_store import ContextStore
from jarvis.vision.capture import ScreenCaptureService


class ContinuousVisionService:
    """
    Model-independent adaptive desktop & multi-monitor capture service (JARVIS v5.0).
    Evaluates capture backends (`mss_gdi`, `dxgi_dxcam`, `windows_graphics_capture`), stamps
    freshness metadata, supports local OCR on demand, and never bypasses DRM/secure desktops.
    """

    def __init__(
        self,
        *,
        capture_service: ScreenCaptureService,
        context_store: ContextStore,
        event_bus: BoundedEventBus | None = None,
        external_stream_authorized: bool = False,
        active_interval_s: float = 0.85,
        idle_interval_s: float = 2.4,
    ) -> None:
        self.capture_service = capture_service
        self.context_store = context_store
        self.event_bus = event_bus
        self.external_stream_authorized = external_stream_authorized
        self.active_interval_s = max(0.3, float(active_interval_s))
        self.idle_interval_s = max(self.active_interval_s, float(idle_interval_s))

        self._lock = threading.RLock()
        self._running = False
        self._stop_evt = threading.Event()
        self._thread: threading.Thread | None = None
        self._latest_meta: dict[str, Any] = {}
        self._latest_jpeg: bytes = b""
        self._latency_ms: deque[float] = deque(maxlen=200)
        self._backends = self._probe_backends()
        self._active_backend = "mss_gdi" if self._backends["mss_gdi"]["available"] else "unavailable"

    @staticmethod
    def _has_module(name: str) -> bool:
        try:
            return importlib.util.find_spec(name) is not None
        except (ModuleNotFoundError, ValueError):
            return False

    @classmethod
    def _probe_backends(cls) -> dict[str, dict[str, Any]]:
        has_mss = cls._has_module("mss")
        has_dxcam = cls._has_module("dxcam")
        has_wgc = cls._has_module("winsdk") and cls._has_module("winsdk.windows.graphics.capture")
        return {
            "mss_gdi": {
                "available": has_mss,
                "reason": "Activo (GDI/BitBlt multi-monitor compatible sin bloqueo de GPU)",
            },
            "dxgi_dxcam": {
                "available": has_dxcam,
                "reason": "Disponible" if has_dxcam else "Paquete opcional 'dxcam' no instalado; usando mss_gdi",
            },
            "windows_graphics_capture": {
                "available": has_wgc,
                "reason": "Disponible" if has_wgc else "API WinRT WGC no instalada en entorno Python; usando mss_gdi",
            },
        }

    def _safe_list_monitors(self) -> list[dict[str, Any]]:
        if self.capture_service is None:
            return []
        try:
            mons = self.capture_service.list_monitors()
            return list(mons) if isinstance(mons, list) else []
        except Exception:
            return []

    def backend_capabilities(self) -> dict[str, Any]:
        return {
            "active_backend": self._active_backend,
            "backends": self._backends,
            "monitors": self._safe_list_monitors(),
            "external_stream_authorized": self.external_stream_authorized,
        }

    def capture_once(
        self,
        *,
        monitor_index: int = 1,
        with_ocr: bool = False,
        source: str = "continuous_vision_service",
        window_title_override: str | None = None,
    ) -> dict[str, Any]:
        t0 = time.perf_counter()
        if self.context_store.paused:
            obs = {
                "ok": False,
                "blocked": True,
                "block_reason": "Observación de pantalla pausada por el usuario.",
                "timestamp": time.time(),
                "age_seconds": 0.0,
                "is_stale": True,
                "source": source,
                "monitor_index": monitor_index,
                "backend": self._active_backend,
                "external_stream_authorized": self.external_stream_authorized,
            }
            self.context_store.update_screen_observation(obs)
            return obs

        if self.capture_service is None:
            obs_no_cap = {
                "ok": False,
                "blocked": False,
                "block_reason": "Servicio de captura de pantalla no inicializado.",
                "timestamp": time.time(),
                "age_seconds": 0.0,
                "is_stale": True,
                "source": source,
                "monitor_index": monitor_index,
                "backend": "unavailable",
                "external_stream_authorized": self.external_stream_authorized,
            }
            self.context_store.update_screen_observation(obs_no_cap)
            return obs_no_cap

        try:
            if with_ocr:
                raw = self.capture_service.capture_screen(
                    monitor_index=monitor_index,
                    window_title_override=window_title_override,
                    with_local_ocr=True,
                )
            else:
                raw = self.capture_service.capture_stream_jpeg(
                    1024,
                    576,
                    62,
                    monitor_index=monitor_index,
                    window_title_override=window_title_override,
                )
        except Exception as exc:
            raw = {"ok": False, "blocked": False, "reason": f"Error de captura ({type(exc).__name__}): {str(exc)[:120]}"}
        if not isinstance(raw, dict):
            raw = {"ok": False, "blocked": False, "reason": "Respuesta de captura inválida."}

        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        with self._lock:
            self._latency_ms.append(round(elapsed_ms, 3))

        now = time.time()
        blocked = bool(raw.get("blocked", False))
        ok = bool(raw.get("ok", False))
        monitors = self._safe_list_monitors()
        res = f"{raw.get('width', 0)}x{raw.get('height', 0)}" if ok else ""

        meta: dict[str, Any] = {
            "ok": ok,
            "blocked": blocked,
            "block_reason": str(raw.get("reason") or "") if not ok else "",
            "timestamp": now,
            "age_seconds": 0.0,
            "is_stale": not ok,
            "source": source,
            "monitor_index": int(raw.get("monitor_index", monitor_index)),
            "monitors_count": max(1, len(monitors) - 1) if monitors else 1,
            "window_title": str(raw.get("window_title") or ""),
            "resolution": res,
            "dpi_aware": True,
            "backend": self._active_backend,
            "screen_changed": bool(raw.get("screen_changed", False)),
            "change_ratio": float(raw.get("change_ratio", 0.0) or 0.0),
            "external_stream_authorized": self.external_stream_authorized,
            "ocr_text": str(raw.get("ocr_text") or ""),
            "capture_latency_ms": round(elapsed_ms, 2),
        }

        with self._lock:
            self._latest_meta = dict(meta)
            jpeg = raw.get("jpeg_bytes")
            self._latest_jpeg = jpeg if (ok and isinstance(jpeg, bytes)) else b""

        self.context_store.update_screen_observation(meta)
        if self.event_bus is not None and ok and meta["screen_changed"]:
            try:
                self.event_bus.publish(
                    "perception.screen_changed",
                    {
                        "monitor_index": meta["monitor_index"],
                        "window_title": meta["window_title"],
                        "change_ratio": meta["change_ratio"],
                    },
                )
            except Exception:
                pass
        return dict(meta)

    def get_fresh_observation(
        self,
        *,
        max_age_s: float = 2.0,
        with_ocr: bool = False,
        monitor_index: int = 1,
    ) -> dict[str, Any]:
        with self._lock:
            meta = dict(self._latest_meta)
        if (
            meta
            and meta.get("ok")
            and not with_ocr
            and not self.context_store.paused
            and (time.time() - float(meta.get("timestamp") or 0.0)) <= max_age_s
            and int(meta.get("monitor_index") or 1) == monitor_index
        ):
            meta["age_seconds"] = round(max(0.0, time.time() - float(meta["timestamp"])), 2)
            meta["is_stale"] = False
            meta["cache_hit"] = True
            return meta
        fresh = self.capture_once(monitor_index=monitor_index, with_ocr=with_ocr, source="on_demand_refresh")
        fresh["cache_hit"] = False
        return fresh

    def get_latest_jpeg(self) -> tuple[bytes, dict[str, Any]]:
        with self._lock:
            return self._latest_jpeg, dict(self._latest_meta)

    def latency_stats(self) -> dict[str, float]:
        with self._lock:
            arr = sorted(self._latency_ms)
        if not arr:
            return {"count": 0, "p50_ms": 0.0, "p95_ms": 0.0}
        return {
            "count": len(arr),
            "p50_ms": round(arr[int(0.5 * (len(arr) - 1))], 2),
            "p95_ms": round(arr[int(0.95 * (len(arr) - 1))], 2),
        }

    def start(self) -> None:
        with self._lock:
            if self._running and self._thread is not None and self._thread.is_alive():
                return
            self._running = True
            self._stop_evt.clear()
            self._thread = threading.Thread(target=self._loop, daemon=True, name="jarvis-vision-loop")
            self._thread.start()

    def stop(self) -> None:
        with self._lock:
            self._running = False
            self._stop_evt.set()
            th = self._thread
        if th is not None and th.is_alive():
            th.join(timeout=1.5)
        with self._lock:
            if not (self._thread and self._thread.is_alive()):
                self._thread = None

    def _loop(self) -> None:
        idle_streak = 0
        while self._running:
            try:
                screen_ok = self.capture_service is not None and bool(getattr(self.capture_service, "screen_enabled", False))
                if not self.context_store.paused and screen_ok:
                    res = self.capture_once(source="continuous_vision_loop")
                    if res.get("screen_changed"):
                        idle_streak = 0
                    else:
                        idle_streak = min(10, idle_streak + 1)
                else:
                    idle_streak = 5
            except Exception:
                idle_streak = min(10, idle_streak + 1)
            wait_s = self.active_interval_s if idle_streak < 2 else self.idle_interval_s
            if self._stop_evt.wait(wait_s):
                break
