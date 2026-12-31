"""Comprehensive evaluation suite for v134 guide/mark precision & silent Skydive UX."""

from __future__ import annotations

import os
from types import SimpleNamespace

import pytest

from jarvis.core.orchestrator import _format_step_pill_label
from jarvis.providers.llm import parse_screen_guidance_request
from jarvis.tools.visual_agent import _match_guidance_target_in_ocr
from jarvis.ui.guidance_overlay import ScreenGuidanceOverlayWidget
from jarvis.voice.live_session import LiveVoiceBridge

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")


# ---------------------------------------------------------------------------
# 1. Spanish / English guidance intent parsing evals
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "utterance",
    [
        "¿Dónde está nueva conversación?",
        "donde esta nueva conversacion",
        "¿Dónde está nuevo chat?",
        "Marca nueva conversación",
        "marca guardar",
        "marca el botón enviar",
        "señala nueva conversación",
        "encierra nueva conversación en un círculo",
        "¿Dónde está configuración?",
        "¿Dónde está el buscador?",
        "¿Dónde está inicio?",
        "¿Dónde está la carpeta?",
        "Where is new chat button?",
        "circle the send button",
    ],
)
def test_eval_guidance_phrases_route_to_show_mark(utterance: str) -> None:
    parsed = parse_screen_guidance_request(utterance)
    assert parsed is not None, f"Failed to parse: {utterance!r}"
    assert parsed["action"] == "show"
    assert parsed["preferred_shape"] in {"circle", "arrow", "box", "label"}


@pytest.mark.parametrize(
    "utterance",
    [
        "marca un número de teléfono",
        "¿dónde está el archivo report.pdf?",
        "no marques la pantalla",
        "no me muestres nada",
        "¿cuánto es 2+2?",
    ],
)
def test_eval_guidance_rejects_false_positives(utterance: str) -> None:
    assert parse_screen_guidance_request(utterance) is None


# ---------------------------------------------------------------------------
# 2. Silent mark UX: NO "Localizando..." / "Estoy ubicando..." pills
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "args",
    [
        {"action": "show", "goal": "nueva conversación", "preferred_shape": "circle"},
        {"action": "show", "goal": "botón enviar", "preferred_shape": "arrow"},
        {"action": "show", "goal": "guardar"},
        {"action": "clear"},
    ],
)
def test_eval_no_localizando_pill_for_mark_or_clear(args: dict[str, object]) -> None:
    assert LiveVoiceBridge._infer_tool_pill_label("guide_on_screen", args) == ""
    step = SimpleNamespace(tool_name="guide_on_screen", arguments=args, title="Localizando")
    assert _format_step_pill_label(step) == ""


def test_eval_note_pill_still_works() -> None:
    lbl = LiveVoiceBridge._infer_tool_pill_label(
        "guide_on_screen",
        {"action": "show", "preferred_shape": "note", "text": "Hola"},
    )
    assert "Escribiendo" in lbl


# ---------------------------------------------------------------------------
# 3. Tight circle/oval sizing evals (small text -> small mark, no giant balloons)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("lw", "lh", "max_rx", "max_ry"),
    [
        (16.0, 16.0, 12.0, 12.0),   # tiny icon
        (28.0, 14.0, 18.0, 10.5),   # short word ("OK", "Ver")
        (56.0, 14.0, 33.0, 10.5),   # single word ("Guardar")
        (132.0, 16.0, 72.0, 12.0),  # multi-word ("Nueva conversación")
        (180.0, 24.0, 96.0, 16.0),  # wide toolbar label
        (90.0, 48.0, 50.0, 28.0),   # larger button
        (0.0, 0.0, 12.5, 12.5),     # fallback radius
    ],
)
def test_eval_circle_radii_hug_target_tightly(lw: float, lh: float, max_rx: float, max_ry: float) -> None:
    rx, ry = ScreenGuidanceOverlayWidget._compute_circle_radii(lw, lh, pulse=0.0)
    assert rx <= max_rx, f"rx too big for ({lw}, {lh}): got {rx} > {max_rx}"
    assert ry <= max_ry, f"ry too big for ({lw}, {lh}): got {ry} > {max_ry}"
    if lw > 0.0 and lh > 0.0:
        # Must still enclose the target box cleanly
        assert rx * 2.0 >= lw
        assert ry * 2.0 >= lh


# ---------------------------------------------------------------------------
# 4. End-to-end OCR localization evals for "Nueva conversación" & dense UI
# ---------------------------------------------------------------------------


def test_eval_ocr_marks_nueva_conversacion_tightly_and_ignores_neighbors() -> None:
    ocr_boxes = {
        "ok": True,
        "width": 1920,
        "height": 1080,
        "words": [
            {"text": "Nueva", "x": 24, "y": 90, "w": 42, "h": 14},
            {"text": "conversación", "x": 71, "y": 90, "w": 92, "h": 14},
            {"text": "Buscar", "x": 24, "y": 122, "w": 46, "h": 14},
            {"text": "Ajustes", "x": 24, "y": 154, "w": 50, "h": 14},
            {"text": "Historial", "x": 24, "y": 186, "w": 58, "h": 14},
        ],
        "lines": [],
    }
    res = _match_guidance_target_in_ocr(
        "¿Dónde está nueva conversación?",
        ocr_boxes,
        1920,
        1080,
        preferred_shape="circle",
    )
    assert res["matched"] is True, res
    ann = res["annotation"]
    assert ann["shape"] == "circle"
    # Tight span around "Nueva conversación" (24..163 x 90..104 -> w=139, h=14)
    assert 130 <= ann["w"] <= 155
    assert 12 <= ann["h"] <= 20
    assert 80 <= ann["px"] <= 105
    assert 92 <= ann["py"] <= 102


def test_eval_ocr_marks_small_word_tightly_in_dense_row() -> None:
    ocr_boxes = {
        "ok": True,
        "width": 1920,
        "height": 1080,
        "words": [
            {"text": "Inicio", "x": 100, "y": 40, "w": 38, "h": 13},
            {"text": "Editar", "x": 168, "y": 40, "w": 38, "h": 13},
            {"text": "Ver", "x": 236, "y": 40, "w": 22, "h": 13},
            {"text": "Ayuda", "x": 288, "y": 40, "w": 40, "h": 13},
        ],
        "lines": [],
    }
    res = _match_guidance_target_in_ocr("marca Ver", ocr_boxes, 1920, 1080, preferred_shape="circle")
    assert res["matched"] is True, res
    ann = res["annotation"]
    assert 20 <= ann["w"] <= 30
    assert 11 <= ann["h"] <= 18
    assert 240 <= ann["px"] <= 255
