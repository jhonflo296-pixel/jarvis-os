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
        hint = str(args.get("window_hint") or "").strip()
        try:
            mon_idx = max(0, int(args.get("monitor_index") if args.get("monitor_index") is not None else 1))
        except (TypeError, ValueError):
            mon_idx = 1
        run_ocr = bool(args.get("with_ocr", True))
        cap = capture_service.capture_screen(
            monitor_index=mon_idx,
            window_title_override=args.get("window_title_override"),
            with_local_ocr=run_ocr,
        )
        if cap.get("blocked"):
            return {"ok": False, "blocked": True, "reason": cap.get("reason")}
        try:
            uia = inspect_window_uia_tree(hint, max_controls=25)
        except Exception as exc:
            uia = {"found": False, "controls": [], "error": type(exc).__name__}
        return {
            "ok": bool(cap.get("ok") or uia.get("found")),
            "capture_meta": {
                "ok": cap.get("ok"),
                "width": cap.get("width"),
                "height": cap.get("height"),
                "monitor_index": cap.get("monitor_index"),
                "monitors_count": cap.get("monitors_count"),
                "window_title": cap.get("window_title"),
                "screen_changed": cap.get("screen_changed"),
                "change_ratio": cap.get("change_ratio"),
                "ocr_text": str(cap.get("ocr_text") or "")[:2000],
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
        meta = out.get("capture_meta") or {}
        return VerificationResult(
            verified=ok,
            strategy="uia_or_capture_ocr",
            evidence={
                "capture_ok": meta.get("ok"),
                "window_title": meta.get("window_title"),
                "uia_found": (out.get("uia") or {}).get("found"),
                "ocr_chars": len(str(meta.get("ocr_text") or "")),
            },
        )

    registry.register(
        ToolSpec(
            name="analyze_screen_and_uia",
            description="Captura monitor real, ejecuta OCR local Windows y extrae controles UIA + detector de cambios.",
            risk_level=RiskLevel.R0,
            verification_strategy="uia_or_capture_ocr",
            parameters_schema={"window_hint": "string", "monitor_index": "integer", "with_ocr": "boolean"},
        ),
        analyze_screen,
        verify_screen,
        untrusted_output=True,
    )
