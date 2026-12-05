from __future__ import annotations

from typing import Any

from jarvis.core.contracts import ToolResult, VerificationResult
from jarvis.tools.registry import RegisteredTool


def verify_tool_execution(
    tool: RegisteredTool,
    arguments: dict[str, Any],
    output: Any,
) -> VerificationResult:
    """
    Runs independent postcondition verification so model text is NEVER confused with real execution evidence.
    """
    if tool.verifier is None:
        return VerificationResult(
            verified=False,
            strategy=tool.spec.verification_strategy or "none",
            evidence={"raw_output_present": output is not None},
            message="Sin verificador independiente registrado (resultado no verificado).",
        )
    try:
        res = tool.verifier(arguments, output)
        return res
    except Exception as exc:
        return VerificationResult(
            verified=False,
            strategy=tool.spec.verification_strategy,
            evidence={"verifier_error": type(exc).__name__},
            message=f"Fallo en verificador independiente: {exc}",
        )


def summarize_step_evidence(step_id: str, result: ToolResult) -> dict[str, Any]:
    return {
        "step_id": step_id,
        "tool_name": result.tool_name,
        "ok": result.ok,
        "verified": result.verified,
        "verification_strategy": result.verification.strategy if result.verification else "none",
        "verification_message": result.verification.message if result.verification else "",
        "evidence": result.verification.evidence if result.verification else {},
        "duration_ms": result.duration_ms,
    }
