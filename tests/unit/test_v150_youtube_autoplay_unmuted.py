"""Pruebas unitarias para v150: YouTube autoplay sin pausa ni silencio accidental."""

from __future__ import annotations

import shutil
import sys
import types
from pathlib import Path
from typing import Any

import pytest

import jarvis.tools as tools_pkg
import jarvis.tools.visual_agent as vis_mod
from jarvis.app import build_runtime
from jarvis.core.contracts import OperatingMode
from jarvis.tools import audio_control
from jarvis.tools.audio_control import (
    DEFAULT_MEDIA_PROCESSES,
    _compute_media_summary,
    ensure_media_audible,
    parse_youtube_player_uia_controls,
)


def _state(*, peak: float = 0.0, master_vol: int = 70, master_muted: bool = False) -> dict[str, Any]:
    sessions = [
        {
            "pid": 2001,
            "process": "chrome.exe",
            "state": 1 if peak > 0 else 0,
            "volume_pct": 100,
            "muted": False,
            "peak": peak,
        }
    ]
    mm, mv, mp, ma = _compute_media_summary(
        master_muted=master_muted,
        system_peak=peak,
        media_sessions=sessions,
    )
    return {
        "ok": True,
        "supported": True,
        "master_volume_pct": master_vol,
        "master_muted": master_muted,
        "system_peak": peak,
        "media_sessions": sessions,
        "media_muted": mm,
        "media_volume_pct": mv,
        "media_peak": mp,
        "media_audible": ma,
        "error": "",
    }


def _isolated_repo(tmp_path: Path, name: str) -> Path:
    repo_src = Path(__file__).resolve().parents[2]
    root = tmp_path / name
    root.mkdir(parents=True, exist_ok=True)
    shutil.copytree(repo_src / "configs", root / "configs")
    return root


class _UiaPlayerSim:
    """Simulates a YouTube watch player observed via UIA + WASAPI."""

    def __init__(
        self,
        *,
        paused: bool | None = False,
        muted: bool | None = False,
        volume_pct: int | None = 100,
        buffering_probes: int = 0,
        stuck_silent: bool = False,
    ) -> None:
        self.paused = paused
        self.muted = muted
        self.volume_pct = volume_pct
        self.buffering_probes = buffering_probes
        self.stuck_silent = stuck_silent
        self.probe_count = 0
        self.invoked: list[str] = []
        self.keys: list[str] = []
        self.focus_calls = 0

    def probe_wasapi(
        self,
        _process_names: tuple[str, ...] = DEFAULT_MEDIA_PROCESSES,
        *,
        sample_ms: int = 180,
    ) -> dict[str, Any]:
        del sample_ms
        self.probe_count += 1
        still_buffering = self.probe_count <= self.buffering_probes
        playing = (
            not self.stuck_silent
            and not still_buffering
            and self.paused is not True
            and self.muted is not True
            and (self.volume_pct is None or self.volume_pct > 0)
        )
        return _state(peak=0.28 if playing else 0.0)

    def probe_uia(self) -> dict[str, Any]:
        return {
            "detected": True,
            "paused": self.paused,
            "muted": self.muted,
            "volume_pct": self.volume_pct,
            "play_control": {"name": "Reproducir (k)"} if self.paused else None,
            "unmute_control": {"name": "Activar sonido (m)"} if self.muted else None,
            "skip_ad_control": None,
        }

    def invoke(self, action: str) -> bool:
        self.invoked.append(action)
        if action == "unmute" and self.muted is True:
            self.muted = False
            return True
        if action == "play" and self.paused is True:
            self.paused = False
            return True
        if action == "raise_volume" and self.volume_pct is not None and self.volume_pct < 80:
            self.volume_pct = 80
            return True
        return False

    def focus(self) -> bool:
        self.focus_calls += 1
        return True

    def send_hotkey(self, key: str) -> bool:
        self.keys.append(key)
        if key == "m" and self.muted is not None:
            self.muted = not self.muted
        elif key == "k" and self.paused is not None:
            self.paused = not self.paused
        elif key == "up" and self.volume_pct is not None:
            self.volume_pct = min(100, self.volume_pct + 5)
        return True


def test_parse_youtube_player_uia_controls_es_en_and_exclusions() -> None:
    es_state = parse_youtube_player_uia_controls(
        [
            {"name": "Reproducir (k)", "control_type": "Button", "offscreen": False, "width": 48, "height": 48},
            {"name": "Activar sonido (m)", "control_type": "Button", "offscreen": False, "width": 40, "height": 40},
            {"name": "Volumen", "control_type": "Slider", "offscreen": False, "range_value": 0, "max_value": 100},
            {"name": "Reproducir en TV", "control_type": "Button", "offscreen": False, "width": 40, "height": 40},
        ]
    )
    assert es_state["detected"] is True
    assert es_state["paused"] is True
    assert es_state["muted"] is True
    assert es_state["volume_pct"] == 0

    en_state = parse_youtube_player_uia_controls(
        [
            {"name": "Pause (k)", "control_type": "Button", "offscreen": False, "width": 48, "height": 48},
            {"name": "Mute (m)", "control_type": "Button", "offscreen": False, "width": 40, "height": 40},
            {"name": "Volume", "control_type": "Slider", "offscreen": False, "value": "65%"},
        ]
    )
    assert en_state["detected"] is True
    assert en_state["paused"] is False
    assert en_state["muted"] is False
    assert en_state["volume_pct"] == 65

    excluded_only = parse_youtube_player_uia_controls(
        [
            {"name": "Reproducir en TV", "control_type": "Button", "offscreen": False},
            {"name": "Reproducir siguiente", "control_type": "Button", "offscreen": False},
            {"name": "Reproducción automática", "control_type": "Button", "offscreen": False},
            {"name": "Play all", "control_type": "Button", "offscreen": False},
        ]
    )
    assert excluded_only["detected"] is False
    assert excluded_only["paused"] is None
    assert excluded_only["muted"] is None


def test_ensure_media_audible_buffering_with_uia_sends_zero_hotkeys(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sim = _UiaPlayerSim(paused=False, muted=False, buffering_probes=1)
    monkeypatch.setattr(audio_control, "probe_windows_audio_state", sim.probe_wasapi)

    res = ensure_media_audible(
        focus_browser_fn=sim.focus,
        send_hotkey_fn=sim.send_hotkey,
        probe_player_state_fn=sim.probe_uia,
        invoke_player_action_fn=sim.invoke,
        initial_wait_s=0.5,
        step_wait_s=0.0,
        restore_on_failure=True,
    )
    assert res["ok"] is True
    assert res["audible"] is True
    assert sim.invoked == []
    assert sim.keys == []
    assert sim.focus_calls == 0


def test_ensure_media_audible_playing_and_muted_only_unmutes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sim = _UiaPlayerSim(paused=False, muted=True)
    monkeypatch.setattr(audio_control, "probe_windows_audio_state", sim.probe_wasapi)

    res = ensure_media_audible(
        focus_browser_fn=sim.focus,
        send_hotkey_fn=sim.send_hotkey,
        probe_player_state_fn=sim.probe_uia,
        invoke_player_action_fn=sim.invoke,
        step_wait_s=0.0,
    )
    assert res["audible"] is True
    assert sim.invoked == ["unmute"]
    assert sim.keys == []
    assert sim.paused is False
    assert sim.muted is False


def test_ensure_media_audible_paused_and_muted_unmutes_and_plays(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sim = _UiaPlayerSim(paused=True, muted=True)
    monkeypatch.setattr(audio_control, "probe_windows_audio_state", sim.probe_wasapi)

    res = ensure_media_audible(
        focus_browser_fn=sim.focus,
        send_hotkey_fn=sim.send_hotkey,
        probe_player_state_fn=sim.probe_uia,
        invoke_player_action_fn=sim.invoke,
        step_wait_s=0.0,
    )
    assert res["audible"] is True
    assert sim.invoked == ["unmute", "play"]
    assert sim.keys == []
    assert sim.paused is False
    assert sim.muted is False


def test_ensure_media_audible_paused_and_unmuted_only_plays(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sim = _UiaPlayerSim(paused=True, muted=False)
    monkeypatch.setattr(audio_control, "probe_windows_audio_state", sim.probe_wasapi)

    res = ensure_media_audible(
        focus_browser_fn=sim.focus,
        send_hotkey_fn=sim.send_hotkey,
        probe_player_state_fn=sim.probe_uia,
        invoke_player_action_fn=sim.invoke,
        step_wait_s=0.0,
    )
    assert res["audible"] is True
    assert sim.invoked == ["play"]
    assert sim.keys == []
    assert sim.paused is False
    assert sim.muted is False


def test_ensure_media_audible_youtube_volume_zero_raises_without_m_or_k(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sim = _UiaPlayerSim(paused=False, muted=False, volume_pct=0)
    monkeypatch.setattr(audio_control, "probe_windows_audio_state", sim.probe_wasapi)

    res = ensure_media_audible(
        focus_browser_fn=sim.focus,
        send_hotkey_fn=sim.send_hotkey,
        probe_player_state_fn=sim.probe_uia,
        invoke_player_action_fn=sim.invoke,
        step_wait_s=0.0,
    )
    assert res["audible"] is True
    assert sim.invoked == ["raise_volume"]
    assert sim.keys == []
    assert sim.volume_pct == 80


def test_ensure_media_audible_buffering_without_uia_sends_zero_hotkeys(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    probes = iter([_state(peak=0.0), _state(peak=0.3)])
    sent: list[str] = []
    monkeypatch.setattr(audio_control, "probe_windows_audio_state", lambda *_a, **_kw: next(probes))

    res = ensure_media_audible(
        send_hotkey_fn=sent.append,
        initial_wait_s=0.5,
        step_wait_s=0.0,
    )
    assert res["audible"] is True
    assert sent == []


def test_ensure_media_audible_persistent_failure_restores_play_state(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sent: list[str] = []
    monkeypatch.setattr(audio_control, "probe_windows_audio_state", lambda *_a, **_kw: _state(peak=0.0))

    res = ensure_media_audible(
        send_hotkey_fn=sent.append,
        step_wait_s=0.0,
        restore_on_failure=True,
    )
    assert res["audible"] is False
    assert sent[-1] == "k"
    assert "hotkey:k:restore" in res["actions"]


def test_ensure_media_audible_partial_uia_never_touches_confirmed_side(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sim = _UiaPlayerSim(paused=None, muted=False, stuck_silent=True)
    monkeypatch.setattr(audio_control, "probe_windows_audio_state", sim.probe_wasapi)

    res = ensure_media_audible(
        focus_browser_fn=sim.focus,
        send_hotkey_fn=sim.send_hotkey,
        probe_player_state_fn=sim.probe_uia,
        invoke_player_action_fn=sim.invoke,
        step_wait_s=0.0,
        restore_on_failure=True,
    )
    assert res["audible"] is False
    assert "m" not in sim.keys
    assert sim.keys == ["k", "k"]
    assert "hotkey:k:restore" in res["actions"]


def test_direct_watch_passes_uia_callbacks_and_restore_flag(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rt = build_runtime(_isolated_repo(tmp_path, "v150_direct_watch"), offline=True)
    try:
        captured: dict[str, Any] = {}
        fake_mod = types.ModuleType("jarvis.tools.audio_control")
        fake_mod.probe_youtube_player_uia_state = lambda *_a, **_kw: {"detected": True, "paused": False, "muted": False}
        fake_mod.invoke_youtube_player_uia_action = lambda *_a, **_kw: True

        def _fake_ensure(**kwargs: Any) -> dict[str, Any]:
            captured.update(kwargs)
            return {
                "ok": True,
                "audible": True,
                "changed": True,
                "actions": ["uia:unmute"],
                "after": {"master_volume_pct": 70, "master_muted": False, "media_peak": 0.31, "media_audible": True},
                "summary_es": "Audio ok",
            }

        fake_mod.ensure_media_audible = _fake_ensure
        monkeypatch.setitem(sys.modules, "jarvis.tools.audio_control", fake_mod)
        monkeypatch.setattr(tools_pkg, "audio_control", fake_mod, raising=False)
        monkeypatch.setattr(
            vis_mod,
            "resolve_direct_youtube_watch_url",
            lambda query, *, randomize=False, **_kw: {
                "video_id": "VID150ABCD1",
                "title": "Synthwave Mix",
                "duration": "32:10",
                "url": "https://www.youtube.com/watch?v=VID150ABCD1",
                "query": query,
            },
        )
        opened = {"done": False}

        def _fake_open(url: str, _p: str = "", **_kw: Any) -> dict[str, Any]:
            opened["done"] = True
            return {"opened": url, "reused_window": True}

        monkeypatch.setattr(vis_mod, "_open_url_for_operator", _fake_open)
        monkeypatch.setattr(vis_mod, "_focus_target_environment", lambda **_kw: {"ok": True})
        monkeypatch.setattr(vis_mod, "_focus_any_browser_or_previous_window", lambda **_kw: {"ok": True})
        monkeypatch.setattr(
            vis_mod,
            "get_foreground_window_title",
            lambda: "Synthwave Mix - YouTube - Google Chrome" if opened["done"] else "Facebook - Google Chrome",
        )
        monkeypatch.setattr(vis_mod, "focus_chrome_foreground", lambda *_a, **_kw: True)
        monkeypatch.setattr(vis_mod, "send_vk_combo", lambda _k: True)
        monkeypatch.setattr(vis_mod.time, "sleep", lambda _s: None)

        res, _, _ = rt.executor.execute_step(
            task_id="t_v150_direct",
            step_id="s1",
            correlation_id="c1",
            tool_name="operate_screen_and_web",
            arguments={
                "goal": "Abre YouTube y reproduce synthwave",
                "start_url": "https://www.youtube.com",
                "resolve_direct_video": True,
                "dry_run": False,
            },
            mode=OperatingMode.OPERATOR,
        )
        assert res.ok is True
        assert captured.get("initial_wait_s") == 2.4
        assert captured.get("restore_on_failure") is True
        assert callable(captured.get("probe_player_state_fn"))
        assert callable(captured.get("invoke_player_action_fn"))
        assert res.output["audio_verified"] is True
        assert res.output["audio_actions"] == ["uia:unmute"]
    finally:
        rt.shutdown()
