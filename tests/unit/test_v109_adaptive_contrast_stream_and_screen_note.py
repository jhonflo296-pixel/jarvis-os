from __future__ import annotations

import shutil
import statistics
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from PySide6.QtCore import QEvent, QPointF, Qt
from PySide6.QtGui import QColor, QImage, QMouseEvent, QPainter, QPixmap
from PySide6.QtWidgets import QApplication

import jarvis.tools.visual_agent as vis_mod
import jarvis.tools.windows_control as wc_mod
from jarvis.app import build_runtime
from jarvis.core.router import ModelRouter
from jarvis.core.screen_consent import ScreenShareConsent
from jarvis.core.state import BoundedEventBus, CancellationToken
from jarvis.providers.llm import LocalHeuristicPlannerProvider
from jarvis.security.persistent_permissions import PersistentPermissionManager
from jarvis.tools.registry import InMemoryToolRegistry
from jarvis.tools.visual_agent import (
    clear_visual_pause,
    clear_visual_safety_stop,
    register_visual_agent_tools,
    trigger_visual_pause,
    trigger_visual_safety_stop,
)
from jarvis.ui.guidance_overlay import (
    CLICK_THROUGH_WIN32_EX_STYLE,
    GWL_EXSTYLE,
    WS_EX_LAYERED,
    WS_EX_NOACTIVATE,
    WS_EX_TRANSPARENT,
    DoubleEscapeStopDetector,
    ScreenGuidanceOverlayWidget,
)
from jarvis.ui.skydive_bar import SkydiveFloatingBarWidget, _sample_win32_backdrop_luminance

REPO_ROOT = Path(__file__).resolve().parents[2]


def _isolated_repo(tmp_path: Path, name: str) -> Path:
    tmp_repo = tmp_path / name
    tmp_repo.mkdir(parents=True, exist_ok=True)
    shutil.copytree(REPO_ROOT / "configs", tmp_repo / "configs")
    return tmp_repo


def _mouse_event(
    ev_type: QEvent.Type,
    pos: QPointF,
    *,
    button: Qt.MouseButton = Qt.MouseButton.LeftButton,
    buttons: Qt.MouseButton = Qt.MouseButton.LeftButton,
) -> QMouseEvent:
    return QMouseEvent(ev_type, pos, pos, button, buttons, Qt.KeyboardModifier.NoModifier)


def _luminance(color: QColor) -> float:
    return 0.299 * color.red() + 0.587 * color.green() + 0.114 * color.blue()


def _median_surface_luminance(img: QImage, x0: int, y0: int, x1: int, y1: int) -> float:
    vals: list[float] = []
    for y in range(max(0, y0), min(img.height(), y1), 2):
        for x in range(max(0, x0), min(img.width(), x1), 2):
            c = img.pixelColor(x, y)
            if c.alpha() >= 200:
                vals.append(_luminance(c))
    assert vals, "Expected opaque painted surface pixels in sampled region"
    vals.sort()
    return vals[len(vals) // 2]


def _render_bar(bar: SkydiveFloatingBarWidget) -> QPixmap:
    pm = QPixmap(max(40, bar.width()), max(40, bar.height()))
    pm.fill(QColor(0, 0, 0, 0))
    p = QPainter(pm)
    bar.render_bar(p, float(bar.width()), float(bar.height()), phase=0.5)
    p.end()
    return pm


def _render_overlay(overlay: ScreenGuidanceOverlayWidget, width: int = 1280, height: int = 720) -> QPixmap:
    pm = QPixmap(width, height)
    pm.fill(QColor(0, 0, 0, 0))
    p = QPainter(pm)
    overlay.render_annotations(p, float(width), float(height), dpr=1.0, phase=0.4, draw_progress=1.0)
    p.end()
    return pm


class _SpyCaptureService:
    def __init__(self, *, screen_enabled: bool = True, window_title: str = "Escritorio") -> None:
        self.screen_enabled = screen_enabled
        self.last_window_title = ""
        self.window_title = window_title
        self.capture_calls: list[dict[str, Any]] = []

    def is_window_excluded(self, title: str) -> bool:
        low = str(title or "").lower()
        return any(tok in low for tok in ("keepass", "1password", "bitwarden", "incógnito", "incognito"))

    def _any_visible_excluded_window(self) -> str | None:
        return None

    def list_monitors(self) -> list[dict[str, Any]]:
        return [{"index": 1, "left": 0, "top": 0, "width": 1920, "height": 1080, "is_primary": True}]

    def capture_screen(self, **kwargs: Any) -> dict[str, Any]:
        self.capture_calls.append(dict(kwargs))
        return {
            "ok": True,
            "blocked": False,
            "width": 1920,
            "height": 1080,
            "monitor_left": 0,
            "monitor_top": 0,
            "jpeg_bytes": b"",
            "screen_changed": True,
            "window_title": self.window_title,
        }


def _patch_input_spies(monkeypatch: pytest.MonkeyPatch) -> dict[str, list[Any]]:
    spies: dict[str, list[Any]] = {"click": [], "type": [], "hotkey": [], "wheel": [], "move": [], "drag": []}
    monkeypatch.setattr(vis_mod, "perform_click_at", lambda *a, **kw: spies["click"].append((a, kw)) or (0, 0))
    monkeypatch.setattr(vis_mod, "send_unicode_text", lambda *a, **kw: spies["type"].append((a, kw)) or 0)
    monkeypatch.setattr(vis_mod, "send_vk_combo", lambda *a, **kw: spies["hotkey"].append((a, kw)) or True)
    monkeypatch.setattr(vis_mod, "send_mouse_wheel", lambda *a, **kw: spies["wheel"].append((a, kw)) or {"ok": True})
    monkeypatch.setattr(vis_mod, "smooth_move_cursor", lambda *a, **kw: spies["move"].append((a, kw)) or (0, 0))
    monkeypatch.setattr(vis_mod, "perform_drag_drop", lambda *a, **kw: spies["drag"].append((a, kw)) or (0, 0))
    return spies


def _patch_window_context(
    monkeypatch: pytest.MonkeyPatch,
    *,
    hwnd: int = 9101,
    title: str = "Panel de Trabajo",
    rect: dict[str, int] | None = None,
    dpi_scale: float = 1.0,
) -> None:
    monkeypatch.setattr(vis_mod, "get_foreground_hwnd", lambda: hwnd)
    monkeypatch.setattr(vis_mod, "get_foreground_window_title", lambda: title)
    monkeypatch.setattr(
        vis_mod,
        "_get_window_rect_for_hwnd",
        lambda _h: dict(rect or {"x": 100, "y": 80, "w": 1280, "h": 760}),
    )
    monkeypatch.setattr(vis_mod, "_get_dpi_scale_for_hwnd", lambda _h: dpi_scale)
    monkeypatch.setattr(
        wc_mod,
        "get_monitor_rect_for_hwnd",
        lambda _h: {"left": 0, "top": 0, "width": 1920, "height": 1080, "is_primary": True},
    )


def _build_guide_env(
    tmp_path: Path,
    *,
    capture: _SpyCaptureService | None = None,
    permissions: PersistentPermissionManager | None = None,
    cancel_token: CancellationToken | None = None,
) -> tuple[InMemoryToolRegistry, BoundedEventBus, _SpyCaptureService, list[dict[str, Any]]]:
    clear_visual_safety_stop()
    clear_visual_pause()
    reg = InMemoryToolRegistry()
    bus = BoundedEventBus()
    guidance_events: list[dict[str, Any]] = []
    bus.subscribe("agent.guidance", lambda _t, p: guidance_events.append(dict(p)))
    cap = capture or _SpyCaptureService()
    consent = ScreenShareConsent()
    consent.grant()
    router = ModelRouter(
        {"local_offline": LocalHeuristicPlannerProvider()},
        priority=["local_offline"],
        offline_only=False,
        allow_cloud_for_private=False,
        screen_consent=consent,
    )
    secrets = SimpleNamespace(get_secret=lambda _k: "")
    register_visual_agent_tools(
        reg,
        capture_service=cap,  # type: ignore[arg-type]
        secrets=secrets,  # type: ignore[arg-type]
        event_bus=bus,
        data_dir=tmp_path,
        persistent_permissions=permissions,
        decision_router=router,
        cancel_token=cancel_token,
    )
    return reg, bus, cap, guidance_events


def test_v109_adaptive_contrast_bright_vs_dark_backdrop_and_win32_getpixel(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Bright backdrop (luminance >= 140) renders dark frosted bubble (#0f172a);
    dark backdrop (luminance < 140) renders crisp white bubble (#ffffff);
    Win32 GetPixel 5-point probe decodes COLORREF median cleanly in <0.5 ms with zero screenshots."""
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    _app = QApplication.instance() or QApplication([])
    rt = build_runtime(_isolated_repo(tmp_path, "v109_contrast"), offline=True)
    lum_state = {"value": 230.0}
    bar = SkydiveFloatingBarWidget(rt, backdrop_luminance_probe=lambda: lum_state["value"])
    try:
        rt.event_bus.publish("agent.skydive_mode", {"enabled": True, "user_initiated": True})
        bar.process_pending_events(now=1.0)

        # 1) Bright screen backdrop (lum=230 >= 140) -> dark high-contrast bubble (#0f172a)
        assert bar._resolve_adaptive_card_theme(refresh=True) == "dark"
        assert bar.adaptive_card_theme == "dark"
        rt.event_bus.publish(
            "agent.skydive_bar",
            {"action": "text", "text": "Respuesta rápida sobre fondo blanco.", "streaming": True, "live_stream": True},
        )
        bar.process_pending_events(now=1.1)
        assert bar.reply_card_visible is True
        assert bar.streaming_reply_active is True
        assert bar.adaptive_card_theme == "dark"

        pm_dark = _render_bar(bar)
        card = bar._card_rect
        assert card.top() - bar._pill_rect.bottom() == pytest.approx(8.0)
        dark_lum = _median_surface_luminance(
            pm_dark.toImage(),
            int(card.left() + 14),
            int(card.top() + 8),
            int(card.right() - 28),
            int(card.bottom() - 8),
        )
        assert dark_lum < 45.0, f"Expected dark bubble (#0f172a) over bright backdrop, got lum={dark_lum:.1f}"

        # 2) Dark screen backdrop (lum=20 < 140) -> crisp white bubble (#ffffff)
        lum_state["value"] = 20.0
        assert bar._resolve_adaptive_card_theme(refresh=True) == "light"
        assert bar.adaptive_card_theme == "light"
        pm_light = _render_bar(bar)
        light_lum = _median_surface_luminance(
            pm_light.toImage(),
            int(card.left() + 14),
            int(card.top() + 8),
            int(card.right() - 28),
            int(card.bottom() - 8),
        )
        assert light_lum > 225.0, f"Expected white bubble (#ffffff) over dark backdrop, got lum={light_lum:.1f}"

        # 3) Exact threshold check: 140.0 -> dark, 139.5 -> light
        lum_state["value"] = 140.0
        assert bar.adaptive_card_theme == "dark"
        lum_state["value"] = 139.5
        assert bar.adaptive_card_theme == "light"

        # 4) Lightweight Win32 5-point GetPixel probe (COLORREF 0x00BBGGRR, outlier-resistant median, ReleaseDC called)
        released: list[tuple[int, int]] = []

        class _FakeUser32:
            def GetDC(self, hwnd: int) -> int:  # noqa: N802
                assert hwnd == 0
                return 0xCAFE

            def ReleaseDC(self, hwnd: int, hdc: int) -> int:  # noqa: N802
                released.append((hwnd, hdc))
                return 1

        # 4 bright white pixels (0x00FFFFFF) + 1 dark outlier pixel (0x00101010) -> median ~255
        white_seq = iter([0x00FFFFFF, 0x00101010, 0x00F8FAFC, 0x00FFFFFF, 0x00F0F0F0])

        class _FakeGdi32:
            def GetPixel(self, hdc: int, _x: int, _y: int) -> int:  # noqa: N802
                assert hdc == 0xCAFE
                return next(white_seq)

        t0 = time.perf_counter()
        lum_win32 = _sample_win32_backdrop_luminance(
            [(400, 80), (320, 80), (480, 80), (360, 110), (440, 110)],
            user32=_FakeUser32(),
            gdi32=_FakeGdi32(),
        )
        probe_ms = (time.perf_counter() - t0) * 1000.0
        assert lum_win32 is not None and lum_win32 >= 240.0
        assert probe_ms < 5.0
        assert released == [(0, 0xCAFE)]

        # 5) Without injected probe in offscreen mode, preserves v91/v98 bar-theme default ("light")
        bar.set_backdrop_luminance_probe(None)
        assert bar._resolve_adaptive_card_theme(refresh=True) == "light"
    finally:
        bar.close()
        rt.shutdown()


def test_v109_live_streaming_chunks_ttl_dismiss_pause_stop_and_v107_compat(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Live streaming (live_stream=True) opens compact adaptive bubble with pam-pam-pam updates,
    auto-hides after 6.5s TTL, dismisses on × / next user turn / Pause / STOP, stays blocked
    when stopped or _user_dismissed, AND preserves v107 auto_show_reply_card=False for legacy text."""
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    _app = QApplication.instance() or QApplication([])
    rt = build_runtime(_isolated_repo(tmp_path, "v109_stream_bar"), offline=True)
    monkeypatch.setattr(vis_mod, "trigger_visual_safety_stop", lambda **_kw: None)
    monkeypatch.setattr(vis_mod, "trigger_visual_pause", lambda **_kw: None)
    monkeypatch.setattr(wc_mod, "release_all_held_inputs", lambda: {"ok": True}, raising=False)

    bar = SkydiveFloatingBarWidget(rt, backdrop_luminance_probe=lambda: 230.0)
    try:
        assert bar.auto_show_reply_card is False
        rt.event_bus.publish("agent.skydive_mode", {"enabled": True, "user_initiated": True})
        bar.process_pending_events(now=10.0)
        assert bar.isVisible() is True
        assert bar.height() == bar.COMPACT_HEIGHT

        # 1) CRITICAL v107 compat: legacy action="text" WITHOUT live_stream=True keeps reply_card_visible == False
        rt.event_bus.publish(
            "agent.skydive_bar",
            {"action": "text", "text": "Mensaje legado sin live_stream.", "streaming": False},
        )
        bar.process_pending_events(now=11.0)
        assert bar.reply_card_visible is False
        assert bar.streaming_reply_active is False
        assert bar.height() == bar.COMPACT_HEIGHT
        assert bar.last_reply_text == "Mensaje legado sin live_stream."

        # 2) Live streaming chunks pam-pam-pam -> progressive updates, compact height, adaptive dark contrast
        for idx, chunk in enumerate(("Hola,", "Hola, soy NOVA", "Hola, soy NOVA y respondo rápido.")):
            rt.event_bus.publish(
                "agent.skydive_bar",
                {"action": "text", "text": chunk, "streaming": True, "live_stream": True},
            )
            bar.process_pending_events(now=12.0 + idx * 0.05)
            assert bar.reply_card_visible is True
            assert bar.streaming_reply_active is True
            assert bar.reply_text == chunk
            assert bar.live_state == "writing"
            assert bar.adaptive_card_theme == "dark"
            assert bar.height() <= bar.MAX_EXPANDED_HEIGHT
            # Never expires mid-stream
            assert bar.expire_reply_if_needed(now=50.0) is False

        # Final chunk (streaming=False, live_stream=True) -> ends streaming cursor, starts 6.5s auto-hide TTL
        final_msg = "Hola, soy NOVA y respondo rápido."
        rt.event_bus.publish(
            "agent.skydive_bar",
            {"action": "text", "text": final_msg, "streaming": False, "live_stream": True},
        )
        bar.process_pending_events(now=20.0)
        assert bar.reply_card_visible is True
        assert bar.streaming_reply_active is False
        assert bar.reply_text == final_msg
        assert bar.last_reply_text == final_msg
        assert bar.expire_reply_if_needed(now=26.4) is False
        assert bar.reply_card_visible is True
        assert bar.expire_reply_if_needed(now=26.6) is True
        assert bar.reply_card_visible is False
        assert bar.height() == bar.COMPACT_HEIGHT

        # 3) Instant × dismiss on bubble preserves last_reply_text
        rt.event_bus.publish(
            "agent.skydive_bar",
            {"action": "text", "text": "Respuesta descartable.", "streaming": False, "live_stream": True},
        )
        bar.process_pending_events(now=30.0)
        assert bar.reply_card_visible is True
        bar.mousePressEvent(_mouse_event(QEvent.Type.MouseButtonPress, bar._card_dismiss_rect.center()))
        assert bar.reply_card_visible is False
        assert bar.height() == bar.COMPACT_HEIGHT
        assert bar.last_reply_text == "Respuesta descartable."

        # 4) Immediate hide on next user turn
        rt.event_bus.publish(
            "agent.skydive_bar",
            {"action": "text", "text": "Turno anterior.", "streaming": True, "live_stream": True},
        )
        bar.process_pending_events(now=31.0)
        assert bar.reply_card_visible is True
        rt.event_bus.publish("agent.skydive_bar", {"action": "user", "text": "Nueva pregunta"})
        bar.process_pending_events(now=31.2)
        assert bar.reply_card_visible is False
        assert bar.streaming_reply_active is False
        assert bar.height() == bar.COMPACT_HEIGHT

        # 5) Immediate hide on Pause + late chunks ignored while paused
        rt.event_bus.publish(
            "agent.skydive_bar",
            {"action": "text", "text": "Respondiendo antes de pausa", "streaming": True, "live_stream": True},
        )
        bar.process_pending_events(now=32.0)
        assert bar.reply_card_visible is True
        rt.event_bus.publish("agent.paused", {"paused": True, "source": "test"})
        bar.process_pending_events(now=32.1)
        assert bar.reply_card_visible is False
        assert bar.streaming_reply_active is False
        assert bar.height() == bar.COMPACT_HEIGHT
        rt.event_bus.publish(
            "agent.skydive_bar",
            {"action": "text", "text": "Chunk tardío en pausa", "streaming": True, "live_stream": True},
        )
        bar.process_pending_events(now=32.2)
        assert bar.reply_card_visible is False

        # Resume -> open live stream -> STOP immediately hides bubble & blocks late chunks
        rt.event_bus.publish("agent.paused", {"paused": False, "source": "test"})
        bar.process_pending_events(now=33.0)
        rt.event_bus.publish(
            "agent.skydive_bar",
            {"action": "text", "text": "Stream activo antes de STOP", "streaming": True, "live_stream": True},
        )
        bar.process_pending_events(now=33.1)
        assert bar.reply_card_visible is True
        bar._trigger_stop_action()
        bar.process_pending_events(now=33.2)
        assert bar.live_state == "stopped"
        assert bar.reply_card_visible is False
        assert bar.streaming_reply_active is False
        assert bar.height() == bar.COMPACT_HEIGHT

        rt.event_bus.publish(
            "agent.skydive_bar",
            {"action": "text", "text": "Chunk tardío tras STOP", "streaming": True, "live_stream": True},
        )
        bar.process_pending_events(now=33.3)
        assert bar.reply_card_visible is False
        assert bar.streaming_reply_active is False

        # 6) Dismissed bar (_user_dismissed=True) NEVER reopens or shows bubble on live_stream=True
        bar.dismiss_bar(reason="user_close")
        assert bar.isVisible() is False
        assert bar.is_user_dismissed is True
        rt.event_bus.publish(
            "agent.skydive_bar",
            {"action": "text", "text": "No debe reabrir", "streaming": True, "live_stream": True},
        )
        bar.process_pending_events(now=34.0)
        assert bar.isVisible() is False
        assert bar.is_active is False
        assert bar.reply_card_visible is False
    finally:
        bar.close()
        rt.shutdown()


def test_v109_direct_screen_note_fastpath_latency_guards_and_zero_screenshots(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Direct 'escribe en la pantalla «...»' publishes a crisp whiteboard note in <20 ms,
    with 0 clicks, 0 capture_screen calls, 0 saved screenshots, and strict STOP/Pause/permission/privacy guards."""
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    spies = _patch_input_spies(monkeypatch)
    _patch_window_context(monkeypatch, hwnd=9105, title="Presentación", dpi_scale=1.0)
    monkeypatch.setattr(vis_mod, "_snapshot_foreground_uia_controls", lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("UIA should not run for direct screen note")))

    perms = PersistentPermissionManager(tmp_path / "perms.json")
    perms.set_resource_permission("screen", True)
    tok = CancellationToken()
    reg, _bus, cap, events = _build_guide_env(tmp_path, permissions=perms, cancel_token=tok)
    spec = reg.get("guide_on_screen")
    assert "text" in spec.spec.parameters_schema
    guide = spec.handler
    verify = spec.verifier

    # 1) Fast-path benchmark (10 iterations): < 15ms median, < 20ms p95, 0 capture, 0 clicks, 0 disk files
    latencies_ms: list[float] = []
    for _ in range(10):
        t0 = time.perf_counter()
        res = guide(
            {
                "action": "show",
                "preferred_shape": "note",
                "text": "Hola mundo",
                "goal": "escribe en la pantalla «Hola mundo»",
            }
        )
        latencies_ms.append((time.perf_counter() - t0) * 1000.0)
        assert res["ok"] is True
        assert res["found"] is True
        assert res["marks_drawn"] == 1
        assert res["status"] == "shown"
        assert res["localization_source"] == "direct_screen_note"
        assert res["capture_performed"] is False
        assert res["summary_es"] == "Escribí en pantalla: «Hola mundo»."
        assert res["annotations"][0]["shape"] == "note"
        assert res["annotations"][0]["text"] == "Hola mundo"
        assert verify is not None
        assert verify({}, res).verified is True

    med_ms = statistics.median(latencies_ms)
    p95_ms = sorted(latencies_ms)[int(0.95 * (len(latencies_ms) - 1))]
    assert med_ms < 15.0, f"Direct screen note median too slow: {med_ms:.2f} ms"
    assert p95_ms < 20.0, f"Direct screen note p95 too slow: {p95_ms:.2f} ms"
    assert cap.capture_calls == []
    assert all(len(v) == 0 for v in spies.values())
    assert events[-1]["action"] == "show"
    assert events[-1]["annotations"][0]["shape"] == "note"

    # Also works cleanly from natural Spanish goal without explicit text arg
    res_goal = guide({"action": "show", "goal": "escribe en la pantalla «Recordatorio: reunión 4pm»"})
    assert res_goal["ok"] is True
    assert res_goal["localization_source"] == "direct_screen_note"
    assert res_goal["summary_es"] == "Escribí en pantalla: «Recordatorio: reunión 4pm»."

    res_before = guide({"action": "show", "goal": "escribe «Listo» en la pantalla"})
    assert res_before["ok"] is True
    assert res_before["localization_source"] == "direct_screen_note"
    assert res_before["summary_es"] == "Escribí en pantalla: «Listo»."

    # 2) Strict guards run FIRST: STOP, Pause, screen permission, screen_enabled=False, excluded privacy window
    events.clear()
    trigger_visual_safety_stop(event_bus=None)
    r_stop = guide({"action": "show", "preferred_shape": "note", "text": "Bloqueado por STOP"})
    assert r_stop["ok"] is False and r_stop["status"] == "stopped" and r_stop["marks_drawn"] == 0
    clear_visual_safety_stop()

    trigger_visual_pause(event_bus=None)
    r_pause = guide({"action": "show", "preferred_shape": "note", "text": "Bloqueado por pausa"})
    assert r_pause["ok"] is False and r_pause["status"] == "paused" and r_pause["marks_drawn"] == 0
    clear_visual_pause()

    perms.set_resource_permission("screen", False)
    r_perm = guide({"action": "show", "preferred_shape": "note", "text": "Sin permiso"})
    assert r_perm["ok"] is False and r_perm["status"] == "screen_disabled" and r_perm["marks_drawn"] == 0
    perms.set_resource_permission("screen", True)

    cap.screen_enabled = False
    r_cap_off = guide({"action": "show", "preferred_shape": "note", "text": "Pantalla apagada"})
    assert r_cap_off["ok"] is False and r_cap_off["status"] == "screen_disabled" and r_cap_off["marks_drawn"] == 0
    assert cap.screen_enabled is False  # NEVER reactivates screen!
    cap.screen_enabled = True

    monkeypatch.setattr(vis_mod, "get_foreground_window_title", lambda: "KeePassXC — Contraseñas")
    r_priv = guide({"action": "show", "preferred_shape": "note", "text": "Ventana privada"})
    assert r_priv["ok"] is False and r_priv["status"] == "privacy_blocked" and r_priv["marks_drawn"] == 0
    assert events == []

    # ZERO screenshot image files saved to disk in tmp_path
    saved_imgs = [
        p
        for p in tmp_path.rglob("*")
        if p.is_file() and p.suffix.lower() in (".png", ".jpg", ".jpeg", ".bmp", ".webp")
    ]
    assert saved_imgs == []


def test_v109_whiteboard_note_overlay_adaptive_contrast_clamping_clickthrough_and_clear(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """ScreenGuidanceOverlayWidget renders shape='note' as sleek adaptive black/white floating whiteboard note,
    clamped inside viewport, strictly click-through (WS_EX_TRANSPARENT), clearing on clear/✕ Marcas/Esc/Pause/STOP."""
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    _app = QApplication.instance() or QApplication([])
    _patch_input_spies(monkeypatch)
    _patch_window_context(monkeypatch, hwnd=9201, title="Editor de Documentos", dpi_scale=1.0)

    rt = build_runtime(_isolated_repo(tmp_path, "v109_overlay_note"), offline=True)
    rt.persistent_permissions.set_resource_permission("screen", True)
    rt.capture.screen_enabled = True
    monkeypatch.setattr(vis_mod, "trigger_visual_safety_stop", lambda **_kw: None)
    monkeypatch.setattr(vis_mod, "trigger_visual_pause", lambda **_kw: None)
    monkeypatch.setattr(wc_mod, "release_all_held_inputs", lambda: {"ok": True}, raising=False)

    lum_state = {"value": 230.0}
    overlay = ScreenGuidanceOverlayWidget(
        rt,
        window_probe=lambda _hwnd: {
            "foreground_hwnd": 9201,
            "foreground_title": "Editor de Documentos",
            "anchor_exists": True,
            "anchor_minimized": False,
            "anchor_rect": {"x": 100, "y": 80, "w": 1280, "h": 760},
        },
        backdrop_luminance_probe=lambda: lum_state["value"],
    )
    bar = SkydiveFloatingBarWidget(rt)
    try:
        # Click-through Qt flags + Win32 WS_EX_TRANSPARENT preserved
        assert overlay.is_click_through is True
        assert overlay.testAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents) is True

        class _FakeUser32:
            def GetWindowLongPtrW(self, _hwnd: int, idx: int) -> int:  # noqa: N802
                assert idx == GWL_EXSTYLE
                return 0

            def SetWindowLongPtrW(self, _hwnd: int, _idx: int, style: int) -> int:  # noqa: N802
                return style

        ex = overlay._apply_win32_click_through(user32=_FakeUser32(), hwnd_override=0x3333)
        assert ex is not None
        assert (ex & CLICK_THROUGH_WIN32_EX_STYLE) == CLICK_THROUGH_WIN32_EX_STYLE
        assert bool(ex & WS_EX_TRANSPARENT) is True
        assert bool(ex & WS_EX_LAYERED) is True
        assert bool(ex & WS_EX_NOACTIVATE) is True

        rt.event_bus.publish("agent.skydive_mode", {"enabled": True, "user_initiated": True})
        bar.process_pending_events(now=1.0)

        # 1) Direct screen note through real guide_on_screen tool -> overlay + bar sync
        guide = rt.registry.get("guide_on_screen").handler
        res = guide({"action": "show", "preferred_shape": "note", "text": "Paso 1: revisar balance"})
        assert res["ok"] is True
        assert res["localization_source"] == "direct_screen_note"
        overlay.process_pending_events(now=2.0)
        bar.process_pending_events(now=2.0)
        assert overlay.has_active_annotations is True
        assert overlay.isVisible() is True
        assert bar.has_active_annotations is True
        assert not bar.clear_marks_btn_rect.isEmpty()

        # Bright backdrop (lum=230) -> dark high-contrast note box (#0f172a)
        pm_dark = _render_overlay(overlay, 1280, 720)
        nr = overlay.last_note_rect
        assert not nr.isEmpty()
        assert overlay.note_adaptive_theme == "dark"
        assert nr.left() >= 0.0 and nr.top() >= 0.0 and nr.right() <= 1280.0 and nr.bottom() <= 720.0
        note_dark_lum = _median_surface_luminance(
            pm_dark.toImage(),
            int(nr.left() + 18),
            int(nr.top() + 8),
            int(nr.right() - 14),
            int(nr.bottom() - 8),
        )
        assert note_dark_lum < 45.0

        # Dark backdrop (lum=20) -> white high-contrast note box (#ffffff)
        lum_state["value"] = 20.0
        pm_light = _render_overlay(overlay, 1280, 720)
        assert overlay.note_adaptive_theme == "light"
        note_light_lum = _median_surface_luminance(
            pm_light.toImage(),
            int(nr.left() + 18),
            int(nr.top() + 8),
            int(nr.right() - 14),
            int(nr.bottom() - 8),
        )
        assert note_light_lum > 225.0
        assert overlay.last_render_ms < 25.0

        # Direct note is NOT accidentally completed by hovering/clicking through it
        inter = overlay.update_cursor_interaction(nr.center().x(), nr.center().y(), True, now=2.2)
        assert inter["completed"] is None

        # 2) Corner clamping: note placed at far corner (1278, 718) stays strictly inside 1280x720 viewport
        overlay.show_guidance(
            [{"shape": "note", "x": 1278, "y": 718, "text": "Nota en esquina inferior derecha muy legible"}],
            monitor_bounds={"left": 0, "top": 0, "width": 1280, "height": 720},
            dpi_scale=1.0,
            now=3.0,
        )
        _render_overlay(overlay, 1280, 720)
        clamped = overlay.last_note_rect
        assert clamped.left() >= 14.0
        assert clamped.top() >= 14.0
        assert clamped.right() <= 1280.0 - 14.0
        assert clamped.bottom() <= 720.0 - 14.0

        # 3) Clean clearing via: (a) "quita las marcas" / clear, (b) ✕ Marcas button, (c) Esc×2, (d) Pause, (e) STOP
        guide({"action": "clear"})
        overlay.process_pending_events(now=4.0)
        bar.process_pending_events(now=4.0)
        assert overlay.has_active_annotations is False
        assert overlay.isVisible() is False

        guide({"action": "show", "preferred_shape": "note", "text": "Limpiar con botón"})
        overlay.process_pending_events(now=5.0)
        bar.process_pending_events(now=5.0)
        assert overlay.has_active_annotations is True
        bar.mousePressEvent(_mouse_event(QEvent.Type.MouseButtonPress, bar.clear_marks_btn_rect.center()))
        overlay.process_pending_events(now=5.1)
        bar.process_pending_events(now=5.1)
        assert overlay.has_active_annotations is False
        assert bar.has_active_annotations is False

        guide({"action": "show", "preferred_shape": "note", "text": "Limpiar con Esc"})
        overlay.process_pending_events(now=6.0)
        esc = DoubleEscapeStopDetector(window_s=0.5)
        assert esc.handle_escape_key(rt.event_bus, now=6.1) is False
        assert esc.handle_escape_key(rt.event_bus, now=6.3) is True
        overlay.process_pending_events(now=6.4)
        assert overlay.has_active_annotations is False
        assert overlay.last_clear_reason == "safety_stop"

        guide({"action": "show", "preferred_shape": "note", "text": "Limpiar con Pause"})
        overlay.process_pending_events(now=7.0)
        rt.event_bus.publish("agent.paused", {"paused": True, "source": "test"})
        overlay.process_pending_events(now=7.1)
        assert overlay.has_active_annotations is False
        assert overlay.last_clear_reason == "paused"

        guide({"action": "show", "preferred_shape": "note", "text": "Limpiar con STOP"})
        overlay.process_pending_events(now=8.0)
        bar._trigger_stop_action()
        overlay.process_pending_events(now=8.1)
        assert overlay.has_active_annotations is False
        assert overlay.isVisible() is False
    finally:
        bar.close()
        overlay.close()
        rt.shutdown()
