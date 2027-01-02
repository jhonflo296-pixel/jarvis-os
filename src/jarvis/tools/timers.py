from __future__ import annotations

import math
import threading
import time
from typing import Any
from uuid import uuid4

from jarvis.core.contracts import RiskLevel, ToolSpec, VerificationResult
from jarvis.tools.registry import InMemoryToolRegistry

MAX_TIMER_SECONDS: float = 86400.0


class NonBlockingTimerManager:
    """Lightweight daemon threading.Timer manager that never blocks the caller thread."""

    def __init__(self, *, event_bus: Any = None, max_seconds: float = MAX_TIMER_SECONDS) -> None:
        self._event_bus = event_bus
        self._max_seconds = float(max_seconds)
        self._lock = threading.Lock()
        self._entries: dict[str, dict[str, Any]] = {}

    def start(self, seconds: Any, label: str = "Temporizador", note: str = "") -> dict[str, Any]:
        try:
            dur = float(seconds)
        except (TypeError, ValueError):
            return {"ok": False, "error": "La duración 'seconds' debe ser un número válido."}
        if not math.isfinite(dur) or dur <= 0.0:
            return {"ok": False, "error": "La duración 'seconds' debe ser mayor que 0."}
        if dur > self._max_seconds:
            return {
                "ok": False,
                "error": f"La duración máxima permitida es {int(self._max_seconds)} segundos.",
            }

        clean_label = str(label or "Temporizador").strip() or "Temporizador"
        clean_note = str(note or "").strip()
        timer_id = f"tmr_{uuid4().hex[:10]}"
        now_wall = time.time()
        now_mono = time.monotonic()
        ends_wall = now_wall + dur
        ends_mono = now_mono + dur

        def _on_fire() -> None:
            fired_at = time.time()
            with self._lock:
                entry = self._entries.get(timer_id)
                if entry is None or entry.get("status") != "active":
                    return
                entry["status"] = "fired"
                self._entries.pop(timer_id, None)
            if self._event_bus is not None:
                try:
                    self._event_bus.publish(
                        "agent.timer_done",
                        {
                            "timer_id": timer_id,
                            "label": clean_label,
                            "note": clean_note,
                            "seconds": dur,
                            "started_at": now_wall,
                            "fired_at": fired_at,
                        },
                    )
                except Exception:
                    pass

        timer = threading.Timer(dur, _on_fire)
        timer.daemon = True
        timer.name = f"nova-timer-{timer_id}"

        entry = {
            "timer_id": timer_id,
            "label": clean_label,
            "note": clean_note,
            "seconds": dur,
            "started_at": now_wall,
            "ends_at": ends_wall,
            "ends_mono": ends_mono,
            "status": "active",
            "timer": timer,
        }
        with self._lock:
            self._entries[timer_id] = entry
        timer.start()

        return {
            "ok": True,
            "timer_id": timer_id,
            "label": clean_label,
            "note": clean_note,
            "seconds": dur,
            "started_at": now_wall,
            "ends_at": ends_wall,
            "status": "active",
        }

    def list_active(self) -> dict[str, Any]:
        now_mono = time.monotonic()
        with self._lock:
            active_entries = [e for e in self._entries.values() if e.get("status") == "active"]
            active_entries.sort(key=lambda e: float(e["ends_mono"]))
            items = [
                {
                    "timer_id": e["timer_id"],
                    "label": e["label"],
                    "note": e["note"],
                    "seconds": e["seconds"],
                    "started_at": e["started_at"],
                    "ends_at": e["ends_at"],
                    "remaining_s": max(0.0, round(float(e["ends_mono"]) - now_mono, 3)),
                    "status": "active",
                }
                for e in active_entries
            ]
        return {"ok": True, "count": len(items), "timers": items}

    def cancel(self, timer_id: str) -> dict[str, Any]:
        tid = str(timer_id or "").strip()
        if not tid:
            return {"ok": False, "cancelled": False, "error": "Debes indicar 'timer_id'."}
        with self._lock:
            entry = self._entries.get(tid)
            if entry is None or entry.get("status") != "active":
                return {
                    "ok": False,
                    "timer_id": tid,
                    "cancelled": False,
                    "error": f"Temporizador no activo o inexistente: {tid}",
                }
            entry["status"] = "cancelled"
            timer = entry.get("timer")
            label = entry.get("label", "")
            self._entries.pop(tid, None)
        if timer is not None:
            timer.cancel()
        return {
            "ok": True,
            "timer_id": tid,
            "label": label,
            "cancelled": True,
            "status": "cancelled",
        }

    def cancel_all(self) -> int:
        with self._lock:
            timers = []
            for entry in self._entries.values():
                if entry.get("status") == "active":
                    entry["status"] = "cancelled"
                    t = entry.get("timer")
                    if t is not None:
                        timers.append(t)
            self._entries.clear()
        for t in timers:
            t.cancel()
        return len(timers)


def register_timer_tools(
    registry: InMemoryToolRegistry,
    *,
    event_bus: Any = None,
) -> NonBlockingTimerManager:
    """Register non-blocking background timer tools emitting 'agent.timer_done' on event_bus."""
    manager = NonBlockingTimerManager(event_bus=event_bus)

    def start_nonblocking_timer(args: dict[str, Any]) -> dict[str, Any]:
        return manager.start(
            args.get("seconds"),
            label=str(args.get("label") or "Temporizador"),
            note=str(args.get("note") or ""),
        )

    def verify_start_timer(_args: dict[str, Any], out: Any) -> VerificationResult:
        ok = isinstance(out, dict) and bool(out.get("ok")) and bool(out.get("timer_id"))
        return VerificationResult(
            verified=ok,
            strategy="timer_scheduled",
            evidence={"timer_id": (out or {}).get("timer_id"), "seconds": (out or {}).get("seconds")},
            message="" if ok else str((out or {}).get("error") or "No se pudo iniciar el temporizador."),
        )

    def list_timers(_args: dict[str, Any]) -> dict[str, Any]:
        return manager.list_active()

    def verify_list_timers(_args: dict[str, Any], out: Any) -> VerificationResult:
        ok = isinstance(out, dict) and bool(out.get("ok")) and isinstance(out.get("timers"), list)
        return VerificationResult(
            verified=ok,
            strategy="timer_registry",
            evidence={"count": (out or {}).get("count", 0)},
        )

    def cancel_timer(args: dict[str, Any]) -> dict[str, Any]:
        return manager.cancel(str(args.get("timer_id") or ""))

    def verify_cancel_timer(_args: dict[str, Any], out: Any) -> VerificationResult:
        ok = isinstance(out, dict) and bool(out.get("ok")) and bool(out.get("cancelled"))
        return VerificationResult(
            verified=ok,
            strategy="timer_cancelled",
            evidence={"timer_id": (out or {}).get("timer_id")},
            message="" if ok else str((out or {}).get("error") or "No se pudo cancelar el temporizador."),
        )

    registry.register(
        ToolSpec(
            name="start_nonblocking_timer",
            description="Inicia un temporizador en segundo plano sin bloquear la escucha ni el hilo actual; publica 'agent.timer_done' al finalizar (máximo 86400s).",
            risk_level=RiskLevel.R1,
            side_effects=["background_timer"],
            reversible=True,
            verification_strategy="timer_scheduled",
            parameters_schema={"seconds": "number", "label": "string", "note": "string"},
        ),
        start_nonblocking_timer,
        verify_start_timer,
    )
    registry.register(
        ToolSpec(
            name="list_timers",
            description="Lista los temporizadores activos en segundo plano con su tiempo restante.",
            risk_level=RiskLevel.R0,
            verification_strategy="timer_registry",
            parameters_schema={},
        ),
        list_timers,
        verify_list_timers,
    )
    registry.register(
        ToolSpec(
            name="cancel_timer",
            description="Cancela un temporizador activo en segundo plano por su timer_id.",
            risk_level=RiskLevel.R1,
            side_effects=["background_timer"],
            reversible=False,
            verification_strategy="timer_cancelled",
            parameters_schema={"timer_id": "string"},
        ),
        cancel_timer,
        verify_cancel_timer,
    )
    return manager
