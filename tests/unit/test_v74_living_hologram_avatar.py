from __future__ import annotations

import os
import shutil
from pathlib import Path

import numpy as np
from PySide6.QtWidgets import QApplication

from jarvis.app import build_runtime
from jarvis.ui.minimal_orb import (
    MinimalistOrbWidget,
    build_minimal_orb_icon,
    default_orb_assets_dir,
    render_minimal_orb_pixmap,
)
from jarvis.voice.audio import VoiceSubsystem
from jarvis.voice.live_session import LiveVoiceBridge
from jarvis.voice.speech_engine import SemanticTurnDetector
from jarvis.voice.vad import AdaptiveVoiceGate


def _isolated_repo(tmp_path: Path) -> Path:
    repo_src = Path(__file__).resolve().parents[2]
    tmp_repo = tmp_path / "jarvis_v74"
    tmp_repo.mkdir(parents=True, exist_ok=True)
    shutil.copytree(repo_src / "configs", tmp_repo / "configs")
    return tmp_repo


def test_minimal_orb_assets_and_heavy_hologram_removed() -> None:
    assets = default_orb_assets_dir()
    assert (assets / "nova_orb_icon.png").is_file()
    assert (assets / "nova_orb_icon.ico").is_file()
    assert not (assets / "nova_hologram.jpg").exists()
    assert not (assets / "nova_hologram_alpha.png").exists()
    assert not (assets / "nova_hologram.ico").exists()
    assert not (assets / "nova_hologram_icon.png").exists()
    assert not (Path(__file__).resolve().parents[2] / "src" / "jarvis" / "ui" / "hologram_avatar.py").exists()


def test_minimal_orb_vector_renders_orb_and_crest() -> None:
    os.environ["QT_QPA_PLATFORM"] = "offscreen"
    _app = QApplication.instance() or QApplication([])
    pm_orb = render_minimal_orb_pixmap(128, style="orb")
    pm_crest = render_minimal_orb_pixmap(128, style="crest")
    assert pm_orb.width() == 128 and pm_orb.height() == 128 and not pm_orb.isNull()
    assert pm_crest.width() == 128 and pm_crest.height() == 128 and not pm_crest.isNull()


def test_low_latency_voice_defaults_and_compatibility() -> None:
    vs = VoiceSubsystem(language="es")
    assert vs.turn_detector.sensitivity == "high"
    vad_fast = vs.turn_detector.live_vad_parameters()
    assert vad_fast["end_sensitivity"] == "HIGH"
    assert vad_fast["silence_duration_ms"] <= 300
    assert vs.gate.hangover_seconds == 0.30
    assert vs.gate.min_speech_rms <= 45.0
    assert LiveVoiceBridge.BARGE_IN_SUPPRESS_SECONDS <= 0.40

    # Preserve balanced profile contract for deliberate thinking pauses
    vad_bal = SemanticTurnDetector(sensitivity="balanced").live_vad_parameters()
    assert vad_bal["end_sensitivity"] == "LOW"
    assert vad_bal["silence_duration_ms"] >= 520
    assert vad_bal["prefix_padding_ms"] >= 200


def test_voice_gate_output_level_and_desktop_minimal_orb_widget(tmp_path: Path) -> None:
    gate = AdaptiveVoiceGate()
    assert gate.output_level == 0.0
    loud_pcm = (np.ones(480, dtype=np.int16) * 3200).tobytes()
    gate.feed_playback_reference(loud_pcm)
    assert gate.output_level > 0.5
    assert "output_level" in gate.telemetry()

    os.environ["QT_QPA_PLATFORM"] = "offscreen"
    from jarvis.ui.desktop import JarvisMainWindow

    _app = QApplication.instance() or QApplication([])
    icon = build_minimal_orb_icon()
    assert not icon.isNull()

    rt = build_runtime(_isolated_repo(tmp_path), offline=True)
    try:
        win = JarvisMainWindow(rt)
        try:
            assert isinstance(win.compact_orb, MinimalistOrbWidget)
            assert win.compact_orb.windowTitle() == "Nova Agent — Orbe compacto"

            win.switch_to_compact()
            assert win.compact_orb.isVisible() is True
            pm = win.compact_orb.grab()
            assert pm.width() >= 84 and pm.height() >= 84

            win.compact_orb.set_orb_size("large")
            assert win.compact_orb.width() == MinimalistOrbWidget.SIZES["large"][0]
            win.compact_orb.set_orb_style("crest")
            assert win.compact_orb.orb_style == "crest"

            menu_texts = [a.text() for a in win.compact_orb._orb_menu.actions() if a.text()]
            assert "Abrir Centro de Mando" in menu_texts
            assert "Estilo visual" in menu_texts
            assert "Tamaño del orbe" in menu_texts
            win.restore_from_compact()
        finally:
            win._voice_timer.stop()
            rt.event_bus.unsubscribe(win._voice_sub_id)
            if win.indicator is not None:
                win.indicator.close()
            win.agent_cursor.close()
            win.compact_orb.close()
            win.tray.hide()
    finally:
        rt.shutdown()
