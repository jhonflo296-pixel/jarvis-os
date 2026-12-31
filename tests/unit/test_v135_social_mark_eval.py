"""Comprehensive multi-platform social UI evaluation suite for v135 visual marking.

Covers YouTube, X/Twitter, Instagram, TikTok, Facebook, Reddit, and LinkedIn:
- tight circle fit around real UI control sizes (no giant balloons)
- zero bleed across adjacent buttons, stacked menu rows, or delimiters
- natural Spanish marking requests route cleanly to guide_on_screen
- zero unwanted "Señalé ..." / "Localizando ..." / "Señalando…" screen text when marking
"""

from __future__ import annotations

import os
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from jarvis.core.orchestrator import _format_step_pill_label
from jarvis.providers.llm import parse_screen_guidance_request
from jarvis.tools.registry import InMemoryToolRegistry
from jarvis.tools.visual_agent import _match_guidance_target_in_ocr, register_visual_agent_tools
from jarvis.ui.guidance_overlay import ScreenGuidanceOverlayWidget
from jarvis.voice.live_session import LiveVoiceBridge

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")


# ---------------------------------------------------------------------------
# 1. Realistic YouTube dense UI layout (player bar, actions row, left sidebar)
# ---------------------------------------------------------------------------

YOUTUBE_OCR_WORDS = [
    # Top header
    {"text": "Inicio", "x": 24, "y": 80, "w": 36, "h": 14},
    {"text": "Shorts", "x": 24, "y": 112, "w": 42, "h": 14},
    {"text": "Suscripciones", "x": 24, "y": 144, "w": 92, "h": 14},
    {"text": "Historial", "x": 24, "y": 176, "w": 56, "h": 14},
    # Dense action bar under video player (tight horizontal spacing)
    {"text": "Suscribirse", "x": 420, "y": 640, "w": 78, "h": 15},
    {"text": "Me", "x": 620, "y": 640, "w": 22, "h": 15},
    {"text": "gusta", "x": 646, "y": 640, "w": 38, "h": 15},
    {"text": "|", "x": 692, "y": 640, "w": 3, "h": 15},
    {"text": "Compartir", "x": 718, "y": 640, "w": 68, "h": 15},
    {"text": "Descargar", "x": 812, "y": 640, "w": 72, "h": 15},
    {"text": "Guardar", "x": 910, "y": 640, "w": 56, "h": 15},
    {"text": "Buscar", "x": 1120, "y": 24, "w": 48, "h": 15},
]


@pytest.mark.parametrize(
    ("query", "exp_px_range", "exp_py_range", "exp_w_range", "exp_h_range"),
    [
        ("marca Suscribirse", (445, 475), (640, 655), (72, 86), (13, 20)),
        ("¿dónde está Me gusta?", (635, 665), (640, 655), (56, 72), (13, 20)),
        ("marca Compartir", (740, 765), (640, 655), (62, 76), (13, 20)),
        ("señala Descargar", (835, 860), (640, 655), (66, 80), (13, 20)),
        ("marca Guardar", (928, 948), (640, 655), (50, 64), (13, 20)),
        ("¿dónde está Shorts?", (35, 56), (112, 126), (36, 50), (12, 19)),
        ("marca Suscripciones", (58, 82), (144, 158), (84, 102), (12, 19)),
        ("¿dónde está Buscar?", (1135, 1155), (24, 39), (42, 56), (13, 20)),
        ("marca Inicio", (32, 52), (80, 94), (30, 44), (12, 19)),
    ],
)
def test_youtube_dense_ui_tight_marks(
    query: str,
    exp_px_range: tuple[int, int],
    exp_py_range: tuple[int, int],
    exp_w_range: tuple[int, int],
    exp_h_range: tuple[int, int],
) -> None:
    ocr_boxes = {"ok": True, "width": 1920, "height": 1080, "words": YOUTUBE_OCR_WORDS, "lines": []}
    res = _match_guidance_target_in_ocr(query, ocr_boxes, 1920, 1080, preferred_shape="circle")
    assert res["matched"] is True, f"YouTube query failed: {query!r} -> {res}"
    ann = res["annotation"]
    assert ann["shape"] == "circle"
    assert exp_px_range[0] <= ann["px"] <= exp_px_range[1], f"{query}: px={ann['px']}"
    assert exp_py_range[0] <= ann["py"] <= exp_py_range[1], f"{query}: py={ann['py']}"
    assert exp_w_range[0] <= ann["w"] <= exp_w_range[1], f"{query}: w={ann['w']}"
    assert exp_h_range[0] <= ann["h"] <= exp_h_range[1], f"{query}: h={ann['h']}"
    # Rendered circle radii must tightly hug the element (no giant balloon)
    rx, ry = ScreenGuidanceOverlayWidget._compute_circle_radii(float(ann["w"]), float(ann["h"]), pulse=0.0)
    assert rx * 2.0 >= ann["w"]
    assert ry * 2.0 >= ann["h"]
    assert rx - ann["w"] * 0.5 <= 5.5
    assert ry - ann["h"] * 0.5 <= 4.0


def test_youtube_stacked_sidebar_and_delimiter_never_merge() -> None:
    ocr_boxes = {"ok": True, "width": 1920, "height": 1080, "words": YOUTUBE_OCR_WORDS, "lines": []}
    # Delimiter "|" separates "Me gusta" and "Compartir"
    assert _match_guidance_target_in_ocr("marca gusta Compartir", ocr_boxes, 1920, 1080)["matched"] is False
    # Adjacent stacked sidebar rows never merge
    assert _match_guidance_target_in_ocr("marca Inicio Shorts", ocr_boxes, 1920, 1080)["matched"] is False


# ---------------------------------------------------------------------------
# 2. Multi-platform social networks: X, Instagram, TikTok, Facebook, Reddit, LinkedIn
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("platform", "words", "query", "expected_w_bounds"),
    [
        (
            "X/Twitter",
            [
                {"text": "Publicar", "x": 140, "y": 420, "w": 58, "h": 15},
                {"text": "Responder", "x": 420, "y": 310, "w": 72, "h": 14},
                {"text": "Repostear", "x": 518, "y": 310, "w": 68, "h": 14},
                {"text": "Explorar", "x": 140, "y": 140, "w": 56, "h": 15},
                {"text": "Mensajes", "x": 140, "y": 220, "w": 64, "h": 15},
            ],
            "marca Publicar",
            (52, 66),
        ),
        (
            "Instagram",
            [
                {"text": "Seguir", "x": 620, "y": 180, "w": 44, "h": 14},
                {"text": "Mensaje", "x": 688, "y": 180, "w": 56, "h": 14},
                {"text": "Comentar", "x": 520, "y": 620, "w": 66, "h": 14},
                {"text": "Enviar", "x": 612, "y": 620, "w": 44, "h": 14},
                {"text": "Reels", "x": 40, "y": 240, "w": 38, "h": 14},
            ],
            "marca Seguir",
            (38, 52),
        ),
        (
            "TikTok",
            [
                {"text": "Para", "x": 48, "y": 120, "w": 30, "h": 14},
                {"text": "ti", "x": 82, "y": 120, "w": 12, "h": 14},
                {"text": "Siguiendo", "x": 48, "y": 156, "w": 66, "h": 14},
                {"text": "Amigos", "x": 48, "y": 192, "w": 50, "h": 14},
                {"text": "Comentarios", "x": 1220, "y": 540, "w": 82, "h": 14},
            ],
            "marca Comentarios",
            (74, 92),
        ),
        (
            "Facebook",
            [
                {"text": "Compartir", "x": 760, "y": 580, "w": 68, "h": 14},
                {"text": "Comentar", "x": 640, "y": 580, "w": 66, "h": 14},
                {"text": "Notificaciones", "x": 1580, "y": 26, "w": 92, "h": 14},
            ],
            "marca Notificaciones",
            (84, 102),
        ),
        (
            "Reddit",
            [
                {"text": "Unirse", "x": 1280, "y": 190, "w": 44, "h": 14},
                {"text": "Votar", "x": 410, "y": 400, "w": 38, "h": 14},
                {"text": "Responder", "x": 478, "y": 400, "w": 72, "h": 14},
            ],
            "marca Unirse",
            (38, 52),
        ),
        (
            "LinkedIn",
            [
                {"text": "Conectar", "x": 720, "y": 280, "w": 62, "h": 14},
                {"text": "Enviar", "x": 810, "y": 280, "w": 44, "h": 14},
                {"text": "Nueva", "x": 920, "y": 120, "w": 42, "h": 14},
                {"text": "conversación", "x": 966, "y": 120, "w": 88, "h": 14},
            ],
            "¿dónde está nueva conversación?",
            (126, 148),
        ),
    ],
)
def test_social_platforms_tight_mark_eval(
    platform: str,
    words: list[dict[str, object]],
    query: str,
    expected_w_bounds: tuple[int, int],
) -> None:
    assert parse_screen_guidance_request(query) is not None, f"{platform} phrase not parsed: {query!r}"
    ocr_boxes = {"ok": True, "width": 1920, "height": 1080, "words": words, "lines": []}
    res = _match_guidance_target_in_ocr(query, ocr_boxes, 1920, 1080, preferred_shape="circle")
    assert res["matched"] is True, f"{platform} failed: {query!r} -> {res}"
    ann = res["annotation"]
    assert expected_w_bounds[0] <= ann["w"] <= expected_w_bounds[1], f"{platform}: w={ann['w']}"
    rx, ry = ScreenGuidanceOverlayWidget._compute_circle_radii(float(ann["w"]), float(ann["h"]), pulse=0.0)
    assert rx - ann["w"] * 0.5 <= 5.5
    assert ry - ann["h"] * 0.5 <= 4.0


# ---------------------------------------------------------------------------
# 3. Silent marking end-to-end: guide_on_screen publishes guidance, ZERO bar text
# ---------------------------------------------------------------------------


def test_guide_on_screen_silent_mode_emits_zero_bar_text(tmp_path: Path) -> None:
    guidance_events: list[dict[str, object]] = []
    bar_text_events: list[dict[str, object]] = []

    class _FakeBus:
        def publish(self, topic: str, payload: dict[str, object]) -> None:
            if topic == "agent.guidance":
                guidance_events.append(dict(payload))
            elif topic == "agent.skydive_bar":
                bar_text_events.append(dict(payload))

    class _FakeCapture:
        screen_enabled = True

        def capture_screen(self, **_kw: Any) -> dict[str, Any]:
            return {
                "ok": True,
                "jpeg_bytes": b"fake-jpeg",
                "width": 1920,
                "height": 1080,
                "window_title": "YouTube - Google Chrome",
                "screen_changed": True,
            }

    class _EmptySecrets:
        def get_secret(self, _key: str) -> str | None:
            return None

    reg = InMemoryToolRegistry()
    voice_stub = SimpleNamespace(skydive_silent_mode=True)
    register_visual_agent_tools(
        reg,
        event_bus=_FakeBus(),
        capture_service=_FakeCapture(),  # type: ignore[arg-type]
        secrets=_EmptySecrets(),  # type: ignore[arg-type]
        voice=voice_stub,
        data_dir=tmp_path,
    )
    handler = reg.get("guide_on_screen").handler
    res = handler(
        {
            "action": "show",
            "goal": "Suscribirse",
            "preferred_shape": "circle",
            "override_guidance": {
                "found": True,
                "confidence": 0.96,
                "annotations": [
                    {"label": "Suscribirse", "shape": "circle", "x_norm": 240, "y_norm": 600, "w": 78, "h": 15}
                ],
            },
        }
    )
    assert res["ok"] is True
    assert res["found"] is True
    assert len(guidance_events) == 1
    assert [e for e in bar_text_events if e.get("action") == "text"] == []
    assert LiveVoiceBridge._infer_tool_pill_label("guide_on_screen", {"action": "show", "goal": "Suscribirse"}) == ""
    assert _format_step_pill_label(SimpleNamespace(tool_name="guide_on_screen", arguments={"goal": "Suscribirse"})) == ""
