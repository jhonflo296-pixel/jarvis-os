from __future__ import annotations

import base64
import time
from typing import Any

import httpx

from jarvis.core.contracts import (
    DataSensitivity,
    RiskLevel,
    ToolSpec,
    VerificationResult,
)
from jarvis.core.interfaces import SecretStore
from jarvis.observability.metrics import MetricsRegistry
from jarvis.providers.llm import _build_http_error_result, _LazyHttpClientMixin
from jarvis.tools.registry import InMemoryToolRegistry

_VALID_IMAGE_RESOLUTIONS = frozenset({"low", "medium", "high", "ultra_high"})
_VALID_MEDIA_RESOLUTIONS = frozenset({"low", "medium", "high"})


def build_image_input_block(
    image_bytes: bytes,
    *,
    mime_type: str = "image/jpeg",
    resolution: str | None = "medium",
) -> dict[str, Any]:
    """Builds a validated inline image block for the Gemini Decisions API (`v1beta/decisions`)."""
    block: dict[str, Any] = {
        "type": "image",
        "data": base64.b64encode(image_bytes).decode("ascii"),
        "mime_type": mime_type,
    }
    if resolution and resolution in _VALID_IMAGE_RESOLUTIONS:
        block["resolution"] = resolution
    return block


def build_document_input_block(
    pdf_bytes: bytes,
    *,
    mime_type: str = "application/pdf",
    resolution: str | None = "medium",
) -> dict[str, Any]:
    """Builds a validated inline PDF document block for the Gemini Decisions API (`v1beta/decisions`)."""
    block: dict[str, Any] = {
        "type": "document",
        "data": base64.b64encode(pdf_bytes).decode("ascii"),
        "mime_type": mime_type,
    }
    if resolution and resolution in _VALID_MEDIA_RESOLUTIONS:
        block["resolution"] = resolution
    return block


class GeminiDecisionProvider(_LazyHttpClientMixin):
    """
    Calibrated multimodal decision client (`POST /v1beta/decisions`, model `gemini-decision-2`).
    - Zero output tokens (`total_output_tokens == 0`), sub-second latency.
    - Supports `noul` (yes/no over [0, 1]), `choice` (single-select), and `score` (ordered rubric)
      across text, inline images, and PDF documents.
    """

    name = "gemini_decision"
    kind = "cloud"

    def __init__(
        self,
        *,
        secrets: SecretStore,
        model: str = "gemini-decision-2",
        api_base: str = "https://generativelanguage.googleapis.com",
        metrics: MetricsRegistry | None = None,
        timeout_s: float = 8.0,
    ) -> None:
        self._secrets = secrets
        self.model = model
        self.api_base = api_base.rstrip("/")
        self._metrics = metrics
        self._http_client: httpx.Client | None = None
        self._http_timeout = float(timeout_s)

    def is_available(self) -> bool:
        return bool(self._secrets.get_secret("GEMINI_API_KEY"))

    def decide(
        self,
        input_data: str | list[dict[str, Any]],
        questions: dict[str, dict[str, Any]],
        *,
        timeout_s: float = 8.0,
        model: str | None = None,
    ) -> dict[str, Any]:
        api_key = self._secrets.get_secret("GEMINI_API_KEY")
        if not api_key:
            return {"ok": False, "error": "GEMINI_API_KEY no configurada"}
        if not input_data:
            return {"ok": False, "error": "input_data vacío para Decisions API"}
        if not questions or not isinstance(questions, dict):
            return {"ok": False, "error": "questions debe ser un mapa no vacío"}

        eff_model = (model or self.model).strip() or "gemini-decision-2"
        payload: dict[str, Any] = {
            "model": eff_model,
            "input": input_data,
            "questions": questions,
        }
        t0 = time.perf_counter()
        try:
            resp = self._http.post(
                f"{self.api_base}/v1beta/decisions",
                headers={"x-goog-api-key": api_key, "Content-Type": "application/json"},
                json=payload,
                timeout=timeout_s,
            )
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            if self._metrics:
                self._metrics.record_latency("llm.gemini_decision", elapsed_ms)
            if resp.status_code != 200:
                return _build_http_error_result(resp)

            body = resp.json()
            answers = body.get("answers")
            if not isinstance(answers, dict) or not answers:
                return {"ok": False, "error": "Respuesta de Decisions API sin campo answers válido"}
            usage = body.get("usage") if isinstance(body.get("usage"), dict) else {}
            return {
                "ok": True,
                "provider": self.name,
                "model": eff_model,
                "latency_ms": round(elapsed_ms, 2),
                "answers": answers,
                "usage": usage,
                "output_tokens": int(usage.get("total_output_tokens", 0) or 0),
                "input_tokens": int(usage.get("total_input_tokens", 0) or 0),
            }
        except Exception as exc:
            is_net_transient = isinstance(exc, (TimeoutError, ConnectionError, OSError, httpx.TimeoutException))
            return {
                "ok": False,
                "error": f"Error de conexión Gemini Decisions: {type(exc).__name__}",
                "transient": is_net_transient,
            }

    def triage_choice(
        self,
        text: str,
        *,
        instructions: str,
        criteria: dict[str, str],
        min_confidence: float = 0.6,
        fallback: str = "other",
        timeout_s: float = 6.0,
    ) -> dict[str, Any]:
        """Classifies text into one of `criteria` keys with calibrated confidence gating."""
        res = self.decide(
            text,
            {
                "route": {
                    "type": "choice",
                    "instructions": instructions,
                    "criteria": criteria,
                }
            },
            timeout_s=timeout_s,
        )
        if not res.get("ok"):
            return {
                "ok": False,
                "choice": fallback,
                "confidence": 0.0,
                "fallback_used": True,
                "error": res.get("error", "decision_failed"),
            }
        ans = res["answers"].get("route", {})
        choice = str(ans.get("choice") or fallback)
        conf = float(ans.get("confidence", 0.0) or 0.0)
        passed = conf >= float(min_confidence)
        return {
            "ok": True,
            "choice": choice if passed else fallback,
            "raw_choice": choice,
            "confidence": round(conf, 4),
            "probabilities": ans.get("probabilities", {}),
            "fallback_used": not passed,
            "latency_ms": res.get("latency_ms", 0.0),
            "model": res.get("model", self.model),
        }

    def verify_visual_condition(
        self,
        image_bytes: bytes,
        *,
        instructions: str,
        context_text: str = "",
        mime_type: str = "image/jpeg",
        threshold: float = 0.75,
        resolution: str = "medium",
        true_description: str = "",
        false_description: str = "",
        timeout_s: float = 8.0,
    ) -> dict[str, Any]:
        """Evaluates a calibrated yes/no (`noul`) visual postcondition over a screenshot in <1s."""
        blocks: list[dict[str, Any]] = [
            build_image_input_block(image_bytes, mime_type=mime_type, resolution=resolution)
        ]
        if context_text.strip():
            blocks.append({"type": "text", "text": context_text.strip()})

        q_spec: dict[str, Any] = {
            "type": "noul",
            "instructions": instructions,
        }
        if true_description.strip() or false_description.strip():
            q_spec["criteria"] = {
                "true_description": true_description.strip() or "Condition clearly satisfied in the image.",
                "false_description": false_description.strip() or "Condition not satisfied or unclear.",
            }

        res = self.decide(blocks, {"visual_check": q_spec}, timeout_s=timeout_s)
        if not res.get("ok"):
            return {
                "ok": False,
                "passed": False,
                "probability": 0.0,
                "confidence": 0.0,
                "error": res.get("error", "visual_decision_failed"),
            }
        ans = res["answers"].get("visual_check", {})
        prob = float(ans.get("noul", 0.0) or 0.0)
        conf = float(ans.get("confidence", max(prob, 1.0 - prob)) or 0.0)
        return {
            "ok": True,
            "passed": prob >= float(threshold),
            "probability": round(prob, 4),
            "confidence": round(conf, 4),
            "threshold": float(threshold),
            "latency_ms": res.get("latency_ms", 0.0),
            "model": res.get("model", self.model),
        }


def register_decision_tools(registry: InMemoryToolRegistry, *, router: Any) -> None:
    """Registers the R0 calibrated decision tool (`evaluate_calibrated_decision`) with independent verification."""
    spec = ToolSpec(
        name="evaluate_calibrated_decision",
        description=(
            "Evalúa preguntas calibradas (noul sí/no, choice o score) con 0 tokens de salida "
            "usando gemini-decision-2 para triaje, clasificación y verificación rápida."
        ),
        risk_level=RiskLevel.R0,
        reversible=True,
        timeout_s=10.0,
        verification_strategy="calibrated_decision_schema",
        parameters_schema={
            "type": "object",
            "properties": {
                "input_text": {"type": "string"},
                "questions": {"type": "object"},
                "sensitivity": {"type": "string", "enum": ["public", "workspace", "private"]},
            },
            "required": ["input_text", "questions"],
        },
    )

    def _handler(args: dict[str, Any]) -> dict[str, Any]:
        text = str(args.get("input_text") or "").strip()
        questions = args.get("questions")
        sens_raw = str(args.get("sensitivity") or "workspace").lower()
        sens_map = {
            "public": DataSensitivity.PUBLIC,
            "workspace": DataSensitivity.WORKSPACE,
            "private": DataSensitivity.PRIVATE,
        }
        sensitivity = sens_map.get(sens_raw, DataSensitivity.WORKSPACE)
        if not text or not isinstance(questions, dict) or not questions:
            return {"ok": False, "error": "Se requieren input_text y questions no vacíos"}
        return router.route_decision(text, questions, sensitivity=sensitivity)

    def _verifier(args: dict[str, Any], output: Any) -> VerificationResult:
        if not isinstance(output, dict) or not output.get("ok"):
            return VerificationResult(
                verified=False,
                strategy="calibrated_decision_schema",
                evidence={"error": output.get("error") if isinstance(output, dict) else "invalid_output"},
                message="La evaluación calibrada no completó con éxito.",
            )
        answers = output.get("answers")
        req_qs = args.get("questions") if isinstance(args.get("questions"), dict) else {}
        missing = [k for k in req_qs if not isinstance(answers, dict) or k not in answers]
        if missing:
            return VerificationResult(
                verified=False,
                strategy="calibrated_decision_schema",
                evidence={"missing_questions": missing},
                message=f"Faltan respuestas calibradas para: {', '.join(missing)}",
            )
        return VerificationResult(
            verified=True,
            strategy="calibrated_decision_schema",
            evidence={
                "model": output.get("model", "gemini-decision-2"),
                "answers_count": len(answers),
                "output_tokens": output.get("output_tokens", 0),
                "latency_ms": output.get("latency_ms", 0.0),
            },
            message="Decisión calibrada verificada con 0 tokens de salida.",
        )

    registry.register(spec, _handler, verifier=_verifier)
