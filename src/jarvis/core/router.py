from __future__ import annotations

import random
import threading
import time
from dataclasses import dataclass
from typing import Any

from jarvis.core.contracts import DataSensitivity
from jarvis.core.interfaces import LLMProvider


@dataclass
class CircuitState:
    failures: int = 0
    opened_until: float = 0.0
    state: str = "closed"  # closed | open | half_open


class ModelRouter:
    """
    Policy-aware model router with sensitivity isolation, circuit breakers, and jittered backoff.
    - Never sends `DataSensitivity.PRIVATE` data to cloud providers unless explicitly allowed.
    - Automatically degrades to local/offline providers on outage, rate limits, or offline mode.
    """

    def __init__(
        self,
        providers: dict[str, LLMProvider],
        *,
        priority: list[str],
        offline_only: bool = False,
        allow_cloud_for_private: bool = False,
        failure_threshold: int = 3,
        cooldown_seconds: float = 30.0,
        governor: Any = None,
    ) -> None:
        self.providers = providers
        self.priority = priority
        self.offline_only = offline_only
        self.allow_cloud_for_private = allow_cloud_for_private
        self.failure_threshold = failure_threshold
        self.cooldown_seconds = cooldown_seconds
        self.governor = governor
        self._lock = threading.Lock()
        self._circuits: dict[str, CircuitState] = {name: CircuitState() for name in providers}

    def _is_circuit_open(self, name: str) -> bool:
        with self._lock:
            st = self._circuits.setdefault(name, CircuitState())
            if st.state == "open":
                if time.monotonic() >= st.opened_until:
                    st.state = "half_open"
                    return False
                return True
            return False

    def _record_success(self, name: str) -> None:
        with self._lock:
            st = self._circuits.setdefault(name, CircuitState())
            st.failures = 0
            st.opened_until = 0.0
            st.state = "closed"

    def _record_failure(self, name: str) -> None:
        with self._lock:
            st = self._circuits.setdefault(name, CircuitState())
            st.failures += 1
            if st.failures >= self.failure_threshold:
                st.state = "open"
                st.opened_until = time.monotonic() + self.cooldown_seconds

    def circuit_status(self) -> dict[str, dict[str, Any]]:
        with self._lock:
            return {
                k: {
                    "state": v.state,
                    "failures": v.failures,
                    "available": self.providers[k].is_available() if k in self.providers else False,
                    "kind": self.providers[k].kind if k in self.providers else "unknown",
                }
                for k, v in self._circuits.items()
            }

    def _eligible_candidates(self, sensitivity: DataSensitivity) -> list[str]:
        out: list[str] = []
        for name in self.priority:
            prov = self.providers.get(name)
            if not prov or not prov.is_available():
                continue
            if self.offline_only and prov.kind != "local":
                continue
            if sensitivity == DataSensitivity.PRIVATE and prov.kind in ("cloud", "hybrid_cli") and not self.allow_cloud_for_private:
                continue
            if self.governor is not None and prov.kind in ("cloud", "hybrid_cli") and self.governor.is_budget_exceeded():
                continue
            if self._is_circuit_open(name):
                continue
            out.append(name)

        # Ensure local_offline is always last-resort fallback if registered
        if "local_offline" in self.providers and "local_offline" not in out:
            if self.providers["local_offline"].is_available():
                out.append("local_offline")
        return out

    def route_and_generate(
        self,
        prompt: str,
        *,
        sensitivity: DataSensitivity = DataSensitivity.WORKSPACE,
        system: str = "",
        json_schema: dict[str, Any] | None = None,
        max_retries_per_provider: int = 2,
        enable_web_search: bool = False,
    ) -> dict[str, Any]:
        candidates = self._eligible_candidates(sensitivity)
        errors: list[str] = []

        for name in candidates:
            prov = self.providers[name]
            attempts = 1 if prov.kind == "local" else max_retries_per_provider
            for attempt in range(attempts):
                if enable_web_search and bool(getattr(prov, "supports_web_search", False)):
                    res = prov.generate(prompt, system=system, json_schema=json_schema, enable_web_search=True)
                else:
                    res = prov.generate(prompt, system=system, json_schema=json_schema)
                if res.get("ok"):
                    self._record_success(name)
                    if self.governor is not None:
                        try:
                            self.governor.record_api_usage(
                                provider=name,
                                input_chars=len(prompt) + len(system),
                                output_chars=len(str(res.get("text") or "")),
                            )
                        except Exception:
                            pass
                    return res
                errors.append(f"{name}: {res.get('error', 'unknown')}")
                self._record_failure(name)
                if attempt + 1 < attempts and not self._is_circuit_open(name):
                    # Short jittered backoff
                    time.sleep(0.05 + random.uniform(0.01, 0.06))
                else:
                    break

        return {"ok": False, "error": "Ningún proveedor disponible", "details": errors}
