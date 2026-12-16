from __future__ import annotations

import inspect
import math
import random
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Any, Callable

from jarvis.core.contracts import DataSensitivity
from jarvis.core.interfaces import LLMProvider

_TRANSIENT_STATUS_CODES = frozenset({408, 429, 500, 502, 503, 504, 529})
_TRANSIENT_ERROR_MARKERS = (
    "429",
    "503",
    "502",
    "504",
    "408",
    "529",
    "high demand",
    "alta demanda",
    "overloaded",
    "unavailable",
    "service unavailable",
    "rate limit",
    "rate_limit",
    "too many requests",
    "resource_exhausted",
    "quota exceeded",
    "temporarily",
    "timeout",
    "timed out",
    "connecttimeout",
    "readtimeout",
    "connectionerror",
    "remotedisconnected",
    "try again",
)
_PERMANENT_STATUS_CODES = frozenset({400, 401, 403, 404, 422})


def is_transient_provider_error(result: dict[str, Any]) -> bool:
    """Identifies retryable transient failures (429/503/high demand/network timeouts)."""
    raw_code = result.get("status_code")
    if isinstance(raw_code, int):
        if raw_code in _TRANSIENT_STATUS_CODES:
            return True
        if raw_code in _PERMANENT_STATUS_CODES:
            return False
    if result.get("transient") is True:
        return True
    err_low = str(result.get("error") or "").strip().lower()
    if not err_low:
        return False
    return any(marker in err_low for marker in _TRANSIENT_ERROR_MARKERS)


def _percentile_ms(samples: list[float], pct: float) -> float:
    if not samples:
        return 0.0
    ordered = sorted(samples)
    idx = min(len(ordered) - 1, max(0, math.ceil((pct / 100.0) * len(ordered)) - 1))
    return round(ordered[idx], 2)


@dataclass
class CircuitState:
    failures: int = 0
    opened_until: float = 0.0
    state: str = "closed"  # closed | open | half_open
    total_calls: int = 0
    total_successes: int = 0
    total_failures: int = 0
    transient_failures: int = 0
    retries: int = 0
    last_latency_ms: float = 0.0
    last_error: str = ""
    latencies_ms: deque[float] = field(default_factory=lambda: deque(maxlen=120))


class ModelRouter:
    """
    Policy-aware model router with sensitivity isolation, circuit breakers, bounded
    exponential jittered backoff for transient errors (429/503/high demand), and latency telemetry.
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
        metrics: Any = None,
        base_backoff_s: float = 0.05,
        max_backoff_s: float = 1.5,
        sleep_fn: Callable[[float], None] | None = None,
    ) -> None:
        self.providers = providers
        self.priority = priority
        self.offline_only = offline_only
        self.allow_cloud_for_private = allow_cloud_for_private
        self.failure_threshold = max(1, int(failure_threshold))
        self.cooldown_seconds = max(0.1, float(cooldown_seconds))
        self.governor = governor
        self.metrics = metrics
        self.base_backoff_s = max(0.005, float(base_backoff_s))
        self.max_backoff_s = max(self.base_backoff_s, float(max_backoff_s))
        self._sleep = sleep_fn or time.sleep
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

    def _record_success(self, name: str, *, latency_ms: float = 0.0) -> None:
        lat = max(0.0, float(latency_ms))
        with self._lock:
            st = self._circuits.setdefault(name, CircuitState())
            st.failures = 0
            st.opened_until = 0.0
            st.state = "closed"
            st.total_calls += 1
            st.total_successes += 1
            st.last_latency_ms = round(lat, 2)
            st.last_error = ""
            st.latencies_ms.append(lat)
        if self.metrics is not None:
            try:
                self.metrics.record_latency(f"router.{name}", lat)
                self.metrics.incr(f"router.{name}.ok")
            except Exception:
                pass

    def _record_failure(
        self,
        name: str,
        *,
        latency_ms: float = 0.0,
        error: str = "",
        transient: bool = False,
    ) -> None:
        lat = max(0.0, float(latency_ms))
        with self._lock:
            st = self._circuits.setdefault(name, CircuitState())
            st.failures += 1
            st.total_calls += 1
            st.total_failures += 1
            if transient:
                st.transient_failures += 1
            st.last_latency_ms = round(lat, 2)
            st.last_error = str(error or "")[:200]
            st.latencies_ms.append(lat)
            if st.state == "half_open" or st.failures >= self.failure_threshold:
                st.state = "open"
                st.opened_until = time.monotonic() + self.cooldown_seconds
        if self.metrics is not None:
            try:
                self.metrics.record_latency(f"router.{name}", lat)
                self.metrics.incr(f"router.{name}.error")
                if transient:
                    self.metrics.incr(f"router.{name}.transient_error")
            except Exception:
                pass

    def _record_retry(self, name: str) -> None:
        with self._lock:
            st = self._circuits.setdefault(name, CircuitState())
            st.retries += 1
        if self.metrics is not None:
            try:
                self.metrics.incr(f"router.{name}.retry")
            except Exception:
                pass

    def _compute_backoff_seconds(self, attempt: int, result: dict[str, Any]) -> float:
        exp_delay = min(self.max_backoff_s, self.base_backoff_s * (2 ** max(0, int(attempt))))
        retry_after = result.get("retry_after_s")
        if isinstance(retry_after, (int, float)) and retry_after > 0:
            exp_delay = min(self.max_backoff_s, max(exp_delay, float(retry_after)))
        jitter_cap = min(0.06, self.base_backoff_s + 0.05)
        jitter = random.uniform(min(0.01, jitter_cap * 0.25), jitter_cap)
        return min(self.max_backoff_s, exp_delay + jitter)

    def circuit_status(self) -> dict[str, dict[str, Any]]:
        with self._lock:
            return {
                k: {
                    "state": v.state,
                    "failures": v.failures,
                    "available": self.providers[k].is_available() if k in self.providers else False,
                    "kind": self.providers[k].kind if k in self.providers else "unknown",
                    "total_calls": v.total_calls,
                    "transient_failures": v.transient_failures,
                    "retries": v.retries,
                    "last_latency_ms": v.last_latency_ms,
                    "last_error": v.last_error,
                }
                for k, v in self._circuits.items()
            }

    def telemetry_snapshot(self) -> dict[str, dict[str, Any]]:
        """Returns per-provider latency percentiles (p50/p95/avg) and resilience counters."""
        with self._lock:
            out: dict[str, dict[str, Any]] = {}
            for name, st in self._circuits.items():
                samples = list(st.latencies_ms)
                avg_ms = round(sum(samples) / len(samples), 2) if samples else 0.0
                out[name] = {
                    "state": st.state,
                    "calls": st.total_calls,
                    "successes": st.total_successes,
                    "failures": st.total_failures,
                    "transient_failures": st.transient_failures,
                    "retries": st.retries,
                    "last_latency_ms": st.last_latency_ms,
                    "avg_latency_ms": avg_ms,
                    "p50_ms": _percentile_ms(samples, 50.0),
                    "p95_ms": _percentile_ms(samples, 95.0),
                    "last_error": st.last_error,
                }
            return out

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

    def _invoke_provider(
        self,
        prov: LLMProvider,
        prompt: str,
        *,
        system: str,
        json_schema: dict[str, Any] | None,
        enable_web_search: bool,
        timeout_s: float | None = None,
    ) -> tuple[dict[str, Any], float]:
        t0 = time.perf_counter()
        try:
            gen_kwargs: dict[str, Any] = {"system": system, "json_schema": json_schema}
            if enable_web_search and bool(getattr(prov, "supports_web_search", False)):
                gen_kwargs["enable_web_search"] = True
            if timeout_s is not None:
                try:
                    sig = inspect.signature(prov.generate)
                    if "timeout_s" in sig.parameters or any(
                        p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
                    ):
                        gen_kwargs["timeout_s"] = float(timeout_s)
                except (TypeError, ValueError):
                    pass
            res = prov.generate(prompt, **gen_kwargs)
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            if not isinstance(res, dict):
                return {"ok": False, "error": "Respuesta inválida del proveedor", "transient": False}, elapsed_ms
            return res, elapsed_ms
        except Exception as exc:
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            is_net_transient = isinstance(exc, (TimeoutError, ConnectionError, OSError))
            return {
                "ok": False,
                "error": f"{type(exc).__name__}: {exc}",
                "transient": is_net_transient,
            }, elapsed_ms

    def route_and_generate(
        self,
        prompt: str,
        *,
        sensitivity: DataSensitivity = DataSensitivity.WORKSPACE,
        system: str = "",
        json_schema: dict[str, Any] | None = None,
        max_retries_per_provider: int = 2,
        enable_web_search: bool = False,
        timeout_s: float | None = None,
    ) -> dict[str, Any]:
        t_route0 = time.perf_counter()
        candidates = self._eligible_candidates(sensitivity)
        errors: list[str] = []
        retries_performed = 0

        for name in candidates:
            prov = self.providers[name]
            attempts = 1 if prov.kind == "local" else max(1, int(max_retries_per_provider))
            for attempt in range(attempts):
                res, elapsed_ms = self._invoke_provider(
                    prov,
                    prompt,
                    system=system,
                    json_schema=json_schema,
                    enable_web_search=enable_web_search,
                    timeout_s=timeout_s,
                )
                if res.get("ok"):
                    self._record_success(name, latency_ms=elapsed_ms)
                    if "latency_ms" not in res:
                        res = {**res, "latency_ms": round(elapsed_ms, 2)}
                    if self.governor is not None:
                        try:
                            self.governor.record_api_usage(
                                provider=name,
                                input_chars=len(prompt) + len(system),
                                output_chars=len(str(res.get("text") or "")),
                            )
                        except Exception:
                            pass
                    if self.metrics is not None:
                        try:
                            self.metrics.record_latency(
                                "router.total", (time.perf_counter() - t_route0) * 1000.0
                            )
                        except Exception:
                            pass
                    return res

                err_msg = str(res.get("error") or "unknown")
                transient = is_transient_provider_error(res)
                errors.append(f"{name}: {err_msg}")
                self._record_failure(name, latency_ms=elapsed_ms, error=err_msg, transient=transient)

                can_retry = (
                    transient
                    and attempt + 1 < attempts
                    and not self._is_circuit_open(name)
                )
                if can_retry:
                    retries_performed += 1
                    self._record_retry(name)
                    self._sleep(self._compute_backoff_seconds(attempt, res))
                else:
                    break

        total_ms = round((time.perf_counter() - t_route0) * 1000.0, 2)
        if self.metrics is not None:
            try:
                self.metrics.record_latency("router.total", total_ms)
                self.metrics.incr("router.exhausted")
            except Exception:
                pass
        return {
            "ok": False,
            "error": "Ningún proveedor disponible",
            "details": errors,
            "retries": retries_performed,
            "latency_ms": total_ms,
        }
