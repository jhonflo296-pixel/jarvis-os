"""Unit tests for v137 stale UIA cache recovery inside guide_on_screen."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from jarvis.tools import visual_agent as vis_mod
from jarvis.tools.registry import InMemoryToolRegistry
from jarvis.tools.visual_agent import (
    clear_guidance_uia_cache,
    register_visual_agent_tools,
)


class _FakeCapture:
    screen_enabled = True

    def capture_screen(self, **_kw: Any) -> dict[str, Any]:
        return {
            "ok": True,
            "jpeg_bytes": b"fake-jpeg",
            "width": 1920,
            "height": 1080,
            "monitor_left": 0,
            "monitor_top": 0,
            "window_title": "YouTube - Google Chrome",
            "screen_changed": True,
        }


class _EmptySecrets:
    def get_secret(self, _key: str) -> str | None:
        return None


def test_guide_recovers_from_stale_uia_cache_on_miss(tmp_path: Path, monkeypatch: Any) -> None:
    clear_guidance_uia_cache()
    calls = {"n": 0}

    def _fake_uia_query(_win_ctx: dict[str, Any], *, window_hint: str = "", timeout_s: float = 0.32):
        calls["n"] += 1
        if calls["n"] == 1:
            # Stale cached view lacks "Suscribirse"
            return (
                [{"name": "Inicio", "control_type": "Button", "x": 20, "y": 80, "w": 60, "h": 24}],
                {"window_title": "YouTube - Google Chrome", "cache_hit": True},
            )
        # Fresh scan after recovery exposes "Suscribirse"
        return (
            [
                {"name": "Inicio", "control_type": "Button", "x": 20, "y": 80, "w": 60, "h": 24},
                {
                    "name": "Suscribirse",
                    "control_type": "Button",
                    "x": 420,
                    "y": 640,
                    "w": 96,
                    "h": 30,
                    "x_norm": 244,
                    "y_norm": 606,
                    "w_norm": 50,
                    "h_norm": 28,
                },
            ],
            {"window_title": "YouTube - Google Chrome", "cache_hit": False},
        )

    monkeypatch.setattr(vis_mod, "_query_guidance_uia_controls", _fake_uia_query)
    monkeypatch.setattr(
        vis_mod,
        "_resolve_guidance_window_context",
        lambda *_a, **_kw: {
            "anchor_hwnd": 0,
            "anchor_title": "YouTube - Google Chrome",
            "anchor_rect": None,
            "dpi_scale": 1.0,
            "monitor_index": 1,
            "monitor_bounds": {"left": 0, "top": 0, "width": 1920, "height": 1080},
        },
    )

    reg = InMemoryToolRegistry()
    register_visual_agent_tools(
        reg,
        capture_service=_FakeCapture(),  # type: ignore[arg-type]
        secrets=_EmptySecrets(),  # type: ignore[arg-type]
        data_dir=tmp_path,
    )
    handler = reg.get("guide_on_screen").handler
    res = handler({"action": "show", "goal": "Suscribirse", "preferred_shape": "circle"})
    assert calls["n"] == 2
    assert res["found"] is True
    assert res["localization_source"] == "uia"
    assert res["timing_ms"].get("uia_cache_recovered") == 1.0
    clear_guidance_uia_cache()


def test_guide_does_not_retry_when_uia_hit_is_already_fresh(tmp_path: Path, monkeypatch: Any) -> None:
    clear_guidance_uia_cache()
    calls = {"n": 0}

    def _fake_uia_query(_win_ctx: dict[str, Any], *, window_hint: str = "", timeout_s: float = 0.32):
        calls["n"] += 1
        return (
            [{"name": "Inicio", "control_type": "Button", "x": 20, "y": 80, "w": 60, "h": 24}],
            {"window_title": "YouTube - Google Chrome", "cache_hit": False},
        )

    monkeypatch.setattr(vis_mod, "_query_guidance_uia_controls", _fake_uia_query)
    monkeypatch.setattr(
        vis_mod,
        "_resolve_guidance_window_context",
        lambda *_a, **_kw: {
            "anchor_hwnd": 0,
            "anchor_title": "YouTube - Google Chrome",
            "anchor_rect": None,
            "dpi_scale": 1.0,
            "monitor_index": 1,
            "monitor_bounds": {"left": 0, "top": 0, "width": 1920, "height": 1080},
        },
    )

    reg = InMemoryToolRegistry()
    register_visual_agent_tools(
        reg,
        capture_service=_FakeCapture(),  # type: ignore[arg-type]
        secrets=_EmptySecrets(),  # type: ignore[arg-type]
        data_dir=tmp_path,
    )
    handler = reg.get("guide_on_screen").handler
    handler({"action": "show", "goal": "ElementoInexistente", "preferred_shape": "circle"})
    assert calls["n"] == 1
    clear_guidance_uia_cache()
