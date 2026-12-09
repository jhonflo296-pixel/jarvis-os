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


def test_eyeball_only_gaze_continuous_arms_and_ten_finger_rig() -> None:
    eng = LivingHologramEngine()
    assert eng.has_image is True

    # 1. Eyeball-only cursor tracking MUST leave eyebrows completely stationary on equal breath phase
    f_gaze_l = eng.render_frame(
        0.10,
        state="idle",
        gaze_x=-1.0,
        gaze_y=0.0,
        force_blink=0.0,
        force_head_tilt_deg=0.0,
        force_head_yaw_px=0.0,
        force_head_pitch_px=0.0,
        force_expression=(0.0, 0.0, 0.0),
        force_gesture="idle_rest",
    )
    for k in range(1, 14):
        eng.render_frame(
            0.10 + k * 0.03,
            state="idle",
            gaze_x=1.0,
            gaze_y=0.0,
            force_blink=0.0,
            force_head_tilt_deg=0.0,
            force_head_yaw_px=0.0,
            force_head_pitch_px=0.0,
            force_expression=(0.0, 0.0, 0.0),
            force_gesture="idle_rest",
        )
    f_gaze_r = eng.render_frame(
        0.10 + 4.2,
        state="idle",
        gaze_x=1.0,
        gaze_y=0.0,
        force_blink=0.0,
        force_head_tilt_deg=0.0,
        force_head_yaw_px=0.0,
        force_head_pitch_px=0.0,
        force_expression=(0.0, 0.0, 0.0),
        force_gesture="idle_rest",
    )
    brow_y0 = 0.185 * IMAGE_AREA_H / eng.height
    brow_y1 = 0.214 * IMAGE_AREA_H / eng.height
    scl_y0 = 0.2205 * IMAGE_AREA_H / eng.height
    scl_y1 = 0.2330 * IMAGE_AREA_H / eng.height
    assert _roi_diff(f_gaze_l, f_gaze_r, brow_y0, brow_y1, 0.39, 0.61) < 0.05
    assert _roi_diff(f_gaze_l, f_gaze_r, scl_y0, scl_y1, 0.39, 0.61) > 1.5

    # 2. Multi-direction head rotation (yaw + pitch + roll) moves face cohesively with spring hair lag
    for k in range(1, 12):
        f_turn = eng.render_frame(
            4.5 + k * 0.035,
            state="listening",
            gaze_x=-0.4,
            force_blink=0.0,
            force_head_tilt_deg=6.5,
            force_head_yaw_px=-5.0,
            force_head_pitch_px=-2.0,
        )
    assert abs(eng._head_yaw) > 2.5 and abs(eng._head_nod) > 0.8 and abs(eng._hair_swing) > 0.015
    assert _roi_diff(f_gaze_r, f_turn, 0.14 * IMAGE_AREA_H / eng.height, 0.34 * IMAGE_AREA_H / eng.height, 0.36, 0.64) > 2.0

    # 3. Anti-severed-arm / anti-floating-hand test during thinking, greeting, and speaking
    trig = eng.notify_transcript("A ver, déjame pensar un momento", speaker="NOVA", now_t=5.2)
    assert trig == "thinking_poise"
    for k in range(1, 24):
        f_think = eng.render_frame(5.2 + k * 0.033, state="thinking", force_blink=0.0)
    assert abs(eng._rh_lift) > 2.0

    cy0, cy1 = int(0.26 * IMAGE_AREA_H), int(0.42 * IMAGE_AREA_H)
    cx0, cx1 = int(0.64 * eng.width), int(0.74 * eng.width)
    wy0, wy1 = int(0.73 * IMAGE_AREA_H), int(0.82 * IMAGE_AREA_H)
    wx0, wx1 = int(0.76 * eng.width), int(0.84 * eng.width)
    # Empty space beside right cheek MUST remain cleanly transparent (never a floating severed hand)
    assert float(f_think[cy0:cy1, cx0:cx1, 3].mean()) < 12.0
    # Right wrist cuff stays unbroken and opaque (never a dark arm cutoff)
    assert float(f_think[wy0:wy1, wx0:wx1, 3].mean()) > 120.0

    # 4. Individual 10-finger articulation + wrist continuity during expressive speech & greeting
    assert len(eng._lh_fingers) == 5 and len(eng._rh_fingers) == 5
    f_sp_a = eng.render_frame(
        6.10,
        state="speaking",
        speech_level=0.9,
        force_blink=0.0,
        force_head_tilt_deg=0.0,
        force_head_yaw_px=0.0,
        force_head_pitch_px=0.0,
        force_gesture="explain_open",
    )
    assert float(f_sp_a[cy0:cy1, cx0:cx1, 3].mean()) < 12.0
    assert float(f_sp_a[wy0:wy1, wx0:wx1, 3].mean()) > 120.0
    angles_a = list(eng._rh_fingers)
    for k in range(1, 10):
        f_sp_b = eng.render_frame(
            6.10 + k * 0.045,
            state="speaking",
            speech_level=0.95,
            force_blink=0.0,
            force_head_tilt_deg=0.0,
            force_head_yaw_px=0.0,
            force_head_pitch_px=0.0,
            force_gesture="point_idea",
        )
    assert float(f_sp_b[cy0:cy1, cx0:cx1, 3].mean()) < 12.0
    assert float(f_sp_b[wy0:wy1, wx0:wx1, 3].mean()) > 120.0
    angles_b = list(eng._rh_fingers)
    assert any(abs(a - b) > 0.03 for a, b in zip(angles_a, angles_b))
    assert _roi_diff(f_sp_a, f_sp_b, 0.45 * IMAGE_AREA_H / eng.height, 0.78 * IMAGE_AREA_H / eng.height, 0.72, 0.99) > 1.0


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

            rt.event_bus.publish("voice.transcript", {"speaker": "NOVA", "text": "A ver, déjame pensar bien esto"})
            assert win.compact_orb.engine._semantic_gesture == "thinking_poise"
            rt.event_bus.publish("voice.transcript", {"speaker": "NOVA", "text": "Hola buenos días, ¿en qué avanzamos?"})
            assert win.compact_orb.engine._semantic_gesture == "greet_open"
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
