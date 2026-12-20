from __future__ import annotations

import ast
import asyncio
import json
import os
import shutil
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from PySide6.QtWidgets import QApplication

import jarvis.tools.browser as browser_mod
import jarvis.ui.desktop as desktop_mod
from jarvis.app import build_runtime
from jarvis.tools.registry import InMemoryToolRegistry
from jarvis.ui.desktop import JarvisMainWindow, launch_desktop_ui
from jarvis.voice.audio import VoiceSubsystem
from jarvis.voice.live_session import (
    LIVE_FAST_TOOLS,
    VOICE_LIVE_COMPACT_INSTRUCTION,
    VOICE_SYSTEM_INSTRUCTION,
    VOICE_TOOLS,
    LiveVoiceBridge,
)


def _isolated_repo(tmp_path: Path, name: str = "jarvis_v91") -> Path:
    repo_src = Path(__file__).resolve().parents[2]
    tmp_repo = tmp_path / name
    tmp_repo.mkdir(parents=True, exist_ok=True)
    shutil.copytree(repo_src / "configs", tmp_repo / "configs")
    return tmp_repo


def _make_stub_voice_runtime(tmp_path: Path) -> Any:
    vs = VoiceSubsystem(language="es", prefs_path=tmp_path / "voice_prefs.json")
    return SimpleNamespace(
        data_dir=tmp_path,
        voice=vs,
        secrets=SimpleNamespace(get_secret=lambda _k: "fake_key"),
        store=SimpleNamespace(
            query_memory=lambda *_a, **_kw: [],
            format_recent_dialogue_context=lambda **_kw: "",
            append_conversation_turn=lambda **_kw: None,
        ),
        learning=SimpleNamespace(recall_for_prompt=lambda **_kw: []),
        hermes=SimpleNamespace(
            progressive_disclosure_index=lambda **_kw: [],
            profile=SimpleNamespace(compact_summary=lambda **_kw: []),
        ),
        capture=SimpleNamespace(screen_enabled=False, last_window_title="", is_window_excluded=lambda _t: False),
        event_bus=SimpleNamespace(
            subscribe=lambda *_a, **_kw: "sub_v91",
            unsubscribe=lambda *_a, **_kw: None,
            publish=lambda *_a, **_kw: None,
        ),
        logger=SimpleNamespace(info=lambda *_a, **_kw: None, warning=lambda *_a, **_kw: None),
        router=SimpleNamespace(offline_only=False),
        audit=SimpleNamespace(record=lambda *_a, **_kw: None),
    )


def _write_local_state(base_local_app_data: Path, payload: dict[str, Any] | str) -> Path:
    ls_path = base_local_app_data / "Google" / "Chrome" / "User Data" / "Local State"
    ls_path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(payload, str):
        ls_path.write_text(payload, encoding="utf-8")
    else:
        ls_path.write_text(json.dumps(payload), encoding="utf-8")
    return ls_path


def _make_browser_spec(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Any, list[list[str]]]:
    fake_chrome = tmp_path / "chrome.exe"
    fake_chrome.write_bytes(b"")
    spawned_cmds: list[list[str]] = []
    browser_mod.reset_browser_open_state()
    monkeypatch.setattr(browser_mod, "CHROME_EXE", fake_chrome)
    monkeypatch.setattr(browser_mod.time, "sleep", lambda _s: None)
    monkeypatch.setattr(browser_mod, "focus_chrome_foreground", lambda title_hint="": True)
    monkeypatch.setattr(browser_mod.psutil, "pid_exists", lambda pid: pid == 61616)
    monkeypatch.setattr(
        browser_mod.subprocess,
        "Popen",
        lambda cmd, shell=False: spawned_cmds.append(list(cmd)) or SimpleNamespace(pid=61616),
    )
    reg = InMemoryToolRegistry()
    browser_mod.register_browser_tools(reg)
    spec = reg.get("open_browser_url")
    assert spec is not None
    return spec, spawned_cmds


@pytest.mark.asyncio
async def test_v91_watchdog_respects_active_user_speech_and_trips_after_quiet_grace(tmp_path: Path) -> None:
    rt = _make_stub_voice_runtime(tmp_path)
    bridge = LiveVoiceBridge(rt, model="gemini-3.8-live")  # type: ignore[arg-type]
    bridge.running = True
    try:
        # 1. _receive_loop refreshes _last_user_audio_ts whenever input_transcription arrives
        bridge._last_user_audio_ts = 0.0
        bridge._suppress_playback_until = time.monotonic() + 5.0

        class _MultiPartSpeechSession:
            async def receive(self):
                yield SimpleNamespace(
                    interaction_status=None,
                    session_resumption_update=None,
                    go_away=None,
                    tool_call=None,
                    server_content=SimpleNamespace(
                        interrupted=False,
                        model_turn=None,
                        input_transcription=SimpleNamespace(text="Yo tengo una suscripción de ChatGPT, "),
                        output_transcription=None,
                        turn_complete=False,
                    ),
                )
                first_ts = bridge._last_user_audio_ts
                assert first_ts > 0.0
                # Stale playback suppression must still clear cleanly before refreshing _last_user_audio_ts
                assert bridge._suppress_playback_until == 0.0
                await asyncio.sleep(0.03)
                yield SimpleNamespace(
                    interaction_status=None,
                    session_resumption_update=None,
                    go_away=None,
                    tool_call=None,
                    server_content=SimpleNamespace(
                        interrupted=False,
                        model_turn=None,
                        input_transcription=SimpleNamespace(text="pero no encuentro dónde cambiar mi tarjeta."),
                        output_transcription=None,
                        turn_complete=False,
                    ),
                )
                assert bridge._last_user_audio_ts > first_ts
                bridge.running = False

        await bridge._receive_loop(_MultiPartSpeechSession(), asyncio.Lock())
        assert bridge._last_user_audio_ts > 0.0

        # 2. Watchdog MUST NOT trip _hard_stall_timeout_s while user speech is still fresh (< 4.0s)
        bridge.running = True
        bridge._stall_detected = False
        bridge._hard_stall_timeout_s = 12.0
        bridge._stall_timeout_s = 10.0
        bridge._greeting_stall_timeout_s = 0.20  # fast watchdog tick (0.05s) without shrinking hard timeout
        bridge._greeting_spoken = True
        bridge._greeting_pending_since = None
        bridge._first_unanswered_speech_ts = time.monotonic() - 15.0
        bridge._pending_user_speech_since = time.monotonic() - 1.0
        bridge._last_user_audio_ts = time.monotonic() - 1.0
        bridge._stop_evt = asyncio.Event()

        async def _stop_while_fresh() -> None:
            await asyncio.sleep(0.16)
            assert bridge._stall_detected is False
            bridge._stop_evt.set()  # type: ignore[union-attr]

        await asyncio.wait_for(
            asyncio.gather(bridge._stall_watchdog(None, asyncio.Lock()), _stop_while_fresh()),
            timeout=1.5,
        )
        assert bridge._stall_detected is False
        assert bridge._first_unanswered_speech_ts is not None

        # 3. Once speech finished > 4.0s ago, watchdog DOES trip _hard_stall_timeout_s cleanly
        bridge._stall_detected = False
        bridge._first_unanswered_speech_ts = time.monotonic() - 15.0
        bridge._pending_user_speech_since = time.monotonic() - 4.5
        bridge._last_user_audio_ts = time.monotonic() - 4.5
        bridge._stop_evt = asyncio.Event()

        await asyncio.wait_for(bridge._stall_watchdog(None, asyncio.Lock()), timeout=1.5)
        assert bridge._stall_detected is True
        assert bridge._first_unanswered_speech_ts is None
        assert bridge._pending_user_speech_since is None
    finally:
        bridge.stop()


def test_v91_desktop_noise_suppressor_controls_init_limit_and_no_blue_flash_in_skydive(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # AST invariant: JarvisMainWindow.__init__ strictly < 40 lines
    repo_root = Path(__file__).resolve().parents[2]
    desktop_tree = ast.parse((repo_root / "src" / "jarvis" / "ui" / "desktop.py").read_text(encoding="utf-8"))
    main_win_cls = next(
        n for n in ast.walk(desktop_tree) if isinstance(n, ast.ClassDef) and n.name == "JarvisMainWindow"
    )
    init_fn = next(
        m for m in main_win_cls.body if isinstance(m, (ast.FunctionDef, ast.AsyncFunctionDef)) and m.name == "__init__"
    )
    assert (init_fn.end_lineno - init_fn.lineno) < 40

    os.environ["QT_QPA_PLATFORM"] = "offscreen"
    app = QApplication.instance() or QApplication([])
    rt = build_runtime(_isolated_repo(tmp_path, "v91_ui"), offline=True)
    win = JarvisMainWindow(rt)
    try:
        assert win.tabs.count() == 8
        assert hasattr(win, "btn_noise_suppress")
        assert win.btn_noise_suppress.text() == "🎧 SUPRESOR RUIDO: ON"

        # Tray menu exposes defensive noise suppressor toggle
        tray_actions = {a.text(): a for a in win._tray_menu.actions()}
        assert "🎧 Alternar Supresor de Ruido" in tray_actions

        # Wire a mock set_noise_suppression to verify full integration with dsp-noise-suppressor
        calls: list[bool] = []

        def _mock_set_ns(enabled: bool, strength: float | None = None) -> bool:  # noqa: ARG001
            calls.append(bool(enabled))
            rt.voice.gate.noise_suppression_enabled = bool(enabled)
            return bool(enabled)

        monkeypatch.setattr(rt.voice.gate, "noise_suppression_enabled", True, raising=False)
        monkeypatch.setattr(rt.voice.gate, "set_noise_suppression", _mock_set_ns, raising=False)

        win.btn_noise_suppress.click()
        assert calls == [False]
        assert win.btn_noise_suppress.text() == "🎧 SUPRESOR RUIDO: OFF"

        tray_actions["🎧 Alternar Supresor de Ruido"].trigger()
        assert calls == [False, True]
        assert win.btn_noise_suppress.text() == "🎧 SUPRESOR RUIDO: ON"

        # Defensive fallback when gate does NOT expose set_noise_suppression
        monkeypatch.delattr(rt.voice.gate, "set_noise_suppression", raising=False)
        win._toggle_noise_suppression()
        assert win.btn_noise_suppress.text() == "🎧 SUPRESOR RUIDO: OFF"
        assert getattr(rt.voice.gate, "noise_suppression_enabled", None) is False
    finally:
        win.close()
        app.processEvents()
        rt.shutdown()

    # launch_desktop_ui in Skydive silent mode must NEVER show the dark-blue Command Center
    for compact_flag in (True, False):
        rt_sky = build_runtime(_isolated_repo(tmp_path, f"v91_launch_{compact_flag}"), offline=True)
        rt_sky.voice.set_skydive_silent_mode(True, source="test")
        created_windows: list[JarvisMainWindow] = []
        live_snapshot: dict[str, Any] = {}
        orig_cls = desktop_mod.JarvisMainWindow

        def _capture_win(runtime_arg: Any) -> JarvisMainWindow:
            w = orig_cls(runtime_arg)
            created_windows.append(w)
            return w

        def _exec_and_inspect() -> int:
            w = created_windows[0]
            live_snapshot["main_visible"] = w.isVisible()
            live_snapshot["orb_visible"] = w.compact_orb.isVisible()
            live_snapshot["indicator_visible"] = bool(w.indicator is not None and w.indicator.isVisible())
            live_snapshot["skydive_active"] = bool(w.skydive_bar.is_active)
            return 0

        monkeypatch.setattr(desktop_mod, "JarvisMainWindow", _capture_win)
        monkeypatch.setattr(app, "exec", _exec_and_inspect)
        rc = launch_desktop_ui(rt_sky, compact=compact_flag)
        assert rc == 0
        assert len(created_windows) == 1
        assert live_snapshot == {
            "main_visible": False,
            "orb_visible": False,
            "indicator_visible": False,
            "skydive_active": True,
        }
        assert created_windows[0]._resources_released is True
        monkeypatch.setattr(desktop_mod, "JarvisMainWindow", orig_cls)

    # Normal (non-Skydive) non-compact launch still shows the Command Center window cleanly
    rt_norm = build_runtime(_isolated_repo(tmp_path, "v91_launch_normal"), offline=True)
    rt_norm.voice.set_skydive_silent_mode(False, source="test")
    norm_windows: list[JarvisMainWindow] = []
    norm_visible: list[bool] = []
    orig_cls = desktop_mod.JarvisMainWindow

    def _capture_norm(runtime_arg: Any) -> JarvisMainWindow:
        w = orig_cls(runtime_arg)
        norm_windows.append(w)
        return w

    def _exec_norm() -> int:
        norm_visible.append(norm_windows[0].isVisible())
        return 0

    monkeypatch.setattr(desktop_mod, "JarvisMainWindow", _capture_norm)
    monkeypatch.setattr(app, "exec", _exec_norm)
    assert launch_desktop_ui(rt_norm, compact=False) == 0
    assert norm_visible == [True]
    monkeypatch.setattr(desktop_mod, "JarvisMainWindow", orig_cls)


def test_v91_chrome_local_state_last_used_profile_and_safe_fallbacks(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 1. Valid Local State with last_used = "Profile 1"
    lad_ok = tmp_path / "lad_ok"
    _write_local_state(
        lad_ok,
        {
            "profile": {
                "last_used": "Profile 1",
                "last_active_profiles": ["Profile 1"],
                "info_cache": {
                    "Default": {"name": "Default", "user_name": "other@example.com"},
                    "Profile 1": {"name": "1Jhon", "user_name": "jhonflo296@gmail.com"},
                },
            }
        },
    )
    monkeypatch.setenv("LOCALAPPDATA", str(lad_ok))
    assert browser_mod.get_last_used_chrome_profile() == ("Profile 1", "jhonflo296@gmail.com")

    spec, spawned_cmds = _make_browser_spec(tmp_path, monkeypatch)
    monkeypatch.setattr(browser_mod, "_is_chrome_window_open", lambda: False)
    try:
        # Single URL fresh launch without profile_hint respects last_used and never passes stripping flags
        res_single = spec.handler({"url": "https://www.google.com"})
        assert res_single["reused_window"] is False
        assert res_single["profile_directory"] == "Profile 1"
        assert res_single["profile_label"] == "jhonflo296@gmail.com"
        assert len(spawned_cmds) == 1
        assert spawned_cmds[0][1:] == ["--profile-directory=Profile 1", "https://www.google.com"]
        assert not any(
            arg.startswith("--user-data-dir") or arg == "--no-default-browser-check" for arg in spawned_cmds[0]
        )

        # Multi-URL batch fresh launch also preserves last_used profile
        res_batch = spec.handler({"urls": ["youtube", "github"]})
        assert res_batch["reused_window"] is False
        assert res_batch["profile_directory"] == "Profile 1"
        assert len(spawned_cmds) == 2
        assert spawned_cmds[1][1:] == [
            "--profile-directory=Profile 1",
            "https://www.youtube.com",
            "https://github.com",
        ]

        # Explicit profile_hint overrides Local State cleanly
        res_explicit = spec.handler({"url": "https://openai.com", "profile_hint": "Default"})
        assert res_explicit["profile_directory"] == "Default"
        assert spawned_cmds[2][1:] == ["--profile-directory=Default", "https://openai.com"]

        # Missing Local State falls back safely without injecting any blank/wrong --profile-directory
        lad_missing = tmp_path / "lad_missing"
        lad_missing.mkdir()
        monkeypatch.setenv("LOCALAPPDATA", str(lad_missing))
        assert browser_mod.get_last_used_chrome_profile() is None
        res_fallback = spec.handler({"url": "https://anthropic.com"})
        assert res_fallback["profile_directory"] == "default"
        assert spawned_cmds[3][1:] == ["https://anthropic.com"]

        # Corrupt / System Profile Local State falls back safely to None
        lad_bad = tmp_path / "lad_bad"
        _write_local_state(lad_bad, "{not valid json")
        monkeypatch.setenv("LOCALAPPDATA", str(lad_bad))
        assert browser_mod.get_last_used_chrome_profile() is None

        lad_sys = tmp_path / "lad_sys"
        _write_local_state(
            lad_sys,
            {
                "profile": {
                    "last_used": "System Profile",
                    "last_active_profiles": ["Profile 2"],
                    "info_cache": {"Profile 2": {"name": "Trabajo", "user_name": "work@example.com"}},
                }
            },
        )
        monkeypatch.setenv("LOCALAPPDATA", str(lad_sys))
        assert browser_mod.get_last_used_chrome_profile() == ("Profile 2", "work@example.com")
    finally:
        browser_mod.reset_browser_open_state()


def test_v91_live_voice_budgets_28_tokens_and_dynamic_silent_directive(tmp_path: Path) -> None:
    assert len(LIVE_FAST_TOOLS) <= 8
    raw_compact = json.dumps([t.model_dump(exclude_none=True) for t in LIVE_FAST_TOOLS], ensure_ascii=False)
    raw_legacy = json.dumps([t.model_dump(exclude_none=True) for t in VOICE_TOOLS], ensure_ascii=False)
    assert len(raw_compact) < 3940
    assert len(raw_compact) * 4 < len(raw_legacy)
    assert len(VOICE_LIVE_COMPACT_INSTRUCTION) <= 3920
    assert len(VOICE_LIVE_COMPACT_INSTRUCTION) * 3 < len(VOICE_SYSTEM_INSTRUCTION)

    mandatory_28 = (
        "Eres NOVA",
        "EJECUCIÓN SILENCIOSA",
        "CONFIRMACIÓN ÚNICA AL FINAL",
        "VERIFICACIÓN WEB PRIMERO",
        "NAVEGACIÓN DIRECTA EN UNA SOLA VENTANA",
        "control_laptop_system",
        "supervised_self_improve",
        "NO interrogues",
        "como inteligencia artificial no puedo dar opiniones",
        "No tengo la capacidad de reír",
        "operate_screen_and_web",
        "no tengo cursor",
        "guide_on_screen",
        'mode="guide"',
        "escalate_last_guide",
        "steer",
        "Esc",
        "open_or_focus_app",
        "target_app",
        "start_url",
        "control_chrome_tabs",
        "es un acceso directo al navegador",
        "Skydive",
        "SkyDrive",
        "OneDrive",
        "web_search",
        "no puedo acceder",
        "suscripciones",
    )
    assert len(mandatory_28) == 28
    for tok in mandatory_28:
        assert tok in VOICE_LIVE_COMPACT_INSTRUCTION, f"Missing compact token: {tok}"

    rt = _make_stub_voice_runtime(tmp_path)
    bridge = LiveVoiceBridge(rt, model="gemini-3.8-live")  # type: ignore[arg-type]
    try:
        # Normal voice mode must NOT include silent_directive block
        rt.voice.set_skydive_silent_mode(False, source="test")
        normal_instr = bridge._build_live_system_instruction("Richie")
        assert "MODO SKYDIVE SILENCIOSO ACTIVO" not in normal_instr

        # Skydive silent mode injects concise runtime directives for whiteboard, new tab, and noise artifacts
        rt.voice.set_skydive_silent_mode(True, source="test")
        silent_instr = bridge._build_live_system_instruction("Richie")
        assert "MODO SKYDIVE SILENCIOSO ACTIVO" in silent_instr
        assert "modo pizarra" in silent_instr
        assert "guide_on_screen" in silent_instr
        assert 'control_chrome_tabs(action="new")' in silent_instr
        assert "abre una nueva pestaña" in silent_instr
        assert "¿Qué?" in silent_instr
        assert "Mhm." in silent_instr
    finally:
        bridge.stop()
