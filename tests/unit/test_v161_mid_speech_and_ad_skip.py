"""Tests for NOVA v161: safe mid-speech speculative head-start & reactive video ad-skip."""

from __future__ import annotations

import time
from types import SimpleNamespace
from typing import Any

from jarvis.tools import visual_agent as va
from jarvis.voice.live_session import LiveVoiceBridge, _classify_speculative_mid_speech_action


def test_v161_speculative_mid_speech_classifier_safety_and_hits() -> None:
    # Known safe desktop apps
    s_paint = _classify_speculative_mid_speech_action("abre Paint y dibuja un reloj")
    assert s_paint is not None and s_paint["kind"] == "open_or_focus_app" and s_paint["app_name"] == "Paint"

    s_calc = _classify_speculative_mid_speech_action("ábremé la calculadora por favor")
    assert s_calc is None or s_calc["app_name"] == "Calculadora"

    # Known safe websites
    s_yt = _classify_speculative_mid_speech_action("abre YouTube y pon música relajante")
    assert s_yt is not None and s_yt["kind"] == "open_url_warm" and "youtube.com" in s_yt["url"]

    # Read-only web search prefetch (trims trailing stopword while mid-sentence)
    s_q = _classify_speculative_mid_speech_action("investiga sobre energías renovables en")
    assert s_q is not None and s_q["kind"] == "web_search_prefetch"
    assert s_q["query"] == "energias renovables"

    # Incomplete fragment, negation, and irreversible verbs MUST NEVER trigger
    assert _classify_speculative_mid_speech_action("abre pa") is None
    assert _classify_speculative_mid_speech_action("no abras Paint") is None
    assert _classify_speculative_mid_speech_action("cancela y abre Chrome") is None
    assert _classify_speculative_mid_speech_action("abre Gmail y envía un correo") is None
    assert _classify_speculative_mid_speech_action("borra este archivo") is None


def test_v161_speculative_launcher_respects_state_and_runs_background() -> None:
    opened: list[dict[str, Any]] = []
    pills: list[dict[str, Any]] = []

    class _Reg:
        def get_spec(self, name: str) -> Any:
            if name == "open_or_focus_app":
                return SimpleNamespace(handler=lambda a: opened.append(dict(a)) or {"ok": True})
            return None

    bridge = object.__new__(LiveVoiceBridge)
    bridge.runtime = SimpleNamespace(
        registry=_Reg(),
        voice=SimpleNamespace(skydive_silent_mode=False, skydive_action_mode="act"),
        event_bus=SimpleNamespace(publish=lambda _t, p: pills.append(dict(p))),
    )
    bridge._voice_control_state = "paused"
    bridge._visual_paused = True
    bridge._boost_screen_stream = lambda **_kw: None  # type: ignore[method-assign]
    bridge._publish_skydive_bar = lambda *_a, **_kw: True  # type: ignore[method-assign]
    bridge._publish_task_pill = lambda **kw: pills.append(dict(kw))  # type: ignore[method-assign]

    spec = {"kind": "open_or_focus_app", "key": "app:paint", "app_name": "Paint", "label": "Abriendo Paint…"}
    assert bridge._launch_speculative_mid_speech_action(spec) is False
    assert opened == []

    bridge._voice_control_state = "listening"
    bridge._visual_paused = False
    assert bridge._launch_speculative_mid_speech_action(spec) is True
    deadline = time.monotonic() + 2.0
    while not opened and time.monotonic() < deadline:
        time.sleep(0.02)
    assert opened and opened[0]["app_name"] == "Paint"
    assert any(p.get("phase") == "running" and "Paint" in str(p.get("label")) for p in pills)


def test_v161_video_ad_skip_detection_ignores_countdown_and_clicks_enabled() -> None:
    # 1) Countdown / non-skippable text MUST NOT match
    assert va.find_skip_ad_button_box(ocr_boxes={"lines": [{"text": "Saltar en 5", "x": 100, "y": 100, "w": 90, "h": 30}]}) is None
    assert va.find_skip_ad_button_box(ocr_boxes={"lines": [{"text": "Skip in 3", "x": 100, "y": 100, "w": 90, "h": 30}]}) is None
    assert va.find_skip_ad_button_box(uia_controls=[{"name": "Saltar anuncio", "enabled": False, "x": 10, "y": 10, "w": 100, "h": 30}]) is None

    # 2) Enabled UIA button matches cleanly
    btn = va.find_skip_ad_button_box(
        uia_controls=[{"name": "Saltar anuncio ›", "control_type": "button", "enabled": True, "x": 1000, "y": 600, "w": 120, "h": 40}]
    )
    assert btn is not None and btn["source"] == "uia" and btn["px"] == 1060 and btn["py"] == 620

    # 3) try_skip_video_ad_once clicks OCR button on YouTube window and skips non-video windows
    clicks: list[tuple[int, int]] = []
    va.clear_visual_safety_stop()
    va.clear_visual_pause()
    non_vid = va.try_skip_video_ad_once(
        None,
        ocr_boxes={"lines": [{"text": "Skip Ad", "x": 800, "y": 500, "w": 100, "h": 36}]},
        click_fn=lambda x, y: clicks.append((x, y)),
        window_title="Notepad - notas.txt",
    )
    assert non_vid["skipped"] is False and clicks == []

    yt_res = va.try_skip_video_ad_once(
        None,
        ocr_boxes={"lines": [{"text": "Saltar anuncio", "x": 800, "y": 500, "w": 100, "h": 36}]},
        click_fn=lambda x, y: clicks.append((x, y)),
        window_title="YouTube - Google Chrome",
    )
    assert yt_res["ok"] is True and yt_res["skipped"] is True
    assert clicks == [(850, 518)]

    # 4) Watcher starts and stops cleanly
    w = va.VideoAdSkipWatcher()
    w.start(
        None,
        click_fn=lambda x, y: clicks.append((x, y)),
        poll_interval_s=0.3,
        max_duration_s=5.0,
    )
    assert w.is_running() is True
    w.stop()
    assert w.is_running() is False
