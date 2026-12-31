"""Tests for NOVA v158 (non-chess): fast direct draw_on_canvas reroute & voice budget integrity."""

from __future__ import annotations

import asyncio
import json
import threading
from types import SimpleNamespace
from typing import Any

from jarvis.voice.live_session import (
    LIVE_FAST_TOOLS,
    VOICE_LIVE_COMPACT_INSTRUCTION,
    LiveVoiceBridge,
)


def test_v158_live_session_reroutes_canvas_draw_to_draw_on_canvas() -> None:
    class _Reg:
        def __init__(self) -> None:
            self._specs = {
                "draw_on_canvas": SimpleNamespace(name="draw_on_canvas", handler=lambda a: {"ok": True}),
                "operate_screen_and_web": SimpleNamespace(name="operate_screen_and_web", handler=lambda a: {"ok": True}),
            }

        def get_spec(self, name: str) -> Any:
            return self._specs.get(name)

    bridge = object.__new__(LiveVoiceBridge)
    bridge.runtime = SimpleNamespace(
        registry=_Reg(),
        voice=SimpleNamespace(skydive_speed="turbo", skydive_action_mode="act"),
        event_bus=None,
        orchestrator=None,
    )
    bridge._voice_control_state = "listening"
    bridge._visual_paused = False
    bridge._visual_op_lock = threading.Lock()
    bridge._local_text_inflight = False
    bridge._last_user_utterance = ""
    bridge._emit_speculative_action_readiness = lambda *_a, **_kw: None  # type: ignore[method-assign]
    bridge._get_effective_active_window_title = lambda: "Paint"  # type: ignore[method-assign]

    canvas_calls: list[dict[str, Any]] = []

    async def _fake_draw(draw_args: dict[str, Any]) -> dict[str, Any]:
        canvas_calls.append(dict(draw_args))
        return {"ok": True, "verified": True, "route": "draw_on_canvas"}

    bridge._run_canvas_draw_operator = _fake_draw  # type: ignore[method-assign]

    res = asyncio.run(
        bridge._run_voice_tool_body(
            "operate_screen_and_web",
            {"goal": "Dibuja un reloj en Paint", "target_app": "Paint"},
        )
    )
    assert res["ok"] is True
    assert len(canvas_calls) == 1
    assert canvas_calls[0]["clear_stale_stop"] is True

    # Normal web/UI clicks stay on operate_screen_and_web
    assert bridge._maybe_reroute_to_draw_on_canvas({"goal": "Abre YouTube y reproduce música"}) is None
    assert (
        bridge._maybe_reroute_to_draw_on_canvas(
            {"goal": "Dibuja un reloj", "start_url": "https://example.com"}
        )
        is None
    )

    # Voice instruction & fast tool budgets remain strictly intact
    assert len(VOICE_LIVE_COMPACT_INSTRUCTION) <= 3920
    assert "drag_drop" not in VOICE_LIVE_COMPACT_INSTRUCTION
    assert len(LIVE_FAST_TOOLS) <= 8
    raw_tools = json.dumps([t.model_dump(exclude_none=True) for t in LIVE_FAST_TOOLS], ensure_ascii=False)
    assert len(raw_tools.encode("utf-8")) < 3940
