"""Unit tests for v136 guide_on_screen UIA short-TTL cache and latency optimization."""

from __future__ import annotations

import os
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from jarvis.tools import visual_agent as vis_mod
from jarvis.tools.registry import InMemoryToolRegistry
from jarvis.tools.visual_agent import (
    _GUIDE_UIA_CACHE,
    _GUIDE_UIA_CACHE_MAX_ENTRIES,
    _GUIDE_UIA_CACHE_TTL_S,
    _query_guidance_uia_controls,
    clear_guidance_uia_cache,
    register_visual_agent_tools,
)

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")


_YOUTUBE_CONTROLS = [
    {"name": "Suscribirse", "role": "Button", "rect": {"x": 420, "y": 640, "w": 78, "h": 15}},
    {"name": "Me gusta", "role": "Button", "rect": {"x": 620, "y": 640, "w": 64, "h": 15}},
    {"name": "Compartir", "role": "Button", "rect": {"x": 718, "y": 640, "w": 68, "h": 15}},
]


@pytest.fixture(autouse=True)
def _clean_uia_cache() -> Any:
    clear_guidance_uia_cache()
    yield
    clear_guidance_uia_cache()


def _make_ctx(
    hwnd: int = 13601,
    title: str = "YouTube - Google Chrome",
    rect: dict[str, int] | None = None,
) -> dict[str, Any]:
    return {
        "anchor_hwnd": hwnd,
        "anchor_title": title,
        "anchor_rect": rect if rect is not None else {"x": 0, "y": 0, "w": 1920, "h": 1080},
        "monitor_bounds": {"left": 0, "top": 0, "width": 1920, "height": 1080},
    }


def test_guidance_uia_cache_constants() -> None:
    assert _GUIDE_UIA_CACHE_TTL_S == pytest.approx(0.40)
    assert _GUIDE_UIA_CACHE_MAX_ENTRIES == 8


def test_consecutive_queries_hit_cache_under_1ms(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[float] = []

    def _fake_snapshot(*_a: Any, **kw: Any) -> list[dict[str, Any]]:
        calls.append(float(kw.get("timeout_s", -1.0)))
        return [dict(c) for c in _YOUTUBE_CONTROLS]

    monkeypatch.setattr(vis_mod, "_snapshot_foreground_uia_controls", _fake_snapshot)
    ctx = _make_ctx()

    c1, m1 = _query_guidance_uia_controls(ctx, window_hint="YouTube")
    assert len(calls) == 1
    assert m1["cache_hit"] is False
    assert [c["name"] for c in c1] == ["Suscribirse", "Me gusta", "Compartir"]

    t0 = time.perf_counter()
    c2, m2 = _query_guidance_uia_controls(ctx, window_hint="YouTube")
    elapsed_ms = (time.perf_counter() - t0) * 1000.0

    assert len(calls) == 1
    assert m2["cache_hit"] is True
    assert [c["name"] for c in c2] == ["Suscribirse", "Me gusta", "Compartir"]
    assert elapsed_ms < 1.0, f"Cache hit took too long: {elapsed_ms:.3f} ms"


def test_cache_ttl_expiration(monkeypatch: pytest.MonkeyPatch) -> None:
    now = [100.0]
    calls = 0

    def _fake_snapshot(*_a: Any, **_kw: Any) -> list[dict[str, Any]]:
        nonlocal calls
        calls += 1
        return [dict(c) for c in _YOUTUBE_CONTROLS]

    monkeypatch.setattr(vis_mod.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(vis_mod, "_snapshot_foreground_uia_controls", _fake_snapshot)
    ctx = _make_ctx()

    _, m1 = _query_guidance_uia_controls(ctx, window_hint="YouTube")
    assert calls == 1
    assert m1["cache_hit"] is False

    now[0] = 100.39
    _, m2 = _query_guidance_uia_controls(ctx, window_hint="YouTube")
    assert calls == 1
    assert m2["cache_hit"] is True

    now[0] = 100.41
    _, m3 = _query_guidance_uia_controls(ctx, window_hint="YouTube")
    assert calls == 2
    assert m3["cache_hit"] is False


def test_cache_invalidation_on_window_title_rect_and_hint(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = 0

    def _fake_snapshot(*_a: Any, **_kw: Any) -> list[dict[str, Any]]:
        nonlocal calls
        calls += 1
        return [dict(c) for c in _YOUTUBE_CONTROLS]

    monkeypatch.setattr(vis_mod, "_snapshot_foreground_uia_controls", _fake_snapshot)

    base = _make_ctx(hwnd=13602, title="YouTube - Chrome", rect={"x": 0, "y": 0, "w": 1920, "h": 1080})
    _query_guidance_uia_controls(base, window_hint="YouTube")
    assert calls == 1

    # Same key -> hit
    _query_guidance_uia_controls(base, window_hint="YouTube")
    assert calls == 1

    # Changed hwnd -> miss
    _query_guidance_uia_controls(_make_ctx(hwnd=13603, title="YouTube - Chrome"), window_hint="YouTube")
    assert calls == 2

    # Changed title -> miss
    _query_guidance_uia_controls(_make_ctx(hwnd=13602, title="X - Chrome"), window_hint="YouTube")
    assert calls == 3

    # Changed rect -> miss
    _query_guidance_uia_controls(
        _make_ctx(hwnd=13602, title="YouTube - Chrome", rect={"x": 20, "y": 10, "w": 1280, "h": 720}),
        window_hint="YouTube",
    )
    assert calls == 4

    # Changed window_hint -> miss
    _query_guidance_uia_controls(base, window_hint="Chrome")
    assert calls == 5


def test_clear_guidance_uia_cache_forces_rescan(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = 0

    def _fake_snapshot(*_a: Any, **_kw: Any) -> list[dict[str, Any]]:
        nonlocal calls
        calls += 1
        return [dict(c) for c in _YOUTUBE_CONTROLS]

    monkeypatch.setattr(vis_mod, "_snapshot_foreground_uia_controls", _fake_snapshot)
    ctx = _make_ctx(hwnd=13604)

    _query_guidance_uia_controls(ctx, window_hint="YouTube")
    assert calls == 1
    _query_guidance_uia_controls(ctx, window_hint="YouTube")
    assert calls == 1

    clear_guidance_uia_cache()
    _, m_after = _query_guidance_uia_controls(ctx, window_hint="YouTube")
    assert calls == 2
    assert m_after["cache_hit"] is False


def test_cache_caps_at_8_entries_and_evicts_oldest(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[int] = []

    def _fake_snapshot(*_a: Any, **kw: Any) -> list[dict[str, Any]]:
        calls.append(int(kw.get("expected_hwnd") or 0))
        return [dict(c) for c in _YOUTUBE_CONTROLS]

    monkeypatch.setattr(vis_mod, "_snapshot_foreground_uia_controls", _fake_snapshot)

    for i in range(10):
        _query_guidance_uia_controls(_make_ctx(hwnd=14000 + i), window_hint="")

    assert len(_GUIDE_UIA_CACHE) == 8
    assert len(calls) == 10

    # Newest 8 are still cached
    _, m_newest = _query_guidance_uia_controls(_make_ctx(hwnd=14009), window_hint="")
    assert m_newest["cache_hit"] is True
    assert len(calls) == 10

    # Oldest entry (14000) was evicted
    _, m_oldest = _query_guidance_uia_controls(_make_ctx(hwnd=14000), window_hint="")
    assert m_oldest["cache_hit"] is False
    assert len(calls) == 11


def test_cache_does_not_store_empty_results_or_leak_mutations(monkeypatch: pytest.MonkeyPatch) -> None:
    seq = iter([[], [dict(c) for c in _YOUTUBE_CONTROLS]])

    def _fake_snapshot(*_a: Any, **_kw: Any) -> list[dict[str, Any]]:
        return next(seq)

    monkeypatch.setattr(vis_mod, "_snapshot_foreground_uia_controls", _fake_snapshot)
    ctx = _make_ctx(hwnd=13605)

    c_empty, m_empty = _query_guidance_uia_controls(ctx, window_hint="YouTube")
    assert c_empty == []
    assert m_empty["cache_hit"] is False

    c_real, m_real = _query_guidance_uia_controls(ctx, window_hint="YouTube")
    assert len(c_real) == 3
    assert m_real["cache_hit"] is False

    # Mutate returned objects and confirm cache stays intact
    c_real[0]["name"] = "CORRUPTED"
    m_real["window_title"] = "CORRUPTED"
    c_hit, m_hit = _query_guidance_uia_controls(ctx, window_hint="YouTube")
    assert m_hit["cache_hit"] is True
    assert c_hit[0]["name"] == "Suscribirse"
    assert m_hit["window_title"] == "YouTube - Google Chrome"


def test_cache_thread_safety(monkeypatch: pytest.MonkeyPatch) -> None:
    def _fake_snapshot(*_a: Any, **_kw: Any) -> list[dict[str, Any]]:
        return [dict(c) for c in _YOUTUBE_CONTROLS]

    monkeypatch.setattr(vis_mod, "_snapshot_foreground_uia_controls", _fake_snapshot)
    errors: list[Exception] = []

    def _worker(tid: int) -> None:
        try:
            for j in range(25):
                _query_guidance_uia_controls(_make_ctx(hwnd=15000 + ((tid + j) % 10)), window_hint="YT")
        except Exception as exc:
            errors.append(exc)

    threads = [threading.Thread(target=_worker, args=(i,)) for i in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=5.0)

    assert errors == []
    assert len(_GUIDE_UIA_CACHE) <= 8


def test_guide_on_screen_uses_032_timeout_and_reuses_uia_cache(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    seen_timeouts: list[float] = []
    guidance_events: list[dict[str, Any]] = []
    bar_text_events: list[dict[str, Any]] = []

    def _fake_snapshot(*_a: Any, **kw: Any) -> list[dict[str, Any]]:
        seen_timeouts.append(float(kw.get("timeout_s", -1.0)))
        return [dict(c) for c in _YOUTUBE_CONTROLS]

    monkeypatch.setattr(vis_mod, "get_foreground_hwnd", lambda: 13699)
    monkeypatch.setattr(vis_mod, "get_foreground_window_title", lambda: "YouTube - Google Chrome")
    monkeypatch.setattr(
        vis_mod,
        "_get_window_rect_for_hwnd",
        lambda _hwnd: {"x": 0, "y": 0, "w": 1920, "h": 1080},
    )
    monkeypatch.setattr(vis_mod, "_get_dpi_scale_for_hwnd", lambda _hwnd: 1.0)
    monkeypatch.setattr(vis_mod, "_snapshot_foreground_uia_controls", _fake_snapshot)

    class _FakeBus:
        def publish(self, topic: str, payload: dict[str, Any]) -> None:
            if topic == "agent.guidance":
                guidance_events.append(dict(payload))
            elif topic == "agent.skydive_bar":
                bar_text_events.append(dict(payload))

    class _FakeCapture:
        screen_enabled = True

        def capture_screen(self, **_kw: Any) -> dict[str, Any]:
            raise AssertionError("Tier-1 UIA hit must not capture a screenshot")

    class _EmptySecrets:
        def get_secret(self, _key: str) -> str | None:
            return None

    reg = InMemoryToolRegistry()
    register_visual_agent_tools(
        reg,
        event_bus=_FakeBus(),
        capture_service=_FakeCapture(),  # type: ignore[arg-type]
        secrets=_EmptySecrets(),  # type: ignore[arg-type]
        voice=SimpleNamespace(skydive_silent_mode=True),
        data_dir=tmp_path,
    )
    handler = reg.get("guide_on_screen").handler

    r1 = handler({"action": "show", "goal": "marca Suscribirse", "preferred_shape": "circle"})
    assert r1["ok"] is True
    assert r1["found"] is True
    assert seen_timeouts == [pytest.approx(0.32)]

    r2 = handler({"action": "show", "goal": "marca Me gusta", "preferred_shape": "circle"})
    assert r2["ok"] is True
    assert r2["found"] is True
    # Second consecutive mark reuses UIA cache: zero extra UIA scan
    assert len(seen_timeouts) == 1
    assert r2["timing_ms"]["uia_ms"] < 5.0
    assert len(guidance_events) == 2
    assert [e for e in bar_text_events if e.get("action") == "text"] == []
