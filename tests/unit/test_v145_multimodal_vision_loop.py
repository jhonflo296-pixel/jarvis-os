"""Unit tests for v145 direct multimodal vision loop (Skydive-style, selector-free)."""

from __future__ import annotations

import threading
from collections.abc import Sequence
from typing import Any

import pytest

from jarvis.core.multimodal_vision_loop import (
    DirectMultimodalVisionLoop,
    FrameObservation,
    VisionLoopAction,
    VisionLoopStepRecord,
    actions_are_similar,
    compute_frame_digest,
)
from jarvis.core.skydive_v127 import IrreversibleActionGate


def _make_obs(payload: bytes, title: str = "Navegador") -> FrameObservation:
    return FrameObservation(
        frame_bytes=payload,
        width=1920,
        height=1080,
        window_title=title,
    )


def test_frame_observation_digest_and_pixel_coords() -> None:
    obs = _make_obs(b"frame-alpha", title="Editor")
    assert obs.digest == compute_frame_digest(b"frame-alpha")
    assert len(obs.digest) == 32  # 16 bytes -> 32 hex chars
    assert obs.pixel_coords(0.5, 0.5) == (960, 540)
    assert obs.pixel_coords(-0.2, 1.5) == (0, 1079)
    meta = obs.metadata_dict()
    assert meta["window_title"] == "Editor"
    assert meta["byte_len"] == len(b"frame-alpha")
    assert "frame_bytes" not in meta


def test_actions_are_similar_variants() -> None:
    c1 = VisionLoopAction(kind="click", x_norm=0.50, y_norm=0.50)
    c2 = VisionLoopAction(kind="click", x_norm=0.52, y_norm=0.49)
    c3 = VisionLoopAction(kind="click", x_norm=0.80, y_norm=0.20)
    assert actions_are_similar(c1, c2, coord_tolerance=0.04) is True
    assert actions_are_similar(c1, c3, coord_tolerance=0.04) is False

    t1 = VisionLoopAction(kind="type", text="Hola")
    t2 = VisionLoopAction(kind="type", text="  hola ")
    t3 = VisionLoopAction(kind="type", text="Adios")
    assert actions_are_similar(t1, t2) is True
    assert actions_are_similar(t1, t3) is False

    d1 = VisionLoopAction(kind="done", reason="ok")
    assert actions_are_similar(d1, d1) is False


def test_full_observe_reason_act_done_cycle() -> None:
    frames = iter([_make_obs(b"f1"), _make_obs(b"f2"), _make_obs(b"f3")])
    executed: list[tuple[VisionLoopAction, str]] = []
    seen_histories: list[int] = []

    actions = iter(
        [
            VisionLoopAction(kind="click", x_norm=0.25, y_norm=0.40, reason="abrir cuadro de búsqueda", confidence=0.92),
            VisionLoopAction(kind="type", text="clima", reason="escribir consulta", confidence=0.88),
            VisionLoopAction(kind="done", reason="resultados visibles en pantalla", confidence=0.97),
        ]
    )

    def reason_fn(
        obs: FrameObservation,
        history: Sequence[VisionLoopStepRecord],
        goal: str,
        replan_hint: str,
    ) -> VisionLoopAction:
        assert goal == "buscar clima"
        assert replan_hint == ""
        assert obs.frame_bytes
        seen_histories.append(len(history))
        return next(actions)

    def act_fn(action: VisionLoopAction, obs: FrameObservation) -> dict[str, Any]:
        executed.append((action, obs.digest))
        return {"ok": True, "kind": action.kind}

    loop = DirectMultimodalVisionLoop(
        capture_fn=lambda: next(frames),
        reason_fn=reason_fn,
        act_fn=act_fn,
        max_steps=6,
    )
    result = loop.run("buscar clima")

    assert result.ok is True
    assert result.status == "completed"
    assert len(result.steps) == 3
    assert seen_histories == [0, 1, 2]
    assert len(executed) == 2
    assert executed[0][0].kind == "click"
    assert executed[1][0].kind == "type"
    assert result.steps[0].screen_changed is True
    assert result.steps[1].screen_changed is True
    assert result.steps[2].executed is False
    assert result.stall_events == 0
    assert result.final_action is not None and result.final_action.kind == "done"


def test_stall_detection_emits_spanish_replan_hint_and_recovers() -> None:
    # First 3 captures stay identical (two blind clicks produce no change);
    # after alternative hotkey, frame changes and loop completes.
    frames = iter(
        [
            _make_obs(b"stuck-frame", title="Configuración"),
            _make_obs(b"stuck-frame", title="Configuración"),
            _make_obs(b"stuck-frame", title="Configuración"),
            _make_obs(b"new-frame", title="Configuración"),
        ]
    )
    received_hints: list[str] = []
    act_calls: list[str] = []

    scripted = iter(
        [
            VisionLoopAction(kind="click", x_norm=0.50, y_norm=0.50, reason="pulsar botón", confidence=0.85),
            VisionLoopAction(kind="click", x_norm=0.51, y_norm=0.49, reason="reintentar botón", confidence=0.82),
            VisionLoopAction(kind="hotkey", text="ctrl+f", reason="usar búsqueda visual alternativa", confidence=0.90),
            VisionLoopAction(kind="done", reason="alternativa funcionó", confidence=0.95),
        ]
    )

    def reason_fn(
        obs: FrameObservation,
        history: Sequence[VisionLoopStepRecord],
        goal: str,
        replan_hint: str,
    ) -> VisionLoopAction:
        received_hints.append(replan_hint)
        return next(scripted)

    loop = DirectMultimodalVisionLoop(
        capture_fn=lambda: next(frames),
        reason_fn=reason_fn,
        act_fn=lambda a, _o: act_calls.append(a.kind) or {"ok": True},
        stall_threshold=2,
        max_steps=6,
    )
    result = loop.run("abrir opción avanzada")

    assert result.ok is True
    assert result.status == "completed"
    assert result.stall_events == 1
    assert received_hints[0] == ""
    assert received_hints[1] == ""
    assert "no cambió" in received_hints[2]
    assert "alternativa visual" in received_hints[2]
    assert "Configuración" in received_hints[2]
    assert received_hints[3] == ""  # Reset after frame changed
    assert act_calls == ["click", "click", "hotkey"]
    assert result.steps[0].stalled_count == 1
    assert result.steps[1].stalled_count == 2
    assert result.steps[2].screen_changed is True
    assert result.steps[2].stalled_count == 0


def test_explicit_replan_action_tracks_count_without_acting() -> None:
    frames = iter([_make_obs(b"a"), _make_obs(b"b")])
    scripted = iter(
        [
            VisionLoopAction(kind="replan", reason="el modal tapa el botón", confidence=0.4),
            VisionLoopAction(kind="hotkey", text="escape", reason="cerrar modal", confidence=0.9),
            VisionLoopAction(kind="done", reason="listo", confidence=0.95),
        ]
    )
    seen_hints: list[str] = []
    act_calls: list[str] = []

    loop = DirectMultimodalVisionLoop(
        capture_fn=lambda: next(frames),
        reason_fn=lambda _o, _h, _g, hint: (seen_hints.append(hint), next(scripted))[1],
        act_fn=lambda a, _o: act_calls.append(a.kind) or {"ok": True},
    )
    result = loop.run("continuar flujo")

    assert result.ok is True
    assert result.status == "completed"
    assert result.replan_count == 1
    assert act_calls == ["hotkey"]
    assert "el modal tapa el botón" in seen_hints[1]


def test_low_confidence_pauses_with_await_user_instead_of_acting() -> None:
    act_called = False

    def act_fn(_a: VisionLoopAction, _o: FrameObservation) -> dict[str, Any]:
        nonlocal act_called
        act_called = True
        return {}

    loop = DirectMultimodalVisionLoop(
        capture_fn=lambda: _make_obs(b"ambiguous"),
        reason_fn=lambda _o, _h, _g, _hint: VisionLoopAction(
            kind="click",
            x_norm=0.33,
            y_norm=0.66,
            reason="posible icono de archivo",
            confidence=0.30,
        ),
        act_fn=act_fn,
        min_confidence=0.60,
    )
    result = loop.run("abrir informe")

    assert result.ok is True
    assert result.status == "awaiting_user"
    assert act_called is False
    assert result.final_action is not None
    assert result.final_action.kind == "await_user"
    assert "0.30" in result.message
    assert "0.60" in result.message


def test_cancellation_stops_before_reasoning_and_mid_turn() -> None:
    pre_cancel = threading.Event()
    pre_cancel.set()
    captured = False

    def capture_pre() -> FrameObservation:
        nonlocal captured
        captured = True
        return _make_obs(b"x")

    loop_pre = DirectMultimodalVisionLoop(
        capture_fn=capture_pre,
        reason_fn=lambda _o, _h, _g, _hint: VisionLoopAction(kind="done"),
        act_fn=lambda _a, _o: {},
        cancel_event=pre_cancel,
    )
    res_pre = loop_pre.run("test")
    assert res_pre.ok is False
    assert res_pre.status == "cancelled"
    assert captured is False

    mid_cancel = threading.Event()
    acted = False

    def reason_and_cancel(_o: FrameObservation, _h: Sequence[VisionLoopStepRecord], _g: str, _hint: str) -> VisionLoopAction:
        mid_cancel.set()
        return VisionLoopAction(kind="click", x_norm=0.1, y_norm=0.1, confidence=0.95)

    def act_mid(_a: VisionLoopAction, _o: FrameObservation) -> dict[str, Any]:
        nonlocal acted
        acted = True
        return {}

    loop_mid = DirectMultimodalVisionLoop(
        capture_fn=lambda: _make_obs(b"frame"),
        reason_fn=reason_and_cancel,
        act_fn=act_mid,
    )
    res_mid = loop_mid.run("test", cancel_event=mid_cancel)
    assert res_mid.ok is False
    assert res_mid.status == "cancelled"
    assert acted is False


def test_max_steps_bounds_execution() -> None:
    counter = 0

    def capture() -> FrameObservation:
        nonlocal counter
        counter += 1
        return _make_obs(f"frame-{counter}".encode())

    loop = DirectMultimodalVisionLoop(
        capture_fn=capture,
        reason_fn=lambda _o, _h, _g, _hint: VisionLoopAction(
            kind="scroll", text="down", reason="buscar elemento", confidence=0.8
        ),
        act_fn=lambda _a, _o: {"ok": True},
        max_steps=3,
    )
    result = loop.run("encontrar pie de página")

    assert result.ok is False
    assert result.status == "max_steps"
    assert len(result.steps) == 3
    assert "3" in result.message


def test_irreversible_action_gate_blocks_until_user_confirms() -> None:
    gate = IrreversibleActionGate()
    executed: list[str] = []

    frames = iter([_make_obs(b"inbox"), _make_obs(b"inbox"), _make_obs(b"sent")])
    critical = VisionLoopAction(
        kind="click",
        x_norm=0.85,
        y_norm=0.90,
        reason="enviar correo al cliente",
        confidence=0.96,
    )

    loop = DirectMultimodalVisionLoop(
        capture_fn=lambda: next(frames),
        reason_fn=lambda _o, history, _g, _hint: (
            critical if not history else VisionLoopAction(kind="done", reason="correo enviado", confidence=0.98)
        ),
        act_fn=lambda a, _o: executed.append(a.reason) or {"ok": True},
        confirmation_gate=gate,
    )

    paused = loop.run("enviar correo")
    assert paused.ok is True
    assert paused.status == "awaiting_user"
    assert paused.requires_confirmation is True
    assert "enviar correo al cliente" in paused.confirmation_prompt_es
    assert executed == []

    # User explicitly confirms -> gate permits the exact pending action once.
    assert gate.handle_confirmation_reply("sí, confirmo") is True

    resumed = loop.run("enviar correo")
    assert resumed.ok is True
    assert resumed.status == "completed"
    assert executed == ["enviar correo al cliente"]


def test_invalid_configuration_and_callback_error_safety() -> None:
    with pytest.raises(ValueError):
        DirectMultimodalVisionLoop(
            capture_fn=lambda: _make_obs(b"x"),
            reason_fn=lambda _o, _h, _g, _hint: VisionLoopAction(kind="done"),
            act_fn=lambda _a, _o: {},
            max_steps=0,
        )

    with pytest.raises(ValueError):
        VisionLoopAction(kind="invalid")  # type: ignore[arg-type]

    loop = DirectMultimodalVisionLoop(
        capture_fn=lambda: _make_obs(b"x"),
        reason_fn=lambda _o, _h, _g, _hint: VisionLoopAction(kind="click", x_norm=0.5, y_norm=0.5, confidence=0.9),
        act_fn=lambda _a, _o: (_ for _ in ()).throw(RuntimeError("input failed")),
    )
    res = loop.run("pulsar")
    assert res.ok is False
    assert res.status == "error"
    assert "RuntimeError: input failed" in res.error
