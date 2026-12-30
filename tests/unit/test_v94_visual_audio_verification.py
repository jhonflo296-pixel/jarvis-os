from __future__ import annotations

import shutil
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any

import pytest

import jarvis.tools as tools_pkg
import jarvis.tools.visual_agent as vis_mod
from jarvis.app import build_runtime
from jarvis.core.contracts import OperatingMode
from jarvis.tools.visual_agent import (
    _classify_media_audio_command,
    _detect_physical_keyboard_takeover,
    decide_next_visual_step,
)


def _isolated_repo(tmp_path: Path, name: str = "jarvis_v94") -> Path:
    repo_src = Path(__file__).resolve().parents[2]
    tmp_repo = tmp_path / name
    tmp_repo.mkdir(parents=True, exist_ok=True)
    shutil.copytree(repo_src / "configs", tmp_repo / "configs")
    return tmp_repo


def _make_fake_audio_module(**attrs: Any) -> ModuleType:
    mod = ModuleType("jarvis.tools.audio_control")
    defaults: dict[str, Any] = {
        "probe_windows_audio_state": lambda *_a, **_kw: {
            "ok": True,
            "supported": True,
            "master_volume_pct": 50,
            "master_muted": False,
            "system_peak": 0.0,
            "media_sessions": [],
            "media_muted": False,
            "media_volume_pct": 100,
            "media_peak": 0.0,
            "media_audible": False,
            "error": "",
        },
        "set_system_audio_state": lambda *_a, **_kw: {
            "ok": True,
            "master_volume_pct": 50,
            "master_muted": False,
            "before": {},
            "after": {"master_volume_pct": 50, "master_muted": False},
            "error": "",
        },
        "ensure_media_audible": lambda *_a, **_kw: {
            "ok": True,
            "audible": True,
            "changed": True,
            "actions": ["unmute_master", "hotkey:m"],
            "before": {"master_volume_pct": 0, "master_muted": True, "media_peak": 0.0, "media_audible": False},
            "after": {"master_volume_pct": 45, "master_muted": False, "media_peak": 0.32, "media_audible": True},
            "summary_es": "Audio activado y sonando (volumen 45%, pico=0.32).",
        },
        "mute_media_deterministically": lambda *_a, **_kw: {
            "ok": True,
            "audible": False,
            "muted": True,
            "changed": True,
            "actions": ["mute_app_session"],
            "before": {"master_volume_pct": 60, "master_muted": False, "media_peak": 0.4, "media_audible": True},
            "after": {"master_volume_pct": 60, "master_muted": False, "media_muted": True, "media_peak": 0.0, "media_audible": False},
            "summary_es": "Navegador silenciado y verificado (pico=0.0).",
        },
    }
    defaults.update(attrs)
    for k, v in defaults.items():
        setattr(mod, k, v)
    return mod


@pytest.mark.parametrize(
    ("goal", "expected"),
    [
        # verify_audio
        ("verify the mute state", "verify_audio"),
        ("verifica si tiene sonido", "verify_audio"),
        ("verifica el audio", "verify_audio"),
        ("¿tiene sonido?", "verify_audio"),
        ("¿está silenciado?", "verify_audio"),
        ("¿está sonando?", "verify_audio"),
        ("check mute state", "verify_audio"),
        ("is it muted", "verify_audio"),
        ("is audio playing", "verify_audio"),
        # unmute (must win over mute for "desactiva el silencio" / "quita el silencio" / "unmute")
        ("desactiva el silencio", "unmute"),
        ("quita el silencio", "unmute"),
        ("quita el silencio de YouTube", "unmute"),
        ("activa el volumen", "unmute"),
        ("activa el sonido", "unmute"),
        ("unmute", "unmute"),
        ("unmute the video", "unmute"),
        ("activa la música de youtube", "unmute"),
        ("pon sonido", "unmute"),
        ("no se escucha", "unmute"),
        ("no hay sonido", "unmute"),
        ("reanuda la música", "unmute"),
        ("reanuda el video", "unmute"),
        ("resume playback", "unmute"),
        # mute
        ("desactiva el volumen", "mute"),
        ("desactiva el sonido", "mute"),
        ("silencia", "mute"),
        ("mutea", "mute"),
        ("mute the video", "mute"),
        ("mute youtube", "mute"),
        ("pon en silencio", "mute"),
        ("quita el sonido", "mute"),
        ("turn off sound", "mute"),
        ("turn off volume", "mute"),
        # volume_up / volume_down
        ("sube el volumen", "volume_up"),
        ("más volumen", "volume_up"),
        ("increase the volume", "volume_up"),
        ("volume up", "volume_up"),
        ("turn up volume", "volume_up"),
        ("subir volumen", "volume_up"),
        ("baja el volumen", "volume_down"),
        ("menos volumen", "volume_down"),
        ("decrease the volume", "volume_down"),
        ("volume down", "volume_down"),
        ("turn down volume", "volume_down"),
        ("bajar volumen", "volume_down"),
        # pause
        ("pausa el video", "pause"),
        ("pausa la música", "pause"),
        ("pon pausa", "pause"),
        ("pon en pausa", "pause"),
        ("pause the video", "pause"),
        ("pause music", "pause"),
        # non-audio goals (must NOT be intercepted)
        ("pon Linkin Park en YouTube", None),
        ("Abre YouTube y reproduce cualquier música aleatoria", None),
        ("busca la canción unmute en YouTube", None),
        ("revisa mi correo en Gmail", None),
        ("envía un mensaje por WhatsApp", None),
        ("silencia las notificaciones de WhatsApp", None),
        ("desactiva el modo voz", None),
        ("pausa el video en YouTube haciendo clic en el centro del reproductor", None),
    ],
)
def test_classify_media_audio_command_es_en(goal: str, expected: str | None) -> None:
    assert _classify_media_audio_command(goal) == expected


def test_operate_screen_and_web_deterministic_audio_shortcuts(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rt = build_runtime(_isolated_repo(tmp_path, "v94_audio_shortcuts"), offline=True)
    rt.voice.set_skydive_silent_mode(True, source="test")
    bar_evs: list[dict[str, Any]] = []
    sub = rt.event_bus.subscribe("agent.skydive_bar", lambda _t, p: bar_evs.append(dict(p)))
    decide_calls: list[str] = []
    hotkeys: list[str] = []
    open_calls: list[str] = []
    monkeypatch.setattr(
        vis_mod,
        "decide_next_visual_step",
        lambda *_a, **_kw: decide_calls.append("called") or {"ok": True, "status": "completed", "action": "done"},
    )
    monkeypatch.setattr(
        vis_mod,
        "_open_url_for_operator",
        lambda url, *_a, **_kw: open_calls.append(url) or {"opened": url, "reused_window": True},
    )
    monkeypatch.setattr(vis_mod, "focus_chrome_foreground", lambda *_a, **_kw: True)
    monkeypatch.setattr(vis_mod, "send_vk_combo", lambda k: hotkeys.append(str(k)) or True)
    monkeypatch.setattr(vis_mod.time, "sleep", lambda _s: None)

    try:
        def _patch_audio(mod: Any) -> None:
            monkeypatch.setitem(sys.modules, "jarvis.tools.audio_control", mod)
            monkeypatch.setattr(tools_pkg, "audio_control", mod, raising=False)

        # 1. unmute audible=True (also works with bare YouTube start_url without opening a tab)
        _patch_audio(_make_fake_audio_module())
        r_unmute_ok, _, _ = rt.executor.execute_step(
            task_id="t_v94_unmute_ok",
            step_id="s1",
            correlation_id="c1",
            tool_name="operate_screen_and_web",
            arguments={
                "goal": "desactiva el silencio de YouTube",
                "start_url": "https://www.youtube.com",
                "dry_run": True,
                "allow_audio_control": True,
            },
            mode=OperatingMode.OPERATOR,
        )
        assert r_unmute_ok.ok is True
        out = r_unmute_ok.output
        assert out["status"] == "completed"
        assert out["audio_command"] == "unmute"
        assert out["audio_verified"] is True
        assert out["steps_completed"] == 2
        assert out["actions"] == ["unmute_master", "hotkey:m"]
        assert open_calls == []
        assert decide_calls == []
        assert any(e.get("action") == "text" and "45%" in str(e.get("text") or "") for e in bar_evs)

        # 2. unmute audible=False MUST be brutally honest (never claim audio plays!)
        _patch_audio(
            _make_fake_audio_module(
                ensure_media_audible=lambda **_kw: {
                    "ok": True,
                    "audible": False,
                    "changed": True,
                    "actions": ["unmute_master"],
                    "before": {"master_volume_pct": 0, "master_muted": True, "media_peak": 0.0, "media_audible": False},
                    "after": {"master_volume_pct": 35, "master_muted": False, "media_peak": 0.0, "media_audible": False},
                    "summary_es": "Audio aparentemente activo.",  # deliberately misleading upstream text
                }
            )
        )
        r_unmute_fail, _, _ = rt.executor.execute_step(
            task_id="t_v94_unmute_fail",
            step_id="s1",
            correlation_id="c2",
            tool_name="operate_screen_and_web",
            arguments={"goal": "no se escucha", "dry_run": True, "allow_audio_control": True},
            mode=OperatingMode.OPERATOR,
        )
        assert r_unmute_fail.ok is True
        assert r_unmute_fail.output["status"] == "completed"
        assert r_unmute_fail.output["audio_verified"] is False
        sum_honest = r_unmute_fail.output["summary_es"]
        assert "NO se detectó audio real" in sum_honest
        assert "35%" in sum_honest
        assert "silenciado=False" in sum_honest

        # 3. mute runs deterministically once (0 oscillation)
        mute_calls: list[dict[str, Any]] = []
        _patch_audio(
            _make_fake_audio_module(
                mute_media_deterministically=lambda **kw: mute_calls.append(dict(kw))
                or {
                    "ok": True,
                    "audible": False,
                    "muted": True,
                    "changed": True,
                    "actions": ["mute_app_session"],
                    "before": {"master_volume_pct": 60, "master_muted": False, "media_peak": 0.4, "media_audible": True},
                    "after": {"master_volume_pct": 60, "master_muted": False, "media_muted": True, "media_peak": 0.0, "media_audible": False},
                    "summary_es": "Audio silenciado sin oscilación (pico=0.0).",
                }
            )
        )
        r_mute, _, _ = rt.executor.execute_step(
            task_id="t_v94_mute",
            step_id="s1",
            correlation_id="c3",
            tool_name="operate_screen_and_web",
            arguments={"goal": "mute the video", "dry_run": True, "allow_audio_control": True},
            mode=OperatingMode.OPERATOR,
        )
        assert r_mute.ok is True
        assert len(mute_calls) == 1
        assert r_mute.output["audio_command"] == "mute"
        assert r_mute.output["audio_verified"] is True
        assert r_mute.output["muted"] is True

        # 4. volume_up when master is muted passes mute=False and delta_pct=15
        vol_calls: list[dict[str, Any]] = []
        _patch_audio(
            _make_fake_audio_module(
                probe_windows_audio_state=lambda **_kw: {
                    "ok": True,
                    "master_volume_pct": 35,
                    "master_muted": True,
                    "media_peak": 0.0,
                    "media_audible": False,
                },
                set_system_audio_state=lambda **kw: vol_calls.append(dict(kw))
                or {
                    "ok": True,
                    "master_volume_pct": 50,
                    "master_muted": False,
                    "before": {"master_volume_pct": 35, "master_muted": True},
                    "after": {"master_volume_pct": 50, "master_muted": False},
                    "error": "",
                },
            )
        )
        r_vol_up, _, _ = rt.executor.execute_step(
            task_id="t_v94_vol_up",
            step_id="s1",
            correlation_id="c4",
            tool_name="operate_screen_and_web",
            arguments={"goal": "sube el volumen", "dry_run": True, "allow_audio_control": True},
            mode=OperatingMode.OPERATOR,
        )
        assert r_vol_up.ok is True
        assert vol_calls == [{"delta_pct": 15, "mute": False}]
        assert r_vol_up.output["summary_es"] == "Volumen del sistema ajustado a 50%."

        # 5. volume_down passes delta_pct=-15, mute=None
        vol_calls.clear()
        r_vol_dn, _, _ = rt.executor.execute_step(
            task_id="t_v94_vol_dn",
            step_id="s1",
            correlation_id="c5",
            tool_name="operate_screen_and_web",
            arguments={"goal": "volume down", "dry_run": True, "allow_audio_control": True},
            mode=OperatingMode.OPERATOR,
        )
        assert r_vol_dn.ok is True
        assert vol_calls == [{"delta_pct": -15, "mute": None}]

        # 6. verify_audio reports exact WASAPI peak/volume/mute
        _patch_audio(
            _make_fake_audio_module(
                probe_windows_audio_state=lambda **_kw: {
                    "ok": True,
                    "supported": True,
                    "master_volume_pct": 72,
                    "master_muted": False,
                    "system_peak": 0.41,
                    "media_sessions": ["chrome.exe"],
                    "media_muted": False,
                    "media_volume_pct": 100,
                    "media_peak": 0.37,
                    "media_audible": True,
                    "error": "",
                }
            )
        )
        r_ver, _, _ = rt.executor.execute_step(
            task_id="t_v94_verify",
            step_id="s1",
            correlation_id="c6",
            tool_name="operate_screen_and_web",
            arguments={"goal": "verify the mute state", "dry_run": True, "allow_audio_control": True},
            mode=OperatingMode.OPERATOR,
        )
        assert r_ver.ok is True
        assert r_ver.output["audio_verified"] is True
        assert r_ver.output["audio_command"] == "verify_audio"
        assert "72%" in r_ver.output["summary_es"]
        assert "0.37" in r_ver.output["summary_es"]
        assert "sonando" in r_ver.output["summary_es"]

        # 7. pause when already silent -> 0 hotkeys pressed!
        hotkeys.clear()
        _patch_audio(
            _make_fake_audio_module(
                probe_windows_audio_state=lambda **_kw: {
                    "ok": True,
                    "master_volume_pct": 50,
                    "master_muted": False,
                    "media_peak": 0.0,
                    "media_audible": False,
                }
            )
        )
        r_pause_silent, _, _ = rt.executor.execute_step(
            task_id="t_v94_pause_silent",
            step_id="s1",
            correlation_id="c7",
            tool_name="operate_screen_and_web",
            arguments={"goal": "pausa el video", "dry_run": True, "allow_audio_control": True},
            mode=OperatingMode.OPERATOR,
        )
        assert r_pause_silent.ok is True
        assert r_pause_silent.output["audio_command"] == "pause"
        assert r_pause_silent.output["paused"] is True
        assert r_pause_silent.output["audio_verified"] is True
        assert r_pause_silent.output["actions"] == []
        assert hotkeys == []
        assert decide_calls == []
    finally:
        rt.event_bus.unsubscribe(sub)
        rt.shutdown()


def test_direct_watch_verify_audio_and_honest_fallback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rt = build_runtime(_isolated_repo(tmp_path, "v94_direct_audio"), offline=True)
    try:
        monkeypatch.setattr(
            vis_mod,
            "resolve_direct_youtube_watch_url",
            lambda query, *, randomize=False, **_kw: {
                "video_id": "LONGVID0009",
                "title": "Lofi Night Drive",
                "duration": "45:10",
                "url": "https://www.youtube.com/watch?v=LONGVID0009",
                "query": query,
            },
        )
        monkeypatch.setattr(
            vis_mod,
            "_open_url_for_operator",
            lambda url, _p="", **_kw: {"opened": url, "reused_window": True},
        )
        monkeypatch.setattr(vis_mod, "_focus_target_environment", lambda **_kw: {"ok": True})
        monkeypatch.setattr(vis_mod, "_focus_any_browser_or_previous_window", lambda **_kw: {"ok": True})
        monkeypatch.setattr(vis_mod, "get_foreground_window_title", lambda: "Lofi Night Drive - YouTube - Google Chrome")
        monkeypatch.setattr(vis_mod, "focus_chrome_foreground", lambda *_a, **_kw: True)
        monkeypatch.setattr(vis_mod, "send_vk_combo", lambda _k: True)

        def _patch_audio_dir(mod: Any) -> None:
            monkeypatch.setitem(sys.modules, "jarvis.tools.audio_control", mod)
            monkeypatch.setattr(tools_pkg, "audio_control", mod, raising=False)

        # Case 1: audible=False -> honest summary_es + audio_verified=False
        _patch_audio_dir(
            _make_fake_audio_module(
                ensure_media_audible=lambda **_kw: {
                    "ok": True,
                    "audible": False,
                    "changed": True,
                    "actions": ["unmute_master"],
                    "before": {"master_volume_pct": 0, "master_muted": True},
                    "after": {"master_volume_pct": 0, "master_muted": True, "media_peak": 0.0, "media_audible": False},
                    "summary_es": "",
                }
            )
        )
        r_silent, _, _ = rt.executor.execute_step(
            task_id="t_v94_dir_silent",
            step_id="s1",
            correlation_id="c1",
            tool_name="operate_screen_and_web",
            arguments={
                "goal": "Abre YouTube y reproduce lofi",
                "start_url": "https://www.youtube.com",
                "resolve_direct_video": True,
                "verify_direct_audio": True,
                "dry_run": True,
            },
            mode=OperatingMode.OPERATOR,
        )
        assert r_silent.ok is True
        assert r_silent.output["direct_watch_resolved"] is True
        assert r_silent.output["audio_verified"] is False
        assert r_silent.output["audio_state"]["master_volume_pct"] == 0
        assert r_silent.output["summary_es"] == (
            "Abrí 'Lofi Night Drive' en YouTube, pero no detecto audio saliendo todavía (volumen 0%, silenciado=True)."
        )

        # Case 2: audible=True -> audio_verified=True + keeps "Reproduciendo ..."
        _patch_audio_dir(_make_fake_audio_module())
        r_ok, _, _ = rt.executor.execute_step(
            task_id="t_v94_dir_ok",
            step_id="s1",
            correlation_id="c2",
            tool_name="operate_screen_and_web",
            arguments={
                "goal": "Abre YouTube y reproduce lofi",
                "start_url": "https://www.youtube.com",
                "resolve_direct_video": True,
                "verify_direct_audio": True,
                "dry_run": True,
            },
            mode=OperatingMode.OPERATOR,
        )
        assert r_ok.ok is True
        assert r_ok.output["audio_verified"] is True
        assert r_ok.output["audio_state"]["media_peak"] == 0.32
        assert "Reproduciendo 'Lofi Night Drive' en YouTube." == r_ok.output["summary_es"]

        # Case 3: dry_run=True WITHOUT verify_direct_audio must NOT call audio_control (preserves v93)
        audio_called: list[str] = []
        monkeypatch.setitem(
            sys.modules,
            "jarvis.tools.audio_control",
            _make_fake_audio_module(
                ensure_media_audible=lambda **_kw: audio_called.append("called") or {"audible": True, "after": {}}
            ),
        )
        r_v93, _, _ = rt.executor.execute_step(
            task_id="t_v94_v93_compat",
            step_id="s1",
            correlation_id="c3",
            tool_name="operate_screen_and_web",
            arguments={
                "goal": "Abre YouTube y reproduce lofi",
                "start_url": "https://www.youtube.com",
                "resolve_direct_video": True,
                "dry_run": True,
            },
            mode=OperatingMode.OPERATOR,
        )
        assert r_v93.ok is True
        assert audio_called == []
        assert "audio_verified" not in r_v93.output
    finally:
        rt.shutdown()


def test_decide_next_visual_step_injects_real_wasapi_audio_state(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured_prompts: list[str] = []

    def _fake_post(_url: str, *, headers: Any = None, json: Any = None) -> Any:
        captured_prompts.append(json["input"][0]["content"][1]["text"])
        return SimpleNamespace(
            status_code=200,
            json=lambda: {
                "steps": [
                    {
                        "type": "model_output",
                        "content": [
                            {"type": "text", "text": '{"status": "continue", "action": "hotkey", "hotkey": "m", "thought": "Quitando silencio."}'}
                        ],
                    }
                ]
            },
        )

    monkeypatch.setattr(vis_mod._VISION_HTTP, "post", _fake_post)
    step = decide_next_visual_step(
        b"fake",
        1920,
        1080,
        "pon música en YouTube",
        api_key="test-key",
        window_title="Video - YouTube - Google Chrome",
        audio_state={
            "ok": True,
            "master_volume_pct": 40,
            "master_muted": True,
            "media_audible": False,
            "media_peak": 0.0,
        },
    )
    assert step["ok"] is True
    assert (
        "Audio real de Windows (WASAPI): volumen_sistema=40%, silenciado=True, "
        "navegador_emitiendo_audio=False (pico=0.0). "
        "NUNCA afirmes que la música suena si navegador_emitiendo_audio=False."
    ) in captured_prompts[0]

    # Without audio_state, line must not appear
    step2 = decide_next_visual_step(b"fake", 1920, 1080, "abre Gmail", api_key="test-key")
    assert step2["ok"] is True
    assert "Audio real de Windows (WASAPI):" not in captured_prompts[1]


def test_detect_physical_keyboard_takeover_and_yield_in_loop(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    synthetic_verifier,
) -> None:
    # skip=True always returns False
    assert _detect_physical_keyboard_takeover(skip=True, key_state_fn=lambda _vk: 0x8000) is False

    # key_state_fn detects live held key (0x8000), ignores stale press bit (0x0001)
    assert _detect_physical_keyboard_takeover(key_state_fn=lambda vk: 0x8000 if vk == 0x41 else 0) is True
    assert _detect_physical_keyboard_takeover(key_state_fn=lambda vk: 0x0001 if vk == 0x0D else 0) is False

    # Under QT_QPA_PLATFORM=offscreen without injected fn, always returns False
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    assert _detect_physical_keyboard_takeover(skip=False) is False

    # Real Win32 path with offscreen cleared and mocked GetAsyncKeyState
    if vis_mod.os.name == "nt":
        monkeypatch.delenv("QT_QPA_PLATFORM", raising=False)
        monkeypatch.setattr(
            vis_mod.ctypes.windll.user32,
            "GetAsyncKeyState",
            lambda vk: -32768 if vk == 0x20 else 0,
        )
        assert _detect_physical_keyboard_takeover(skip=False) is True

    # Loop yields immediately when user physically types after a non-keyboard step
    rt = build_runtime(_isolated_repo(tmp_path, "v94_kb_yield"), offline=True)
    decisions = synthetic_verifier(rt, lambda frame, title: typed == ["hola"] and "Editor" in title)
    try:
        monkeypatch.setattr(
            rt.capture,
            "capture_screen",
            lambda **_kw: {
                "ok": True,
                "blocked": False,
                "width": 1920,
                "height": 1080,
                "jpeg_bytes": b"fake",
                "screen_changed": True,
                "window_title": "Editor - Google Chrome",
            },
        )
        monkeypatch.setattr(vis_mod, "_snapshot_foreground_uia_controls", lambda *_a, **_kw: [])
        monkeypatch.setattr(vis_mod, "_focus_target_environment", lambda **_kw: {"ok": True})
        monkeypatch.setattr(vis_mod, "_focus_any_browser_or_previous_window", lambda **_kw: {"ok": True})
        monkeypatch.setattr(vis_mod, "_get_physical_cursor_pos", lambda: (960, 540))
        monkeypatch.setattr(vis_mod, "perform_click_at", lambda x, y, **_kw: (int(x), int(y)))
        typed = []
        monkeypatch.setattr(vis_mod, "send_unicode_text", lambda txt: typed.append(txt) or len(txt))
        monkeypatch.setattr(vis_mod.time, "sleep", lambda _s: None)
        monkeypatch.setattr(vis_mod, "_detect_physical_keyboard_takeover", lambda **_kw: True)

        res_kb, _, _ = rt.executor.execute_step(
            task_id="t_v94_kb_yield",
            step_id="s1",
            correlation_id="c1",
            tool_name="operate_screen_and_web",
            arguments={
                "goal": "Clic antes de que el usuario escriba",
                "speed": "turbo",
                "dry_run": False,
                "override_steps": [
                    {"status": "continue", "action": "click", "x_norm": 500, "y_norm": 500, "element_label": "Campo"},
                    {"status": "completed", "action": "done"},
                ],
            },
            mode=OperatingMode.OPERATOR,
        )
        assert not res_kb.ok and not res_kb.verified
        assert res_kb.output["status"] == "yielded_to_user"
        assert "teclado" in res_kb.output["summary_es"].lower()

        # When the executed step itself is type_text, it must NOT self-yield on keyboard!
        assert typed == [] and not decisions
        kb_checks = {"n": 0}

        def _kb_fn(**_kw: Any) -> bool:
            kb_checks["n"] += 1
            return False

        monkeypatch.setattr(vis_mod, "_detect_physical_keyboard_takeover", _kb_fn)
        res_type, _, _ = rt.executor.execute_step(
            task_id="t_v94_no_self_yield",
            step_id="s1",
            correlation_id="c2",
            tool_name="operate_screen_and_web",
            arguments={
                "goal": "Escribir texto sin auto-ceder",
                "speed": "turbo",
                "dry_run": False,
                "override_steps": [
                    {"status": "continue", "action": "type_text", "x_norm": 500, "y_norm": 500, "text": "hola"},
                    {"status": "completed", "action": "done"},
                ],
            },
            mode=OperatingMode.OPERATOR,
        )
        assert res_type.ok is True
        assert res_type.output["status"] == "completed"
        assert kb_checks["n"] > 0 and typed == ["hola"]
        assert decisions == [True]
    finally:
        rt.shutdown()
