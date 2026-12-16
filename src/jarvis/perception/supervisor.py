from __future__ import annotations

import threading
import time
from typing import Any

from jarvis.core.contracts import RiskLevel, ToolSpec, VerificationResult
from jarvis.core.state import BoundedEventBus, CancellationToken
from jarvis.perception.android_adapter import AndroidAdapter
from jarvis.perception.browser_adapter import BrowserAdapter
from jarvis.perception.context_store import ContextStore
from jarvis.perception.desktop_controller import human_idle_ms, manage_clipboard
from jarvis.perception.system_inventory import SystemTelemetryService
from jarvis.perception.vision_service import ContinuousVisionService
from jarvis.perception.window_tracker import WindowTracker
from jarvis.tools.registry import InMemoryToolRegistry
from jarvis.vision.capture import ScreenCaptureService


class HealthMonitor:
    """Tracks perception subsystem thread health, latency percentiles, and OS suspend/resume recovery."""

    def __init__(self) -> None:
        self.started_at: float = 0.0
        self.suspend_recoveries: int = 0
        self.restarts_count: int = 0
        self.last_recovery_ts: float = 0.0
        self.last_error: str = ""

    def to_dict(
        self,
        *,
        running: bool,
        paused: bool,
        window_tracker: WindowTracker | None,
        vision_service: ContinuousVisionService | None,
        telemetry_service: SystemTelemetryService | None,
    ) -> dict[str, Any]:
        empty_lat = {"count": 0, "p50_ms": 0.0, "p95_ms": 0.0}
        return {
            "running": running,
            "paused": paused,
            "uptime_s": round(max(0.0, time.time() - self.started_at), 1) if self.started_at else 0.0,
            "suspend_recoveries": self.suspend_recoveries,
            "component_restarts": self.restarts_count,
            "last_recovery_ts": self.last_recovery_ts,
            "last_error": self.last_error,
            "threads": {
                "window_hook_alive": bool(window_tracker and window_tracker._hook_thread and window_tracker._hook_thread.is_alive()),
                "window_reconcile_alive": bool(window_tracker and window_tracker._reconcile_thread and window_tracker._reconcile_thread.is_alive()),
                "vision_loop_alive": bool(vision_service and vision_service._thread and vision_service._thread.is_alive()),
                "telemetry_loop_alive": bool(telemetry_service and telemetry_service._thread and telemetry_service._thread.is_alive()),
            },
            "vision_backends": vision_service.backend_capabilities() if vision_service is not None else {},
            "latency_ms": {
                "focus_detection": window_tracker.latency_stats() if window_tracker is not None else empty_lat,
                "screen_capture": vision_service.latency_stats() if vision_service is not None else empty_lat,
                "telemetry_sample": telemetry_service.latency_stats() if telemetry_service is not None else empty_lat,
            },
        }


class PerceptionSupervisor:
    """
    Unified coordinator for JARVIS v5.0 continuous perception & digital environment awareness:
    WindowTracker + ContinuousVisionService + BrowserAdapter + SystemTelemetryService + AndroidAdapter + ContextStore.
    """

    def __init__(
        self,
        *,
        capture_service: ScreenCaptureService,
        event_bus: BoundedEventBus | None = None,
        cancel_token: CancellationToken | None = None,
        logger: Any = None,
    ) -> None:
        self.event_bus = event_bus
        self.cancel_token = cancel_token
        self.logger = logger
        self.context_store = ContextStore()
        self.window_tracker = WindowTracker(context_store=self.context_store, event_bus=event_bus)
        self.vision_service = ContinuousVisionService(
            capture_service=capture_service,
            context_store=self.context_store,
            event_bus=event_bus,
        )
        self.browser_adapter = BrowserAdapter(context_store=self.context_store, event_bus=event_bus)
        self.telemetry_service = SystemTelemetryService(
            context_store=self.context_store,
            capture_service=capture_service,
        )
        self.android_adapter = AndroidAdapter(context_store=self.context_store)
        self.health = HealthMonitor()
        self._lock = threading.RLock()
        self._running = False
        self._stop_evt = threading.Event()
        self._watchdog_thread: threading.Thread | None = None

    def start_background(self) -> None:
        with self._lock:
            if self._running:
                return
            self._running = True
            self._stop_evt.clear()
            self.health.started_at = time.time()
            self.window_tracker.start()
            self.vision_service.start()
            self.telemetry_service.start()
            self._watchdog_thread = threading.Thread(target=self._watchdog_loop, daemon=True, name="jarvis-perception-watchdog")
            self._watchdog_thread.start()

    def stop(self) -> None:
        with self._lock:
            self._running = False
            self._stop_evt.set()
            wd = self._watchdog_thread
        if wd is not None and wd.is_alive():
            wd.join(timeout=1.5)
        with self._lock:
            self._watchdog_thread = None
        for svc in (self.vision_service, self.telemetry_service, self.window_tracker):
            try:
                svc.stop()
            except Exception as exc:
                self.health.last_error = f"{type(exc).__name__}: {exc}"

    def pause(self) -> dict[str, Any]:
        paused = self.context_store.set_paused(True)
        if self.event_bus is not None:
            try:
                self.event_bus.publish("perception.state", {"paused": True})
            except Exception:
                pass
        return {"ok": True, "paused": paused}

    def resume(self) -> dict[str, Any]:
        paused = self.context_store.set_paused(False)
        for fn in (
            lambda: self.window_tracker.reconcile_once(source="resume"),
            lambda: self.telemetry_service.sample_live_telemetry(),
            lambda: self.vision_service.capture_once(source="resume"),
        ):
            try:
                fn()
            except Exception as exc:
                self.health.last_error = f"{type(exc).__name__}: {exc}"
        if self.event_bus is not None:
            try:
                self.event_bus.publish("perception.state", {"paused": False})
            except Exception:
                pass
        return {"ok": True, "paused": paused}

    def emergency_stop(self) -> dict[str, Any]:
        if self.cancel_token is not None:
            self.cancel_token.cancel()
        res = self.pause()
        self.context_store.record_event("perception.emergency_stop", {"reason": "user_stop"})
        if self.logger is not None:
            self.logger.warning("Parada de emergencia activada en PerceptionSupervisor")
        return {"ok": True, "stopped": True, "paused": res["paused"]}

    def trigger_suspend_recovery(self, reason: str = "suspend_or_clock_jump") -> dict[str, Any]:
        self.health.suspend_recoveries += 1
        self.health.last_recovery_ts = time.time()
        self.context_store.record_event("system.suspend_recovery", {"reason": reason})
        try:
            w = self.window_tracker.reconcile_once(source="suspend_recovery")
        except Exception as exc:
            self.health.last_error = f"{type(exc).__name__}: {exc}"
            w = {}
        try:
            t = self.telemetry_service.sample_live_telemetry()
        except Exception as exc:
            self.health.last_error = f"{type(exc).__name__}: {exc}"
            t = {}
        try:
            v = self.vision_service.capture_once(source="suspend_recovery") if not self.context_store.paused else {"skipped": True}
        except Exception as exc:
            self.health.last_error = f"{type(exc).__name__}: {exc}"
            v = {"ok": False, "error": str(exc)}
        return {"ok": True, "reason": reason, "window": w.get("active_window", {}), "telemetry_ok": bool(t.get("ram")), "vision": v}

    def get_live_context(
        self,
        *,
        refresh_vision: bool = False,
        with_ocr: bool = False,
        include_tabs: bool = False,
    ) -> dict[str, Any]:
        if not self.context_store.paused:
            try:
                self.window_tracker.reconcile_once(source="live_query")
            except Exception as exc:
                self.health.last_error = f"{type(exc).__name__}: {exc}"
            try:
                self.browser_adapter.inspect_context(include_tab_strip=include_tabs)
            except Exception as exc:
                self.health.last_error = f"{type(exc).__name__}: {exc}"
            snap_pre = self.context_store.snapshot()
            tel_age = snap_pre["direct_observations"].get("telemetry_age_seconds")
            if tel_age is None or tel_age > 3.0:
                try:
                    self.telemetry_service.sample_live_telemetry()
                except Exception as exc:
                    self.health.last_error = f"{type(exc).__name__}: {exc}"
            scr = snap_pre["direct_observations"].get("screen") or {}
            if refresh_vision or with_ocr or not scr or scr.get("is_stale"):
                try:
                    self.vision_service.get_fresh_observation(
                        max_age_s=0.0 if (refresh_vision or with_ocr) else 2.0,
                        with_ocr=with_ocr,
                    )
                except Exception as exc:
                    self.health.last_error = f"{type(exc).__name__}: {exc}"

        snap = self.context_store.snapshot()
        snap["human_idle_ms"] = round(human_idle_ms(), 1)
        snap["health"] = self.health_snapshot()
        return snap

    def health_snapshot(self) -> dict[str, Any]:
        return self.health.to_dict(
            running=self._running,
            paused=self.context_store.paused,
            window_tracker=self.window_tracker,
            vision_service=self.vision_service,
            telemetry_service=self.telemetry_service,
        )

    def latency_report(self) -> dict[str, Any]:
        return {
            "focus_detection": self.window_tracker.latency_stats(),
            "screen_capture": self.vision_service.latency_stats(),
            "telemetry_sample": self.telemetry_service.latency_stats(),
        }

    def _watchdog_loop(self) -> None:
        prev_wall = time.time()
        while not self._stop_evt.wait(2.0):
            try:
                now_wall = time.time()
                delta = now_wall - prev_wall
                prev_wall = now_wall
                if delta > 15.0:
                    try:
                        self.trigger_suspend_recovery(f"wall_jump_{round(delta, 1)}s")
                    except Exception as exc:
                        self.health.last_error = f"{type(exc).__name__}: {exc}"
                if self._running and not self.context_store.paused:
                    try:
                        if not (self.vision_service._thread and self.vision_service._thread.is_alive()):
                            self.vision_service.start()
                            self.health.restarts_count += 1
                        if not (self.telemetry_service._thread and self.telemetry_service._thread.is_alive()):
                            self.telemetry_service.start()
                            self.health.restarts_count += 1
                        if not (self.window_tracker._reconcile_thread and self.window_tracker._reconcile_thread.is_alive()):
                            self.window_tracker.start()
                            self.health.restarts_count += 1
                    except Exception as exc:
                        self.health.last_error = f"{type(exc).__name__}: {exc}"
            except Exception as exc:
                self.health.last_error = f"{type(exc).__name__}: {exc}"


def register_perception_tools(
    registry: InMemoryToolRegistry,
    *,
    supervisor: PerceptionSupervisor,
) -> None:
    def get_digital_context_handler(args: dict[str, Any]) -> dict[str, Any]:
        return supervisor.get_live_context(
            refresh_vision=bool(args.get("refresh_vision", False)),
            with_ocr=bool(args.get("with_ocr", False)),
            include_tabs=bool(args.get("include_tabs", False)),
        )

    def verify_context(_args: dict[str, Any], out: Any) -> VerificationResult:
        ok = isinstance(out, dict) and "direct_observations" in out and "inferences" in out
        aw = (out or {}).get("direct_observations", {}).get("active_window", {}) if ok else {}
        return VerificationResult(
            verified=ok,
            strategy="context_store_verified",
            evidence={"paused": (out or {}).get("paused"), "active_title": aw.get("title", "")},
        )

    def get_full_inventory_handler(args: dict[str, Any]) -> dict[str, Any]:
        return supervisor.telemetry_service.collect_full_inventory(
            include_software=bool(args.get("include_software", True)),
            refresh_static=bool(args.get("refresh_static", False)),
        )

    def verify_inventory(_args: dict[str, Any], out: Any) -> VerificationResult:
        ok = isinstance(out, dict) and bool(out.get("ok")) and "windows" in out and "ram" in out
        return VerificationResult(
            verified=ok,
            strategy="system_inventory_verified",
            evidence={"software_count": (out or {}).get("installed_software_count", 0), "disks": len((out or {}).get("disks", []))},
        )

    def control_perception_handler(args: dict[str, Any]) -> dict[str, Any]:
        act = str(args.get("action") or "health").strip().lower()
        if act == "pause":
            return supervisor.pause()
        if act == "resume":
            return supervisor.resume()
        if act == "emergency_stop":
            return supervisor.emergency_stop()
        if act == "health":
            return {"ok": True, **supervisor.health_snapshot()}
        if act == "clear_history":
            cleared = supervisor.context_store.clear_short_term_history()
            return {"ok": True, "cleared_events": cleared}
        if act == "set_announce_changes":
            val = supervisor.context_store.set_announce_changes(bool(args.get("announce", False)))
            return {"ok": True, "announce_changes": val}
        return {"ok": False, "error": f"Acción de percepción no soportada: {act}"}

    def verify_control(_args: dict[str, Any], out: Any) -> VerificationResult:
        ok = isinstance(out, dict) and bool(out.get("ok"))
        return VerificationResult(verified=ok, strategy="perception_control_verified", evidence=out or {})

    def inspect_browser_handler(args: dict[str, Any]) -> dict[str, Any]:
        act = str(args.get("action") or "status").strip().lower()
        if act == "list_profiles":
            return {"ok": True, **supervisor.browser_adapter.list_profiles()}
        if act == "open_profile":
            return supervisor.browser_adapter.open_profile(
                url=str(args.get("url") or "https://www.google.com"),
                browser=str(args.get("browser") or "chrome"),
                profile_hint=str(args.get("profile_hint") or ""),
            )
        return supervisor.browser_adapter.inspect_context(include_tab_strip=bool(args.get("include_tab_strip", True)))

    def verify_browser(_args: dict[str, Any], out: Any) -> VerificationResult:
        ok = isinstance(out, dict) and (bool(out.get("ok")) or "chrome" in out)
        return VerificationResult(
            verified=ok,
            strategy="browser_adapter_verified",
            evidence={"active_tab": (out or {}).get("active_tab", ""), "injection_detected": (out or {}).get("injection_detected", False)},
        )

    def clipboard_handler(args: dict[str, Any]) -> dict[str, Any]:
        return manage_clipboard(action=str(args.get("action") or "read"), text=str(args.get("text") or ""))

    def verify_clipboard(_args: dict[str, Any], out: Any) -> VerificationResult:
        ok = isinstance(out, dict) and bool(out.get("ok"))
        return VerificationResult(verified=ok, strategy="win32_clipboard_verified", evidence={"action": (out or {}).get("action")})

    def android_handler(args: dict[str, Any]) -> dict[str, Any]:
        act = str(args.get("action") or "list_devices").strip().lower()
        serial = str(args.get("serial") or "").strip() or None
        if act == "list_devices":
            return supervisor.android_adapter.list_devices()
        if act == "status":
            return supervisor.android_adapter.get_device_context(serial=serial)
        try:
            coord_x = int(args.get("x") or 0)
            coord_y = int(args.get("y") or 0)
        except (TypeError, ValueError):
            return {"ok": False, "error": "Coordenadas x/y inválidas para interacción Android."}
        return supervisor.android_adapter.interact(
            action=act,
            serial=serial,
            x=coord_x,
            y=coord_y,
            text=str(args.get("text") or ""),
            keyevent=str(args.get("keyevent") or ""),
            package_or_apk=str(args.get("package_or_apk") or ""),
        )

    def verify_android(_args: dict[str, Any], out: Any) -> VerificationResult:
        ok = isinstance(out, dict) and ("adb_available" in out or "ok" in out)
        return VerificationResult(
            verified=ok,
            strategy="android_adb_checked",
            evidence={"ok": (out or {}).get("ok"), "adb_available": (out or {}).get("adb_available")},
        )

    registry.register(
        ToolSpec(
            name="get_digital_context",
            description="Consulta en tiempo real la ventana activa, ventanas abiertas, navegador, pestaña, pantalla fresca (con OCR opcional), hardware y estado desconocido/no disponible.",
            risk_level=RiskLevel.R0,
            verification_strategy="context_store_verified",
            parameters_schema={"refresh_vision": "boolean", "with_ocr": "boolean", "include_tabs": "boolean"},
        ),
        get_digital_context_handler,
        verify_context,
        untrusted_output=True,
    )
    registry.register(
        ToolSpec(
            name="get_full_system_inventory",
            description="Inventario real completo del PC: Windows, CPU, GPU/VRAM, RAM, discos, pantallas, adaptadores de red, procesos, batería/sensores y software instalado.",
            risk_level=RiskLevel.R0,
            verification_strategy="system_inventory_verified",
            parameters_schema={"include_software": "boolean", "refresh_static": "boolean"},
        ),
        get_full_inventory_handler,
        verify_inventory,
    )
    registry.register(
        ToolSpec(
            name="control_perception_service",
            description="Controla el servicio de percepción continua (`pause`, `resume`, `emergency_stop`, `health`, `clear_history`, `set_announce_changes`).",
            risk_level=RiskLevel.R1,
            side_effects=["perception_state"],
            reversible=True,
            verification_strategy="perception_control_verified",
            parameters_schema={"action": "string", "announce": "boolean"},
        ),
        control_perception_handler,
        verify_control,
    )
    registry.register(
        ToolSpec(
            name="inspect_browser_context",
            description="Inspecciona Chrome/Edge (`status`, `list_profiles`, `open_profile`) sin extraer contraseñas ni cookies y protegiendo contra inyección.",
            risk_level=RiskLevel.R0,
            verification_strategy="browser_adapter_verified",
            parameters_schema={"action": "string", "browser": "string", "profile_hint": "string", "url": "string", "include_tab_strip": "boolean"},
        ),
        inspect_browser_handler,
        verify_browser,
        untrusted_output=True,
    )
    registry.register(
        ToolSpec(
            name="manage_clipboard",
            description="Lee o escribe en el portapapeles de Windows (`read`, `write`) redactando secretos en auditoría.",
            risk_level=RiskLevel.R1,
            side_effects=["clipboard"],
            reversible=True,
            verification_strategy="win32_clipboard_verified",
            parameters_schema={"action": "string", "text": "string"},
        ),
        clipboard_handler,
        verify_clipboard,
        untrusted_output=True,
    )
    registry.register(
        ToolSpec(
            name="android_device_control",
            description="Observa e interactúa con dispositivos/emuladores Android por ADB (`list_devices`, `status`, `tap`, `text`, `keyevent`, `launch_app`; `install_apk` exige R2).",
            risk_level=RiskLevel.R1,
            side_effects=["android_adb"],
            reversible=True,
            verification_strategy="android_adb_checked",
            parameters_schema={"action": "string", "serial": "string", "x": "integer", "y": "integer", "text": "string", "keyevent": "string", "package_or_apk": "string"},
        ),
        android_handler,
        verify_android,
    )
