from __future__ import annotations

import base64
import inspect
import logging
import math
import random
import re
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from jarvis.core.contracts import DataSensitivity
from jarvis.core.interfaces import LLMProvider

_LOGGER = logging.getLogger(__name__)
_SECRET_REDACT_RE = re.compile(
    r"(?:AIza[0-9A-Za-z_\-]{12,}|sk-[0-9A-Za-z_\-]{12,}|Bearer\s+[0-9A-Za-z._\-]{8,}|x-goog-api-key[\"'\s:=]+[^\s\"',}]+)",
    re.IGNORECASE,
)


def _redact_diag_text(text: Any, max_len: int = 180) -> str:
    clean = re.sub(r"\s+", " ", str(text or "")).strip()
    if not clean:
        return ""
    clean = _SECRET_REDACT_RE.sub("[REDACTED]", clean)
    return clean[:max_len]


def _extract_http_error_detail(resp: Any) -> str:
    detail = ""
    try:
        body = resp.json()
        if isinstance(body, dict):
            err = body.get("error")
            if isinstance(err, dict):
                parts = [str(err.get("status") or "").strip(), str(err.get("message") or "").strip()]
                detail = " ".join(p for p in parts if p)
            elif isinstance(err, str):
                detail = err
            else:
                detail = str(body.get("message") or body.get("detail") or "")
    except Exception:
        pass
    if not detail:
        try:
            detail = str(getattr(resp, "text", "") or "")
        except Exception:
            detail = ""
    return _redact_diag_text(detail, max_len=180)


def _extract_gemini_interactions_text(data: Any) -> str:
    """Extracts assistant text from Gemini Interactions (`outputs`, `steps`) or `candidates` schemas."""
    if not isinstance(data, dict):
        return ""

    def _collect_parts(parts: Any, acc: list[str]) -> None:
        if isinstance(parts, str):
            if parts.strip():
                acc.append(parts)
            return
        if not isinstance(parts, list):
            return
        for part in parts:
            if isinstance(part, str):
                if part.strip():
                    acc.append(part)
                continue
            if not isinstance(part, dict):
                continue
            ptype = str(part.get("type") or "").strip().lower()
            if part.get("thought") is True or ptype in ("thought", "thinking", "reasoning"):
                continue
            txt = part.get("text")
            if isinstance(txt, str) and txt:
                acc.append(txt)
            elif "content" in part:
                _collect_parts(part.get("content"), acc)

    chunks: list[str] = []
    # 1) Standard Gemini Interactions API schema: `outputs`
    for out_item in data.get("outputs") or []:
        if isinstance(out_item, str):
            if out_item.strip():
                chunks.append(out_item)
            continue
        if not isinstance(out_item, dict):
            continue
        otype = str(out_item.get("type") or "").strip().lower()
        if out_item.get("thought") is True or otype in ("thought", "thinking", "reasoning"):
            continue
        if isinstance(out_item.get("text"), str) and out_item["text"] and otype in ("", "text", "output_text", "model_output", "message"):
            chunks.append(out_item["text"])
        if "content" in out_item:
            _collect_parts(out_item.get("content"), chunks)
        if "parts" in out_item:
            _collect_parts(out_item.get("parts"), chunks)
    joined = "".join(chunks).strip()
    if joined:
        return joined

    # 2) Legacy Interactions `steps` schema
    for step in data.get("steps") or []:
        if not isinstance(step, dict) or step.get("type") != "model_output":
            continue
        if isinstance(step.get("text"), str) and step["text"]:
            chunks.append(step["text"])
        _collect_parts(step.get("content"), chunks)
    joined = "".join(chunks).strip()
    if joined:
        return joined

    # 3) Standard Gemini `candidates` schema
    for cand in data.get("candidates") or []:
        if not isinstance(cand, dict):
            continue
        content = cand.get("content")
        if isinstance(content, dict):
            _collect_parts(content.get("parts"), chunks)
        elif isinstance(content, list):
            _collect_parts(content, chunks)
    joined = "".join(chunks).strip()
    if joined:
        return joined

    # 4) Top-level direct text fallback
    for key in ("output_text", "text"):
        val = data.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return ""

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


def _detect_image_mime(raw: bytes, fallback: str = "image/jpeg") -> str:
    if raw.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if raw.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if len(raw) >= 12 and raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
        return "image/webp"
    clean = str(fallback or "").strip().lower()
    return clean if clean.startswith("image/") else "image/jpeg"


def _extract_image_payload(
    *,
    image_bytes: bytes | None = None,
    image_b64: str | None = None,
    image_path: str | Path | None = None,
    mime_type: str = "image/jpeg",
    max_bytes: int = 6 * 1024 * 1024,
) -> tuple[bytes, str, str] | None:
    """Validates and normalizes a screen screenshot into `(raw_bytes, b64_str, mime_type)`."""
    if isinstance(image_bytes, (bytes, bytearray)) and 0 < len(image_bytes) <= max_bytes:
        raw = bytes(image_bytes)
        mime = _detect_image_mime(raw, mime_type)
        return raw, base64.b64encode(raw).decode("ascii"), mime

    if isinstance(image_b64, str) and image_b64.strip():
        clean_b64 = image_b64.strip()
        eff_mime = str(mime_type or "image/jpeg")
        if clean_b64.startswith("data:") and "," in clean_b64:
            header, clean_b64 = clean_b64.split(",", 1)
            if ";" in header:
                eff_mime = header[5:].split(";", 1)[0].strip() or eff_mime
        if len(clean_b64) <= int(max_bytes * 1.4):
            try:
                raw = base64.b64decode(clean_b64, validate=False)
                if 0 < len(raw) <= max_bytes:
                    mime = _detect_image_mime(raw, eff_mime)
                    return raw, base64.b64encode(raw).decode("ascii"), mime
            except Exception:
                return None

    if image_path:
        try:
            p = Path(image_path)
            if p.is_file() and 0 < p.stat().st_size <= max_bytes:
                raw = p.read_bytes()
                ext_mime = {
                    ".png": "image/png",
                    ".jpg": "image/jpeg",
                    ".jpeg": "image/jpeg",
                    ".webp": "image/webp",
                }.get(p.suffix.lower(), mime_type)
                mime = _detect_image_mime(raw, ext_mime)
                return raw, base64.b64encode(raw).decode("ascii"), mime
        except OSError:
            return None
    return None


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
        decision_provider: Any = None,
        tier_routing: dict[str, dict[str, Any]] | None = None,
        screen_consent: Any = None,
        screen_permission_check: Callable[[], bool] | None = None,
    ) -> None:
        self.providers = providers
        self.priority = priority
        self.offline_only = offline_only
        self.allow_cloud_for_private = allow_cloud_for_private
        self.screen_consent = screen_consent
        self._screen_permission_check = screen_permission_check
        self.failure_threshold = max(1, int(failure_threshold))
        self.cooldown_seconds = max(0.1, float(cooldown_seconds))
        self.governor = governor
        self.metrics = metrics
        self.base_backoff_s = max(0.005, float(base_backoff_s))
        self.max_backoff_s = max(self.base_backoff_s, float(max_backoff_s))
        self._sleep = sleep_fn or time.sleep
        self.decision_provider = decision_provider
        self.tier_routing: dict[str, dict[str, Any]] = dict(tier_routing or {})
        self._lock = threading.Lock()
        self._circuits: dict[str, CircuitState] = {name: CircuitState() for name in providers}
        self._gen_sig_cache: dict[tuple[type, Any], tuple[bool, frozenset[str]]] = {}
        self._stream_sig_cache: dict[tuple[type, Any], tuple[bool, frozenset[str]]] = {}
        if decision_provider is not None:
            self._circuits.setdefault(getattr(decision_provider, "name", "gemini_decision"), CircuitState())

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

    def circuit_status_fast(self) -> dict[str, dict[str, Any]]:
        """Non-blocking circuit snapshot without live TCP/socket availability probes."""
        with self._lock:
            return {
                k: {
                    "state": v.state,
                    "failures": v.failures,
                    "available": "comprobando…",
                    "kind": self.providers[k].kind if k in self.providers else "unknown",
                    "total_calls": v.total_calls,
                    "transient_failures": v.transient_failures,
                    "retries": v.retries,
                    "last_latency_ms": v.last_latency_ms,
                    "last_error": v.last_error,
                }
                for k, v in self._circuits.items()
            }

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

    def _eligible_candidates(
        self,
        sensitivity: DataSensitivity,
        *,
        task_tier: str | None = None,
        exclude_providers: set[str] | None = None,
    ) -> list[str]:
        tier_cfg = self.tier_routing.get(task_tier, {}) if task_tier else {}
        base_order = list(tier_cfg.get("priority") or self.priority)
        for p in self.priority:
            if p not in base_order:
                base_order.append(p)

        out: list[str] = []
        deferred: list[str] = []
        excluded = set(exclude_providers or ())
        for name in base_order:
            prov = self.providers.get(name)
            if not prov:
                continue
            is_local = prov.kind == "local"
            if self.offline_only and not is_local:
                continue
            if sensitivity == DataSensitivity.PRIVATE and not is_local and not self.allow_cloud_for_private:
                continue
            if self.governor is not None and not is_local and self.governor.is_budget_exceeded():
                continue
            if not prov.is_available():
                continue
            if self._is_circuit_open(name):
                continue
            if name in excluded:
                deferred.append(name)
            else:
                out.append(name)

        # Cross-model critic mode: keep excluded builder providers as fallback only if no alternate succeeds
        if task_tier == "critic" and deferred:
            out.extend(deferred)

        # Ensure local_offline is always last-resort fallback if registered
        if "local_offline" in self.providers and "local_offline" not in out:
            local_fallback = self.providers["local_offline"]
            if local_fallback.kind == "local" and local_fallback.is_available():
                out.append("local_offline")
        return out

    def _get_generate_signature(self, prov: LLMProvider) -> tuple[bool, frozenset[str]]:
        gen_fn = prov.generate
        cache_key = (type(prov), getattr(gen_fn, "__func__", gen_fn))
        cached = self._gen_sig_cache.get(cache_key)
        if cached is not None:
            return cached
        try:
            sig = inspect.signature(gen_fn)
            has_varkw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())
            param_names = frozenset(sig.parameters.keys())
        except (TypeError, ValueError):
            has_varkw = False
            param_names = frozenset()
        result = (has_varkw, param_names)
        if len(self._gen_sig_cache) < 64:
            self._gen_sig_cache[cache_key] = result
        return result

    def _get_stream_signature(self, prov: LLMProvider) -> tuple[bool, frozenset[str]]:
        stream_fn = getattr(prov, "generate_stream", None)
        if not callable(stream_fn):
            return False, frozenset()
        cache_key = (type(prov), getattr(stream_fn, "__func__", stream_fn))
        cached = self._stream_sig_cache.get(cache_key)
        if cached is not None:
            return cached
        try:
            sig = inspect.signature(stream_fn)
            has_varkw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())
            param_names = frozenset(sig.parameters.keys())
        except (TypeError, ValueError):
            has_varkw = False
            param_names = frozenset()
        result = (has_varkw, param_names)
        if len(self._stream_sig_cache) < 64:
            self._stream_sig_cache[cache_key] = result
        return result

    def _invoke_stream_provider(
        self,
        prov: LLMProvider,
        prompt: str,
        *,
        on_chunk: Callable[[str, str], Any] | None,
        system: str,
        enable_web_search: bool,
        timeout_s: float | None = None,
        model_override: str | None = None,
        thinking_level: str | None = None,
        cancel_check: Callable[[], bool] | None = None,
    ) -> tuple[dict[str, Any], float]:
        t0 = time.perf_counter()
        try:
            stream_fn = getattr(prov, "generate_stream")
            has_varkw, params = self._get_stream_signature(prov)
            kw: dict[str, Any] = {}
            if "system" in params or has_varkw:
                kw["system"] = system
            if "on_chunk" in params or has_varkw:
                kw["on_chunk"] = on_chunk
            if enable_web_search and bool(getattr(prov, "supports_web_search", False)) and (
                "enable_web_search" in params or has_varkw
            ):
                kw["enable_web_search"] = True
            if timeout_s is not None and ("timeout_s" in params or has_varkw):
                kw["timeout_s"] = float(timeout_s)
            if model_override and ("model" in params or has_varkw):
                kw["model"] = str(model_override)
            if thinking_level and ("thinking_level" in params or has_varkw):
                kw["thinking_level"] = str(thinking_level)
            if cancel_check is not None and ("cancel_check" in params or has_varkw):
                kw["cancel_check"] = cancel_check
            res = stream_fn(prompt, **kw)
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            if not isinstance(res, dict):
                return {"ok": False, "error": "Respuesta streaming inválida del proveedor", "transient": False}, elapsed_ms
            return res, elapsed_ms
        except Exception as exc:
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            is_net_transient = isinstance(exc, (TimeoutError, ConnectionError, OSError))
            return {
                "ok": False,
                "error": f"{type(exc).__name__}: {exc}",
                "transient": is_net_transient,
            }, elapsed_ms

    def _invoke_provider(
        self,
        prov: LLMProvider,
        prompt: str,
        *,
        system: str,
        json_schema: dict[str, Any] | None,
        enable_web_search: bool,
        timeout_s: float | None = None,
        model_override: str | None = None,
        thinking_level: str | None = None,
    ) -> tuple[dict[str, Any], float]:
        t0 = time.perf_counter()
        try:
            gen_kwargs: dict[str, Any] = {"system": system, "json_schema": json_schema}
            if enable_web_search and bool(getattr(prov, "supports_web_search", False)):
                gen_kwargs["enable_web_search"] = True
            has_varkw, params = self._get_generate_signature(prov)
            if timeout_s is not None and ("timeout_s" in params or has_varkw):
                gen_kwargs["timeout_s"] = float(timeout_s)
            if model_override and ("model" in params or has_varkw):
                gen_kwargs["model"] = str(model_override)
            if thinking_level and ("thinking_level" in params or has_varkw):
                gen_kwargs["thinking_level"] = str(thinking_level)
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

    def screen_share_generation(self) -> int | None:
        return self.screen_consent.snapshot() if self.screen_consent is not None else None

    def screen_cloud_allowed(self, generation: int | None = None) -> bool:
        # Screen consent is narrower than the generic private-data permission.
        if self.offline_only or self.screen_consent is None or not self.screen_consent.is_active(generation):
            return False
        try:
            if self._screen_permission_check is not None and not self._screen_permission_check():
                return False
            if self.governor is not None and self.governor.is_budget_exceeded():
                return False
        except Exception:
            return False
        return True

    def route_screen_decision(self, input_data: list[dict[str, Any]], questions: dict[str, dict[str, Any]],
                              *, timeout_s: float = 4.0, max_retries: int = 1) -> dict[str, Any]:
        """Screen verification only; this cannot authorize generic private text/documents."""
        if (not isinstance(input_data, list) or not 1 <= len(input_data) <= 2
                or not all(isinstance(b, dict) and b.get("type") in ("image", "text") for b in input_data)
                or sum(b.get("type") == "image" for b in input_data) != 1):
            return {"ok": False, "error": "El consentimiento de pantalla solo permite una imagen y su contexto."}
        generation = self.screen_share_generation()
        if generation is None or not self.screen_cloud_allowed(generation):
            return {"ok": False, "error": "Compartir pantalla con IA no está autorizado."}
        return self._route_decision(input_data, questions, sensitivity=DataSensitivity.PRIVATE,
                                    timeout_s=timeout_s, max_retries=max_retries, screen_generation=generation)

    def _provider_supports_vision(self, prov: Any) -> bool:
        if getattr(prov, "name", "") == "local_offline":
            return False
        if callable(getattr(prov, "analyze_image", None)):
            return True
        if bool(getattr(prov, "supports_vision", False) or getattr(prov, "supports_multimodal", False)):
            return True
        if callable(getattr(prov, "generate", None)):
            _has_varkw, params = self._get_generate_signature(prov)
            if params.intersection({"image_b64", "image_bytes", "images"}):
                return True
        pname = str(getattr(prov, "name", "") or "")
        if pname == "gemini" and hasattr(prov, "_secrets") and hasattr(prov, "_http") and hasattr(prov, "api_base"):
            return True
        if pname == "anthropic" and hasattr(prov, "_secrets") and hasattr(prov, "_http"):
            return True
        if (
            pname == "openai_compatible"
            and getattr(prov, "kind", "") in ("cloud", "local")
            and hasattr(prov, "_http")
            and hasattr(prov, "api_base")
        ):
            return True
        return False

    def _resolve_gemini_vision_params(self, prov: Any) -> tuple[str, str]:
        fast_tier = self.tier_routing.get("fast") if isinstance(self.tier_routing, dict) else None
        fast_models = (
            fast_tier.get("models")
            if isinstance(fast_tier, dict) and isinstance(fast_tier.get("models"), dict)
            else {}
        )
        eff_model = (
            str(
                fast_models.get("gemini")
                or getattr(prov, "fast_model", "")
                or getattr(prov, "model", "")
                or "gemini-3.1-flash-lite"
            ).strip()
            or "gemini-3.1-flash-lite"
        )
        raw_thinking = (
            str(fast_tier.get("thinking_level") or "").strip().lower()
            if isinstance(fast_tier, dict)
            else ""
        )
        eff_thinking = raw_thinking if raw_thinking in ("minimal", "low", "medium", "high") else "low"
        return eff_model, eff_thinking

    def _invoke_vision_provider(
        self,
        prov: Any,
        prompt: str,
        *,
        raw_bytes: bytes,
        b64_str: str,
        mime_type: str,
        system: str,
        timeout_s: float,
    ) -> tuple[dict[str, Any], float]:
        t0 = time.perf_counter()
        try:
            analyze_fn = getattr(prov, "analyze_image", None)
            if callable(analyze_fn):
                try:
                    sig = inspect.signature(analyze_fn)
                    has_varkw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())
                    pnames = frozenset(sig.parameters.keys())
                except (TypeError, ValueError):
                    has_varkw, pnames = False, frozenset()
                kw: dict[str, Any] = {}
                if system and ("system" in pnames or has_varkw):
                    kw["system"] = system
                if "mime_type" in pnames or has_varkw:
                    kw["mime_type"] = mime_type
                if "timeout_s" in pnames or has_varkw:
                    kw["timeout_s"] = float(timeout_s)
                res = analyze_fn(raw_bytes, prompt, **kw)
                elapsed_ms = (time.perf_counter() - t0) * 1000.0
                if not isinstance(res, dict):
                    return {"ok": False, "error": "Respuesta multimodal inválida"}, elapsed_ms
                return res, elapsed_ms

            gen_fn = getattr(prov, "generate", None)
            if callable(gen_fn):
                has_varkw, pnames = self._get_generate_signature(prov)
                explicit_img = pnames.intersection({"image_b64", "image_bytes", "images"})
                if explicit_img or (
                    has_varkw
                    and bool(getattr(prov, "supports_vision", False) or getattr(prov, "supports_multimodal", False))
                ):
                    kw = {"system": system, "json_schema": None}
                    if "image_b64" in pnames or (not explicit_img and has_varkw):
                        kw["image_b64"] = b64_str
                    if "image_bytes" in pnames:
                        kw["image_bytes"] = raw_bytes
                    if "images" in pnames:
                        kw["images"] = [{"mime_type": mime_type, "data": b64_str}]
                    if "mime_type" in pnames or has_varkw:
                        kw["mime_type"] = mime_type
                    if "timeout_s" in pnames or has_varkw:
                        kw["timeout_s"] = float(timeout_s)
                    res = gen_fn(prompt, **kw)
                    elapsed_ms = (time.perf_counter() - t0) * 1000.0
                    if not isinstance(res, dict):
                        return {"ok": False, "error": "Respuesta multimodal inválida"}, elapsed_ms
                    return res, elapsed_ms

            pname = str(getattr(prov, "name", "") or "")
            full_text = f"{system.strip()}\n\n{prompt}" if system.strip() else prompt
            if pname == "gemini" and hasattr(prov, "_secrets") and hasattr(prov, "_http"):
                api_key = prov._secrets.get_secret("GEMINI_API_KEY")
                if not api_key:
                    return {"ok": False, "error": "GEMINI_API_KEY no configurada"}, (time.perf_counter() - t0) * 1000.0
                eff_model, eff_thinking = self._resolve_gemini_vision_params(prov)
                payload = {
                    "model": eff_model,
                    "store": False,
                    "generation_config": {"thinking_level": eff_thinking},
                    "input": [
                        {
                            "type": "user_input",
                            "content": [
                                {"type": "image", "data": b64_str, "mime_type": mime_type},
                                {"type": "text", "text": full_text},
                            ],
                        }
                    ],
                }
                resp = prov._http.post(
                    f"{str(prov.api_base).rstrip('/')}/v1/interactions",
                    headers={"x-goog-api-key": api_key, "Content-Type": "application/json"},
                    json=payload,
                    timeout=timeout_s,
                )
                elapsed_ms = (time.perf_counter() - t0) * 1000.0
                if resp.status_code != 200:
                    detail = _extract_http_error_detail(resp)
                    err_str = f"HTTP {resp.status_code}: {detail}" if detail else f"HTTP {resp.status_code}"
                    _LOGGER.warning(
                        "route_screen_qa provider=%s model=%s failed: %s (%.1fms)",
                        pname,
                        eff_model,
                        err_str,
                        elapsed_ms,
                    )
                    return {"ok": False, "status_code": int(resp.status_code), "error": err_str}, elapsed_ms
                try:
                    data = resp.json()
                except Exception as exc:
                    err_str = f"JSON inválido en respuesta Gemini: {type(exc).__name__}"
                    _LOGGER.warning("route_screen_qa provider=%s model=%s parse_error=%s (%.1fms)", pname, eff_model, err_str, elapsed_ms)
                    return {"ok": False, "error": err_str}, elapsed_ms
                out_txt = _extract_gemini_interactions_text(data)
                if not out_txt:
                    keys = sorted(str(k) for k in data.keys())[:8] if isinstance(data, dict) else []
                    err_str = f"Respuesta Gemini sin texto legible (keys={keys})"
                    _LOGGER.warning("route_screen_qa provider=%s model=%s empty_parse: %s (%.1fms)", pname, eff_model, err_str, elapsed_ms)
                    return {"ok": False, "provider": pname, "model": eff_model, "error": err_str, "latency_ms": round(elapsed_ms, 2)}, elapsed_ms
                return {
                    "ok": True,
                    "provider": pname,
                    "model": eff_model,
                    "text": out_txt,
                    "latency_ms": round(elapsed_ms, 2),
                }, elapsed_ms

            if pname == "anthropic" and hasattr(prov, "_secrets") and hasattr(prov, "_http"):
                key = prov._secrets.get_secret("ANTHROPIC_API_KEY")
                if not key:
                    return {"ok": False, "error": "ANTHROPIC_API_KEY no configurada"}, (time.perf_counter() - t0) * 1000.0
                resp = prov._http.post(
                    "https://api.anthropic.com/v1/messages",
                    headers={
                        "x-api-key": key,
                        "anthropic-version": "2023-06-01",
                        "Content-Type": "application/json",
                    },
                    json={
                        "model": str(getattr(prov, "model", "claude-haiku-4-5")),
                        "max_tokens": 512,
                        "system": system.strip() or "Eres NOVA.",
                        "messages": [
                            {
                                "role": "user",
                                "content": [
                                    {
                                        "type": "image",
                                        "source": {"type": "base64", "media_type": mime_type, "data": b64_str},
                                    },
                                    {"type": "text", "text": prompt},
                                ],
                            }
                        ],
                    },
                    timeout=timeout_s,
                )
                elapsed_ms = (time.perf_counter() - t0) * 1000.0
                if resp.status_code != 200:
                    detail = _extract_http_error_detail(resp)
                    err_str = f"HTTP {resp.status_code}: {detail}" if detail else f"HTTP {resp.status_code}"
                    _LOGGER.warning("route_screen_qa provider=%s failed: %s (%.1fms)", pname, err_str, elapsed_ms)
                    return {"ok": False, "status_code": int(resp.status_code), "error": err_str}, elapsed_ms
                blocks = resp.json().get("content") or []
                txt = " ".join(str(b.get("text") or "") for b in blocks if b.get("type") == "text").strip()
                return {
                    "ok": bool(txt),
                    "provider": pname,
                    "model": str(getattr(prov, "model", "")),
                    "text": txt,
                    "latency_ms": round(elapsed_ms, 2),
                }, elapsed_ms

            if pname == "openai_compatible" and hasattr(prov, "_http") and hasattr(prov, "api_base"):
                headers = {"Content-Type": "application/json"}
                secrets_obj = getattr(prov, "_secrets", None)
                key = secrets_obj.get_secret("OPENAI_API_KEY") if secrets_obj is not None else None
                if key:
                    headers["Authorization"] = f"Bearer {key}"
                messages: list[dict[str, Any]] = []
                if system.strip():
                    messages.append({"role": "system", "content": system.strip()})
                messages.append(
                    {
                        "role": "user",
                        "content": [
                            {"type": "text", "text": prompt},
                            {"type": "image_url", "image_url": {"url": f"data:{mime_type};base64,{b64_str}"}},
                        ],
                    }
                )
                resp = prov._http.post(
                    f"{str(prov.api_base).rstrip('/')}/chat/completions",
                    headers=headers,
                    json={"model": str(getattr(prov, "model", "")), "messages": messages, "temperature": 0.1},
                    timeout=timeout_s,
                )
                elapsed_ms = (time.perf_counter() - t0) * 1000.0
                if resp.status_code != 200:
                    detail = _extract_http_error_detail(resp)
                    err_str = f"HTTP {resp.status_code}: {detail}" if detail else f"HTTP {resp.status_code}"
                    _LOGGER.warning("route_screen_qa provider=%s failed: %s (%.1fms)", pname, err_str, elapsed_ms)
                    return {"ok": False, "status_code": int(resp.status_code), "error": err_str}, elapsed_ms
                msg_content = (((resp.json().get("choices") or [{}])[0].get("message") or {}).get("content"))
                if isinstance(msg_content, list):
                    txt = " ".join(
                        str(b.get("text") or "")
                        for b in msg_content
                        if isinstance(b, dict) and b.get("type") in ("text", "output_text", None, "")
                    ).strip()
                else:
                    txt = str(msg_content or "").strip()
                return {
                    "ok": bool(txt),
                    "provider": pname,
                    "model": str(getattr(prov, "model", "")),
                    "text": txt,
                    "latency_ms": round(elapsed_ms, 2),
                }, elapsed_ms

            return {"ok": False, "error": "Proveedor sin soporte multimodal"}, (time.perf_counter() - t0) * 1000.0
        except Exception as exc:
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            err_str = _redact_diag_text(f"{type(exc).__name__}: {exc}", max_len=200)
            _LOGGER.warning(
                "route_screen_qa provider=%s exception=%s (%.1fms)",
                str(getattr(prov, "name", "unknown")),
                err_str,
                elapsed_ms,
            )
            return {
                "ok": False,
                "error": err_str,
                "transient": isinstance(exc, (TimeoutError, ConnectionError, OSError)),
            }, elapsed_ms

    def route_screen_qa(
        self,
        prompt: str,
        *,
        image_bytes: bytes | None = None,
        image_b64: str | None = None,
        image_path: str | Path | None = None,
        mime_type: str = "image/jpeg",
        system: str = "",
        timeout_s: float = 12.0,
        max_retries_per_provider: int = 1,
    ) -> dict[str, Any]:
        """
        Consent-gated multimodal screen Q&A routing.
        Never sends screenshots to cloud when `offline_only=True`, `screen_consent` is inactive/revoked,
        or screen permission / budget blocks cloud usage.
        """
        img_payload = _extract_image_payload(
            image_bytes=image_bytes,
            image_b64=image_b64,
            image_path=image_path,
            mime_type=mime_type,
        )
        if img_payload is None:
            return {"ok": False, "error": "No hay imagen de pantalla válida disponible."}
        raw_bytes, b64_str, eff_mime = img_payload

        generation: int | None = None
        cloud_allowed = not self.offline_only
        consent_required = False
        if cloud_allowed:
            if self.screen_consent is not None:
                generation = self.screen_share_generation()
                if generation is None or not self.screen_cloud_allowed(generation):
                    cloud_allowed = False
                    consent_required = True
            else:
                try:
                    if self._screen_permission_check is not None and not self._screen_permission_check():
                        cloud_allowed = False
                        consent_required = True
                    if self.governor is not None and self.governor.is_budget_exceeded():
                        cloud_allowed = False
                except Exception:
                    cloud_allowed = False

        candidates: list[str] = []
        for name in self.priority:
            prov = self.providers.get(name)
            if prov is None or not prov.is_available() or self._is_circuit_open(name):
                continue
            if getattr(prov, "kind", "cloud") != "local" and not cloud_allowed:
                continue
            if not self._provider_supports_vision(prov):
                continue
            candidates.append(name)

        if not candidates:
            if consent_required:
                return {
                    "ok": False,
                    "error": "Compartir pantalla con IA no está autorizado.",
                    "consent_required": True,
                }
            return {"ok": False, "error": "Ningún proveedor multimodal disponible."}

        errors: list[str] = []
        for name in candidates:
            prov = self.providers[name]
            is_local = getattr(prov, "kind", "cloud") == "local"
            attempts = 1 if is_local else max(1, int(max_retries_per_provider))
            for attempt in range(attempts):
                if not is_local and generation is not None and not self.screen_cloud_allowed(generation):
                    return {
                        "ok": False,
                        "error": "El permiso de pantalla se revocó.",
                        "consent_required": True,
                    }
                res, elapsed_ms = self._invoke_vision_provider(
                    prov,
                    prompt,
                    raw_bytes=raw_bytes,
                    b64_str=b64_str,
                    mime_type=eff_mime,
                    system=system,
                    timeout_s=timeout_s,
                )
                if not is_local and generation is not None and not self.screen_cloud_allowed(generation):
                    return {
                        "ok": False,
                        "error": "El permiso de pantalla se revocó.",
                        "consent_required": True,
                    }
                if res.get("ok") and str(res.get("text") or "").strip():
                    self._record_success(name, latency_ms=elapsed_ms)
                    if self.governor is not None:
                        try:
                            self.governor.record_api_usage(
                                provider=name,
                                input_chars=len(prompt) + len(system) + 1024,
                                output_chars=len(str(res.get("text") or "")),
                            )
                        except Exception:
                            pass
                    return {
                        **res,
                        "ok": True,
                        "provider": str(res.get("provider") or name),
                        "text": str(res.get("text") or "").strip(),
                        "multimodal": True,
                        "latency_ms": round(elapsed_ms, 2),
                    }
                err_msg = str(res.get("error") or "Respuesta vacía del proveedor multimodal")
                transient = is_transient_provider_error(res)
                errors.append(f"{name}: {err_msg}")
                self._record_failure(name, latency_ms=elapsed_ms, error=err_msg, transient=transient)
                if transient and attempt + 1 < attempts and not self._is_circuit_open(name):
                    self._record_retry(name)
                    self._sleep(self._compute_backoff_seconds(attempt, res))
                else:
                    break

        _LOGGER.warning("route_screen_qa exhausted all candidates: %s", "; ".join(errors[:4]))
        return {"ok": False, "error": "Ningún proveedor multimodal respondió correctamente.", "details": errors}

    def route_decision(
        self,
        input_data: str | list[dict[str, Any]],
        questions: dict[str, dict[str, Any]],
        *,
        sensitivity: DataSensitivity = DataSensitivity.WORKSPACE,
        timeout_s: float = 8.0,
        max_retries: int = 2,
    ) -> dict[str, Any]:
        return self._route_decision(input_data, questions, sensitivity=sensitivity,
                                    timeout_s=timeout_s, max_retries=max_retries)

    def _route_decision(
        self,
        input_data: str | list[dict[str, Any]],
        questions: dict[str, dict[str, Any]],
        *,
        sensitivity: DataSensitivity = DataSensitivity.WORKSPACE,
        timeout_s: float = 8.0,
        max_retries: int = 2,
        screen_generation: int | None = None,
    ) -> dict[str, Any]:
        """Policy-aware calibrated decision routing (`gemini-decision-2`, 0 output tokens)."""
        prov = self.decision_provider
        if prov is None or not prov.is_available():
            return {"ok": False, "error": "DecisionProvider no disponible"}
        if self.offline_only:
            return {"ok": False, "error": "Modo offline_only activo; Decisions API omitida"}
        if screen_generation is not None:
            if not self.screen_cloud_allowed(screen_generation):
                return {"ok": False, "error": "Compartir pantalla con IA no está autorizado."}
        elif sensitivity == DataSensitivity.PRIVATE and not self.allow_cloud_for_private:
            return {"ok": False, "error": "Política de privacidad bloquea datos PRIVATE hacia Decisions API"}
        if self.governor is not None and self.governor.is_budget_exceeded():
            return {"ok": False, "error": "Presupuesto diario de API excedido"}

        pname = getattr(prov, "name", "gemini_decision")
        if self._is_circuit_open(pname):
            return {"ok": False, "error": f"Circuit breaker abierto para {pname}"}

        last_err = "unknown"
        attempts = max(1, int(max_retries))
        for attempt in range(attempts):
            if screen_generation is not None and not self.screen_cloud_allowed(screen_generation):
                return {"ok": False, "error": "El permiso de pantalla se revocó."}
            t0 = time.perf_counter()
            res = prov.decide(input_data, questions, timeout_s=timeout_s)
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            if res.get("ok"):
                self._record_success(pname, latency_ms=elapsed_ms)
                if self.governor is not None:
                    try:
                        in_chars = len(input_data) if isinstance(input_data, str) else 1024
                        self.governor.record_api_usage(provider=pname, input_chars=in_chars, output_chars=0)
                    except Exception:
                        pass
                return res
            last_err = str(res.get("error") or "unknown")
            transient = is_transient_provider_error(res)
            self._record_failure(pname, latency_ms=elapsed_ms, error=last_err, transient=transient)
            if transient and attempt + 1 < attempts and not self._is_circuit_open(pname):
                self._record_retry(pname)
                self._sleep(self._compute_backoff_seconds(attempt, res))
            else:
                break
        return {"ok": False, "error": last_err, "provider": pname}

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
        task_tier: str | None = None,
        exclude_providers: list[str] | set[str] | None = None,
    ) -> dict[str, Any]:
        t_route0 = time.perf_counter()
        excluded_set = set(exclude_providers or ())
        candidates = self._eligible_candidates(
            sensitivity,
            task_tier=task_tier,
            exclude_providers=excluded_set,
        )
        tier_cfg = self.tier_routing.get(task_tier, {}) if task_tier else {}
        tier_models = tier_cfg.get("models") if isinstance(tier_cfg.get("models"), dict) else {}
        tier_thinking = tier_cfg.get("thinking_level")
        errors: list[str] = []
        retries_performed = 0

        for name in candidates:
            prov = self.providers[name]
            attempts = 1 if prov.kind == "local" else max(1, int(max_retries_per_provider))
            model_override = tier_models.get(name) if isinstance(tier_models, dict) else None
            for attempt in range(attempts):
                res, elapsed_ms = self._invoke_provider(
                    prov,
                    prompt,
                    system=system,
                    json_schema=json_schema,
                    enable_web_search=enable_web_search,
                    timeout_s=timeout_s,
                    model_override=model_override,
                    thinking_level=str(tier_thinking) if tier_thinking else None,
                )
                if res.get("ok"):
                    self._record_success(name, latency_ms=elapsed_ms)
                    if "latency_ms" not in res:
                        res = {**res, "latency_ms": round(elapsed_ms, 2)}
                    if task_tier:
                        res = {
                            **res,
                            "task_tier": task_tier,
                            "cross_model_review": bool(task_tier == "critic" and excluded_set and name not in excluded_set),
                        }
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

    def has_streaming_provider(
        self,
        *,
        sensitivity: DataSensitivity = DataSensitivity.PUBLIC,
        task_tier: str | None = None,
        exclude_providers: list[str] | set[str] | None = None,
    ) -> bool:
        """Returns True when an eligible provider natively supports incremental `generate_stream`."""
        if (
            type(self).route_and_generate is not ModelRouter.route_and_generate
            or "route_and_generate" in self.__dict__
        ):
            return False
        candidates = self._eligible_candidates(
            sensitivity,
            task_tier=task_tier,
            exclude_providers=set(exclude_providers or ()),
        )
        return any(callable(getattr(self.providers.get(name), "generate_stream", None)) for name in candidates)

    def route_text_stream(
        self,
        prompt: str,
        *,
        on_chunk: Callable[[str, str], Any] | None = None,
        sensitivity: DataSensitivity = DataSensitivity.PUBLIC,
        task_tier: str | None = None,
        system: str = "",
        enable_web_search: bool = False,
        timeout_s: float = 12.0,
        thinking_level: str | None = None,
        max_retries_per_provider: int = 2,
        exclude_providers: list[str] | set[str] | None = None,
        cancel_check: Callable[[], bool] | None = None,
    ) -> dict[str, Any]:
        """Policy-aware incremental text streaming across eligible providers with transparent fallback."""
        t_route0 = time.perf_counter()
        if (
            type(self).route_and_generate is not ModelRouter.route_and_generate
            or "route_and_generate" in self.__dict__
        ):
            res = self.route_and_generate(
                prompt,
                sensitivity=sensitivity,
                system=system,
                enable_web_search=enable_web_search,
                timeout_s=timeout_s,
                task_tier=task_tier,
                exclude_providers=exclude_providers,
            )
            elapsed_ms = round((time.perf_counter() - t_route0) * 1000.0, 2)
            if isinstance(res, dict) and res.get("ok"):
                txt = str(res.get("text") or "").strip()
                if txt and callable(on_chunk) and not (callable(cancel_check) and cancel_check()):
                    try:
                        on_chunk(txt, txt)
                    except Exception:
                        pass
                res = {
                    **res,
                    "latency_ms": round(float(res.get("latency_ms") or elapsed_ms), 2),
                    "ttft_ms": round(float(res.get("ttft_ms") or res.get("latency_ms") or elapsed_ms), 2),
                    "streamed": bool(res.get("streamed", False)),
                }
            return res

        excluded_set = set(exclude_providers or ())
        candidates = self._eligible_candidates(
            sensitivity,
            task_tier=task_tier,
            exclude_providers=excluded_set,
        )
        tier_cfg = self.tier_routing.get(task_tier, {}) if task_tier else {}
        tier_models = tier_cfg.get("models") if isinstance(tier_cfg.get("models"), dict) else {}
        tier_thinking = tier_cfg.get("thinking_level")
        stream_thinking = str(thinking_level or tier_thinking) if (thinking_level or tier_thinking) else None
        fallback_thinking = str(tier_thinking or thinking_level) if (tier_thinking or thinking_level) else None
        errors: list[str] = []
        retries_performed = 0

        for name in candidates:
            if callable(cancel_check) and cancel_check():
                return {
                    "ok": False,
                    "cancelled": True,
                    "error": "Cancelado por el usuario",
                    "latency_ms": round((time.perf_counter() - t_route0) * 1000.0, 2),
                }
            prov = self.providers[name]
            attempts = 1 if prov.kind == "local" else max(1, int(max_retries_per_provider))
            model_override = tier_models.get(name) if isinstance(tier_models, dict) else None
            supports_stream = callable(getattr(prov, "generate_stream", None))

            for attempt in range(attempts):
                if callable(cancel_check) and cancel_check():
                    return {
                        "ok": False,
                        "cancelled": True,
                        "error": "Cancelado por el usuario",
                        "latency_ms": round((time.perf_counter() - t_route0) * 1000.0, 2),
                    }
                emitted_chunks = 0
                first_chunk_ms: float | None = None
                t_call0 = time.perf_counter()

                if supports_stream:
                    def _wrapped_chunk(delta: str, acc: str) -> None:
                        nonlocal emitted_chunks, first_chunk_ms
                        if first_chunk_ms is None:
                            first_chunk_ms = round((time.perf_counter() - t_call0) * 1000.0, 2)
                        emitted_chunks += 1
                        if callable(on_chunk):
                            on_chunk(delta, acc)

                    res, elapsed_ms = self._invoke_stream_provider(
                        prov,
                        prompt,
                        on_chunk=_wrapped_chunk,
                        system=system,
                        enable_web_search=enable_web_search,
                        timeout_s=timeout_s,
                        model_override=model_override,
                        thinking_level=stream_thinking,
                        cancel_check=cancel_check,
                    )
                else:
                    res, elapsed_ms = self._invoke_provider(
                        prov,
                        prompt,
                        system=system,
                        json_schema=None,
                        enable_web_search=enable_web_search,
                        timeout_s=timeout_s,
                        model_override=model_override,
                        thinking_level=fallback_thinking,
                    )

                if res.get("cancelled"):
                    return res

                if res.get("ok"):
                    txt = str(res.get("text") or "").strip()
                    if emitted_chunks == 0 and txt and callable(on_chunk) and not (
                        callable(cancel_check) and cancel_check()
                    ):
                        try:
                            on_chunk(txt, txt)
                        except Exception:
                            pass
                    self._record_success(name, latency_ms=elapsed_ms)
                    eff_lat = round(float(res.get("latency_ms") or elapsed_ms), 2)
                    eff_ttft = round(
                        float(
                            res.get("ttft_ms")
                            if isinstance(res.get("ttft_ms"), (int, float))
                            else (first_chunk_ms if first_chunk_ms is not None else eff_lat)
                        ),
                        2,
                    )
                    out_res: dict[str, Any] = {
                        **res,
                        "latency_ms": eff_lat,
                        "ttft_ms": eff_ttft,
                        "streamed": bool(res.get("streamed", supports_stream and emitted_chunks > 0)),
                    }
                    if task_tier:
                        out_res["task_tier"] = task_tier
                        out_res["cross_model_review"] = bool(
                            task_tier == "critic" and excluded_set and name not in excluded_set
                        )
                    if self.governor is not None:
                        try:
                            self.governor.record_api_usage(
                                provider=name,
                                input_chars=len(prompt) + len(system),
                                output_chars=len(txt),
                            )
                        except Exception:
                            pass
                    if self.metrics is not None:
                        try:
                            self.metrics.record_latency(
                                "router.total", (time.perf_counter() - t_route0) * 1000.0
                            )
                            self.metrics.record_latency("router.ttft", eff_ttft)
                        except Exception:
                            pass
                    return out_res

                err_msg = str(res.get("error") or "unknown")
                transient = is_transient_provider_error(res)
                errors.append(f"{name}: {err_msg}")
                self._record_failure(name, latency_ms=elapsed_ms, error=err_msg, transient=transient)

                can_retry = (
                    emitted_chunks == 0
                    and transient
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
