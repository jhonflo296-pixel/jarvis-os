"""Tests for NOVA v123: all 5 Skydive roadmap phases in order."""

from __future__ import annotations

import shutil
from pathlib import Path
from typing import Any

import pytest
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication

import jarvis.tools.windows_control as wc_mod
from jarvis.app import build_runtime
from jarvis.core.app_preferences import AppPreferencesStore
from jarvis.ui.skydive_bar import SkydiveFloatingBarWidget
from jarvis.voice.live_session import LiveVoiceBridge, extract_source_label_from_result

REPO_ROOT = Path(__file__).resolve().parents[2]


def _isolated_repo(tmp_path: Path, name: str) -> Path:
    root = tmp_path / name
    root.mkdir(parents=True, exist_ok=True)
    shutil.copytree(REPO_ROOT / "configs", root / "configs")
    return root


def test_v123_phase1_mouse_speed_sync_and_keep_focus(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    _app = QApplication.instance() or QApplication([])
    rt = build_runtime(_isolated_repo(tmp_path, "v123_p1"), offline=True)
    bar = SkydiveFloatingBarWidget(rt, minimal_dock=True)
    try:
        assert bar.set_mouse_speed_preset("deliberate") == "deliberate"
        assert wc_mod.get_mouse_speed_preset() == "deliberate"
        assert wc_mod.mouse_step_delay_seconds() == pytest.approx(0.018)

        assert bar.set_mouse_speed_preset("balanced") == "balanced"
        assert wc_mod.get_mouse_speed_preset() == "balanced"
        assert wc_mod.mouse_step_delay_seconds() == pytest.approx(0.008)

        assert bar.set_mouse_speed_preset("invalid_value") == "fast"
        assert wc_mod.get_mouse_speed_preset() == "fast"
        assert wc_mod.mouse_step_delay_seconds() == pytest.approx(0.002)

        bar.set_keep_focus_in_bar(True)
        assert bar.keep_focus_in_bar is True
        assert bar.testAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating) is False

        bar.set_keep_focus_in_bar(False)
        assert bar.keep_focus_in_bar is False
        assert bar.testAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating) is True
    finally:
        bar.close()
        rt.shutdown()


def test_v123_phase2_live_caption_mode_and_safety_guards(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    rt = build_runtime(_isolated_repo(tmp_path, "v123_p2"), offline=True)
    bridge = LiveVoiceBridge(rt, model="synthetic-only")
    events: list[dict[str, Any]] = []
    rt.event_bus.subscribe("agent.guidance", lambda _t, p: events.append(dict(p)))
    try:
        assert bridge._publish_live_caption("Hello world", source_label="Fuente: openai.com", streaming=True) is True
        ev = events[-1]
        assert ev["action"] == "show"
        assert ev["note_id"] == "skydive_live_caption"
        assert ev["caption_mode"] is True
        assert ev["keep_visible"] is False
        assert ev["replace_live_replies"] is False
        assert ev["source_label"] == "Fuente: openai.com"
        assert ev["annotations"][0]["caption_mode"] is True
        assert 4.5 <= ev["ttl_seconds"] <= 10.0

        # Clear works
        assert bridge._publish_live_caption(clear=True) is True
        assert events[-1]["action"] == "clear"
        assert events[-1]["note_id"] == "skydive_live_caption"

        # Blocked while paused/stopped/dismissed
        bridge.pause_session(source="ui")
        n = len(events)
        assert bridge._publish_live_caption("Should not emit") is False
        assert len(events) == n
    finally:
        bridge.stop()
        rt.shutdown()


def test_v123_phase3_app_preferences_store(tmp_path: Path) -> None:
    prefs_path = tmp_path / "app_prefs.json"
    store = AppPreferencesStore(prefs_path)
    assert store.all_preferences() == {}
    assert store.format_summary() == ""

    store.set_preference("  Browser ", "Google Chrome")
    store.set_preference("Sheets", "Google Sheets")
    assert store.get_preference("browser") == "Google Chrome"
    assert store.get_preference("missing", "fallback") == "fallback"
    assert "browser=Google Chrome" in store.format_summary()

    # Reload persists cleanly from JSON
    reloaded = AppPreferencesStore(prefs_path)
    assert reloaded.all_preferences() == {"browser": "Google Chrome", "sheets": "Google Sheets"}
    assert reloaded.remove_preference("sheets") is True
    assert reloaded.remove_preference("sheets") is False

    # Corrupt JSON tolerated safely
    bad_path = tmp_path / "bad.json"
    bad_path.write_text("{not valid json", encoding="utf-8")
    assert AppPreferencesStore(bad_path).all_preferences() == {}


def test_v123_phase4_should_prefer_keyboard_shortcut() -> None:
    assert wc_mod.should_prefer_keyboard_shortcut("Busca en la página precios") == "ctrl+f"
    assert wc_mod.should_prefer_keyboard_shortcut("find on page pricing") == "ctrl+f"
    assert wc_mod.should_prefer_keyboard_shortcut("Cierra la pestaña actual") == "ctrl+w"
    assert wc_mod.should_prefer_keyboard_shortcut("Ve a la barra de direcciones") == "ctrl+l"
    assert wc_mod.should_prefer_keyboard_shortcut("Abre la calculadora") is None


def test_v123_phase5_source_label_extraction_and_reply_propagation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert extract_source_label_from_result({"source_url": "https://www.reuters.com/world/"}) == "Fuente: reuters.com"
    assert extract_source_label_from_result({"sources": [{"url": "https://es.wikipedia.org/wiki/IA"}]}) == "Fuente: es.wikipedia.org"
    assert extract_source_label_from_result({"url": "not-a-url"}) == ""
    assert extract_source_label_from_result({}) == ""

    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    rt = build_runtime(_isolated_repo(tmp_path, "v123_p5"), offline=True)
    bridge = LiveVoiceBridge(rt, model="synthetic-only")
    events: list[dict[str, Any]] = []
    rt.event_bus.subscribe("agent.guidance", lambda _t, p: events.append(dict(p)))
    try:
        assert (
            bridge._publish_free_zone_screen_reply(
                "Dato verificado",
                streaming=False,
                source_label="Fuente: openai.com",
            )
            is True
        )
        ev = events[-1]
        assert ev["source_label"] == "Fuente: openai.com"
        assert ev["annotations"][0]["source_label"] == "Fuente: openai.com"
    finally:
        bridge.stop()
        rt.shutdown()
