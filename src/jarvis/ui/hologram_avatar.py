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
DEFAULT_RENDER_H = 376  # 320x328 portrait area + 48 px open transparent space for falling droplets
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
    cleanly without dark halo fringes, and pads transparent bottom space for falling droplets.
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
class _DropletParticle:
    x: float
    y: float
    start_y: float
    vy: float
    gravity: float
    radius: float
    tail_len: float
    alpha_scale: float


_LEFT_FINGERS: tuple[tuple[str, float, float, float, float, float], ...] = (
    # (name, knuckle_x, knuckle_y, tip_x, tip_y, capsule_radius)
    ("thumb", 0.130, 0.684, 0.064, 0.638, 0.025),
    ("index", 0.098, 0.730, 0.022, 0.733, 0.023),
    ("middle", 0.128, 0.752, 0.109, 0.788, 0.022),
    ("ring", 0.156, 0.764, 0.148, 0.802, 0.020),
    ("pinky", 0.180, 0.769, 0.178, 0.791, 0.017),
)

_RIGHT_FINGERS: tuple[tuple[str, float, float, float, float, float], ...] = tuple(
    (name, 1.0 - kx, ky, 1.0 - tx, ty, rad)
    for name, kx, ky, tx, ty, rad in _LEFT_FINGERS
)


def _smoothstep(edge0: float, edge1: float, x: np.ndarray) -> np.ndarray:
    t = np.clip((x - edge0) / max(edge1 - edge0, 1e-5), 0.0, 1.0)
    return (t * t * (3.0 - 2.0 * t)).astype(np.float32)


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


def _capsule_finger_mask(
    xn: np.ndarray,
    yn: np.ndarray,
    kx: float,
    ky: float,
    tx: float,
    ty: float,
    rad: float,
) -> np.ndarray:
    """Returns a soft capsule mask anchored strictly distal to the MCP knuckle pivot."""
    vx = tx - kx
    vy = ty - ky
    len2 = max(vx * vx + vy * vy, 1e-6)
    u = ((xn - kx) * vx + (yn - ky) * vy) / len2
    u_clamped = np.clip(u, -0.08, 1.18)
    px = kx + u_clamped * vx
    py = ky + u_clamped * vy
    dist = np.sqrt((xn - px) ** 2 + (yn - py) ** 2)
    radial = 1.0 - _smoothstep(rad * 0.55, rad * 1.18, dist)
    hinge = _smoothstep(-0.08, 0.32, u) * (1.0 - _smoothstep(1.12, 1.40, u))
    return np.clip(radial * hinge, 0.0, 1.0).astype(np.float32)


class LivingHologramEngine:
    """
    Human-like articulated Live2D-style hologram avatar engine (ZERO water-ripple distortion):
    - Rigid articulated multi-direction head turn (yaw, pitch, roll) around neck joint with
      cohesive face plane so eyebrows never distort independently of eye gaze
    - Strict eyeball/sclera-only cursor tracking with zero eyebrow/eyelid drift
    - 2nd-order spring-damper hair pendulum physics reacting strictly to head movement
    - Expressive human facial rig: independent brows, Duchenne smile, blinking, A/E/O/U lip-sync
    - True independent left/right RGBA hand layers with 5-finger knuckle articulation and
      semantic conversational poses (including hand-to-cheek 'déjame pensar' thinking pose)
    - Gravity-driven luminous cyan droplets falling ONLY from bottom edges of hands & body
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
        self._body_clean_rgba = np.zeros((self.height, self.width, 4), dtype=np.uint8)
        yy, xx = np.mgrid[0 : self.height, 0 : self.width].astype(np.float32)
        self._base_x = xx
        self._base_y = yy
        self._xn = xx / float(self.width)
        self._yn = yy / float(self.img_height)

        # Pixel-calibrated human landmarks normalized to portrait box (0..1)
        self.neck_pivot = (0.500, 0.425)
        self.left_eye = (0.451, 0.226)
        self.right_eye = (0.549, 0.226)
        self.left_brow = (0.444, 0.201)
        self.right_brow = (0.556, 0.201)
        self.mouth_center = (0.500, 0.321)
        self.chest_core = (0.504, 0.578)
        self.left_shoulder_pivot = (0.215, 0.575)
        self.right_shoulder_pivot = (0.785, 0.575)
        self.left_wrist_pivot = (0.188, 0.778)
        self.right_wrist_pivot = (0.812, 0.778)
        self.left_hand = (0.132, 0.730)
        self.right_hand = (0.868, 0.730)

        self._build_anatomical_rig_masks()
        self._drip_anchors: list[tuple[float, float]] = []
        self._droplets: list[_DropletParticle] = []

        # Independent RGBA hand layers & cached per-finger coordinate maps
        self._left_hand_sprite: np.ndarray | None = None
        self._right_hand_sprite: np.ndarray | None = None
        self._left_hand_bbox: tuple[int, int, int, int] = (0, 0, 1, 1)
        self._right_hand_bbox: tuple[int, int, int, int] = (0, 0, 1, 1)
        self._lf_local_grids: tuple[np.ndarray, np.ndarray, list[tuple[float, float, np.ndarray]]] | None = None
        self._rf_local_grids: tuple[np.ndarray, np.ndarray, list[tuple[float, float, np.ndarray]]] | None = None

        # Continuous biomechanical state
        self._last_t: float = 0.0
        self._smooth_speech: float = 0.0
        self._viseme_round: float = 0.0
        self._smooth_gaze_x: float = 0.0
        self._smooth_gaze_y: float = 0.0
        self._saccade_x: float = 0.0
        self._saccade_y: float = 0.0
        self._next_saccade_t: float = 1.8

        # Full 3-axis human head articulation (roll in rad, yaw/nod in px)
        self._head_roll: float = 0.0
        self._head_roll_vel: float = 0.0
        self._head_nod: float = 0.0
        self._head_nod_vel: float = 0.0
        self._head_yaw: float = 0.0
        self._head_yaw_vel: float = 0.0
        self._target_head_roll: float = 0.0
        self._target_head_nod: float = 0.0
        self._target_head_yaw: float = 0.0
        self._next_head_pose_t: float = 2.4

        # 2nd-order spring-pendulum hair physics reacting strictly to head motion
        self._hair_swing: float = 0.0
        self._hair_swing_vel: float = 0.0
        self._hair_bounce: float = 0.0
        self._hair_bounce_vel: float = 0.0

        # Expressive human facial mímicas (brows stay independent of mouse cursor)
        self._brow_l: float = 0.0
        self._brow_r: float = 0.0
        self._smile: float = 0.15
        self._expr_target_bl: float = 0.0
        self._expr_target_br: float = 0.0
        self._expr_target_smile: float = 0.15
        self._next_expr_t: float = 3.0

        # Independent hands, wrists, 5+5 finger joints & semantic gesture state
        self._lh_angle: float = 0.0
        self._lh_lift: float = 0.0
        self._lh_shift_x: float = 0.0
        self._lh_detach: float = 0.0
        self._lh_pos_x: float = self.left_hand[0]
        self._lh_pos_y: float = self.left_hand[1]
        self._lh_scale: float = 1.0
        self._lh_fingers: list[float] = [0.0, 0.0, 0.0, 0.0, 0.0]

        self._rh_angle: float = 0.0
        self._rh_lift: float = 0.0
        self._rh_shift_x: float = 0.0
        self._rh_detach: float = 0.0
        self._rh_pos_x: float = self.right_hand[0]
        self._rh_pos_y: float = self.right_hand[1]
        self._rh_scale: float = 1.0
        self._rh_fingers: list[float] = [0.0, 0.0, 0.0, 0.0, 0.0]

        self._gesture_phase: float = 0.0
        self._gesture_mode: str = "idle_rest"
        self._next_gesture_t: float = 1.8
        self._finger_wave: float = 0.0
        self._semantic_gesture: str = ""
        self._semantic_gesture_until: float = 0.0

        # Natural blinking
        self._next_blink_t: float = 2.8
        self._blink_start_t: float = -10.0
        self._blink_duration: float = 0.18
        self._double_blink_pending: bool = False

        target = image_path or default_hologram_image_path()
        if target and target.exists():
            self.load_image(target)
        else:
            self._init_droplets()

    def _build_anatomical_rig_masks(self) -> None:
        xn, yn = self._xn, self._yn

        # Rigid flat-plateau HEAD mask (1.0 over entire face/skull, smooth hinge only at lower neck)
        head_y = 1.0 - _smoothstep(0.375, 0.465, yn)
        head_x = _smoothstep(0.24, 0.31, xn) * (1.0 - _smoothstep(0.69, 0.76, xn))
        self._w_head_rigid = np.clip(head_y * head_x, 0.0, 1.0).astype(np.float32)

        # Cohesive flat-plateau face plane: brows, eyes, nose & mouth move together during head turn
        face_px = _smoothstep(0.335, 0.405, xn) * (1.0 - _smoothstep(0.595, 0.665, xn))
        face_py = _smoothstep(0.135, 0.175, yn) * (1.0 - _smoothstep(0.355, 0.410, yn))
        self._w_face_plane = np.clip(face_px * face_py, 0.0, 1.0).astype(np.float32)

        # Loose hanging hair strands reacting strictly to head pendulum physics (excludes face oval)
        face_protect = _gaussian_ellipse(xn, yn, 0.500, 0.248, 0.094, 0.116, power=1.8)
        left_lock = _gaussian_ellipse(xn, yn, 0.358, 0.375, 0.064, 0.160, power=1.2)
        right_lock = _gaussian_ellipse(xn, yn, 0.620, 0.345, 0.056, 0.130, power=1.2)
        crown_tips = _gaussian_ellipse(xn, yn, 0.495, 0.115, 0.175, 0.105, power=1.2) * (1.0 - _smoothstep(0.16, 0.24, yn))
        strand_leverage = np.clip((yn - 0.18) / 0.28, 0.15, 1.0).astype(np.float32)
        self._w_hair_pendulum = np.clip(
            ((left_lock * 1.15 + right_lock * 1.10) * strand_leverage + crown_tips * 0.35)
            * np.clip(1.0 - face_protect * 1.6, 0.0, 1.0),
            0.0,
            1.0,
        ).astype(np.float32)

        # Solid torso breathing mask
        torso_y = _smoothstep(0.41, 0.50, yn) * (1.0 - _smoothstep(0.84, 0.96, yn))
        torso_x = _smoothstep(0.14, 0.24, xn) * (1.0 - _smoothstep(0.76, 0.86, xn))
        self._w_torso_breath = np.clip(torso_y * torso_x, 0.0, 1.0).astype(np.float32)

        # Anatomical hand-only cutout masks (strictly distal to forearm cuff, leaving upper arm & drip base on body)
        def _hand_cutout(x_in: np.ndarray, y_in: np.ndarray) -> np.ndarray:
            # Defined for viewer's left hand; mirror x for right hand
            box = (
                (1.0 - _smoothstep(0.205, 0.238, x_in))
                * _smoothstep(0.610, 0.634, y_in)
                * (1.0 - _smoothstep(0.812, 0.834, y_in))
            )
            # Exclude upper biceps/forearm column above the wrist ring
            bicep_excl = _smoothstep(0.152, 0.180, x_in) * (1.0 - _smoothstep(0.688, 0.728, y_in))
            # Curved wrist cut line from ~(0.142, 0.815) up-right to ~(0.218, 0.735)
            wrist_diag = (x_in - 0.188) * 0.78 + (y_in - 0.778) * 0.62
            wrist_keep = 1.0 - _smoothstep(-0.008, 0.022, wrist_diag)
            return np.clip(box * (1.0 - bicep_excl) * wrist_keep, 0.0, 1.0).astype(np.float32)

        self._w_left_hand_cut = _hand_cutout(xn, yn)
        self._w_right_hand_cut = _hand_cutout(1.0 - xn, yn)

        # Tighter body fade masks that preserve the solid glowing forearm edge & bottom drips
        def _body_fade(x_in: np.ndarray, y_in: np.ndarray) -> np.ndarray:
            box = (
                (1.0 - _smoothstep(0.172, 0.206, x_in))
                * _smoothstep(0.610, 0.634, y_in)
                * (1.0 - _smoothstep(0.778, 0.808, y_in))
            )
            bicep_excl = _smoothstep(0.138, 0.168, x_in) * (1.0 - _smoothstep(0.682, 0.720, y_in))
            wrist_diag = (x_in - 0.180) * 0.82 + (y_in - 0.772) * 0.58
            wrist_fade = 1.0 - _smoothstep(-0.022, 0.005, wrist_diag)
            return np.clip(box * (1.0 - bicep_excl) * wrist_fade, 0.0, 1.0).astype(np.float32)

        self._w_left_body_fade = _body_fade(xn, yn)
        self._w_right_body_fade = _body_fade(1.0 - xn, yn)
        self._lx_fade_roi = (slice(int(0.58 * self.img_height), int(0.84 * self.img_height)), slice(0, int(0.24 * self.width)))
        self._rx_fade_roi = (slice(int(0.58 * self.img_height), int(0.84 * self.img_height)), slice(int(0.76 * self.width), self.width))

        # Gentle shoulder sway masks when arms remain resting at sides
        left_arm_x = 1.0 - _smoothstep(0.23, 0.31, xn)
        left_arm_y = _smoothstep(0.50, 0.60, yn) * (1.0 - _smoothstep(0.95, 1.03, yn))
        self._w_left_arm_rigid = np.clip(left_arm_x * left_arm_y, 0.0, 1.0).astype(np.float32)

        right_arm_x = _smoothstep(0.69, 0.77, xn)
        right_arm_y = _smoothstep(0.50, 0.60, yn) * (1.0 - _smoothstep(0.95, 1.03, yn))
        self._w_right_arm_rigid = np.clip(right_arm_x * right_arm_y, 0.0, 1.0).astype(np.float32)

        # Expressive Facial Rig masks
        lx, ly = self.left_eye
        rx, ry = self.right_eye
        lbx, lby = self.left_brow
        rbx, rby = self.right_brow
        mx, my = self.mouth_center

        # Hard-clipped brow band stops strictly above eyelid crease (y <= 0.214) -> ZERO bleed into eyes
        brow_band = (yn <= 0.214).astype(np.float32)
        self._w_brow_l = _gaussian_ellipse(xn, yn, lbx, lby, 0.036, 0.0085, power=1.5) * brow_band
        self._w_brow_r = _gaussian_ellipse(xn, yn, rbx, rby, 0.036, 0.0085, power=1.5) * brow_band

        # Strictly eyeball/sclera-only hard-clipped almond aperture (y in [0.2205, 0.2330]):
        # guarantees ZERO pixels of upper lashes, eyelids, eyebrows, or forehead move on cursor tracking!
        sclera_band = ((yn >= 0.2205) & (yn <= 0.2330)).astype(np.float32)
        self._w_sclera_l = _gaussian_ellipse(xn, yn, lx, ly, 0.0175, 0.0062, power=1.7) * sclera_band
        self._w_sclera_r = _gaussian_ellipse(xn, yn, rx, ry, 0.0175, 0.0062, power=1.7) * sclera_band
        self._w_sclera = np.clip(self._w_sclera_l + self._w_sclera_r, 0.0, 1.0).astype(np.float32)

        eye_band = ((yn >= 0.216) & (yn <= 0.237)).astype(np.float32)
        self._w_blink = np.clip(
            (_gaussian_ellipse(xn, yn, lx, ly + 0.001, 0.024, 0.0078, power=1.8)
             + _gaussian_ellipse(xn, yn, rx, ry + 0.001, 0.024, 0.0078, power=1.8)) * eye_band,
            0.0,
            1.0,
        ).astype(np.float32)

        self._w_cheeks = np.clip(
            _gaussian_ellipse(xn, yn, 0.435, 0.278, 0.038, 0.024)
            + _gaussian_ellipse(xn, yn, 0.565, 0.278, 0.038, 0.024),
            0.0,
            1.0,
        ).astype(np.float32)

        self._w_jaw = (
            _gaussian_ellipse(xn, yn, mx, my + 0.020, 0.044, 0.028, power=1.4)
            * _smoothstep(my - 0.002, my + 0.006, yn)
        ).astype(np.float32)
        self._w_upper_lip = (
            _gaussian_ellipse(xn, yn, mx, my - 0.007, 0.032, 0.007, power=1.6)
            * (1.0 - _smoothstep(my - 0.002, my + 0.003, yn))
        ).astype(np.float32)
        self._w_mouth_corner_l = _gaussian_ellipse(xn, yn, mx - 0.034, my, 0.015, 0.011, power=1.4)
        self._w_mouth_corner_r = _gaussian_ellipse(xn, yn, mx + 0.034, my, 0.015, 0.011, power=1.4)
        self._w_mouth_corners = np.clip(self._w_mouth_corner_l + self._w_mouth_corner_r, 0.0, 1.0).astype(np.float32)
        self._w_mouth_width = _gaussian_ellipse(xn, yn, mx, my + 0.003, 0.036, 0.016, power=1.5)

    def _build_hand_layers(self) -> None:
        """Extracts clean RGBA left/right hand sprites with 5 precomputed finger-kinematic masks."""
        def _extract_side(
            cut_mask: np.ndarray,
            fingers: tuple[tuple[str, float, float, float, float, float], ...],
            x_min_n: float,
            x_max_n: float,
            y_min_n: float,
            y_max_n: float,
        ) -> tuple[np.ndarray, tuple[int, int, int, int], tuple[np.ndarray, np.ndarray, list[tuple[float, float, np.ndarray]]]]:
            x0 = max(0, int(math.floor(x_min_n * self.width)) - 8)
            x1 = min(self.width, int(math.ceil(x_max_n * self.width)) + 8)
            y0 = max(0, int(math.floor(y_min_n * self.img_height)) - 8)
            y1 = min(self.img_height, int(math.ceil(y_max_n * self.img_height)) + 8)
            sprite = self._base_rgba[y0:y1, x0:x1].copy()
            sub_cut = cut_mask[y0:y1, x0:x1]
            sprite[..., 3] = np.clip(sprite[..., 3].astype(np.float32) * sub_cut, 0, 255).round().astype(np.uint8)
            sh, sw = sprite.shape[:2]
            gy, gx = np.mgrid[0:sh, 0:sw].astype(np.float32)
            lxn = (gx + x0) / float(self.width)
            lyn = (gy + y0) / float(self.img_height)
            f_list: list[tuple[float, float, np.ndarray]] = []
            raw_masks = [
                _capsule_finger_mask(lxn, lyn, kx, ky, tx, ty, rad)
                for _nm, kx, ky, tx, ty, rad in fingers
            ]
            # Normalize overlapping capsule seams softly so adjacent fingers stay smooth without tearing
            w_sum = np.maximum(1.0, sum(raw_masks))
            for (_nm, kx, ky, _tx, _ty, _rad), fm in zip(fingers, raw_masks):
                kx_l = kx * self.width - x0
                ky_l = ky * self.img_height - y0
                f_list.append((kx_l, ky_l, (fm / w_sum).astype(np.float32)))
            return sprite, (x0, y0, x1, y1), (gx, gy, f_list)

        self._left_hand_sprite, self._left_hand_bbox, self._lf_local_grids = _extract_side(
            self._w_left_hand_cut,
            _LEFT_FINGERS,
            0.00,
            0.235,
            0.605,
            0.835,
        )
        self._right_hand_sprite, self._right_hand_bbox, self._rf_local_grids = _extract_side(
            self._w_right_hand_cut,
            _RIGHT_FINGERS,
            0.765,
            1.00,
            0.605,
            0.835,
        )

        # Synthesize clean continuous holographic forearm sleeves (for when hands detach & lift up)
        body_clean = self._base_rgba.copy()
        for is_left, cut_m in ((True, self._w_left_body_fade), (False, self._w_right_body_fade)):
            # Erase protruding hand/fingers while keeping solid forearm/cuff intact & softly filled
            fade_m = np.clip(cut_m * 1.25, 0.0, 1.0)
            body_clean[..., 3] = np.clip(body_clean[..., 3].astype(np.float32) * (1.0 - fade_m), 0, 255).round().astype(np.uint8)
            body_clean[..., :3] = (body_clean[..., :3].astype(np.float32) * (1.0 - fade_m[..., None])).round().astype(np.uint8)
            # Inpaint narrow forearm seam zone between bicep & drip cuff so raised-hand poses show no bite mark
            if is_left:
                x_s, x_e = int(0.140 * self.width), int(0.220 * self.width)
            else:
                x_s, x_e = int(0.780 * self.width), int(0.860 * self.width)
            y_s, y_e = int(0.720 * self.img_height), int(0.815 * self.img_height)
            inp_mask = np.zeros((self.height, self.width), dtype=np.uint8)
            arm_strip = (fade_m[y_s:y_e, x_s:x_e] > 0.25).astype(np.uint8) * 255
            if int(arm_strip.sum()) > 0:
                inp_mask[y_s:y_e, x_s:x_e] = arm_strip
                inpainted_rgb = cv2.inpaint(body_clean[..., :3], inp_mask, 7, cv2.INPAINT_TELEA)
                blend_a = cv2.GaussianBlur((inp_mask.astype(np.float32) / 255.0), (9, 9), 2.5)
                # Keep alpha gentle around outer cuff edge so it fades like soft hologram mesh
                seam_a = np.clip(blend_a * 0.62, 0.0, 1.0)
                body_clean[..., :3] = np.clip(
                    body_clean[..., :3].astype(np.float32) * (1.0 - seam_a[..., None])
                    + inpainted_rgb.astype(np.float32) * seam_a[..., None],
                    0,
                    255,
                ).astype(np.uint8)
                body_clean[..., 3] = np.clip(
                    np.maximum(body_clean[..., 3].astype(np.float32), seam_a * 175.0),
                    0,
                    255,
                ).astype(np.uint8)
        self._body_clean_rgba = body_clean

    def _articulate_hand_sprite(
        self,
        sprite: np.ndarray,
        local_grids: tuple[np.ndarray, np.ndarray, list[tuple[float, float, np.ndarray]]],
        finger_angles: list[float],
    ) -> np.ndarray:
        """Applies crisp per-finger knuckle rotation inside a small hand sprite (<0.4 ms CPU)."""
        if max((abs(a) for a in finger_angles), default=0.0) < 0.006:
            return sprite
        gx, gy, f_list = local_grids
        sx = gx.copy()
        sy = gy.copy()
        for ang, (kx_l, ky_l, w_f) in zip(finger_angles, f_list):
            if abs(ang) < 0.004:
                continue
            ca, sa = math.cos(-ang), math.sin(-ang)
            dx = gx - kx_l
            dy = gy - ky_l
            rx = kx_l + dx * ca - dy * sa
            ry = ky_l + dx * sa + dy * ca
            sx += w_f * (rx - gx)
            sy += w_f * (ry - gy)
        return cv2.remap(
            sprite,
            sx.astype(np.float32),
            sy.astype(np.float32),
            interpolation=cv2.INTER_LINEAR,
            borderMode=cv2.BORDER_CONSTANT,
            borderValue=(0, 0, 0, 0),
        )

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
        self._build_hand_layers()
        self._detect_drip_anchors()
        self._init_droplets()
        return True

    def notify_transcript(self, text: str, *, speaker: str = "NOVA", now_t: float | None = None) -> str | None:
        """Maps conversational Spanish phrases directly to human hand gestures & facial poise."""
        low = (text or "").strip().lower()
        if not low:
            return None
        cur_t = self._last_t if now_t is None else float(now_t)
        gesture: str | None = None
        dur = 2.8
        if any(k in low for k in ("pensar", "déjame", "dejame", "a ver", "veamos", "analiz", "inspir", "hmm", "reflexion")):
            gesture = "thinking_cheek"
            dur = 3.6
        elif any(k in low for k in ("hola", "buenos días", "buenos dias", "buenas tardes", "buenas noches", "qué tal", "que tal")):
            gesture = "greet_wave"
            dur = 2.8
        elif any(k in low for k in ("gracias", "genial", "excelente", "encanta", "claro", "perfecto", "feliz")):
            gesture = "heart_warm"
            dur = 2.6
        elif any(k in low for k in ("primero", "segundo", "mira", "fíjate", "fijate", "explico", "entonces", "observa")):
            gesture = "point_idea"
            dur = 2.8
        if gesture is not None:
            self._semantic_gesture = gesture
            self._semantic_gesture_until = max(self._semantic_gesture_until, cur_t + dur)
            if speaker == "Tú" and gesture == "thinking_cheek":
                self._next_gesture_t = cur_t + dur
        return gesture

    def _detect_drip_anchors(self) -> None:
        anchors: list[tuple[float, float]] = []
        alpha = self._base_rgba[: self.img_height, :, 3]
        blue = self._base_rgba[: self.img_height, :, 2]
        y_start = int(self.img_height * 0.74)
        for x in range(int(self.width * 0.12), int(self.width * 0.88), 3):
            col_a = alpha[y_start:, x]
            col_b = blue[y_start:, x]
            bright = np.where((col_a > 60) & (col_b > 85))[0]
            if bright.size > 0:
                y_tip = float(y_start + int(bright[-1]))
                anchors.append((float(x), y_tip))
        if not anchors:
            for frac in np.linspace(0.16, 0.84, 30):
                anchors.append((float(frac * self.width), float(self.img_height * 0.86)))
        self._drip_anchors = anchors

    def _init_droplets(self) -> None:
        self._droplets.clear()
        anchors = self._drip_anchors or [
            (float(f * self.width), float(self.img_height * 0.86)) for f in np.linspace(0.16, 0.84, 30)
        ]
        for _ in range(56):
            ax, ay = self._rng.choice(anchors)
            fall_span = max(24.0, float(self.height - ay))
            y0 = ay + self._rng.uniform(0.0, fall_span)
            self._droplets.append(
                _DropletParticle(
                    x=ax + self._rng.uniform(-1.5, 1.5),
                    y=y0,
                    start_y=max(float(self.img_height * 0.76), ay - 2.0),
                    vy=self._rng.uniform(22.0, 52.0),
                    gravity=self._rng.uniform(45.0, 95.0),
                    radius=self._rng.uniform(1.0, 2.0),
                    tail_len=self._rng.uniform(4.0, 12.0),
                    alpha_scale=self._rng.uniform(0.60, 1.0),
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
                    self._next_blink_t = t + 0.30
                else:
                    self._next_blink_t = t + self._rng.uniform(3.0, 5.6)
        elapsed = t - self._blink_start_t
        if 0.0 <= elapsed <= self._blink_duration:
            frac = elapsed / self._blink_duration
            if frac < 0.38:
                return math.sin((frac / 0.38) * (math.pi / 2.0))
            return math.cos(((frac - 0.38) / 0.62) * (math.pi / 2.0))
        return 0.0

    def _step_human_biomechanics(
        self,
        t: float,
        dt: float,
        *,
        state: str,
        speech_level: float,
        gaze_x: float,
        gaze_y: float,
        mood: str,
        force_head_tilt_deg: float | None = None,
        force_head_yaw_px: float | None = None,
        force_head_pitch_px: float | None = None,
        force_expression: tuple[float, float, float] | None = None,
        force_gesture: str | None = None,
    ) -> None:
        speaking = state == "speaking"
        thinking = state == "thinking"
        listening = state == "listening"
        muted = state == "muted"

        # 1. Voice-synced lip-sync + vowel visemes
        if speaking:
            syll = 0.50 + 0.32 * math.sin(t * 14.5) + 0.18 * math.sin(t * 23.0 + 0.8)
            tgt_speech = min(1.0, max(0.22, float(speech_level) * 1.2) * (0.50 + 0.60 * max(0.0, syll)))
            tgt_round = max(0.0, math.sin(t * 7.8 + 1.1)) * tgt_speech
        else:
            tgt_speech = 0.0
            tgt_round = 0.0
        rate_s = min(1.0, dt * (18.0 if tgt_speech > self._smooth_speech else 11.0))
        self._smooth_speech += (tgt_speech - self._smooth_speech) * rate_s
        self._viseme_round += (tgt_round - self._viseme_round) * min(1.0, dt * 10.0)

        # 2. Strict eyeball-only eye tracking + natural micro-saccades (zero brow/forehead drift)
        if force_gesture is not None:
            sem_g = force_gesture
        elif t < self._semantic_gesture_until and self._semantic_gesture:
            sem_g = self._semantic_gesture
        else:
            sem_g = ""

        is_thinking_pose = thinking or sem_g == "thinking_cheek"

        if t >= self._next_saccade_t:
            self._next_saccade_t = t + self._rng.uniform(1.6, 3.6)
            if is_thinking_pose:
                self._saccade_x = self._rng.choice([-0.40, 0.48])
                self._saccade_y = -0.35
            elif speaking:
                self._saccade_x = self._rng.uniform(-0.20, 0.20)
                self._saccade_y = self._rng.uniform(-0.10, 0.10)
            else:
                self._saccade_x = self._rng.uniform(-0.24, 0.24)
                self._saccade_y = self._rng.uniform(-0.12, 0.12)
        gaze_weight = 0.55 if speaking else 1.0
        tgt_gx = float(max(-1.0, min(1.0, gaze_x * gaze_weight + (self._saccade_x if abs(gaze_x) < 0.15 else 0.0))))
        tgt_gy = float(max(-1.0, min(1.0, gaze_y * gaze_weight + (self._saccade_y if abs(gaze_y) < 0.15 else 0.0))))
        self._smooth_gaze_x += (tgt_gx - self._smooth_gaze_x) * min(1.0, dt * 14.0)
        self._smooth_gaze_y += (tgt_gy - self._smooth_gaze_y) * min(1.0, dt * 14.0)

        # 3. Full 3-axis natural human head rotation (roll, yaw left/right, pitch up/down)
        if t >= self._next_head_pose_t and force_head_tilt_deg is None and force_head_yaw_px is None and force_head_pitch_px is None:
            self._next_head_pose_t = t + (self._rng.uniform(1.1, 2.2) if speaking else self._rng.uniform(2.3, 4.4))
            if muted:
                self._target_head_roll = 0.0
                self._target_head_yaw = 0.0
                self._target_head_nod = 1.6
            elif is_thinking_pose:
                self._target_head_roll = math.radians(-5.5)
                self._target_head_yaw = 3.2
                self._target_head_nod = -2.4
            elif speaking:
                self._target_head_roll = math.radians(self._rng.uniform(-6.5, 6.5))
                self._target_head_yaw = self._rng.uniform(-4.8, 4.8)
                self._target_head_nod = self._rng.uniform(-3.0, 3.2)
            elif listening:
                side = self._rng.choice([-1.0, 1.0])
                self._target_head_roll = math.radians(side * self._rng.uniform(3.5, 6.2))
                self._target_head_yaw = side * self._rng.uniform(2.0, 4.2)
                self._target_head_nod = self._rng.uniform(-1.4, 2.4)
            else:
                self._target_head_roll = math.radians(self._rng.uniform(-3.8, 3.8))
                self._target_head_yaw = self._rng.uniform(-3.2, 3.2)
                self._target_head_nod = self._rng.uniform(-1.5, 1.5)

        tgt_roll = math.radians(float(force_head_tilt_deg)) if force_head_tilt_deg is not None else self._target_head_roll
        prev_roll = self._head_roll
        k_head = 14.0 if speaking else 8.2
        c_head = 6.2 if speaking else 5.0
        roll_acc = k_head * (tgt_roll - self._head_roll) - c_head * self._head_roll_vel
        self._head_roll_vel += roll_acc * dt
        self._head_roll += self._head_roll_vel * dt

        speak_nod = (math.sin(t * 5.2) * 1.5 * self._smooth_speech) if (speaking and force_head_pitch_px is None) else 0.0
        tgt_nod = float(force_head_pitch_px) if force_head_pitch_px is not None else (self._target_head_nod + speak_nod)
        prev_nod = self._head_nod
        nod_acc = 13.0 * (tgt_nod - self._head_nod) - 6.0 * self._head_nod_vel
        self._head_nod_vel += nod_acc * dt
        self._head_nod += self._head_nod_vel * dt
        nod_vel = (self._head_nod - prev_nod) / max(dt, 1e-3)

        speak_yaw = (math.sin(t * 1.7) * 1.3 * self._smooth_speech) if (speaking and force_head_yaw_px is None) else 0.0
        tgt_yaw = float(force_head_yaw_px) if force_head_yaw_px is not None else (self._target_head_yaw + speak_yaw)
        prev_yaw = self._head_yaw
        yaw_acc = 12.0 * (tgt_yaw - self._head_yaw) - 5.6 * self._head_yaw_vel
        self._head_yaw_vel += yaw_acc * dt
        self._head_yaw += self._head_yaw_vel * dt
        yaw_vel = (self._head_yaw - prev_yaw) / max(dt, 1e-3)

        # 4. 2nd-order spring-pendulum hair physics reacting strictly to head tilt, turn & nod velocity
        roll_vel = (self._head_roll - prev_roll) / max(dt, 1e-3)
        hair_eq = -self._head_roll * 0.72 - roll_vel * 0.22 - (self._head_yaw * 0.012 + yaw_vel * 0.008)
        hair_acc = 22.0 * (hair_eq - self._hair_swing) - 5.2 * self._hair_swing_vel
        self._hair_swing_vel += hair_acc * dt
        self._hair_swing += self._hair_swing_vel * dt

        hair_b_eq = -nod_vel * 0.14
        hair_b_acc = 26.0 * (hair_b_eq - self._hair_bounce) - 6.0 * self._hair_bounce_vel
        self._hair_bounce_vel += hair_b_acc * dt
        self._hair_bounce += self._hair_bounce_vel * dt

        # 5. Expressive eyebrows & smile (never triggered by cursor gaze!)
        if force_expression is not None:
            self._brow_l = float(force_expression[0])
            self._brow_r = float(force_expression[1])
            self._smile = float(force_expression[2])
        else:
            if t >= self._next_expr_t:
                self._next_expr_t = t + (self._rng.uniform(1.2, 2.4) if speaking else self._rng.uniform(2.5, 4.8))
                m_low = (mood or "").lower()
                if muted:
                    self._expr_target_bl, self._expr_target_br, self._expr_target_smile = -0.2, -0.2, 0.0
                elif is_thinking_pose:
                    self._expr_target_bl, self._expr_target_br, self._expr_target_smile = -0.15, 0.90, 0.08
                elif sem_g in ("greet_wave", "heart_warm"):
                    self._expr_target_bl, self._expr_target_br, self._expr_target_smile = 0.55, 0.65, 0.85
                elif listening:
                    self._expr_target_bl, self._expr_target_br, self._expr_target_smile = 0.42, 0.56, 0.55
                elif speaking:
                    asym = self._rng.uniform(-0.35, 0.45)
                    base_b = 0.35 + 0.55 * self._smooth_speech
                    self._expr_target_bl = max(-0.4, min(1.0, base_b - asym * 0.4))
                    self._expr_target_br = max(-0.4, min(1.0, base_b + asym))
                    self._expr_target_smile = (
                        0.78
                        if any(k in m_low for k in ("alegre", "divert", "cariñ"))
                        else self._rng.uniform(0.35, 0.72)
                    )
                else:
                    self._expr_target_bl = self._rng.uniform(-0.1, 0.30)
                    self._expr_target_br = self._expr_target_bl + self._rng.uniform(-0.15, 0.25)
                    self._expr_target_smile = self._rng.uniform(0.15, 0.48)

            exp_rate = min(1.0, dt * 6.5)
            self._brow_l += (self._expr_target_bl - self._brow_l) * exp_rate
            self._brow_r += (self._expr_target_br - self._brow_r) * exp_rate
            self._smile += (self._expr_target_smile - self._smile) * exp_rate

        # 6. Semantic conversational hand & 5-finger kinematics
        if force_gesture is not None:
            self._gesture_mode = force_gesture
        elif sem_g:
            self._gesture_mode = sem_g
        elif thinking:
            self._gesture_mode = "thinking_cheek"
        elif t >= self._next_gesture_t:
            self._next_gesture_t = t + (self._rng.uniform(1.4, 2.5) if speaking else self._rng.uniform(3.2, 5.2))
            if speaking:
                self._gesture_mode = self._rng.choice([
                    "explain_open",
                    "emphasize_right",
                    "emphasize_left",
                    "point_idea",
                    "heart_warm",
                ])
            elif listening:
                self._gesture_mode = "welcome_poise"
            else:
                self._gesture_mode = "idle_rest"
        elif not speaking and not listening and not is_thinking_pose and self._gesture_mode != "idle_rest":
            self._gesture_mode = "idle_rest"

        self._gesture_phase += dt * (3.2 + 1.8 * self._smooth_speech if speaking else 1.4)
        self._finger_wave += dt * (4.8 + 2.5 * self._smooth_speech if speaking else 1.5)
        gp = self._gesture_phase
        fw = self._finger_wave
        sp = max(0.45, self._smooth_speech) if speaking else 0.35

        # Defaults (resting holographic palms at bottom sides)
        lx0, ly0 = self.left_hand
        rx0, ry0 = self.right_hand
        tgt_lh_px, tgt_lh_py, tgt_lh_sc, tgt_lh_ang, tgt_lh_det = lx0, ly0, 1.0, 0.0, 0.0
        tgt_rh_px, tgt_rh_py, tgt_rh_sc, tgt_rh_ang, tgt_rh_det = rx0, ry0, 1.0, 0.0, 0.0
        tgt_lf = [0.03 * math.sin(fw + i * 0.6) for i in range(5)]
        tgt_rf = [0.03 * math.cos(fw + i * 0.6) for i in range(5)]

        mode = self._gesture_mode
        if muted:
            tgt_lh_det, tgt_rh_det = 0.0, 0.0
            tgt_lf = [0.0] * 5
            tgt_rf = [0.0] * 5
        elif mode == "thinking_cheek":
            # Right hand rises gracefully & curves fingers onto her right cheek/jawline ("déjame pensar")
            tgt_rh_px = 0.620 + 0.004 * math.sin(gp * 0.6)
            tgt_rh_py = 0.342 + 0.004 * math.cos(gp * 0.6)
            tgt_rh_sc = 0.62
            tgt_rh_ang = math.radians(86.0 + 3.0 * math.sin(gp * 0.5))
            tgt_rh_det = 1.0
            # Left hand stays calm with slight chest lift
            tgt_lh_px = 0.205 + 0.006 * math.sin(gp * 0.5)
            tgt_lh_py = 0.672 + 0.006 * math.cos(gp * 0.5)
            tgt_lh_sc = 0.95
            tgt_lh_ang = math.radians(-9.0)
            tgt_lh_det = 0.48
            # Natural softly curled thinking fingers resting gently on her cheek & chin
            tgt_rf = [0.16, 0.12, 0.22, 0.24, 0.19]
            tgt_lf = [0.05 * math.sin(fw + i * 0.5) for i in range(5)]
        elif mode == "greet_wave":
            # Warm welcoming hand raise & smooth side-to-side wave
            wave = math.sin(gp * 2.2)
            tgt_rh_px = 0.758 + 0.020 * wave
            tgt_rh_py = 0.485 + 0.008 * abs(wave)
            tgt_rh_sc = 0.78
            tgt_rh_ang = math.radians(32.0 + 14.0 * wave)
            tgt_rh_det = 1.0
            tgt_lh_px = 0.188
            tgt_lh_py = 0.692
            tgt_lh_sc = 0.97
            tgt_lh_ang = math.radians(-7.0)
            tgt_lh_det = 0.40
            tgt_rf = [-0.12 * abs(wave), 0.10 * wave, 0.08 * wave, -0.06 * wave, -0.10 * wave]
            tgt_lf = [0.06 * math.sin(fw + i * 0.6) for i in range(5)]
        elif mode == "heart_warm":
            # Both palms glide smoothly inward/upward toward chest core
            pulse = 0.5 + 0.5 * math.sin(gp * 1.1)
            tgt_lh_px = 0.305 + 0.015 * pulse
            tgt_lh_py = 0.605 - 0.018 * sp
            tgt_lh_sc = 0.86
            tgt_lh_ang = math.radians(-22.0 - 5.0 * pulse)
            tgt_lh_det = 0.95
            tgt_rh_px = 0.695 - 0.015 * pulse
            tgt_rh_py = 0.605 - 0.018 * sp
            tgt_rh_sc = 0.86
            tgt_rh_ang = math.radians(22.0 + 5.0 * pulse)
            tgt_rh_det = 0.95
            tgt_lf = [-0.06 + 0.08 * math.sin(fw + i * 0.45) for i in range(5)]
            tgt_rf = [0.06 - 0.08 * math.sin(fw + i * 0.45) for i in range(5)]
        elif mode == "point_idea":
            # Right hand raised high to emphasize an idea with articulated pointing fingers
            bob = math.sin(gp * 1.3)
            tgt_rh_px = 0.725 + 0.015 * bob
            tgt_rh_py = 0.505 - 0.025 * sp * abs(bob)
            tgt_rh_sc = 0.82
            tgt_rh_ang = math.radians(32.0 + 8.0 * bob)
            tgt_rh_det = 1.0
            tgt_lh_px = 0.210 + 0.012 * math.cos(gp)
            tgt_lh_py = 0.655 - 0.018 * sp
            tgt_lh_sc = 0.94
            tgt_lh_ang = math.radians(-10.0)
            tgt_lh_det = 0.65
            # Index + thumb extend clearly while middle/ring/pinky curl expressively
            tgt_rf = [-0.14, 0.08 + 0.07 * bob, 0.16, 0.19, 0.16]
            tgt_lf = [0.10 * math.sin(fw + i * 0.7) for i in range(5)]
        elif mode == "emphasize_right":
            beat = math.sin(gp * 1.2)
            tgt_rh_px = 0.765 - 0.020 * sp * abs(beat)
            tgt_rh_py = 0.560 - 0.032 * sp * (0.5 + 0.5 * beat)
            tgt_rh_sc = 0.88
            tgt_rh_ang = math.radians(18.0 * sp + 7.0 * beat)
            tgt_rh_det = 0.92
            tgt_lh_px = lx0 + 0.022
            tgt_lh_py = ly0 - 0.024
            tgt_lh_sc = 0.98
            tgt_lh_ang = math.radians(-6.0)
            tgt_lh_det = 0.35
            tgt_rf = [0.15 * sp * math.sin(fw + i * 0.65) for i in range(5)]
            tgt_lf = [0.09 * sp * math.cos(fw + i * 0.55) for i in range(5)]
        elif mode == "emphasize_left":
            beat = math.sin(gp * 1.2)
            tgt_lh_px = 0.235 + 0.020 * sp * abs(beat)
            tgt_lh_py = 0.560 - 0.032 * sp * (0.5 + 0.5 * beat)
            tgt_lh_sc = 0.88
            tgt_lh_ang = math.radians(-18.0 * sp - 7.0 * beat)
            tgt_lh_det = 0.92
            tgt_rh_px = rx0 - 0.022
            tgt_rh_py = ry0 - 0.024
            tgt_rh_sc = 0.98
            tgt_rh_ang = math.radians(6.0)
            tgt_rh_det = 0.35
            tgt_lf = [-0.15 * sp * math.sin(fw + i * 0.65) for i in range(5)]
            tgt_rf = [-0.09 * sp * math.cos(fw + i * 0.55) for i in range(5)]
        elif mode == "explain_open" or speaking:
            sway_l = math.sin(gp * 0.95)
            sway_r = math.cos(gp * 0.88 + 0.4)
            tgt_lh_px = lx0 + 0.055 + 0.028 * sp * sway_l
            tgt_lh_py = ly0 - 0.068 - 0.035 * sp * (0.5 + 0.5 * sway_l)
            tgt_lh_sc = 0.93
            tgt_lh_ang = math.radians(-12.0 - 9.0 * sp * sway_l)
            tgt_lh_det = 0.85
            tgt_rh_px = rx0 - 0.055 - 0.028 * sp * sway_r
            tgt_rh_py = ry0 - 0.068 - 0.035 * sp * (0.5 + 0.5 * sway_r)
            tgt_rh_sc = 0.93
            tgt_rh_ang = math.radians(12.0 + 9.0 * sp * sway_r)
            tgt_rh_det = 0.85
            tgt_lf = [-0.14 * sp * math.sin(fw + i * 0.62) for i in range(5)]
            tgt_rf = [0.14 * sp * math.cos(fw + i * 0.62) for i in range(5)]
        elif mode == "welcome_poise" or listening:
            tgt_lh_px = lx0 + 0.020
            tgt_lh_py = ly0 - 0.024 + 0.008 * math.sin(gp)
            tgt_lh_sc = 0.97
            tgt_lh_ang = math.radians(-5.0)
            tgt_lh_det = 0.42
            tgt_rh_px = rx0 - 0.020
            tgt_rh_py = ry0 - 0.024 + 0.008 * math.cos(gp)
            tgt_rh_sc = 0.97
            tgt_rh_ang = math.radians(5.0)
            tgt_rh_det = 0.42
            tgt_lf = [0.06 * math.sin(fw + i * 0.55) for i in range(5)]
            tgt_rf = [-0.06 * math.cos(fw + i * 0.55) for i in range(5)]
        else:  # idle_rest
            tgt_lh_px = lx0 + 0.004 * math.sin(gp * 0.6)
            tgt_lh_py = ly0 + 0.006 * math.sin(gp * 0.7)
            tgt_lh_sc = 1.0
            tgt_lh_ang = math.radians(2.0 * math.sin(gp * 0.5))
            tgt_lh_det = 0.0
            tgt_rh_px = rx0 - 0.004 * math.cos(gp * 0.6)
            tgt_rh_py = ry0 + 0.006 * math.cos(gp * 0.7)
            tgt_rh_sc = 1.0
            tgt_rh_ang = math.radians(-2.0 * math.cos(gp * 0.5))
            tgt_rh_det = 0.0
            tgt_lf = [0.05 * math.sin(fw * 0.6 + i * 0.5) for i in range(5)]
            tgt_rf = [-0.05 * math.cos(fw * 0.6 + i * 0.5) for i in range(5)]

        h_rate = min(1.0, dt * (7.2 if (speaking or is_thinking_pose or sem_g) else 4.2))
        self._lh_pos_x += (tgt_lh_px - self._lh_pos_x) * h_rate
        self._lh_pos_y += (tgt_lh_py - self._lh_pos_y) * h_rate
        self._lh_scale += (tgt_lh_sc - self._lh_scale) * h_rate
        self._lh_angle += (tgt_lh_ang - self._lh_angle) * h_rate
        self._lh_detach += (tgt_lh_det - self._lh_detach) * h_rate

        self._rh_pos_x += (tgt_rh_px - self._rh_pos_x) * h_rate
        self._rh_pos_y += (tgt_rh_py - self._rh_pos_y) * h_rate
        self._rh_scale += (tgt_rh_sc - self._rh_scale) * h_rate
        self._rh_angle += (tgt_rh_ang - self._rh_angle) * h_rate
        self._rh_detach += (tgt_rh_det - self._rh_detach) * h_rate

        # Maintain backward-compatible lift/shift scalars in pixel units
        self._lh_lift = (self._lh_pos_y - ly0) * self.img_height
        self._rh_lift = (self._rh_pos_y - ry0) * self.img_height
        self._lh_shift_x = (self._lh_pos_x - lx0) * self.width
        self._rh_shift_x = (self._rh_pos_x - rx0) * self.width

        f_rate = min(1.0, dt * 11.0)
        for i in range(5):
            self._lh_fingers[i] += (tgt_lf[i] - self._lh_fingers[i]) * f_rate
            self._rh_fingers[i] += (tgt_rf[i] - self._rh_fingers[i]) * f_rate

    def _draw_holographic_tether(
        self,
        canvas: np.ndarray,
        elbow_px: tuple[float, float],
        wrist_px: tuple[float, float],
        strength: float,
    ) -> None:
        """Draws a subtle soft cyan forearm aura bridging elbow cuff to lifted wrist (tight ROI)."""
        if strength <= 0.10:
            return
        ex, ey = elbow_px
        wx, wy = wrist_px
        dist = math.hypot(wx - ex, wy - ey)
        if dist < 16.0:
            return
        ctrl = ((ex + wx) * 0.5 + (ex - wx) * 0.10, max(ey, wy) * 0.94)
        bx0 = max(0, int(math.floor(min(ex, wx, ctrl[0])) - 16))
        bx1 = min(self.width, int(math.ceil(max(ex, wx, ctrl[0])) + 16))
        by0 = max(0, int(math.floor(min(ey, wy, ctrl[1])) - 16))
        by1 = min(self.height, int(math.ceil(max(ey, wy, ctrl[1])) + 16))
        bw, bh = bx1 - bx0, by1 - by0
        if bw <= 4 or bh <= 4:
            return
        overlay = np.zeros((bh, bw, 4), dtype=np.uint8)
        pts: list[tuple[int, int]] = []
        for s in np.linspace(0.06, 0.92, 12):
            u = float(s)
            iu = 1.0 - u
            px = iu * iu * ex + 2.0 * iu * u * ctrl[0] + u * u * wx - bx0
            py = iu * iu * ey + 2.0 * iu * u * ctrl[1] + u * u * wy - by0
            pts.append((int(round(px)), int(round(py))))
        arr = np.array(pts, dtype=np.int32).reshape((-1, 1, 2))
        # Subtle translucent cyan energy shimmer (soft glow, never a sharp white laser beam)
        cv2.polylines(overlay, [arr], False, (55, 195, 255, int(44 * strength)), thickness=12, lineType=cv2.LINE_AA)
        cv2.polylines(overlay, [arr], False, (95, 225, 255, int(68 * strength)), thickness=5, lineType=cv2.LINE_AA)
        overlay = cv2.GaussianBlur(overlay, (9, 9), 2.8)
        roi = canvas[by0:by1, bx0:bx1]
        oa = overlay[..., 3:4].astype(np.float32) / 255.0
        ca = roi[..., 3:4].astype(np.float32) / 255.0
        out_rgb = roi[..., :3].astype(np.float32) * (1.0 - oa * 0.45) + overlay[..., :3].astype(np.float32) * oa
        out_a = np.clip(ca + oa * (1.0 - ca), 0.0, 1.0)
        roi[..., :3] = np.clip(out_rgb, 0.0, 255.0).astype(np.uint8)
        roi[..., 3] = np.clip(out_a[..., 0] * 255.0, 0.0, 255.0).astype(np.uint8)

    def _composite_hand_sprite(
        self,
        canvas: np.ndarray,
        sprite: np.ndarray,
        bbox: tuple[int, int, int, int],
        rest_hand_norm: tuple[float, float],
        cur_pos_norm: tuple[float, float],
        scale: float,
        angle_rad: float,
        breath_lift: float,
    ) -> None:
        """Affine-transforms one articulated hand sprite inside a tight ROI (<1 ms CPU)."""
        x0, y0, x1, y1 = bbox
        sh, sw = sprite.shape[:2]
        cx_loc = rest_hand_norm[0] * self.width - x0
        cy_loc = rest_hand_norm[1] * self.img_height - y0

        tgt_x = cur_pos_norm[0] * self.width
        tgt_y = cur_pos_norm[1] * self.img_height - breath_lift * 0.35

        m = cv2.getRotationMatrix2D((cx_loc, cy_loc), math.degrees(angle_rad), scale)
        m[0, 2] += tgt_x - cx_loc
        m[1, 2] += tgt_y - cy_loc

        # Exact tight canvas ROI from the 4 transformed corners of the sprite
        corners = np.array([[0.0, 0.0, 1.0], [sw, 0.0, 1.0], [sw, sh, 1.0], [0.0, sh, 1.0]], dtype=np.float32)
        tc = corners @ m.T
        bx0 = max(0, int(math.floor(float(tc[:, 0].min()))) - 2)
        bx1 = min(self.width, int(math.ceil(float(tc[:, 0].max()))) + 2)
        by0 = max(0, int(math.floor(float(tc[:, 1].min()))) - 2)
        by1 = min(self.height, int(math.ceil(float(tc[:, 1].max()))) + 2)
        bw, bh = bx1 - bx0, by1 - by0
        if bw <= 2 or bh <= 2:
            return

        m_local = m.copy()
        m_local[0, 2] -= bx0
        m_local[1, 2] -= by0

        placed = cv2.warpAffine(
            sprite,
            m_local,
            (bw, bh),
            flags=cv2.INTER_LINEAR,
            borderMode=cv2.BORDER_CONSTANT,
            borderValue=(0, 0, 0, 0),
        )
        roi = canvas[by0:by1, bx0:bx1]
        sa = placed[..., 3:4].astype(np.float32) / 255.0
        ca = roi[..., 3:4].astype(np.float32) / 255.0
        inv_sa = 1.0 - sa
        out_a = sa + ca * inv_sa
        out_rgb = placed[..., :3].astype(np.float32) * sa + roi[..., :3].astype(np.float32) * ca * inv_sa
        safe_a = np.maximum(out_a, 1e-4)
        roi[..., :3] = np.clip(out_rgb / safe_a, 0.0, 255.0).astype(np.uint8)
        roi[..., 3] = np.clip(out_a[..., 0] * 255.0, 0.0, 255.0).astype(np.uint8)

    def render_frame(
        self,
        t: float,
        *,
        state: str = "idle",
        speech_level: float = 0.0,
        gaze_x: float = 0.0,
        gaze_y: float = 0.0,
        mood: str = "natural_expresiva",
        force_blink: float | None = None,
        force_head_tilt_deg: float | None = None,
        force_head_yaw_px: float | None = None,
        force_head_pitch_px: float | None = None,
        force_expression: tuple[float, float, float] | None = None,
        force_gesture: str | None = None,
    ) -> np.ndarray:
        """
        Renders one crisp RGBA uint8 frame `(H, W, 4)` of the articulated living hologram.
        """
        dt = max(0.008, min(0.08, t - self._last_t)) if self._last_t > 0.0 else 0.033
        self._last_t = t

        if not self.has_image:
            return self._base_rgba.copy()

        speaking = state == "speaking"
        thinking = state == "thinking" or (force_gesture == "thinking_cheek")
        muted = state == "muted"

        self._step_human_biomechanics(
            t,
            dt,
            state=state,
            speech_level=speech_level,
            gaze_x=gaze_x,
            gaze_y=gaze_y,
            mood=mood,
            force_head_tilt_deg=force_head_tilt_deg,
            force_head_yaw_px=force_head_yaw_px,
            force_head_pitch_px=force_head_pitch_px,
            force_expression=force_expression,
            force_gesture=force_gesture,
        )
        blink = float(force_blink) if force_blink is not None else self._compute_blink(t)

        # Asymmetric realistic breathing cycle (~4.2 s)
        breath_cycle = (t % 4.2) / 4.2
        if breath_cycle < 0.42:
            breath = math.sin((breath_cycle / 0.42) * (math.pi / 2.0))
        else:
            breath = math.cos(((breath_cycle - 0.42) / 0.58) * (math.pi / 2.0))
        breath_lift = breath * (2.4 if not muted else 0.8)

        src_x = self._base_x.copy()
        src_y = self._base_y.copy()

        # 1. Solid torso breathing
        chest_cx = self.chest_core[0] * self.width
        chest_cy = self.chest_core[1] * self.img_height
        b_scale = 0.014 * breath
        src_x -= self._w_torso_breath * ((self._base_x - chest_cx) * b_scale)
        src_y += self._w_torso_breath * (breath_lift - (self._base_y - chest_cy) * (b_scale * 0.5))

        # 2. Gentle shoulder sway at sides
        sway_l = math.sin(self._gesture_phase * 0.6) * (0.8 if speaking else 0.35)
        sway_r = math.cos(self._gesture_phase * 0.6) * (0.8 if speaking else 0.35)
        src_y += self._w_left_arm_rigid * (breath_lift * 0.55 - sway_l)
        src_y += self._w_right_arm_rigid * (breath_lift * 0.55 - sway_r)

        # 3. Rigid articulated HEAD rotation + cohesive 3D face plane turn/pitch around neck pivot
        np_x = self.neck_pivot[0] * self.width
        np_y = self.neck_pivot[1] * self.img_height
        cos_h, sin_h = math.cos(-self._head_roll), math.sin(-self._head_roll)
        dhx = self._base_x - np_x
        dhy = self._base_y - np_y
        head_rx = np_x + dhx * cos_h - dhy * sin_h
        head_ry = np_y + dhx * sin_h + dhy * cos_h - (self._head_nod - breath_lift * 0.75)

        src_x += self._w_head_rigid * (head_rx - self._base_x)
        src_y += self._w_head_rigid * (head_ry - self._base_y)
        src_x -= self._w_face_plane * self._head_yaw
        src_y -= self._w_face_plane * (self._head_nod * 0.25)

        # 4. Real spring-pendulum hair lag reacting to head movement
        hair_root_y = 0.21 * self.img_height
        hair_lever_y = np.maximum(0.0, self._base_y - hair_root_y)
        src_x -= self._w_hair_pendulum * (self._hair_swing * hair_lever_y * 0.55)
        src_y -= self._w_hair_pendulum * (self._hair_bounce * 3.5)

        # 5. Expressive Facial Rig: cursor gaze moves ONLY eyeballs inside sclera aperture!
        src_y += self._w_brow_l * (self._brow_l * 3.0)
        src_y += self._w_brow_r * (self._brow_r * 3.0)
        src_x -= self._w_sclera * (self._smooth_gaze_x * 3.1)
        src_y -= self._w_sclera * (self._smooth_gaze_y * 1.15)
        if blink > 0.01:
            src_y -= self._w_blink * (blink * 4.0)

        src_y += self._w_cheeks * (self._smile * 1.4)
        src_y += self._w_mouth_corners * (self._smile * 1.9)
        mx_px_base = self.mouth_center[0] * self.width
        src_x -= self._w_mouth_width * ((self._base_x - mx_px_base) * (self._smile * 0.032 - self._viseme_round * 0.055))

        mouth_open = self._smooth_speech
        if mouth_open > 0.01:
            src_y -= self._w_jaw * (mouth_open * 3.8)
            src_y += self._w_upper_lip * (mouth_open * 0.55)

        src_clean_src = self._body_clean_rgba if (self._lh_detach > 0.15 or self._rh_detach > 0.15) else self._base_rgba
        warped = cv2.remap(
            src_clean_src,
            src_x.astype(np.float32),
            src_y.astype(np.float32),
            interpolation=cv2.INTER_LINEAR,
            borderMode=cv2.BORDER_CONSTANT,
            borderValue=(0, 0, 0, 0),
        )

        # 6. Fade resting hand pixels cleanly behind wrist cuff when articulating independent hands
        lh_active = (
            self._lh_detach > 0.02
            or max((abs(a) for a in self._lh_fingers), default=0.0) > 0.015
            or abs(self._lh_angle) > 0.015
        )
        rh_active = (
            self._rh_detach > 0.02
            or max((abs(a) for a in self._rh_fingers), default=0.0) > 0.015
            or abs(self._rh_angle) > 0.015
        )
        if lh_active and self._lh_detach <= 0.15:
            sy_l, sx_l = self._lx_fade_roi
            sub_a = warped[sy_l, sx_l, 3].astype(np.float32)
            warped[sy_l, sx_l, 3] = np.clip(sub_a * (1.0 - self._w_left_body_fade[sy_l, sx_l]), 0, 255).round().astype(np.uint8)
        if rh_active and self._rh_detach <= 0.15:
            sy_r, sx_r = self._rx_fade_roi
            sub_a = warped[sy_r, sx_r, 3].astype(np.float32)
            warped[sy_r, sx_r, 3] = np.clip(sub_a * (1.0 - self._w_right_body_fade[sy_r, sx_r]), 0, 255).round().astype(np.uint8)

        if lh_active and self._left_hand_sprite is not None and self._lf_local_grids is not None:
            l_art = self._articulate_hand_sprite(self._left_hand_sprite, self._lf_local_grids, self._lh_fingers)
            self._draw_holographic_tether(
                warped,
                (self.left_wrist_pivot[0] * self.width, self.left_wrist_pivot[1] * self.img_height - breath_lift * 0.4),
                (self._lh_pos_x * self.width, self._lh_pos_y * self.img_height - breath_lift * 0.35),
                min(1.0, self._lh_detach * 1.15),
            )
            self._composite_hand_sprite(
                warped,
                l_art,
                self._left_hand_bbox,
                self.left_hand,
                (self._lh_pos_x, self._lh_pos_y),
                self._lh_scale,
                self._lh_angle,
                breath_lift,
            )

        if rh_active and self._right_hand_sprite is not None and self._rf_local_grids is not None:
            r_art = self._articulate_hand_sprite(self._right_hand_sprite, self._rf_local_grids, self._rh_fingers)
            self._draw_holographic_tether(
                warped,
                (self.right_wrist_pivot[0] * self.width, self.right_wrist_pivot[1] * self.img_height - breath_lift * 0.4),
                (self._rh_pos_x * self.width, self._rh_pos_y * self.img_height - breath_lift * 0.35),
                min(1.0, self._rh_detach * 1.15),
            )
            self._composite_hand_sprite(
                warped,
                r_art,
                self._right_hand_bbox,
                self.right_hand,
                (self._rh_pos_x, self._rh_pos_y),
                self._rh_scale,
                self._rh_angle,
                breath_lift,
            )

        def _head_pt(nx: float, ny: float) -> tuple[float, float]:
            px0 = nx * self.width
            py0 = ny * self.img_height
            vx = px0 - np_x
            vy = py0 - np_y
            ch_f, sh_f = math.cos(self._head_roll), math.sin(self._head_roll)
            x_out = np_x + vx * ch_f - vy * sh_f + self._head_yaw
            y_out = np_y + vx * sh_f + vy * ch_f + self._head_nod * 1.25 - breath_lift * 0.75
            return x_out, y_out

        # 7. Photographic mouth interior + teeth edge highlight synced to speech
        if mouth_open > 0.08:
            mx_c, my_c = _head_pt(self.mouth_center[0], self.mouth_center[1])
            mx_px = int(round(mx_c))
            my_px = int(round(my_c + mouth_open * 1.1))
            width_factor = max(0.82, 1.0 - self._viseme_round * 0.15)
            rx_px = max(4, int(round(self.width * (0.021 + 0.005 * mouth_open) * width_factor)))
            ry_px = max(1, int(round(mouth_open * 2.7)))
            y0, y1 = max(0, my_px - ry_px - 2), min(self.height, my_px + ry_px + 2)
            x0, x1 = max(0, mx_px - rx_px - 2), min(self.width, mx_px + rx_px + 2)
            if y1 > y0 and x1 > x0:
                sub_y, sub_x = np.mgrid[y0:y1, x0:x1].astype(np.float32)
                ell = ((sub_x - mx_px) / max(1.0, float(rx_px))) ** 2 + ((sub_y - my_px) / max(1.0, float(ry_px))) ** 2
                cav_mask = np.clip(1.0 - ell, 0.0, 1.0) ** 0.85
                cav_blend = (cav_mask * min(0.82, mouth_open * 0.88))[..., None]
                roi = warped[y0:y1, x0:x1, :3].astype(np.float32)
                dark_interior = np.array([12.0, 30.0, 62.0], dtype=np.float32)
                blended = roi * (1.0 - cav_blend) + dark_interior * cav_blend
                if mouth_open > 0.35 and ry_px >= 2:
                    teeth_band = (
                        cav_mask
                        * np.clip(1.0 - np.abs(sub_y - (my_px - ry_px * 0.42)) / 1.4, 0.0, 1.0)
                        * min(0.38, (mouth_open - 0.30) * 0.55)
                    )[..., None]
                    teeth_col = np.array([165.0, 228.0, 255.0], dtype=np.float32)
                    blended = blended * (1.0 - teeth_band) + teeth_col * teeth_band
                warped[y0:y1, x0:x1, :3] = np.clip(blended, 0, 255).astype(np.uint8)

        # 7. Crisp closed-eyelid shader following rigid head rotation
        if blink > 0.25:
            lid_blend = min(0.90, (blink - 0.20) * 1.08)
            roll_deg = math.degrees(self._head_roll)
            for ex_n, ey_n in (self.left_eye, self.right_eye):
                cx_f, cy_f = _head_pt(ex_n, ey_n)
                cx_i, cy_i = int(round(cx_f)), int(round(cy_f + 0.8))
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
                    roll_deg,
                    15,
                    165,
                    (18, 58, 108, int(warped[sy_c, sx_c, 3])),
                    1,
                    cv2.LINE_AA,
                )

        # 8. Gentle chest triangle core glow
        rgb_f = warped[..., :3].astype(np.float32)
        if muted:
            rgb_f *= 0.72
        cx_c = int(round(self.chest_core[0] * self.width))
        cy_c = int(round(self.chest_core[1] * self.img_height - breath_lift))
        core_r = int(round(self.width * (0.068 + 0.022 * mouth_open)))
        cy0, cy1 = max(0, cy_c - core_r), min(self.height, cy_c + core_r)
        cx0, cx1 = max(0, cx_c - core_r), min(self.width, cx_c + core_r)
        if cy1 > cy0 and cx1 > cx0:
            gy, gx = np.mgrid[cy0:cy1, cx0:cx1].astype(np.float32)
            dist2 = ((gx - cx_c) ** 2 + (gy - cy_c) ** 2) / max(1.0, float(core_r * core_r))
            pulse_strength = (
                (0.24 + 0.42 * mouth_open)
                if speaking
                else ((0.20 + 0.12 * math.sin(t * 3.8)) if thinking else (0.10 + 0.06 * breath))
            )
            if muted:
                pulse_strength *= 0.25
            glow_w = np.clip(1.0 - dist2, 0.0, 1.0) ** 2.2 * pulse_strength
            tint = np.array([145.0, 235.0, 255.0], dtype=np.float32) if not thinking else np.array([175.0, 195.0, 255.0], dtype=np.float32)
            rgb_f[cy0:cy1, cx0:cx1] += glow_w[..., None] * tint
        warped[..., :3] = np.clip(rgb_f, 0.0, 255.0).astype(np.uint8)

        # 9. Gravity-driven falling droplets ONLY at the bottom edges
        self._step_and_draw_droplets(warped, dt, state=state)
        return warped

    def _step_and_draw_droplets(self, rgba: np.ndarray, dt: float, *, state: str) -> None:
        h, w = rgba.shape[:2]
        anchors = self._drip_anchors
        muted_scale = 0.45 if state == "muted" else 1.0

        for dp in self._droplets:
            dp.vy += dp.gravity * dt
            dp.y += dp.vy * dt
            if dp.y - dp.tail_len > h + 3:
                if anchors:
                    ax, ay = self._rng.choice(anchors)
                    dp.x = ax + self._rng.uniform(-1.5, 1.5)
                    dp.start_y = max(float(self.img_height * 0.76), ay - 2.0)
                    dp.y = dp.start_y
                else:
                    dp.y = float(self.img_height * 0.84)
                dp.vy = self._rng.uniform(22.0, 50.0)
                dp.gravity = self._rng.uniform(45.0, 95.0)
                dp.tail_len = self._rng.uniform(4.0, 12.0)

            fall_total = max(20.0, float(h - dp.start_y))
            prog = max(0.0, min(1.0, (dp.y - dp.start_y) / fall_total))
            fade = math.sin(min(1.0, prog * 4.0) * (math.pi / 2.0)) * ((1.0 - prog) ** 1.15)
            alpha_f = max(0.0, min(1.0, fade * dp.alpha_scale * muted_scale))
            if alpha_f < 0.04:
                continue

            x_i = int(round(dp.x))
            y_tip = int(round(dp.y))
            y_top = int(round(dp.y - dp.tail_len))
            if x_i < 1 or x_i >= w - 1:
                continue

            ys = max(0, y_top)
            ye = min(h - 1, y_tip)
            if ye > ys:
                seg_len = max(1, ye - ys)
                for yy in range(ys, ye + 1):
                    u = (yy - ys) / float(seg_len)
                    a_u8 = int(min(255, alpha_f * (0.12 + 0.78 * (u ** 1.8)) * 255))
                    if a_u8 > rgba[yy, x_i, 3]:
                        rgba[yy, x_i, 0] = max(int(rgba[yy, x_i, 0]), int(95 + 135 * (u ** 2.0)))
                        rgba[yy, x_i, 1] = max(int(rgba[yy, x_i, 1]), int(210 + 45 * u))
                        rgba[yy, x_i, 2] = 255
                        rgba[yy, x_i, 3] = min(255, max(int(rgba[yy, x_i, 3]), a_u8))

            if 1 <= y_tip < h - 1:
                bead_a = int(min(255, alpha_f * 245))
                rad = 1 if dp.radius < 1.55 else 2
                for by in range(max(0, y_tip - rad), min(h, y_tip + rad + 1)):
                    for bx in range(max(0, x_i - 1), min(w, x_i + 2)):
                        d2 = (bx - x_i) ** 2 + ((by - y_tip) * 0.85) ** 2
                        if d2 > rad * rad + 0.5:
                            continue
                        w_b = 1.0 if d2 == 0 else max(0.32, 1.0 - d2 / float(rad * rad + 1.2))
                        aa = int(bead_a * w_b)
                        if aa > rgba[by, bx, 3]:
                            rgba[by, bx, 0] = max(int(rgba[by, bx, 0]), 220 if w_b > 0.8 else 95)
                            rgba[by, bx, 1] = max(int(rgba[by, bx, 1]), 248 if w_b > 0.8 else 215)
                            rgba[by, bx, 2] = 255
                            rgba[by, bx, 3] = min(255, max(int(rgba[by, bx, 3]), aa))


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
    """Frameless floating transparent living hologram avatar for NOVA."""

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
        self._transcript_sub_id = None
        bus = getattr(runtime, "event_bus", None)
        if bus is not None and hasattr(bus, "subscribe"):
            self._think_sub_id = bus.subscribe("agent.thinking", self._on_thinking)
            self._transcript_sub_id = bus.subscribe("voice.transcript", self._on_voice_transcript)

        self._timer = QTimer(self)
        self._timer.timeout.connect(self._tick)
        self._timer.start(33)

    def _on_thinking(self, _topic: str, payload: dict[str, Any]) -> None:
        active = bool(payload.get("active")) if isinstance(payload, dict) else False
        self._active_thinking = active
        self._thinking_until = (time.monotonic() + 20.0) if active else 0.0

    def _on_voice_transcript(self, _topic: str, payload: dict[str, Any]) -> None:
        if not isinstance(payload, dict):
            return
        txt = str(payload.get("text") or "").strip()
        speaker = str(payload.get("speaker") or "NOVA")
        if txt:
            self.engine.notify_transcript(txt, speaker=speaker, now_t=time.monotonic() - self._start_ts)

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
        if bus is not None:
            for sub_id in (self._think_sub_id, self._transcript_sub_id):
                if sub_id is not None:
                    try:
                        bus.unsubscribe(sub_id)
                    except Exception:
                        pass
        super().closeEvent(event)

    def _read_voice_state(self) -> tuple[str, float, str]:
        voice = getattr(self.runtime, "voice", None)
        gate = getattr(voice, "gate", None)
        mood = str(getattr(voice, "mood", "natural_expresiva") or "natural_expresiva")
        if gate is None:
            return "idle", 0.0, mood
        if bool(getattr(gate, "muted", False)):
            return "muted", 0.0, mood
        now = time.monotonic()
        if bool(getattr(gate, "is_speaking", False)):
            out_lvl = float(getattr(gate, "output_level", 0.0) or 0.0)
            return "speaking", max(0.32, out_lvl), mood
        if self._active_thinking or now < self._thinking_until:
            return "thinking", 0.0, mood
        in_lvl = float(getattr(gate, "level", 0.0) or 0.0)
        if (now - float(getattr(gate, "last_user_ts", 0.0) or 0.0)) < 1.2 or in_lvl > 0.06:
            return "listening", in_lvl, mood
        return "idle", 0.0, mood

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
        state, speech_lvl, mood = self._read_voice_state()
        gx, gy = self._compute_cursor_gaze()

        if self.engine.has_image:
            frame_rgba = self.engine.render_frame(
                t,
                state=state,
                speech_level=speech_lvl,
                gaze_x=gx,
                gaze_y=gy,
                mood=mood,
            )
            h, w = frame_rgba.shape[:2]
            raw = np.ascontiguousarray(frame_rgba).tobytes()
            self._last_buf = raw
            qimg = QImage(raw, w, h, w * 4, QImage.Format.Format_RGBA8888)
            self._last_qimage = qimg

            aura_y = int(self.height() * 0.87)
            grad = QRadialGradient(self.width() * 0.5, aura_y, self.width() * 0.34)
            col_core = QColor("#38bdf8") if state != "thinking" else QColor("#818cf8")
            col_core.setAlpha(34 if state != "muted" else 12)
            grad.setColorAt(0.0, col_core)
            grad.setColorAt(1.0, QColor(0, 0, 0, 0))
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(grad)
            p.drawEllipse(int(self.width() * 0.16), aura_y - 14, int(self.width() * 0.68), 30)

            p.drawImage(self.rect(), qimg)
        else:
            cx, cy = self.width() / 2.0, self.height() / 2.0
            p.setPen(QPen(QColor(56, 189, 248, 120), 2.0))
            p.setBrush(QColor(4, 15, 32, 200))
            p.drawEllipse(int(cx - 56), int(cy - 56), 112, 112)

        p.end()
