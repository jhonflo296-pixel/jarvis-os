from __future__ import annotations

import os
import shutil
from pathlib import Path

import numpy as np
from PIL import Image
from PySide6.QtWidgets import QApplication

from jarvis.app import build_runtime
from jarvis.ui.hologram_avatar import (
    IMAGE_AREA_H,
    LivingHologramEngine,
    LivingHologramWidget,
    build_hologram_window_icon,
    default_hologram_assets_dir,
)
from jarvis.voice.vad import AdaptiveVoiceGate


def _isolated_repo(tmp_path: Path) -> Path:
    repo_src = Path(__file__).resolve().parents[2]
    tmp_repo = tmp_path / "jarvis_v74"
    tmp_repo.mkdir(parents=True, exist_ok=True)
    shutil.copytree(repo_src / "configs", tmp_repo / "configs")
    return tmp_repo


def _roi_diff(a: np.ndarray, b: np.ndarray, y0: float, y1: float, x0: float, x1: float) -> float:
    h, w = a.shape[:2]
    sub_a = a[int(y0 * h) : int(y1 * h), int(x0 * w) : int(x1 * w), :3].astype(np.float32)
    sub_b = b[int(y0 * h) : int(y1 * h), int(x0 * w) : int(x1 * w), :3].astype(np.float32)
    return float(np.mean(np.abs(sub_a - sub_b)))


def test_hologram_assets_and_icon_generated() -> None:
    assets = default_hologram_assets_dir()
    assert (assets / "nova_hologram.jpg").is_file()
    assert (assets / "nova_hologram_alpha.png").is_file()
    assert (assets / "nova_hologram.ico").is_file()
    assert (assets / "nova_hologram_icon.png").is_file()

    alpha_im = np.asarray(Image.open(assets / "nova_hologram_alpha.png").convert("RGBA"))
    assert int(alpha_im[0:10, 0:10, 3].max()) == 0
    assert int(alpha_im[alpha_im.shape[0] // 2, alpha_im.shape[1] // 2, 3]) > 180


def test_human_articulated_rig_expressions_spring_hair_and_gravity_drips() -> None:
    eng = LivingHologramEngine()
    assert eng.has_image is True

    # 1. Stationary head should NOT wobble hair like water ripples
    still_a = eng.render_frame(0.03, state="idle", speech_level=0.0, gaze_x=0.0, gaze_y=0.0, force_blink=0.0, force_head_tilt_deg=0.0)
    still_b = eng.render_frame(0.07, state="idle", speech_level=0.0, gaze_x=0.0, gaze_y=0.0, force_blink=0.0, force_head_tilt_deg=0.0)
    # Loose hair strands remain calm when head isn't tilting (zero water-wave oscillation)
    assert abs(eng._hair_swing) < 0.005
    assert _roi_diff(still_a, still_b, 0.25, 0.38, 0.31, 0.39) < 2.0

    # 2. Head tilt activates real 2nd-order spring hair pendulum + articulated rotation
    for step_i in range(1, 9):
        tilted = eng.render_frame(
            0.11 + step_i * 0.035,
            state="listening",
            speech_level=0.0,
            gaze_x=0.8,
            gaze_y=-0.2,
            force_blink=0.0,
            force_head_tilt_deg=6.5,
        )
    assert abs(eng._head_roll) > 0.03
    assert abs(eng._hair_swing) > 0.015
    assert _roi_diff(still_a, tilted, 0.14, 0.34, 0.36, 0.64) > 1.8

    # 3. Speaking triggers articulated lip-sync, eyebrows/muecas, & conversational hand gestures
    for step_i in range(1, 10):
        f_speak = eng.render_frame(
            0.40 + step_i * 0.033,
            state="speaking",
            speech_level=0.95,
            gaze_x=-0.5,
            gaze_y=0.0,
            mood="alegre",
            force_blink=0.0,
            force_head_tilt_deg=-4.5,
        )
    assert eng._smooth_speech > 0.25
    assert abs(eng._lh_lift) > 2.0 and abs(eng._rh_lift) > 2.0
    assert _roi_diff(tilted, f_speak, 0.22, 0.34, 0.42, 0.58) > 1.5
    assert _roi_diff(still_a, f_speak, 0.56, 0.78, 0.03, 0.26) > 1.0
    assert _roi_diff(still_a, f_speak, 0.56, 0.78, 0.74, 0.97) > 1.0

    # 4. Natural blinking closes eyelids cleanly while torso breathes
    f_blink = eng.render_frame(
        2.10,
        state="thinking",
        speech_level=0.0,
        gaze_x=0.0,
        gaze_y=0.0,
        force_blink=1.0,
        force_head_tilt_deg=-4.5,
    )
    assert _roi_diff(f_speak, f_blink, 0.17, 0.23, 0.40, 0.60) > 1.5

    # 5. Bottom gravity droplets fall continuously below portrait image
    bottom_a = f_speak[IMAGE_AREA_H:, :, :]
    bottom_b = f_blink[IMAGE_AREA_H:, :, :]
    assert int((bottom_a[..., 3] > 35).sum()) >= 35
    assert float(np.mean(np.abs(bottom_a.astype(np.float32) - bottom_b.astype(np.float32)))) > 0.2


def test_voice_gate_output_level_and_desktop_hologram_widget(tmp_path: Path) -> None:
    gate = AdaptiveVoiceGate()
    assert gate.output_level == 0.0
    loud_pcm = (np.ones(480, dtype=np.int16) * 3200).tobytes()
    gate.feed_playback_reference(loud_pcm)
    assert gate.output_level > 0.5
    assert "output_level" in gate.telemetry()

    os.environ["QT_QPA_PLATFORM"] = "offscreen"
    from jarvis.ui.desktop import JarvisMainWindow

    _app = QApplication.instance() or QApplication([])
    icon = build_hologram_window_icon()
    assert not icon.isNull()

    rt = build_runtime(_isolated_repo(tmp_path), offline=True)
    try:
        win = JarvisMainWindow(rt)
        try:
            assert isinstance(win.compact_orb, LivingHologramWidget)
            assert "NOVA" in win.compact_orb.windowTitle()

            win.switch_to_compact()
            assert win.compact_orb.isVisible() is True
            pm = win.compact_orb.grab()
            assert pm.width() > 200 and pm.height() > 200

            win.compact_orb.set_hologram_size("large")
            assert win.compact_orb.width() == LivingHologramWidget.SIZES["large"][0]

            menu_texts = [a.text() for a in win.compact_orb._orb_menu.actions() if a.text()]
            assert "Abrir Centro de Mando" in menu_texts
            assert "Cambiar imagen de holograma..." in menu_texts
            assert any("Tamaño del holograma" in t for t in menu_texts)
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
