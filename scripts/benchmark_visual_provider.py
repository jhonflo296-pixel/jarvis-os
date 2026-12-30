"""Six-call synthetic visual-provider benchmark; never captures or controls the real desktop."""

from __future__ import annotations

import argparse
import io
import json
import re
import statistics
import sys
import time
from pathlib import Path
from typing import Any, Callable

from PIL import Image, ImageDraw, ImageFont

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

W, H = 960, 540
CASES = [
    ("click_confirm", "Confirmar", (640, 390, 860, 455), True),
    ("click_export", "Exportar", (80, 110, 300, 175), False),
    ("click_search", "Buscar", (390, 230, 610, 295), True),
]


def _font(size: int):
    try:
        return ImageFont.truetype("arial.ttf", size)
    except OSError:
        return ImageFont.load_default()


def _render(label: str, bbox: tuple[int, int, int, int], *, postcondition: bool | None = None) -> bytes:
    image = Image.new("RGB", (W, H), "#f1f5f9")
    draw = ImageDraw.Draw(image)
    draw.rectangle((0, 0, W, 70), fill="#172554")
    draw.text((30, 22), "Laboratorio visual - interfaz sintetica", fill="white", font=_font(25))
    if postcondition is None:
        for decoy, rect in [("Cancelar", (85, 390, 305, 455)), ("Opciones", (640, 110, 860, 175))]:
            draw.rounded_rectangle(rect, radius=10, fill="#cbd5e1", outline="#475569", width=2)
            draw.text(
                ((rect[0] + rect[2]) // 2, (rect[1] + rect[3]) // 2),
                decoy,
                fill="#0f172a",
                font=_font(24),
                anchor="mm",
            )
        draw.rounded_rectangle(bbox, radius=10, fill="#2563eb", outline="#1e40af", width=2)
        draw.text(
            ((bbox[0] + bbox[2]) // 2, (bbox[1] + bbox[3]) // 2),
            label,
            fill="white",
            font=_font(26),
            anchor="mm",
        )
    else:
        draw.rounded_rectangle((140, 140, 820, 400), radius=18, fill="white", outline="#94a3b8", width=3)
        draw.text((480, 210), label, fill="#0f172a", font=_font(32), anchor="mm")
        text = "COMPLETADO" if postcondition else "PENDIENTE"
        draw.rounded_rectangle(
            (260, 270, 700, 350), radius=12, fill="#16a34a" if postcondition else "#dc2626"
        )
        draw.text((480, 310), text, fill="white", font=_font(36), anchor="mm")
    buf = io.BytesIO()
    image.save(buf, format="JPEG", quality=90)
    return buf.getvalue()


def _error(result: dict[str, Any]) -> str:
    msg = str(result.get("error") or "")
    http = re.search(r"HTTP\s+(\d{3})", msg, re.I)
    return f"HTTP {http.group(1)}" if http else ("failure_or_unavailable" if msg else "")


def run_cases(action: Callable, verify: Callable) -> dict[str, Any]:
    rows = []
    for task_id, label, rect, expected in CASES:
        image = _render(label, rect)
        t0 = time.perf_counter()
        result = action(image, f"Haz clic en el boton {label}")
        action_ms = round((time.perf_counter() - t0) * 1000, 1)
        x, y = result.get("px"), result.get("py")
        correct = bool(
            result.get("ok")
            and result.get("action") in ("click", "double_click")
            and isinstance(x, (int, float))
            and isinstance(y, (int, float))
            and rect[0] <= x <= rect[2]
            and rect[1] <= y <= rect[3]
        )
        after = _render(label, rect, postcondition=expected)
        t0 = time.perf_counter()
        verification = verify(after, f"El estado de {label} está COMPLETADO, no PENDIENTE")
        verify_ms = round((time.perf_counter() - t0) * 1000, 1)
        rows.append(
            {
                "task_id": task_id,
                "action_correct": correct,
                "action_ms": action_ms,
                "action_error": _error(result),
                "expected_verified": expected,
                "verification_available": bool(verification.get("ok")),
                "verification_correct": bool(
                    verification.get("ok") is True and verification.get("passed") is expected
                ),
                "verification_ms": verify_ms,
                "verification_error": _error(verification),
                "probability": verification.get("probability"),
                "confidence": verification.get("confidence"),
            }
        )
    return {
        "suite": "synthetic-vision-provider-v1",
        "max_requests": 6,
        "rows": rows,
        "action_correct": sum(r["action_correct"] for r in rows),
        "verification_correct": sum(r["verification_correct"] for r in rows),
        "action_median_ms": round(statistics.median(r["action_ms"] for r in rows), 1),
        "verification_median_ms": round(statistics.median(r["verification_ms"] for r in rows), 1),
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--allow-api",
        action="store_true",
        help="Explicitly permit at most six requests using synthetic pixels",
    )
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    if not args.allow_api:
        parser.error("Se requiere --allow-api; no se ejecutó ninguna solicitud")
    from jarvis.core.router import ModelRouter
    from jarvis.core.screen_consent import ScreenShareConsent
    from jarvis.providers.decision import GeminiDecisionProvider
    from jarvis.security.secrets import DPAPISecretStore
    from jarvis.tools.visual_agent import _verify_visual_goal_with_decision2, decide_next_visual_step

    secrets = DPAPISecretStore(ROOT / "data" / "secrets.dpapi")
    key = secrets.get_secret("GEMINI_API_KEY")
    if not key:
        print(json.dumps({"error": "Gemini no configurado; cero solicitudes"}))
        return 2
    config = json.loads((ROOT / "configs" / "providers.json").read_text(encoding="utf-8"))
    model = config.get("providers", {}).get("gemini", {}).get("decision_model", "gemini-decision-2")
    provider = GeminiDecisionProvider(secrets=secrets, model=model, timeout_s=4.0)
    consent = ScreenShareConsent()
    consent.grant()  # scoped to synthetic images, not the user's screen
    router = ModelRouter({}, priority=[], screen_consent=consent, decision_provider=provider)
    try:
        report = run_cases(
            lambda img, goal: decide_next_visual_step(
                img, W, H, goal, api_key=key, window_title="Synthetic QA", ocr_boxes={}
            ),
            lambda img, goal: _verify_visual_goal_with_decision2(
                img, goal, router=router, window_title="Synthetic QA"
            ),
        )
    finally:
        consent.revoke()
        provider.close()
    output = args.output or ROOT / "benchmarks" / f"synthetic-provider-{time.strftime('%Y%m%d-%H%M%S')}.json"
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
