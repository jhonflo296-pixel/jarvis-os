from __future__ import annotations

import asyncio
import json
import math
import shutil
import sqlite3
import struct
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from PySide6.QtCore import QEvent, QPointF, Qt
from PySide6.QtGui import QMouseEvent
from PySide6.QtWidgets import QApplication, QMessageBox

import jarvis.tools.visual_agent as vis_mod
import jarvis.tools.windows as win_mod
import jarvis.tools.windows_control as wc_mod
import jarvis.ui.desktop as desktop_mod
import jarvis.voice.live_session as live_mod
from jarvis.app import JarvisRuntime, build_runtime
from jarvis.core.contracts import TaskStatus, UserRequest
from jarvis.ui.desktop import JarvisMainWindow, launch_desktop_ui
from jarvis.voice.live_session import LiveVoiceBridge
from jarvis.voice.stt_worker import should_warmup_local_stt, warmup_stt_async

REPO_ROOT = Path(__file__).resolve().parents[2]


def _isolated_repo(tmp_path: Path, name: str, *, with_authorized_perms: bool = True) -> Path:
    root = tmp_path / name
    root.mkdir(parents=True, exist_ok=True)
    shutil.copytree(REPO_ROOT / "configs", root / "configs")
    if with_authorized_perms:
        data_dir = root / "data"
        data_dir.mkdir(parents=True, exist_ok=True)
        (data_dir / "permissions_state.json").write_text(
            json.dumps(
                {
                    "resources": {
                        "screen": True,
                        "microphone": True,
                        "keyboard_mouse": True,
                        "camera": False,
                        "files_workspace": True,
                    }
                }
            ),
            encoding="utf-8",
        )
    return root


def _mouse_event(
    ev_type: QEvent.Type,
    local_pos: QPointF,
    global_pos: QPointF | None = None,
    *,
    button: Qt.MouseButton = Qt.MouseButton.LeftButton,
    buttons: Qt.MouseButton = Qt.MouseButton.LeftButton,
) -> QMouseEvent:
    gpos = local_pos if global_pos is None else global_pos
    return QMouseEvent(ev_type, local_pos, gpos, button, buttons, Qt.KeyboardModifier.NoModifier)


def _menu_action_map(menu: Any, prefix: str = "") -> dict[str, Any]:
    out: dict[str, Any] = {}
    for act in menu.actions():
        txt = act.text()
        if not txt:
            continue
        key = f"{prefix}/{txt}" if prefix else txt
        out[key] = act
        if act.menu() is not None:
            out.update(_menu_action_map(act.menu(), key))
    return out


def _tone_pcm16(amp: int = 2700, n_samples: int = 320, freq_hz: float = 440.0, sr: int = 16000) -> bytes:
    samples = [
        int(max(-32767, min(32767, amp * math.sin(2.0 * math.pi * freq_hz * i / sr))))
        for i in range(n_samples)
    ]
    return struct.pack(f"<{len(samples)}h", *samples)


def _wait_until(pred: Any, *, timeout_s: float = 3.0) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if pred():
            return True
        time.sleep(0.01)
    return bool(pred())


def _assert_zero_persisted_screenshots(repo_root: Path) -> None:
    db_path = repo_root / "data" / "jarvis.db"
    if db_path.exists():
        conn = sqlite3.connect(db_path)
        try:
            rows = conn.execute("SELECT state_json FROM missions").fetchall()
        finally:
            conn.close()
        for (state_json,) in rows:
            assert "screenshot_b64" not in state_json
            assert "jpeg_bytes" not in state_json
            assert "/9j/" not in state_json
    assert list(repo_root.rglob("*.jpg")) == []
    assert list(repo_root.rglob("*.jpeg")) == []
    assert list(repo_root.rglob("*.png")) == []


# ---------------------------------------------------------------------------
# 1. Startup Activation Order (Real JarvisMainWindow + Zero Modal Dialogs)
# ---------------------------------------------------------------------------


def test_v108_e2e_startup_activation_order_real_window_and_zero_modals(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """E2E with real JarvisRuntime + launch_desktop_ui + real JarvisMainWindow + LiveVoiceBridge:
    - `activate_screen_sharing_on_startup()` runs right after `perception.start_background()`
      and STRICTLY BEFORE `start_live_voice()` and `JarvisMainWindow(runtime)`.
    - Already-authorized `screen` & `microphone` + `screen_share_on_startup=True` are active
      from ms 0 inside `start_live_voice()` and `JarvisMainWindow.__init__()`.
    - Zero modal prompts during startup; `permissions_state.json` untouched; zero screenshots on disk."""
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    app = QApplication.instance() or QApplication([])

    repo = _isolated_repo(tmp_path, "v108_e2e_startup", with_authorized_perms=True)
    perms_before = (repo / "data" / "permissions_state.json").read_text(encoding="utf-8")

    rt = build_runtime(repo, offline=True)
    rt.config.offline_only = False
    rt.router.offline_only = False
    rt.config.screen_share_on_startup = True
    assert rt.persistent_permissions.is_resource_enabled("screen") is True
    assert rt.persistent_permissions.is_resource_enabled("microphone") is True
    assert rt.capture.screen_enabled is True
    assert rt.screen_consent.is_active() is False

    events: list[str] = []
    snapshots: dict[str, Any] = {}
    modals: list[str] = []
    created_wins: list[JarvisMainWindow] = []
    bridges: list[LiveVoiceBridge] = []

    def _forbid_modal(*_a: Any, **_kw: Any) -> Any:
        modals.append("modal")
        return QMessageBox.StandardButton.No

    monkeypatch.setattr(QMessageBox, "question", _forbid_modal)
    monkeypatch.setattr(QMessageBox, "information", _forbid_modal)
    monkeypatch.setattr(QMessageBox, "warning", _forbid_modal)

    monkeypatch.setattr(rt.perception, "start_background", lambda: events.append("perception.start_background"))

    orig_activate = JarvisRuntime.activate_screen_sharing_on_startup

    def _spy_activate() -> bool:
        events.append("activate_screen_sharing_on_startup")
        ok = orig_activate(rt)
        snapshots["after_activate_consent"] = rt.screen_consent.is_active()
        snapshots["after_activate_cloud_allowed"] = rt.router.screen_cloud_allowed()
        return ok

    def _spy_start_live_voice() -> bool:
        events.append("start_live_voice")
        bridge = LiveVoiceBridge(rt, model="synthetic-only")
        rt.live_voice = bridge
        bridges.append(bridge)
        snapshots["voice_screen_consent"] = rt.screen_consent.is_active()
        snapshots["voice_screen_enabled"] = rt.capture.screen_enabled
        snapshots["voice_cloud_allowed"] = rt.router.screen_cloud_allowed()
        snapshots["voice_stream_permitted"] = bridge._screen_stream_permitted()
        snapshots["voice_mic_perm"] = rt.persistent_permissions.is_resource_enabled("microphone")
        snapshots["voice_screen_perm"] = rt.persistent_permissions.is_resource_enabled("screen")
        return True

    monkeypatch.setattr(rt, "activate_screen_sharing_on_startup", _spy_activate)
    monkeypatch.setattr(rt, "start_live_voice", _spy_start_live_voice)

    orig_win_cls = desktop_mod.JarvisMainWindow

    class _TrackedMainWindow(orig_win_cls):
        def __init__(self, runtime_arg: JarvisRuntime) -> None:
            events.append("JarvisMainWindow")
            snapshots["win_init_consent"] = runtime_arg.screen_consent.is_active()
            snapshots["win_init_cloud_allowed"] = runtime_arg.router.screen_cloud_allowed()
            super().__init__(runtime_arg)
            created_wins.append(self)

        def _refresh_cloud_screen_ui(self) -> None:
            events.append("_refresh_cloud_screen_ui")
            super()._refresh_cloud_screen_ui()

        def switch_to_compact(self, _checked: bool = False, *, force_skydive: bool = False) -> None:
            events.append("switch_to_compact")
            super().switch_to_compact(_checked, force_skydive=force_skydive)

    monkeypatch.setattr(desktop_mod, "JarvisMainWindow", _TrackedMainWindow)
    monkeypatch.setattr(app, "setQuitOnLastWindowClosed", lambda _v: None)

    def _inspect_on_exec() -> int:
        w = created_wins[0]
        bar = w.skydive_bar
        menu = bar.build_context_menu()
        items = _menu_action_map(menu)
        snapshots["main_visible"] = w.isVisible()
        snapshots["bar_visible"] = bar.isVisible()
        snapshots["bar_screen_ai_active"] = bar.screen_ai_active
        snapshots["btn_cloud_text"] = w.btn_cloud_screen.text()
        snapshots["status_in_menu"] = "Voz: Escuchando · Pantalla IA: Activa" in items
        snapshots["zero_submenus"] = all(a.menu() is None for a in menu.actions())
        return 0

    monkeypatch.setattr(app, "exec", _inspect_on_exec)

    # Exercise the real desktop launch branch safely (no physical mic/threads started)
    monkeypatch.setenv("QT_QPA_PLATFORM", "windows")
    try:
        rc = launch_desktop_ui(rt, compact=True)
    finally:
        monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
        for b in bridges:
            b.stop()

    assert rc == 0
    assert modals == []
    assert events.index("perception.start_background") < events.index("activate_screen_sharing_on_startup")
    assert events.index("activate_screen_sharing_on_startup") < events.index("start_live_voice")
    assert events.index("start_live_voice") < events.index("JarvisMainWindow")
    assert events.index("JarvisMainWindow") < events.index("switch_to_compact")
    assert snapshots == {
        "after_activate_consent": True,
        "after_activate_cloud_allowed": True,
        "voice_screen_consent": True,
        "voice_screen_enabled": True,
        "voice_cloud_allowed": True,
        "voice_stream_permitted": True,
        "voice_mic_perm": True,
        "voice_screen_perm": True,
        "win_init_consent": True,
        "win_init_cloud_allowed": True,
        "main_visible": False,
        "bar_visible": True,
        "bar_screen_ai_active": True,
        "btn_cloud_text": "PANTALLA IA: ON",
        "status_in_menu": True,
        "zero_submenus": True,
    }
    assert (repo / "data" / "permissions_state.json").read_text(encoding="utf-8") == perms_before
    _assert_zero_persisted_screenshots(repo)


# ---------------------------------------------------------------------------
# 2. Ultra-Clean ⋯ Menu, 1-Click "Reactivar todo", Pause Preservation & Mission Center
# ---------------------------------------------------------------------------


def test_v108_e2e_ultra_clean_menu_stop_reactivate_all_pause_preservation_and_mission_center(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """E2E with real JarvisRuntime + LiveVoiceBridge + JarvisMainWindow + SkydiveFloatingBarWidget:
    - ⋯ menu has ZERO Ajustes submenu wall and crisp 'Voz: ... · Pantalla IA: ...' status.
    - STOP revokes Screen AI, pauses perception, blocks voice self-resume; STOP + Close + summon
      preserves stopped state; 1-click 'Reactivar todo' restores voice + perception + pre-authorized
      Screen AI cleanly while still respecting offline/permission security guards.
    - 'Reanudar voz' from Pause keeps manually-revoked Screen AI strictly OFF.
    - Mission Center preserves all 8 tabs, settings, LLAMADAS: AUTO, and confirmation dialog."""
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    vis_mod.clear_visual_safety_stop()
    vis_mod.clear_visual_pause()
    _app = QApplication.instance() or QApplication([])

    repo = _isolated_repo(tmp_path, "v108_e2e_menu_stop", with_authorized_perms=True)
    rt = build_runtime(repo, offline=True)
    rt.config.offline_only = False
    rt.router.offline_only = False
    rt.config.screen_share_on_startup = True
    rt.capture.screen_enabled = True
    rt.screen_consent.grant()
    assert rt.screen_consent.is_active() is True
    assert rt.router.screen_cloud_allowed() is True

    bridge = LiveVoiceBridge(rt, model="synthetic-only")
    rt.live_voice = bridge
    monkeypatch.setattr(wc_mod, "release_all_held_inputs", lambda: {"ok": True}, raising=False)

    win = JarvisMainWindow(rt)
    try:
        win.switch_to_compact(force_skydive=True)
        bar = win.skydive_bar

        # 1) Open ⋯ menu by real button click: zero submenus, zero Ajustes wall, crisp status
        bar.mousePressEvent(_mouse_event(QEvent.Type.MouseButtonPress, bar.menu_btn_rect.center()))
        assert bar._last_menu is not None
        items = _menu_action_map(bar._last_menu)
        assert all(a.menu() is None for a in bar._last_menu.actions())
        assert "Voz: Escuchando · Pantalla IA: Activa" in items
        assert items["Voz: Escuchando · Pantalla IA: Activa"].isEnabled() is False
        for forbidden in (
            "Ajustes",
            "Tema",
            "Modo",
            "Velocidad",
            "Color de guía",
            "Atajo",
            "Instrucciones personalizadas",
            "voz hablada",
            "Icono mínimo",
            "Barra siempre visible",
            "Compartir pantalla con IA",
            "trial",
            "preview",
        ):
            assert not any(forbidden.lower() in k.lower() for k in items), f"Found removed setting: {forbidden}"
        assert "Ver última respuesta" not in items
        assert "Quitar marcas" not in items
        assert "Reactivar todo" not in items

        # 2) Trigger STOP via real STOP button click, mute mic too, close bar, then explicitly summon
        bar._toggle_mic_mute()
        assert rt.voice.gate.mic_muted is True
        bar.mousePressEvent(_mouse_event(QEvent.Type.MouseButtonPress, bar.visible_bar_controls["stop"].center()))
        assert bar.live_state == "stopped"
        assert bridge.voice_control_state == "stopped"
        assert rt.screen_consent.is_active() is False
        assert rt.capture.screen_enabled is False
        assert rt.perception.context_store.paused is True
        assert vis_mod.is_visual_safety_stop_set() is True
        assert bridge._screen_stream_permitted() is False

        # Speech attempt after STOP never lifts STOP or re-enables Screen AI
        assert bridge.resume_session(reactivate_screen=True, source="voice")["ok"] is False
        assert bridge.voice_control_state == "stopped"
        assert rt.screen_consent.is_active() is False

        # Close bar (×) after STOP, then summon explicitly -> still stopped and offers 'Reactivar todo'
        bar.mousePressEvent(_mouse_event(QEvent.Type.MouseButtonPress, bar.visible_bar_controls["close"].center()))
        assert bar.isVisible() is False
        assert bar.is_stopped_dismissed is True
        assert win.summon_skydive_bar() is True
        assert bar.isVisible() is True
        assert bar.live_state == "stopped"

        stopped_items = _menu_action_map(bar.build_context_menu())
        assert "Voz: Detenido (STOP) · Pantalla IA: Desactivada" in stopped_items
        assert "Reactivar todo" in stopped_items
        assert "Reanudar voz" in stopped_items

        # 3) 1-click "Reactivar todo" restores voice, mic unmute, perception, visual stop flag, and Screen AI
        stopped_items["Reactivar todo"].trigger()
        assert bar.live_state == "listening"
        assert bridge.voice_control_state == "listening"
        assert rt.voice.gate.mic_muted is False
        assert rt.perception.context_store.paused is False
        assert vis_mod.is_visual_safety_stop_set() is False
        assert rt.screen_consent.is_active() is True
        assert rt.capture.screen_enabled is True
        assert rt.router.screen_cloud_allowed() is True
        assert bridge._screen_stream_permitted() is True
        assert win.btn_cloud_screen.text() == "PANTALLA IA: ON"
        assert win.btn_perc_pause.text() == "▶ PERCEPCIÓN ACTIVA"
        assert "Reactivar todo" not in _menu_action_map(bar.build_context_menu())

        # 4) Security guard check: if persistent screen permission is revoked, 'Reactivar todo' keeps Screen AI OFF
        rt.persistent_permissions.set_resource_permission("screen", False)
        bar._trigger_stop_action()
        _menu_action_map(bar.build_context_menu())["Reactivar todo"].trigger()
        assert bridge.voice_control_state == "listening"
        assert rt.perception.context_store.paused is False
        assert rt.screen_consent.is_active() is False
        assert rt.capture.screen_enabled is False
        assert bridge._screen_stream_permitted() is False
        rt.persistent_permissions.set_resource_permission("screen", True)

        # 5) Pause -> 'Reanudar voz' keeps manually-revoked Screen AI strictly OFF (no 'Reactivar todo' shown)
        bar._quick_toggle_screen_ai()  # explicitly enable Screen AI first
        assert rt.screen_consent.is_active() is True
        _menu_action_map(bar.build_context_menu())["Desactivar Pantalla IA"].trigger()
        assert rt.screen_consent.is_active() is False
        assert rt.capture.screen_enabled is False

        _menu_action_map(bar.build_context_menu())["Pausar voz"].trigger()
        assert bar.is_paused is True
        assert bridge.voice_control_state == "paused"
        paused_items = _menu_action_map(bar.build_context_menu())
        assert "Voz: Pausado · Pantalla IA: Desactivada" in paused_items
        assert "Reactivar todo" not in paused_items
        assert "Reanudar voz" in paused_items

        paused_items["Reanudar voz"].trigger()
        assert bar.is_paused is False
        assert bridge.voice_control_state == "listening"
        assert rt.screen_consent.is_active() is False
        assert rt.capture.screen_enabled is False
        assert bridge._screen_stream_permitted() is False

        # 6) Mission Center preserves all 8 tabs, settings, LLAMADAS: AUTO, and confirmation on cloud toggle
        _menu_action_map(bar.build_context_menu())["Abrir Centro de Misión"].trigger()
        assert win.isVisible() is True
        assert win.tabs.count() == 8
        assert win.tabs.tabText(0) == "Centro de Misión"
        assert win.btn_call_audio.text() == "📞 LLAMADAS: AUTO"
        assert win._show_skydive_instructions_dialog(text_override="Sé breve y preciso.") == "Sé breve y preciso."
        assert win.skydive_instructions_input.text() == "Sé breve y preciso."

        confirm_prompts: list[str] = []

        def _confirm_info(*_a: Any, **_kw: Any) -> QMessageBox.StandardButton:
            confirm_prompts.append("information")
            return QMessageBox.StandardButton.Ok

        def _confirm_no(*_a: Any, **_kw: Any) -> QMessageBox.StandardButton:
            confirm_prompts.append("question")
            return QMessageBox.StandardButton.No

        monkeypatch.setattr(QMessageBox, "information", _confirm_info)
        monkeypatch.setattr(QMessageBox, "question", _confirm_no)
        # With local screen capture OFF, Mission Center informs user & refuses grant
        win._toggle_cloud_screen()
        assert confirm_prompts == ["information"]
        assert rt.screen_consent.is_active() is False

        # With local screen capture ON, Mission Center asks explicit QMessageBox.question
        rt.capture.screen_enabled = True
        win._toggle_cloud_screen()
        assert confirm_prompts == ["information", "question"]
        assert rt.screen_consent.is_active() is False

        monkeypatch.setattr(QMessageBox, "question", lambda *_a, **_k: QMessageBox.StandardButton.Yes)
        win._toggle_cloud_screen()
        assert rt.screen_consent.is_active() is True
    finally:
        vis_mod.clear_visual_safety_stop()
        vis_mod.clear_visual_pause()
        bridge.stop()
        win.close()
        rt.shutdown()
    _assert_zero_persisted_screenshots(repo)


# ---------------------------------------------------------------------------
# 3. E2E Local Voice Fallback on `gemini-live-1` `quota_exceeded` + Safety Gates
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_v108_e2e_quota_exceeded_local_voice_fallback_with_real_runtime_bar_and_safety_gates(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """E2E with real JarvisRuntime + real MissionOrchestrator + real open_application tool +
    real LiveVoiceBridge + real JarvisMainWindow/SkydiveFloatingBarWidget:
    - When `gemini-live-1` hits `1011 quota_exceeded` and enters multi-second backoff, local offline STT
      fallback captures speech and dispatches fast commands directly in `listening`.
    - When `paused`, `mic_muted`, or `stopped` (including STOP + bar close), local fallback performs
      ZERO dispatch, ZERO STT calls, ZERO screen capture, and ZERO bar popups.
    - 1-click 'Reactivar todo' after STOP restores voice + Screen AI + local voice fallback cleanly."""
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    vis_mod.clear_visual_safety_stop()
    vis_mod.clear_visual_pause()
    _app = QApplication.instance() or QApplication([])

    repo = _isolated_repo(tmp_path, "v108_e2e_quota_fallback", with_authorized_perms=True)
    rt = build_runtime(repo, offline=True)
    rt.config.offline_only = False
    rt.router.offline_only = False
    rt.config.screen_share_on_startup = True
    rt.capture.screen_enabled = True
    rt.screen_consent.grant()
    assert rt.screen_consent.is_active() is True

    # Ensure background STT warm-up is safely skipped under QT_QPA_PLATFORM=offscreen
    assert should_warmup_local_stt(stt=rt.voice.stt) is False
    assert warmup_stt_async(rt.voice.stt) is None

    # Mock ONLY external OS process launch (Popen/psutil), screen capture spy, Live WS, sounddevice, and STT
    launched_cmds: list[tuple[list[str], int, float]] = []
    next_pid = {"val": 61080}

    class _HealthyProc:
        def __init__(self, pid: int) -> None:
            self.pid = pid

        def poll(self) -> int | None:
            return None

    def _fake_popen(cmd: list[str], **_kw: Any) -> _HealthyProc:
        pid = next_pid["val"]
        next_pid["val"] += 1
        launched_cmds.append((list(cmd), pid, time.perf_counter()))
        return _HealthyProc(pid)

    monkeypatch.setattr(win_mod.subprocess, "Popen", _fake_popen)
    monkeypatch.setattr(win_mod.psutil, "pid_exists", lambda pid: 61080 <= int(pid) < next_pid["val"])
    monkeypatch.setattr(wc_mod, "release_all_held_inputs", lambda: {"ok": True}, raising=False)

    screen_captures: list[str] = []
    monkeypatch.setattr(rt.capture, "capture_screen", lambda *_a, **_kw: screen_captures.append("cap"), raising=False)

    stt_calls: list[int] = []
    stt_script = iter(["abre el bloc de notas", "abre la calculadora"])
    rt.voice.stt = SimpleNamespace(
        is_available=lambda: True,
        transcribe_pcm16=lambda pcm, sample_rate=16000, language="es": (
            stt_calls.append(len(pcm)) or next(stt_script, "")
        ),
    )

    bridge = LiveVoiceBridge(rt, model="gemini-live-1")
    bridge.running = True
    rt.live_voice = bridge

    bar_events: list[dict[str, Any]] = []
    rt.event_bus.subscribe("agent.skydive_bar", lambda ev: bar_events.append(dict(ev.payload)))

    win = JarvisMainWindow(rt)
    win.switch_to_compact(force_skydive=True)
    bar = win.skydive_bar

    mic_opened = asyncio.Event()
    mic_closed = asyncio.Event()
    captured_cb: dict[str, Any] = {}

    class _FakeInputStream:
        def __init__(self, *args: Any, callback: Any = None, **kwargs: Any) -> None:
            captured_cb["fn"] = callback

        def __enter__(self) -> "_FakeInputStream":
            mic_opened.set()
            return self

        def __exit__(self, *_a: Any) -> None:
            mic_closed.set()

    monkeypatch.setattr(live_mod, "sd", SimpleNamespace(RawInputStream=_FakeInputStream))

    class _QuotaExceededCM:
        async def __aenter__(self) -> Any:
            raise RuntimeError(
                "APIError: 1011 None. You exceeded your current quota, please check your plan and billing details."
            )

        async def __aexit__(self, *_a: Any) -> None:
            return None

    fake_client = SimpleNamespace(
        aio=SimpleNamespace(live=SimpleNamespace(connect=lambda **_kw: _QuotaExceededCM()))
    )

    loop_task = asyncio.create_task(bridge._live_session_loop(fake_client))
    try:
        # 1) gemini-live-1 hits 1011 quota_exceeded -> enters 6s+ backoff -> local fallback mic opens immediately!
        await asyncio.wait_for(mic_opened.wait(), timeout=2.0)
        assert bridge._live_connected is False
        assert bridge.local_voice_fallback_active is True
        assert bridge._reconnect_counts.get("quota_exceeded", 0) == 1
        assert bridge._last_backoff_s >= 6.0

        # 2) User speaks "abre el bloc de notas" during quota backoff -> dispatched through REAL orchestrator & open_application!
        t_speak = time.perf_counter()
        speech_frame = _tone_pcm16(amp=2800, n_samples=320)
        quiet_frame = b"\x00" * 640
        for _ in range(20):
            captured_cb["fn"](speech_frame, 320, None, None)
        for _ in range(3):
            captured_cb["fn"](quiet_frame, 320, None, None)
        rt.voice.gate.last_user_ts = time.monotonic() - 1.0
        bridge._local_fallback_last_speech_ts = time.monotonic() - 0.60
        captured_cb["fn"](quiet_frame, 320, None, None)

        assert await asyncio.to_thread(_wait_until, lambda: len(launched_cmds) == 1, timeout_s=3.0) is True
        e2e_fallback_s = launched_cmds[0][2] - t_speak
        assert e2e_fallback_s < 1.8, f"Expected fast local fallback dispatch (<1.8s), got {e2e_fallback_s:.3f}s"
        assert any("notepad" in part.lower() for part in launched_cmds[0][0])
        assert len(stt_calls) == 1
        assert bridge._local_fallback_dispatched_count == 1
        bar.process_pending_events(now=2.0)
        assert bar.reply_card_visible is False

        speech_blob = _tone_pcm16(amp=2600, n_samples=16000 // 2)

        # 3) PAUSED via ⋯ menu -> ZERO dispatch, ZERO STT, ZERO screen capture, ZERO bar popups
        _menu_action_map(bar.build_context_menu())["Pausar voz"].trigger()
        assert bridge.voice_control_state == "paused"
        assert bridge.local_voice_fallback_active is False
        bar_events.clear()
        stt_before = len(stt_calls)
        r_pause_pcm = bridge.process_local_fallback_pcm(speech_blob, speech_detected=True, force_flush=True, sync=True)
        r_pause_txt = bridge.handle_local_fallback_transcript("abre el bloc de notas")
        assert r_pause_pcm["dispatched"] is False and r_pause_pcm["action"] == "ignored_while_paused"
        assert r_pause_txt["dispatched"] is False and r_pause_txt["action"] == "ignored_while_paused"
        assert len(stt_calls) == stt_before
        assert len(launched_cmds) == 1
        assert screen_captures == []
        assert bar_events == []

        # Resume voice from pause -> listening again
        _menu_action_map(bar.build_context_menu())["Reanudar voz"].trigger()
        assert bridge.voice_control_state == "listening"
        assert bridge.local_voice_fallback_active is True

        # 4) MIC MUTED via ⋯ menu -> ZERO dispatch, ZERO STT, ZERO screen capture, ZERO bar popups
        _menu_action_map(bar.build_context_menu())["Silenciar micrófono"].trigger()
        assert rt.voice.gate.mic_muted is True
        assert bridge.local_voice_fallback_active is False
        bar_events.clear()
        r_mute_pcm = bridge.process_local_fallback_pcm(speech_blob, speech_detected=True, force_flush=True, sync=True)
        r_mute_txt = bridge.handle_local_fallback_transcript("abre el bloc de notas")
        assert r_mute_pcm["dispatched"] is False and r_mute_pcm["action"] == "ignored_while_muted"
        assert r_mute_txt["dispatched"] is False and r_mute_txt["action"] == "ignored_while_muted"
        assert len(stt_calls) == stt_before
        assert len(launched_cmds) == 1
        assert screen_captures == []
        assert bar_events == []
        _menu_action_map(bar.build_context_menu())["Activar micrófono"].trigger()
        assert bridge.local_voice_fallback_active is True

        # 5) STOP via ⋯ menu + close bar (×) -> tears down backoff mic immediately, ZERO dispatch/STT/capture/popups!
        t_stop = time.perf_counter()
        _menu_action_map(bar.build_context_menu())["Detener todo (STOP)"].trigger()
        bar.dismiss_bar(reason="user_close")
        await asyncio.wait_for(mic_closed.wait(), timeout=1.0)
        assert (time.perf_counter() - t_stop) < 0.8
        assert bar.isVisible() is False
        assert bridge.voice_control_state == "stopped"
        assert bridge.local_voice_fallback_active is False
        assert rt.screen_consent.is_active() is False
        assert rt.capture.screen_enabled is False

        bar_events.clear()
        r_stop_pcm = bridge.process_local_fallback_pcm(speech_blob, speech_detected=True, force_flush=True, sync=True)
        r_stop_txt1 = bridge.handle_local_fallback_transcript("abre el bloc de notas")
        r_stop_txt2 = bridge.handle_local_fallback_transcript("NOVA reanuda")
        assert r_stop_pcm["dispatched"] is False and r_stop_pcm["action"] == "ignored_while_stopped"
        assert r_stop_txt1["dispatched"] is False and r_stop_txt1["action"] == "ignored_while_stopped"
        assert r_stop_txt2["dispatched"] is False and r_stop_txt2["action"] == "ignored_while_stopped"
        assert len(stt_calls) == stt_before
        assert len(launched_cmds) == 1
        assert screen_captures == []
        assert bar_events == []
        assert bar.isVisible() is False

        # 6) Explicit summon + 1-click 'Reactivar todo' -> restores voice + Screen AI + local fallback cleanly!
        assert win.summon_skydive_bar() is True
        _menu_action_map(bar.build_context_menu())["Reactivar todo"].trigger()
        assert bridge.voice_control_state == "listening"
        assert rt.screen_consent.is_active() is True
        assert rt.capture.screen_enabled is True
        assert bridge.local_voice_fallback_active is True

        res_calc = bridge.process_local_fallback_pcm(
            speech_blob,
            speech_detected=True,
            now=time.monotonic(),
            force_flush=True,
            sync=True,
        )
        assert res_calc["ok"] is True
        assert res_calc["dispatched"] is True
        assert res_calc["text"] == "abre la calculadora"
        assert await asyncio.to_thread(_wait_until, lambda: len(launched_cmds) == 2, timeout_s=3.0) is True
        assert any("calc" in part.lower() for part in launched_cmds[1][0])
    finally:
        bridge.running = False
        bridge._signal_stop_event()
        loop_task.cancel()
        await asyncio.gather(loop_task, return_exceptions=True)
        vis_mod.clear_visual_safety_stop()
        vis_mod.clear_visual_pause()
        bridge.stop()
        win.close()
        rt.shutdown()
    _assert_zero_persisted_screenshots(repo)


# ---------------------------------------------------------------------------
# 4. E2E `open_application` Warm Poll Latency Benchmark & Crash Verification
# ---------------------------------------------------------------------------


def test_v108_e2e_open_application_warm_poll_latency_and_crash_verification(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """E2E with real JarvisRuntime + MissionOrchestrator + Windows open_application tool:
    - Warm launches complete in ~20ms (well under 80ms avg vs prior 250ms unconditional sleep floor).
    - Immediate crash (exit_code=1) and short-lived delayed crash (exit_code=2) are reliably caught
      and rejected by verify_open_app (`strategy='process_exit_code'`).
    - End-to-end orchestrator mission 'abre el bloc de notas' verifies cleanly with zero persisted screenshots."""
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    repo = _isolated_repo(tmp_path, "v108_e2e_open_app_speed", with_authorized_perms=True)
    rt = build_runtime(repo, offline=True)
    try:
        open_app = rt.registry.get("open_application")
        assert open_app is not None and open_app.verifier is not None

        class _WarmProc:
            def __init__(self, pid: int = 72001) -> None:
                self.pid = pid

            def poll(self) -> int | None:
                return None

        monkeypatch.setattr(win_mod.subprocess, "Popen", lambda *_a, **_kw: _WarmProc(72001))
        monkeypatch.setattr(win_mod.psutil, "pid_exists", lambda pid: int(pid) == 72001)

        samples_ms: list[float] = []
        for _ in range(10):
            t0 = time.perf_counter()
            out = open_app.handler({"app": "notepad"})
            samples_ms.append((time.perf_counter() - t0) * 1000.0)
            assert out["pid"] == 72001
            assert out["pid_alive"] is True
            assert open_app.verifier({"app": "notepad"}, out).verified is True

        avg_ms = sum(samples_ms) / len(samples_ms)
        assert avg_ms < 80.0, f"Expected fast bounded poll (<80ms avg), got {avg_ms:.2f}ms ({samples_ms})"
        assert max(samples_ms) < 120.0, f"Unexpected warm launch spike: {max(samples_ms):.2f}ms"

        # End-to-end orchestrator mission execution with real planner + executor + verifier
        t_m0 = time.perf_counter()
        mission = rt.orchestrator.run_mission(
            UserRequest(text="abre el bloc de notas", source="voice_local_fallback", mode=rt.session.mode)
        )
        mission_ms = (time.perf_counter() - t_m0) * 1000.0
        assert mission.status == TaskStatus.SUCCEEDED
        assert mission_ms < 500.0

        # Immediate crash detection (exit_code=1)
        class _CrashNowProc:
            pid = 72002

            def poll(self) -> int | None:
                return 1

        monkeypatch.setattr(win_mod.subprocess, "Popen", lambda *_a, **_kw: _CrashNowProc())
        monkeypatch.setattr(win_mod.psutil, "pid_exists", lambda _pid: False)
        crash_out = open_app.handler({"app": "notepad"})
        assert crash_out["pid_alive"] is False
        assert crash_out["exit_code"] == 1
        assert crash_out["ok"] is False
        v_crash = open_app.verifier({"app": "notepad"}, crash_out)
        assert v_crash.verified is False
        assert v_crash.strategy == "process_exit_code"

        # Short-lived delayed crash (poll returns None at t=0, exit_code=2 at settle check)
        class _ShortCrashProc:
            pid = 72003

            def __init__(self) -> None:
                self.n = 0

            def poll(self) -> int | None:
                self.n += 1
                return None if self.n == 1 else 2

        monkeypatch.setattr(win_mod.subprocess, "Popen", lambda *_a, **_kw: _ShortCrashProc())
        monkeypatch.setattr(win_mod.psutil, "pid_exists", lambda pid: int(pid) == 72003)
        dcrash_out = open_app.handler({"app": "notepad"})
        assert dcrash_out["pid_alive"] is False
        assert dcrash_out["exit_code"] == 2
        assert dcrash_out["ok"] is False
        v_dcrash = open_app.verifier({"app": "notepad"}, dcrash_out)
        assert v_dcrash.verified is False
        assert v_dcrash.strategy == "process_exit_code"
    finally:
        rt.shutdown()
    _assert_zero_persisted_screenshots(repo)
