from __future__ import annotations

from typing import Any

from jarvis.core.contracts import RiskLevel, ToolSpec, VerificationResult
from jarvis.tools.registry import InMemoryToolRegistry
from jarvis.tools.windows import inspect_window_uia_tree
from jarvis.vision.capture import ScreenCaptureService


def register_vision_tools(
    registry: InMemoryToolRegistry,
    *,
    capture_service: ScreenCaptureService,
) -> None:
    def analyze_screen(args: dict[str, Any]) -> dict[str, Any]:
        hint = str(args.get("window_hint") or "")
        cap = capture_service.capture_screen(
            window_title_override=args.get("window_title_override")
        )
        if cap.get("blocked"):
            return {"ok": False, "blocked": True, "reason": cap.get("reason")}
        uia = inspect_window_uia_tree(hint, max_controls=25)
        return {
            "ok": bool(cap.get("ok") or uia.get("found")),
            "capture_meta": {
                "ok": cap.get("ok"),
                "width": cap.get("width"),
                "height": cap.get("height"),
                "window_title": cap.get("window_title"),
                "reason": cap.get("reason"),
            },
            "uia": uia,
        }

    def verify_screen(_args: dict[str, Any], out: Any) -> VerificationResult:
        if not isinstance(out, dict):
            return VerificationResult(verified=False, strategy="uia_or_capture")
        if out.get("blocked"):
            return VerificationResult(verified=False, strategy="privacy_gate", message=str(out.get("reason")))
        ok = bool(out.get("ok"))
        return VerificationResult(
            verified=ok,
            strategy="uia_or_capture",
            evidence={
                "capture_ok": (out.get("capture_meta") or {}).get("ok"),
                "uia_found": (out.get("uia") or {}).get("found"),
            },
        )

    registry.register(
        ToolSpec(
            name="analyze_screen_and_uia",
            description="Inspecciona ventana autorizada combinando UIA semántico y captura de pantalla respetando exclusiones de privacidad.",
            risk_level=RiskLevel.R0,
            verification_strategy="uia_or_capture",
            parameters_schema={"window_hint": "string"},
        ),
        analyze_screen,
        verify_screen,
        untrusted_output=True,
    )
