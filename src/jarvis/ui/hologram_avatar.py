from __future__ import annotations

import math
import random
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import cv2
import numpy as np
from PIL import Image
from PySide6.QtCore import QPoint, Qt, QTimer
from PySide6.QtGui import (
    QColor,
    QCursor,
    QGuiApplication,
    QIcon,
    QImage,
    QPainter,
    QPen,
    QPixmap,
    QRadialGradient,
)
from PySide6.QtWidgets import QFileDialog, QMenu, QWidget

DEFAULT_RENDER_W = 320
DEFAULT_RENDER_H = 376  # 320x328 portrait area + 48 px open transparent space for falling light drips
IMAGE_AREA_H = 328


def default_hologram_assets_dir() -> Path:
    return Path(__file__).resolve().parents[3] / "assets"


def default_hologram_image_path() -> Path:
    assets = default_hologram_assets_dir()
    for name in ("nova_hologram_alpha.png", "nova_hologram.jpg", "nova_hologram.png"):
        cand = assets / name
        if cand.exists():
            return cand
    return assets / "nova_hologram_alpha.png"


def default_hologram_icon_path() -> Path:
    assets = default_hologram_assets_dir()
    for name in ("nova_hologram_icon.png", "nova_hologram.ico", "nova_hologram_alpha.png"):
        cand = assets / name
        if cand.exists():
            return cand
    return assets / "nova_hologram_icon.png"


def build_hologram_rgba(
    image_path: Path,
    *,
    width: int = DEFAULT_RENDER_W,
    img_height: int = IMAGE_AREA_H,
    total_height: int = DEFAULT_RENDER_H,
) -> np.ndarray:
    """
    Loads an avatar image (RGBA PNG or dark-background JPG/PNG), keys out black space
    cleanly without dark halo fringes, and pads transparent bottom space for falling drips.
    """
    im = Image.open(image_path).convert("RGBA")
    im = im.resize((width, img_height), Image.Resampling.LANCZOS)
    rgba = np.asarray(im, dtype=np.uint8).copy()

    if int(rgba[..., 3].min()) >= 250:
        rgb = rgba[..., :3].astype(np.float32) / 255.0
        lum_max = rgb.max(axis=2)
        alpha = np.clip((lum_max - 0.024) / (0.26 - 0.024), 0.0, 1.0) ** 0.72
        yy, xx = np.mgrid[0:img_height, 0:width].astype(np.float32)
        yn, xn = yy / float(img_height), xx / float(width)
        face_ell = ((xn - 0.50) / 0.13) ** 2 + ((yn - 0.24) / 0.14) ** 2
        face_boost = np.clip(1.0 - face_ell, 0.0, 1.0)
        alpha = np.where(lum_max > 0.06, np.maximum(alpha, face_boost * 0.96), alpha)
        alpha = cv2.GaussianBlur(alpha, (3, 3), 0.6)
        alpha = np.where(lum_max < 0.015, 0.0, alpha)
        denom = np.maximum(alpha[..., None], 0.30)
        rgb_unpre = np.clip(rgb / denom, 0.0, 1.0)
        fringe = np.clip(1.0 - alpha, 0.0, 1.0)[..., None] * 0.65
        rgb_out = np.clip(rgb * (1.0 - fringe) + rgb_unpre * fringe, 0.0, 1.0)
        rgba[..., :3] = (rgb_out * 255.0).round().astype(np.uint8)
        rgba[..., 3] = (np.clip(alpha, 0.0, 1.0) * 255.0).round().astype(np.uint8)

    canvas = np.zeros((total_height, width, 4), dtype=np.uint8)
    canvas[:img_height, :width] = rgba
    return canvas


@dataclass
class _DripParticle:
    x: float
    y: float
    start_y: float
    vy: float
    length: float
    width: float
    alpha_scale: float
    phase: float


@dataclass
class _PalmMote:
    side: int
    offset_x: float
    offset_y: float
    vy: float
    radius: float
    phase: float
    life: float


def _gaussian_ellipse(
    xn: np.ndarray,
    yn: np.ndarray,
    cx: float,
    cy: float,
    rx: float,
    ry: float,
    power: float = 1.0,
) -> np.ndarray:
    d2 = ((xn - cx) / max(rx, 1e-4)) ** 2 + ((yn - cy) / max(ry, 1e-4)) ** 2
    return np.exp(-0.5 * (d2 ** power)).astype(np.float32)


class LivingHologramEngine:
    """
    Real-time CPU-efficient living hologram deformation & particle engine via cv2.remap:
    - Voice-synced lip & jaw motion
    - Eye gaze tracking toward cursor/user + periodic natural blinking
    - Breathing torso & gentle head parallax sway
    - Flowing holographic hair strands
    - Expressive gesturing hands + floating palm energy motes
    - Continuous falling cyan light drips along bottom silhouette + chest core pulse + scanlines
    """

    def __init__(
        self,
        image_path: Path | None = None,
        *,
        width: int = DEFAULT_RENDER_W,
        height: int = DEFAULT_RENDER_H,
        seed: int = 42,
    ) -> None:
        self.width = int(width)
        self.height = int(height)
        self.img_height = int(round(height * (IMAGE_AREA_H / float(DEFAULT_RENDER_H))))
        self._rng = random.Random(seed)
        self.image_path: Path | None = None
        self.has_image: bool = False

        self._base_rgba = np.zeros((self.height, self.width, 4), dtype=np.uint8)
        yy, xx = np.mgrid[0 : self.height, 0 : self.width].astype(np.float32)
        self._base_x = xx
        self._base_y = yy
        self._xn = xx / float(self.width)
        self._yn = yy / float(self.img_height)

        # Measured landmarks normalized to portrait box (0..1)
        self.left_eye = (0.448, 0.222)
        self.right_eye = (0.550, 0.222)
        self.mouth_center = (0.500, 0.321)
        self.chest_core = (0.504, 0.578)
        self.left_hand = (0.145, 0.725)
        self.right_hand = (0.855, 0.725)

        self._build_weight_masks()
        self._drip_anchors: list[tuple[float, float]] = []
        self._drips: list[_DripParticle] = []
        self._palm_motes: list[_PalmMote] = []

        self._smooth_speech: float = 0.0
        self._smooth_gaze_x: float = 0.0
        self._smooth_gaze_y: float = 0.0
        self._next_blink_t: float = 2.6
        self._blink_start_t: float = -10.0
        self._blink_duration: float = 0.22
        self._double_blink_pending: bool = False
        self._last_t: float = 0.0

        target = image_path or default_hologram_image_path()
        if target and target.exists():
            self.load_image(target)
        else:
            self._init_default_particles()

    def _build_weight_masks(self) -> None:
        xn, yn = self._xn, self._yn

        face_core = _gaussian_ellipse(xn, yn, 0.500, 0.245, 0.088, 0.112, power=1.4)
        self._w_face_core = face_core
        self._w_head = np.clip(_gaussian_ellipse(xn, yn, 0.500, 0.210, 0.18, 0.19), 0.0, 1.0)
        self._w_torso = np.clip(
            _gaussian_ellipse(xn, yn, 0.500, 0.595, 0.30, 0.20) * (1.0 - face_core * 0.9),
            0.0,
            1.0,
        )

        hair_crown = _gaussian_ellipse(xn, yn, 0.495, 0.145, 0.165, 0.135)
        hair_left_tendrils = _gaussian_ellipse(xn, yn, 0.362, 0.365, 0.062, 0.155)
        hair_right_tendrils = _gaussian_ellipse(xn, yn, 0.618, 0.340, 0.056, 0.125)
        self._w_hair = np.clip(
            (hair_crown * 0.65 + hair_left_tendrils * 1.15 + hair_right_tendrils * 1.10)
            * np.clip(1.0 - face_core * 1.45, 0.0, 1.0),
            0.0,
            1.0,
        )

        self._w_left_hand = np.clip(_gaussian_ellipse(xn, yn, 0.135, 0.725, 0.125, 0.125, power=1.15), 0.0, 1.0)
        self._w_right_hand = np.clip(_gaussian_ellipse(xn, yn, 0.865, 0.725, 0.125, 0.125, power=1.15), 0.0, 1.0)
        self._w_drip = np.clip((yn - 0.74) / 0.14, 0.0, 1.0).astype(np.float32) * (yn <= 1.02).astype(np.float32)

        lx, ly = self.left_eye
        rx, ry = self.right_eye
        self._w_iris_l = _gaussian_ellipse(xn, yn, lx, ly, 0.018, 0.009, power=1.6)
        self._w_iris_r = _gaussian_ellipse(xn, yn, rx, ry, 0.018, 0.009, power=1.6)
        self._w_iris = np.clip(self._w_iris_l + self._w_iris_r, 0.0, 1.0)

        # Keep blink strictly inside the orbital aperture below the eyebrows
        eye_band = ((yn >= (ly - 0.010)) & (yn <= (ly + 0.014))).astype(np.float32)
        self._w_blink_l = _gaussian_ellipse(xn, yn, lx, ly + 0.002, 0.026, 0.0085, power=1.8) * eye_band
        self._w_blink_r = _gaussian_ellipse(xn, yn, rx, ry + 0.002, 0.026, 0.0085, power=1.8) * eye_band
        self._w_blink = np.clip(self._w_blink_l + self._w_blink_r, 0.0, 1.0)

        mx, my = self.mouth_center
        self._w_jaw = _gaussian_ellipse(xn, yn, mx, my + 0.026, 0.052, 0.036, power=1.25) * (yn >= (my - 0.004)).astype(np.float32)
        self._w_upper_lip = _gaussian_ellipse(xn, yn, mx, my - 0.009, 0.038, 0.010, power=1.4) * (yn <= (my + 0.003)).astype(np.float32)
        self._w_mouth_corners = np.clip(
            _gaussian_ellipse(xn, yn, mx - 0.038, my, 0.018, 0.012)
            + _gaussian_ellipse(xn, yn, mx + 0.038, my, 0.018, 0.012),
            0.0,
            1.0,
        )

        self._scanline_y = np.arange(self.height, dtype=np.float32)[:, None]

    def load_image(self, image_path: Path) -> bool:
        p = Path(image_path)
        if not p.exists():
            return False
        self._base_rgba = build_hologram_rgba(
            p,
            width=self.width,
            img_height=self.img_height,
            total_height=self.height,
        )
        self.image_path = p
        self.has_image = True
        self._detect_drip_anchors()
        self._init_default_particles()
        return True

    def _detect_drip_anchors(self) -> None:
        anchors: list[tuple[float, float]] = []
        alpha = self._base_rgba[: self.img_height, :, 3]
        blue = self._base_rgba[: self.img_height, :, 2]
        y_start = int(self.img_height * 0.72)
        for x in range(int(self.width * 0.11), int(self.width * 0.89), 3):
            col_a = alpha[y_start:, x]
            col_b = blue[y_start:, x]
            bright = np.where((col_a > 55) & (col_b > 80))[0]
            if bright.size > 0:
                y_tip = float(y_start + int(bright[-1]))
                anchors.append((float(x), y_tip))
        if not anchors:
            for frac in np.linspace(0.16, 0.84, 32):
                anchors.append((float(frac * self.width), float(self.img_height * 0.86)))
        self._drip_anchors = anchors

    def _init_default_particles(self) -> None:
        self._drips.clear()
        anchors = self._drip_anchors or [(float(f * self.width), float(self.img_height * 0.86)) for f in np.linspace(0.16, 0.84, 36)]
        for _ in range(68):
            ax, ay = self._rng.choice(anchors)
            fall_span = max(24.0, float(self.height - ay))
            y0 = ay + self._rng.uniform(-10.0, fall_span)
            self._drips.append(
                _DripParticle(
                    x=ax + self._rng.uniform(-1.8, 1.8),
                    y=y0,
                    start_y=max(float(self.img_height * 0.74), ay - self._rng.uniform(2.0, 14.0)),
                    vy=self._rng.uniform(36.0, 96.0),
                    length=self._rng.uniform(6.0, 22.0),
                    width=self._rng.uniform(1.0, 2.4),
                    alpha_scale=self._rng.uniform(0.55, 1.0),
                    phase=self._rng.uniform(0.0, math.tau),
                )
            )

        self._palm_motes.clear()
        for side in (-1, 1):
            for _ in range(11):
                self._palm_motes.append(
                    _PalmMote(
                        side=side,
                        offset_x=self._rng.uniform(-22.0, 22.0),
                        offset_y=self._rng.uniform(-34.0, 4.0),
                        vy=self._rng.uniform(14.0, 32.0),
                        radius=self._rng.uniform(1.1, 2.5),
                        phase=self._rng.uniform(0.0, math.tau),
                        life=self._rng.uniform(0.0, 1.0),
                    )
                )

    def _compute_blink(self, t: float) -> float:
        if t >= self._next_blink_t:
            self._blink_start_t = t
            if self._double_blink_pending:
                self._double_blink_pending = False
                self._next_blink_t = t + self._rng.uniform(3.2, 5.4)
            else:
                if self._rng.random() < 0.22:
                    self._double_blink_pending = True
                    self._next_blink_t = t + 0.34
                else:
                    self._next_blink_t = t + self._rng.uniform(3.0, 5.6)
        elapsed = t - self._blink_start_t
        if 0.0 <= elapsed <= self._blink_duration:
            frac = elapsed / self._blink_duration
            if frac < 0.40:
                return math.sin((frac / 0.40) * (math.pi / 2.0))
            return math.cos(((frac - 0.40) / 0.60) * (math.pi / 2.0))
        return 0.0

    def render_frame(
        self,
        t: float,
        *,
        state: str = "idle",
        speech_level: float = 0.0,
        gaze_x: float = 0.0,
        gaze_y: float = 0.0,
        force_blink: float | None = None,
    ) -> np.ndarray:
        """
        Renders one RGBA uint8 frame `(H, W, 4)` of the animated living hologram.
        """
        dt = max(0.008, min(0.08, t - self._last_t)) if self._last_t > 0.0 else 0.033
        self._last_t = t

        if not self.has_image:
            return self._base_rgba.copy()

        speaking = state == "speaking"
        thinking = state == "thinking"
        listening = state == "listening"
        muted = state == "muted"

        if speaking:
            syllable = 0.5 + 0.32 * math.sin(t * 15.5) + 0.18 * math.sin(t * 24.3 + 0.7)
            target_speech = min(1.0, max(0.18, float(speech_level) * 1.15) * (0.55 + 0.55 * max(0.0, syllable)))
        else:
            target_speech = 0.0
        alpha_s = 0.42 if target_speech > self._smooth_speech else 0.26
        self._smooth_speech += (target_speech - self._smooth_speech) * alpha_s
        mouth_open = self._smooth_speech

        tgt_gx = float(max(-1.0, min(1.0, gaze_x))) * (0.35 if speaking else 1.0)
        tgt_gy = float(max(-1.0, min(1.0, gaze_y))) * (0.35 if speaking else 1.0)
        self._smooth_gaze_x += (tgt_gx - self._smooth_gaze_x) * 0.16
        self._smooth_gaze_y += (tgt_gy - self._smooth_gaze_y) * 0.16

        blink = float(force_blink) if force_blink is not None else self._compute_blink(t)

        dx = np.zeros((self.height, self.width), dtype=np.float32)
        dy = np.zeros((self.height, self.width), dtype=np.float32)

        # 1. Breathing body + living head sway
        breath = math.sin(t * 1.75)
        breath_amp = 2.6 + (1.4 if speaking else 0.0)
        dx += self._w_torso * ((self._xn - 0.5) * (breath * 2.2))
        dy += self._w_torso * (-breath * breath_amp)

        head_sway_x = math.sin(t * 0.85) * 1.8 + (math.sin(t * 2.6) * 1.1 if speaking else 0.0) + self._smooth_gaze_x * 1.5
        head_nod_y = -breath * 1.9 + (math.sin(t * 3.4) * 1.6 if speaking else (math.sin(t * 1.6) * 0.9 if listening else 0.0)) + self._smooth_gaze_y * 1.0
        dx += self._w_head * head_sway_x
        dy += self._w_head * head_nod_y

        # 2. Flowing holographic hair waves
        hair_wave_x = (
            np.sin(self._yn * 20.0 - t * 3.3 + self._xn * 3.0) * 3.6
            + np.sin(self._yn * 11.0 - t * 2.0) * 1.8
        )
        hair_wave_y = np.cos(self._yn * 14.0 - t * 2.5) * 1.4
        dx += self._w_hair * hair_wave_x
        dy += self._w_hair * hair_wave_y

        # 3. Expressive levitating & gesturing hands
        hand_energy = 1.0 + (1.35 * mouth_open if speaking else (0.35 if thinking else 0.0))
        lh_dy = math.sin(t * 2.1) * 5.2 * hand_energy + (math.sin(t * 4.8) * 3.4 * mouth_open if speaking else 0.0)
        lh_dx = math.cos(t * 1.45) * 3.0 * hand_energy
        rh_dy = math.sin(t * 2.1 + 1.15) * 5.2 * hand_energy + (math.cos(t * 4.4) * 3.4 * mouth_open if speaking else 0.0)
        rh_dx = -math.cos(t * 1.45 + 0.7) * 3.0 * hand_energy

        lh_ang = math.sin(t * 1.8) * 0.055 * hand_energy
        rh_ang = -math.sin(t * 1.8 + 0.9) * 0.055 * hand_energy
        lh_rx = self._base_x - self.left_hand[0] * self.width
        lh_ry = self._base_y - self.left_hand[1] * self.img_height
        rh_rx = self._base_x - self.right_hand[0] * self.width
        rh_ry = self._base_y - self.right_hand[1] * self.img_height

        dx += self._w_left_hand * (lh_dx - lh_ry * lh_ang)
        dy += self._w_left_hand * (lh_dy + lh_rx * lh_ang)
        dx += self._w_right_hand * (rh_dx - rh_ry * rh_ang)
        dy += self._w_right_hand * (rh_dy + rh_rx * rh_ang)

        # 4. Bottom drip edge undulation
        drip_wave_y = (np.sin(self._xn * 42.0 - t * 4.2) * 0.5 + 0.5) * 4.2
        drip_wave_x = np.sin(self._yn * 26.0 - t * 3.8 + self._xn * 12.0) * 1.2
        dx += self._w_drip * drip_wave_x
        dy += self._w_drip * drip_wave_y

        # 5. Eye gaze tracking + upper-eyelid blink (eyebrows remain fixed)
        dx += self._w_iris * (self._smooth_gaze_x * 2.8)
        dy += self._w_iris * (self._smooth_gaze_y * 1.4)
        if blink > 0.01:
            dy += self._w_blink * (blink * 4.2)

        # 6. Voice-driven lip-sync
        if mouth_open > 0.01:
            dy += self._w_jaw * (mouth_open * 7.8)
            dy -= self._w_upper_lip * (mouth_open * 1.65)
        smile_lift = 0.85 if (listening or speaking) else (0.35 * (0.5 + 0.5 * math.sin(t * 0.7)))
        dy -= self._w_mouth_corners * smile_lift

        map_x = (self._base_x - dx).astype(np.float32)
        map_y = (self._base_y - dy).astype(np.float32)

        warped = cv2.remap(
            self._base_rgba,
            map_x,
            map_y,
            interpolation=cv2.INTER_LINEAR,
            borderMode=cv2.BORDER_CONSTANT,
            borderValue=(0, 0, 0, 0),
        )

        # 7. Inner mouth shading when open during speech
        if mouth_open > 0.06:
            mx_px = int(round(self.mouth_center[0] * self.width + head_sway_x))
            my_px = int(round(self.mouth_center[1] * self.img_height + head_nod_y + mouth_open * 1.8))
            rx_px = max(4, int(round(self.width * (0.025 + 0.008 * mouth_open))))
            ry_px = max(1, int(round(mouth_open * 4.4)))
            y0, y1 = max(0, my_px - ry_px - 3), min(self.height, my_px + ry_px + 3)
            x0, x1 = max(0, mx_px - rx_px - 3), min(self.width, mx_px + rx_px + 3)
            if y1 > y0 and x1 > x0:
                sub_y, sub_x = np.mgrid[y0:y1, x0:x1].astype(np.float32)
                ell = ((sub_x - mx_px) / max(1.0, float(rx_px))) ** 2 + ((sub_y - my_px) / max(1.0, float(ry_px))) ** 2
                cav_mask = np.clip(1.0 - ell, 0.0, 1.0) ** 0.65
                cav_blend = (cav_mask * min(0.88, mouth_open * 0.95))[..., None]
                roi = warped[y0:y1, x0:x1, :3].astype(np.float32)
                dark_interior = np.array([10.0, 26.0, 58.0], dtype=np.float32)
                warped[y0:y1, x0:x1, :3] = np.clip(roi * (1.0 - cav_blend) + dark_interior * cav_blend, 0, 255).astype(np.uint8)

        # 8. Soft glowing closed-eyelid shader + curved lash line during blink (natural expression, zero brow distortion)
        if blink > 0.25:
            lid_blend = min(0.88, (blink - 0.20) * 1.05)
            for ex_n, ey_n in (self.left_eye, self.right_eye):
                cx_i = int(round(ex_n * self.width + head_sway_x))
                cy_i = int(round(ey_n * self.img_height + head_nod_y + 1.0))
                rx_i = max(6, int(round(self.width * 0.025)))
                ry_lid = max(3, int(round(self.img_height * 0.008)))
                y0, y1 = max(0, cy_i - ry_lid), min(self.height, cy_i + ry_lid + 1)
                x0, x1 = max(0, cx_i - rx_i), min(self.width, cx_i + rx_i + 1)
                if y1 > y0 and x1 > x0:
                    sy, sx = np.mgrid[y0:y1, x0:x1].astype(np.float32)
                    ell = ((sx - cx_i) / max(1.0, float(rx_i))) ** 2 + ((sy - cy_i) / max(1.0, float(ry_lid))) ** 2
                    m_lid = (np.clip(1.0 - ell, 0.0, 1.0) ** 0.7) * lid_blend
                    lid_tone = np.array([72.0, 152.0, 228.0], dtype=np.float32)
                    roi = warped[y0:y1, x0:x1, :3].astype(np.float32)
                    warped[y0:y1, x0:x1, :3] = np.clip(roi * (1.0 - m_lid[..., None]) + lid_tone * m_lid[..., None], 0, 255).astype(np.uint8)
                sy_c = min(self.height - 1, max(0, cy_i + 1))
                sx_c = min(self.width - 1, max(0, cx_i))
                cv2.ellipse(
                    warped,
                    (cx_i, cy_i + 1),
                    (rx_i, 2),
                    0,
                    15,
                    165,
                    (18, 58, 108, int(warped[sy_c, sx_c, 3])),
                    1,
                    cv2.LINE_AA,
                )

        # 9. Holographic scanlines + chest triangle core pulse
        scan = 0.94 + 0.06 * np.sin(self._scanline_y * 1.15 - t * 6.5)
        if muted:
            scan = scan * 0.72
        rgb_f = warped[..., :3].astype(np.float32) * scan[..., None]

        cx_c = int(round(self.chest_core[0] * self.width))
        cy_c = int(round(self.chest_core[1] * self.img_height - breath * breath_amp))
        core_r = int(round(self.width * (0.075 + 0.025 * mouth_open)))
        cy0, cy1 = max(0, cy_c - core_r), min(self.height, cy_c + core_r)
        cx0, cx1 = max(0, cx_c - core_r), min(self.width, cx_c + core_r)
        if cy1 > cy0 and cx1 > cx0:
            gy, gx = np.mgrid[cy0:cy1, cx0:cx1].astype(np.float32)
            dist2 = ((gx - cx_c) ** 2 + (gy - cy_c) ** 2) / max(1.0, float(core_r * core_r))
            pulse_strength = (
                (0.28 + 0.45 * mouth_open)
                if speaking
                else ((0.22 + 0.14 * math.sin(t * 4.5)) if thinking else (0.14 + 0.09 * math.sin(t * 2.2)))
            )
            if muted:
                pulse_strength *= 0.25
            glow_w = np.clip(1.0 - dist2, 0.0, 1.0) ** 2.0 * pulse_strength
            tint = np.array([150.0, 235.0, 255.0], dtype=np.float32) if not thinking else np.array([175.0, 195.0, 255.0], dtype=np.float32)
            rgb_f[cy0:cy1, cx0:cx1] += glow_w[..., None] * tint

        warped[..., :3] = np.clip(rgb_f, 0.0, 255.0).astype(np.uint8)

        # 10. Continuous falling holographic drips + floating palm motes
        self._step_and_draw_particles(warped, t, dt, state=state, mouth_open=mouth_open, lh_dy=lh_dy, rh_dy=rh_dy)
        return warped

    def _step_and_draw_particles(
        self,
        rgba: np.ndarray,
        t: float,
        dt: float,
        *,
        state: str,
        mouth_open: float,
        lh_dy: float,
        rh_dy: float,
    ) -> None:
        h, w = rgba.shape[:2]
        speed_mult = 1.35 if state == "speaking" else (1.15 if state == "thinking" else (0.45 if state == "muted" else 1.0))
        anchors = self._drip_anchors

        for dp in self._drips:
            dp.y += dp.vy * speed_mult * dt
            if dp.y - dp.length > h + 4:
                if anchors:
                    ax, ay = self._rng.choice(anchors)
                    dp.x = ax + self._rng.uniform(-2.0, 2.0)
                    dp.start_y = max(float(self.img_height * 0.72), ay - self._rng.uniform(2.0, 14.0))
                    dp.y = dp.start_y
                else:
                    dp.y = float(self.img_height * 0.80)
                dp.vy = self._rng.uniform(38.0, 98.0)
                dp.length = self._rng.uniform(7.0, 24.0)

            fall_total = max(20.0, float(h - dp.start_y))
            prog = max(0.0, min(1.0, (dp.y - dp.start_y) / fall_total))
            fade = math.sin(min(1.0, prog * 3.5) * (math.pi / 2.0)) * ((1.0 - prog) ** 1.15)
            alpha_f = max(0.0, min(1.0, fade * dp.alpha_scale * (0.45 if state == "muted" else 1.0)))
            if alpha_f < 0.04:
                continue

            x_i = int(round(dp.x + math.sin(t * 2.5 + dp.phase) * 0.8))
            y_tip = int(round(dp.y))
            y_top = int(round(dp.y - dp.length))
            if x_i < 1 or x_i >= w - 1:
                continue
            ys = max(0, y_top)
            ye = min(h - 1, y_tip)
            if ye <= ys:
                continue
            seg_len = max(1, ye - ys)
            for yy in range(ys, ye + 1):
                u = (yy - ys) / float(seg_len)
                a_px = alpha_f * (0.20 + 0.80 * (u ** 1.6))
                r_c = int(110 + 135 * (u ** 2.2))
                g_c = int(215 + 40 * u)
                a_u8 = int(min(255, a_px * 255))
                if a_u8 > rgba[yy, x_i, 3]:
                    rgba[yy, x_i, 0] = min(255, max(int(rgba[yy, x_i, 0]), r_c))
                    rgba[yy, x_i, 1] = min(255, max(int(rgba[yy, x_i, 1]), g_c))
                    rgba[yy, x_i, 2] = 255
                    rgba[yy, x_i, 3] = min(255, max(int(rgba[yy, x_i, 3]), a_u8))
                if dp.width > 1.7 and u > 0.55:
                    side_a = int(a_u8 * 0.52)
                    for sx in (x_i - 1, x_i + 1):
                        if side_a > rgba[yy, sx, 3]:
                            rgba[yy, sx, 0] = max(int(rgba[yy, sx, 0]), int(r_c * 0.7))
                            rgba[yy, sx, 1] = max(int(rgba[yy, sx, 1]), int(g_c * 0.9))
                            rgba[yy, sx, 2] = 255
                            rgba[yy, sx, 3] = min(255, max(int(rgba[yy, sx, 3]), side_a))

            if 1 <= y_tip < h - 1:
                bead_a = int(min(255, alpha_f * 245))
                for by in range(max(0, y_tip - 1), min(h, y_tip + 2)):
                    for bx in range(max(0, x_i - 1), min(w, x_i + 2)):
                        w_b = 1.0 if (bx == x_i and by == y_tip) else 0.45
                        aa = int(bead_a * w_b)
                        if aa > rgba[by, bx, 3]:
                            rgba[by, bx, 0] = max(int(rgba[by, bx, 0]), 210 if w_b > 0.8 else 90)
                            rgba[by, bx, 1] = max(int(rgba[by, bx, 1]), 245 if w_b > 0.8 else 210)
                            rgba[by, bx, 2] = 255
                            rgba[by, bx, 3] = min(255, max(int(rgba[by, bx, 3]), aa))

        palm_energy = 0.55 + (0.65 * mouth_open if state == "speaking" else (0.35 if state == "thinking" else 0.0))
        if state == "muted":
            palm_energy *= 0.25
        for pm in self._palm_motes:
            pm.offset_y -= pm.vy * dt * (1.0 + 0.5 * mouth_open)
            pm.life += dt * 0.55
            if pm.offset_y < -48.0 or pm.life >= 1.0:
                pm.offset_x = self._rng.uniform(-22.0, 22.0)
                pm.offset_y = self._rng.uniform(-4.0, 8.0)
                pm.life = 0.0
            base_hx = (self.left_hand[0] if pm.side < 0 else self.right_hand[0]) * w
            base_hy = (self.left_hand[1] if pm.side < 0 else self.right_hand[1]) * self.img_height + (lh_dy if pm.side < 0 else rh_dy)
            px = int(round(base_hx + pm.offset_x + math.sin(t * 3.0 + pm.phase) * 3.5))
            py = int(round(base_hy - 12.0 + pm.offset_y))
            fade = math.sin(pm.life * math.pi) * palm_energy
            if fade < 0.06 or px < 2 or px >= w - 2 or py < 2 or py >= h - 2:
                continue
            aa = int(min(255, fade * 220))
            rad = max(1, int(round(pm.radius)))
            for oy in range(-rad, rad + 1):
                for ox in range(-rad, rad + 1):
                    d2 = ox * ox + oy * oy
                    if d2 > rad * rad + 1:
                        continue
                    fall = max(0.0, 1.0 - d2 / float(rad * rad + 1.5))
                    ap = int(aa * fall)
                    if ap > rgba[py + oy, px + ox, 3]:
                        rgba[py + oy, px + ox, 0] = max(int(rgba[py + oy, px + ox, 0]), 165)
                        rgba[py + oy, px + ox, 1] = max(int(rgba[py + oy, px + ox, 1]), 240)
                        rgba[py + oy, px + ox, 2] = 255
                        rgba[py + oy, px + ox, 3] = min(255, max(int(rgba[py + oy, px + ox, 3]), ap))


def build_hologram_window_icon() -> QIcon:
    """Returns NOVA's circular glowing hologram portrait icon (with procedural fallback)."""
    icon_p = default_hologram_icon_path()
    if icon_p.exists():
        ic = QIcon(str(icon_p))
        if not ic.isNull():
            return ic
    pm = QPixmap(64, 64)
    pm.fill(Qt.GlobalColor.transparent)
    p = QPainter(pm)
    p.setRenderHint(QPainter.RenderHint.Antialiasing)
    p.setBrush(QColor("#0a192f"))
    p.setPen(QPen(QColor("#38bdf8"), 4))
    p.drawEllipse(6, 6, 52, 52)
    p.setPen(QPen(QColor("#fbbf24"), 3))
    p.drawEllipse(18, 18, 28, 28)
    p.end()
    return QIcon(pm)


class LivingHologramWidget(QWidget):
    """
    Frameless floating transparent living hologram avatar for NOVA.
    """

    SIZES: dict[str, tuple[int, int]] = {
        "small": (256, 300),
        "medium": (340, 400),
        "large": (430, 506),
    }

    def __init__(
        self,
        runtime: Any,
        on_expand: Any,
        parent: QWidget | None = None,
        *,
        on_quit: Any = None,
        on_open_permissions: Any = None,
        on_toggle_mute: Any = None,
        on_toggle_pause: Any = None,
        on_stop: Any = None,
        image_path: Path | None = None,
    ) -> None:
        super().__init__(parent)
        self.runtime = runtime
        self.on_expand = on_expand
        self.on_quit = on_quit
        self.phase = 0.0
        self._start_ts = time.monotonic()
        self._drag_offset: QPoint | None = None
        self._placed = False
        self._thinking_until = 0.0
        self._active_thinking = False
        self._size_key = "medium"

        self.engine = LivingHologramEngine(image_path=image_path)
        self._last_qimage: QImage | None = None
        self._last_buf: bytes = b""

        self.setWindowTitle("NOVA — Holograma Vivo")
        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.Tool
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.WindowDoesNotAcceptFocus
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
        self.resize(*self.SIZES[self._size_key])

        menu = QMenu(self)
        act_open = menu.addAction("Abrir Centro de Mando")
        act_open.triggered.connect(self.on_expand)
        act_img = menu.addAction("Cambiar imagen de holograma...")
        act_img.triggered.connect(self._choose_custom_image)

        size_menu = menu.addMenu("Tamaño del holograma")
        for key, label in (("small", "Pequeño"), ("medium", "Mediano"), ("large", "Grande")):
            act_sz = size_menu.addAction(label)
            act_sz.triggered.connect(lambda _checked=False, k=key: self.set_hologram_size(k))

        if callable(on_toggle_mute):
            act_mute = menu.addAction("Silenciar / Activar Voz")
            act_mute.triggered.connect(on_toggle_mute)
        if callable(on_open_permissions):
            act_perm = menu.addAction("Configurar Permisos y Visión")
            act_perm.triggered.connect(on_open_permissions)
        if callable(on_toggle_pause):
            act_pause = menu.addAction("Pausar / Reanudar Percepción")
            act_pause.triggered.connect(on_toggle_pause)
        if callable(on_stop):
            act_stop = menu.addAction("■ Detener Acción (STOP)")
            act_stop.triggered.connect(on_stop)
        if callable(on_quit):
            menu.addSeparator()
            act_quit = menu.addAction("⏻ Cerrar NOVA por completo")
            act_quit.triggered.connect(on_quit)
        self._orb_menu = menu

        self._think_sub_id = None
        bus = getattr(runtime, "event_bus", None)
        if bus is not None and hasattr(bus, "subscribe"):
            self._think_sub_id = bus.subscribe("agent.thinking", self._on_thinking)

        self._timer = QTimer(self)
        self._timer.timeout.connect(self._tick)
        self._timer.start(33)

    def _on_thinking(self, _topic: str, payload: dict[str, Any]) -> None:
        active = bool(payload.get("active")) if isinstance(payload, dict) else False
        self._active_thinking = active
        self._thinking_until = (time.monotonic() + 20.0) if active else 0.0

    def set_hologram_size(self, key: str) -> None:
        if key in self.SIZES:
            self._size_key = key
            self.resize(*self.SIZES[key])
            self.update()

    def set_custom_image(self, path: str | Path) -> bool:
        ok = self.engine.load_image(Path(path))
        if ok:
            self.update()
        return ok

    def _choose_custom_image(self) -> None:
        chosen, _ = QFileDialog.getOpenFileName(
            self,
            "Seleccionar imagen para el holograma de NOVA",
            str(default_hologram_assets_dir()),
            "Imágenes (*.png *.jpg *.jpeg *.webp)",
        )
        if chosen:
            self.set_custom_image(chosen)

    def showEvent(self, event) -> None:  # noqa: N802 - Qt API
        if not self._placed:
            scr = self.screen() or QGuiApplication.primaryScreen()
            if scr is not None:
                geo = scr.availableGeometry()
                self.move(
                    max(geo.left(), geo.right() - self.width() - 20),
                    max(geo.top(), geo.bottom() - self.height() - 18),
                )
            self._placed = True
        super().showEvent(event)

    def closeEvent(self, event) -> None:  # noqa: N802 - Qt API
        self._timer.stop()
        bus = getattr(self.runtime, "event_bus", None)
        if bus is not None and self._think_sub_id is not None:
            try:
                bus.unsubscribe(self._think_sub_id)
            except Exception:
                pass
        super().closeEvent(event)

    def _read_voice_state(self) -> tuple[str, float]:
        gate = getattr(getattr(self.runtime, "voice", None), "gate", None)
        if gate is None:
            return "idle", 0.0
        if bool(getattr(gate, "muted", False)):
            return "muted", 0.0
        now = time.monotonic()
        if bool(getattr(gate, "is_speaking", False)):
            out_lvl = float(getattr(gate, "output_level", 0.0) or 0.0)
            return "speaking", max(0.32, out_lvl)
        if self._active_thinking or now < self._thinking_until:
            return "thinking", 0.0
        in_lvl = float(getattr(gate, "level", 0.0) or 0.0)
        if (now - float(getattr(gate, "last_user_ts", 0.0) or 0.0)) < 1.2 or in_lvl > 0.06:
            return "listening", in_lvl
        return "idle", 0.0

    def _compute_cursor_gaze(self) -> tuple[float, float]:
        try:
            cur = QCursor.pos()
            center = self.mapToGlobal(QPoint(int(self.width() * 0.50), int(self.height() * 0.22)))
            gx = max(-1.0, min(1.0, (cur.x() - center.x()) / 420.0))
            gy = max(-1.0, min(1.0, (cur.y() - center.y()) / 320.0))
            return gx, gy
        except Exception:
            return 0.0, 0.0

    def _tick(self) -> None:
        self.phase += 0.06
        if not self.isVisible():
            return
        self.update()

    def mousePressEvent(self, event) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self._drag_offset = event.globalPosition().toPoint() - self.pos()
        elif event.button() == Qt.MouseButton.RightButton:
            self._orb_menu.popup(event.globalPosition().toPoint())

    def mouseMoveEvent(self, event) -> None:
        if self._drag_offset is not None and event.buttons() & Qt.MouseButton.LeftButton:
            self.move(event.globalPosition().toPoint() - self._drag_offset)

    def mouseDoubleClickEvent(self, _event) -> None:
        self.on_expand()

    def paintEvent(self, _event) -> None:  # noqa: N802 - Qt API
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        p.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)

        t = time.monotonic() - self._start_ts
        state, speech_lvl = self._read_voice_state()
        gx, gy = self._compute_cursor_gaze()

        if self.engine.has_image:
            frame_rgba = self.engine.render_frame(
                t,
                state=state,
                speech_level=speech_lvl,
                gaze_x=gx,
                gaze_y=gy,
            )
            h, w = frame_rgba.shape[:2]
            raw = np.ascontiguousarray(frame_rgba).tobytes()
            self._last_buf = raw
            qimg = QImage(raw, w, h, w * 4, QImage.Format.Format_RGBA8888)
            self._last_qimage = qimg

            aura_y = int(self.height() * 0.87)
            grad = QRadialGradient(self.width() * 0.5, aura_y, self.width() * 0.36)
            col_core = QColor("#38bdf8") if state != "thinking" else QColor("#818cf8")
            col_core.setAlpha(42 if state != "muted" else 14)
            grad.setColorAt(0.0, col_core)
            grad.setColorAt(1.0, QColor(0, 0, 0, 0))
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(grad)
            p.drawEllipse(int(self.width() * 0.14), aura_y - 16, int(self.width() * 0.72), 34)

            p.drawImage(self.rect(), qimg)
        else:
            cx, cy = self.width() / 2.0, self.height() / 2.0
            p.setPen(QPen(QColor(56, 189, 248, 120), 2.0))
            p.setBrush(QColor(4, 15, 32, 200))
            p.drawEllipse(int(cx - 56), int(cy - 56), 112, 112)

        p.end()
