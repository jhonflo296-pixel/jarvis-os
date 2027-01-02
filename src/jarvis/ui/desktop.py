from __future__ import annotations

import concurrent.futures
import html
import json
import os
import platform
import queue
import sys
import threading
import time
from pathlib import Path
from typing import Any

import psutil
from PySide6.QtCore import Qt, QTimer
from PySide6.QtGui import QFont, QGuiApplication, QIcon, QPainter
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QDialog,
    QFrame,
    QGroupBox,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMainWindow,
    QMenu,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QSplitter,
    QSystemTrayIcon,
    QTabWidget,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

from jarvis.app import JarvisRuntime
from jarvis.core.contracts import OperatingMode, UserRequest
from jarvis.core.desktop_turn import bind_turn, guide_only
from jarvis.core.instance import instance_pid_path
from jarvis.tools.browser import list_chrome_profiles
from jarvis.tools.hardware import collect_fast_world_facts, collect_real_hardware_telemetry
from jarvis.tools.trading import (
    fetch_market_analysis,
    run_strategy_backtest,
    scan_market_opportunities,
)
from jarvis.ui.agent_cursor import JarvisAgentCursorWidget
from jarvis.ui.guidance_overlay import (
    DoubleEscapeStopDetector,
    ScreenGuidanceOverlayWidget,
)
from jarvis.ui.indicator import DesktopIndicatorWidget, indicator_enabled
from jarvis.ui.minimal_orb import (
    _STATE_LABELS as _ORB_STATE_LABELS,
)
from jarvis.ui.minimal_orb import (
    MinimalistOrbWidget,
    _draw_orb_vector,
    build_minimal_orb_icon,
)
from jarvis.ui.skydive_bar import GlobalSkydiveHotkeyListener, SkydiveFloatingBarWidget
from jarvis.voice.audio import AVAILABLE_FALLBACK_VOICES, AVAILABLE_LIVE_VOICES


def _build_orb_icon() -> QIcon:
    return build_minimal_orb_icon()


CompactOrbWidget = MinimalistOrbWidget

_GOOGLE_FLOW_DEFAULT_URL = "https://labs.google/fx/tools/flow"

_PROPOSAL_STATUS_BADGES: dict[str, str] = {
    "pending_approval": "PENDIENTE",
    "applied": "APLICADA",
    "rejected": "RECHAZADA",
    "rolled_back": "REVERTIDA",
    "rolled_back_on_verification_failure": "AUTO-REVERTIDA",
}


def _compute_continuity_badge(score: int | float | None) -> tuple[str, str, str]:
    """Returns `(grade, label_text, accent_hex)` for a Google Flow continuity score."""
    if score is None:
        return "—", "Sin auditar", "#94a3b8"
    val = int(round(float(score)))
    if val >= 95:
        return "A+", f"A+ · {val}/100", "#34d399"
    if val >= 90:
        return "A", f"A · {val}/100", "#38bdf8"
    if val >= 85:
        return "A-", f"A- · {val}/100", "#38bdf8"
    if val >= 75:
        return "B", f"B · {val}/100", "#fbbf24"
    return "C", f"C · {val}/100", "#f87171"


def _format_eta_seconds(seconds: int | float | None) -> str:
    if seconds is None or float(seconds) <= 0:
        return "—"
    total = int(round(float(seconds)))
    if total < 60:
        return f"~{total} s"
    mins, secs = divmod(total, 60)
    if mins < 60:
        return f"~{mins} min {secs:02d} s" if secs else f"~{mins} min"
    hrs, rem_m = divmod(mins, 60)
    return f"~{hrs} h {rem_m:02d} min"


def _make_pill_style(accent_hex: str, bg_rgba: str) -> str:
    return (
        f"background-color: {bg_rgba}; border: 1px solid {accent_hex}; "
        f"border-radius: 11px; padding: 3px 10px; color: {accent_hex}; "
        f"font-size: 11px; font-weight: 600;"
    )


class _StudioOrbPreviewWidget(QWidget):
    """Zero-timer inline vector preview of NOVA's refined minimalist orb."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._state = "idle"
        self._energy = 0.34
        self._phase = 0.85
        self._style = "orb"
        self.setFixedSize(92, 92)

    def set_visual_state(self, state: str, *, energy: float = 0.42, style: str = "orb") -> None:
        self._state = state or "idle"
        self._energy = max(0.0, min(1.0, float(energy)))
        self._style = style if style in ("orb", "crest") else "orb"
        self.update()

    def paintEvent(self, _event) -> None:  # noqa: N802 - Qt API
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        p.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
        cx, cy = self.width() / 2.0, self.height() * 0.47
        radius = min(self.width(), self.height()) * 0.35
        _draw_orb_vector(
            p,
            cx,
            cy,
            radius,
            style=self._style,
            state=self._state,
            phase=self._phase,
            energy=self._energy,
            show_status_indicator=True,
        )
        p.end()


class JarvisMainWindow(QMainWindow):
    """JARVIS v2.0 / NOVA v4.0 Operational Desktop Command Center (High-Contrast PySide6)."""

    def __init__(self, runtime: JarvisRuntime) -> None:
        super().__init__()
        self.runtime = runtime
        self._force_quit = False
        self._closing = False
        self._resources_released = False
        self._compact_skydive_mode = False
        self._si_busy = False

        self.setWindowTitle("Nova Agent — Centro de Misión")
        self.setAccessibleName(self.windowTitle())
        self.setWindowIcon(_build_orb_icon())
        self.resize(1180, 760)
        self._apply_theme()

        self._apply_native_active_defaults()
        central = QWidget()
        self.setCentralWidget(central)
        root_lay = QVBoxLayout(central)
        root_lay.addLayout(self._build_top_bar())

        self.tabs = QTabWidget()
        root_lay.addWidget(self.tabs)
        self._populate_tabs()

        self._init_overlays_and_events()
        self._initial_refresh()

    # ------------------------------------------------------------------ UI builders
    def _apply_theme(self) -> None:
        self.setStyleSheet("""
            QMainWindow, QWidget {
                background-color: #050b16;
                color: #e2f1ff;
                font-family: 'Segoe UI', 'Inter', sans-serif;
                font-size: 13px;
            }
            QTabWidget::pane {
                background-color: #081120;
                border: 1px solid #1a2f4d;
                border-radius: 10px;
                padding: 8px;
                margin-top: -1px;
            }
            QTabBar::tab {
                background: #091426;
                color: #94a3b8;
                padding: 8px 14px;
                border: 1px solid transparent;
                border-top-left-radius: 8px;
                border-top-right-radius: 8px;
                margin-right: 3px;
                font-weight: 500;
            }
            QTabBar::tab:hover {
                background: #0e1e38;
                color: #cbd5e1;
            }
            QTabBar::tab:selected {
                background: #0e2444;
                color: #38bdf8;
                font-weight: 700;
                border: 1px solid #1e3f66;
                border-bottom: 2px solid #38bdf8;
            }
            QGroupBox {
                background-color: #0a1527;
                border: 1px solid #1b3152;
                border-radius: 10px;
                margin-top: 12px;
                padding: 12px 10px 10px 10px;
                font-weight: 600;
                color: #7dd3fc;
            }
            QGroupBox::title {
                subcontrol-origin: margin;
                left: 12px;
                padding: 0 8px;
            }
            QFrame#flowHeroCard {
                background: qlineargradient(x1:0, y1:0, x2:1, y2:1, stop:0 #0b1830, stop:0.65 #0d1633, stop:1 #151434);
                border: 1px solid #223b66;
                border-radius: 12px;
            }
            QFrame#flowCard, QFrame#flowActionsCard {
                background-color: #0a1526;
                border: 1px solid #1b3152;
                border-radius: 10px;
            }
            QFrame#flowOrbCard {
                background-color: #071020;
                border: 1px solid #1e3962;
                border-radius: 12px;
            }
            QTextEdit, QListWidget, QLineEdit, QComboBox {
                background: #081224;
                border: 1px solid #1b3254;
                border-radius: 8px;
                padding: 6px 8px;
                color: #f1f5f9;
                selection-background-color: #0284c7;
            }
            QLineEdit:focus, QTextEdit:focus, QComboBox:focus {
                border: 1px solid #38bdf8;
            }
            QListWidget::item {
                padding: 6px 8px;
                border-radius: 6px;
            }
            QListWidget::item:selected {
                background: #102b52;
                color: #e0f2fe;
            }
            QPushButton {
                background: #0e2444;
                border: 1px solid #1f4470;
                border-radius: 8px;
                padding: 6px 12px;
                color: #bae6fd;
                font-weight: 600;
            }
            QPushButton:hover {
                background: #163763;
                border-color: #38bdf8;
            }
            QPushButton:pressed {
                background: #0a1c36;
            }
            QPushButton:disabled {
                background: #091424;
                border-color: #1e293b;
                color: #64748b;
            }
            QProgressBar#flowProgress {
                background-color: #071120;
                border: 1px solid #1b3457;
                border-radius: 5px;
                height: 10px;
                text-align: center;
                color: transparent;
            }
            QProgressBar#flowProgress::chunk {
                border-radius: 4px;
                background: qlineargradient(x1:0, y1:0, x2:1, y2:0, stop:0 #38bdf8, stop:0.55 #818cf8, stop:1 #f59e0b);
            }
            QScrollBar:vertical {
                background: #060e1c;
                width: 9px;
                border-radius: 4px;
            }
            QScrollBar::handle:vertical {
                background: #1d3557;
                min-height: 24px;
                border-radius: 4px;
            }
            QScrollBar::handle:vertical:hover {
                background: #2b4d7c;
            }
            QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {
                height: 0px;
            }
            QScrollBar:horizontal {
                background: #060e1c;
                height: 8px;
                border-radius: 4px;
            }
            QScrollBar::handle:horizontal {
                background: #1d3557;
                min-width: 24px;
                border-radius: 4px;
            }
            QScrollBar::handle:horizontal:hover {
                background: #2b4d7c;
            }
            QScrollBar::add-line:horizontal, QScrollBar::sub-line:horizontal {
                width: 0px;
            }
        """)

    def _build_top_bar(self) -> QVBoxLayout:
        runtime = self.runtime
        header = QVBoxLayout()
        header.setSpacing(6)

        row_brand = QHBoxLayout()
        row_brand.setSpacing(8)

        title_lbl = QLabel("◈ Nova Agent")
        title_lbl.setStyleSheet("color: #38bdf8; font-size: 16px; font-weight: 700; letter-spacing: 0.4px;")
        row_brand.addWidget(title_lbl)

        self.mode_combo = QComboBox()
        for m in OperatingMode:
            self.mode_combo.addItem(m.value.upper(), m)
        self.mode_combo.setCurrentText(runtime.session.mode.value.upper())
        self.mode_combo.currentIndexChanged.connect(self._on_mode_changed)
        row_brand.addWidget(QLabel("Modo:"))
        row_brand.addWidget(self.mode_combo)

        self.listen_combo = QComboBox()
        self.listen_combo.addItem("Voz: Continua", "continuous")
        self.listen_combo.addItem("Palabra: NOVA", "wakeword")
        self.listen_combo.addItem("Push-to-Talk", "push_to_talk")
        self.listen_combo.currentIndexChanged.connect(self._on_listen_mode_changed)
        row_brand.addWidget(self.listen_combo)

        self.voice_combo = QComboBox()
        self.voice_combo.setMaximumWidth(210)
        cur_voice = str(getattr(runtime.voice, "voice_name", "Kore") or "Kore")
        for vid, vlabel, _vgender in AVAILABLE_LIVE_VOICES:
            self.voice_combo.addItem(vlabel, vid)
        vidx = self.voice_combo.findData(cur_voice)
        if vidx >= 0:
            self.voice_combo.setCurrentIndex(vidx)
        self.voice_combo.currentIndexChanged.connect(self._on_voice_changed)
        row_brand.addWidget(self.voice_combo)

        self.fallback_voice_combo = QComboBox()
        self.fallback_voice_combo.setMaximumWidth(235)
        self.fallback_voice_combo.setToolTip("Voz concreta usada si entra el respaldo local de Windows.")
        cur_fb = str(getattr(runtime.voice, "fallback_voice_name", "Microsoft Sabina Desktop") or "Microsoft Sabina Desktop")
        for fbid, fblabel, _fbgender in AVAILABLE_FALLBACK_VOICES:
            self.fallback_voice_combo.addItem(f"Respaldo: {fblabel}", fbid)
        fbidx = self.fallback_voice_combo.findData(cur_fb)
        if fbidx >= 0:
            self.fallback_voice_combo.setCurrentIndex(fbidx)
        self.fallback_voice_combo.currentIndexChanged.connect(self._on_fallback_voice_changed)
        row_brand.addWidget(self.fallback_voice_combo)

        self.lbl_active_voice = QLabel(f"Voz activa: {cur_voice} (en vivo)")
        self.lbl_active_voice.setStyleSheet("color: #7dd3fc; font-size: 11px;")
        row_brand.addWidget(self.lbl_active_voice)
        row_brand.addStretch(1)

        row_actions = QHBoxLayout()
        row_actions.setSpacing(6)
        self._add_top_bar_action_buttons(row_actions)
        row_actions.addStretch(1)

        header.addLayout(row_brand)
        header.addLayout(row_actions)
        return header

    def _apply_native_active_defaults(self) -> None:
        """Keep the 7 core capabilities natively active on normal startup without bypassing STOP or revoked permissions."""
        runtime = self.runtime
        voice = getattr(runtime, "voice", None)
        state = str(getattr(voice, "voice_control_state", "listening") or "listening").strip().lower()
        if state == "stopped":
            return

        perms = getattr(runtime, "persistent_permissions", None)
        mic_allowed = bool(perms.is_resource_enabled("microphone")) if perms is not None else True
        screen_allowed = bool(perms.is_resource_enabled("screen")) if perms is not None else True

        if voice is not None:
            gate = getattr(voice, "gate", None)
            if mic_allowed and gate is not None and bool(getattr(gate, "muted", False)):
                if callable(getattr(voice, "set_muted", None)):
                    voice.set_muted(False)
                else:
                    try:
                        gate.muted = False
                    except Exception:
                        pass

            if gate is not None and not bool(getattr(gate, "noise_suppression_enabled", True)):
                setter = getattr(gate, "set_noise_suppression", None)
                if callable(setter):
                    try:
                        setter(True)
                    except Exception:
                        pass
                else:
                    try:
                        gate.noise_suppression_enabled = True
                    except Exception:
                        pass

            cur_call_mode = str(getattr(voice, "call_audio_mode", "") or "").strip().lower()
            if cur_call_mode not in ("auto", "on", "off"):
                if callable(getattr(voice, "set_call_audio_mode", None)):
                    voice.set_call_audio_mode("auto")
                else:
                    voice.call_audio_mode = "auto"

        perception = getattr(runtime, "perception", None)
        ctx_store = getattr(perception, "context_store", None) if perception is not None else None
        if state != "paused" and ctx_store is not None and bool(getattr(ctx_store, "paused", False)):
            if callable(getattr(perception, "resume", None)):
                perception.resume()

        capture = getattr(runtime, "capture", None)
        cfg = getattr(runtime, "config", None)
        router = getattr(runtime, "router", None)
        share = getattr(runtime, "screen_consent", None)
        startup_applied = bool(getattr(runtime, "_startup_screen_permission_applied", False))
        consent_revoked = bool(
            share is not None and not share.is_active() and int(getattr(share, "_generation", 0)) > 0
        )
        can_attempt_screen_startup = (
            state != "paused"
            and screen_allowed
            and not startup_applied
            and not consent_revoked
            and callable(getattr(runtime, "activate_screen_sharing_on_startup", None))
        )
        if can_attempt_screen_startup:
            prev_cap = bool(getattr(capture, "screen_enabled", False)) if capture is not None else False
            elevated_cap = False
            if (
                capture is not None
                and not prev_cap
                and os.environ.get("QT_QPA_PLATFORM") != "offscreen"
                and bool(getattr(cfg, "screen_capture_enabled", True))
                and bool(getattr(cfg, "screen_share_on_startup", False))
                and not bool(getattr(cfg, "offline_only", False))
                and not bool(getattr(router, "offline_only", False))
            ):
                capture.screen_enabled = True
                elevated_cap = True
            activated = bool(runtime.activate_screen_sharing_on_startup())
            if elevated_cap and not activated and capture is not None:
                capture.screen_enabled = prev_cap

    def _add_top_bar_action_buttons(self, top_bar: QHBoxLayout) -> None:
        runtime = self.runtime
        self._top_bar_actions_layout = top_bar

        # Hidden native-active controls: kept as owned attributes for state sync & legacy callers/tests,
        # never added to the visible Mission Center top toolbar.
        self.btn_mute = QPushButton("🎙 VOZ ACTIVA" if not runtime.voice.gate.muted else "🔇 SILENCIADO", self)
        self.btn_mute.clicked.connect(self._toggle_mute)
        self.btn_mute.hide()
        self.btn_mute.setVisible(False)

        ns_enabled = bool(getattr(getattr(runtime.voice, "gate", None), "noise_suppression_enabled", True))
        self.btn_noise_suppress = QPushButton(self._noise_suppress_label(ns_enabled), self)
        self.btn_noise_suppress.setToolTip(
            "Activa o desactiva el supresor espectral de ruido de fondo en tiempo real (ventilador, TV, teclado, tráfico)."
        )
        self.btn_noise_suppress.clicked.connect(self._toggle_noise_suppression)
        self.btn_noise_suppress.hide()
        self.btn_noise_suppress.setVisible(False)

        cur_call_mode = str(getattr(runtime.voice, "call_audio_mode", "auto") or "auto").lower()
        self.btn_call_audio = QPushButton(self._call_audio_label(cur_call_mode), self)
        self.btn_call_audio.setToolTip(
            "Escucha las voces de los demás participantes en llamadas de PC (Meet, Zoom, Teams, Discord, WhatsApp) vía WASAPI loopback sin eco propio."
        )
        self.btn_call_audio.clicked.connect(self._cycle_call_audio_mode)
        self.btn_call_audio.hide()
        self.btn_call_audio.setVisible(False)

        self.btn_screen = QPushButton("👁 PANTALLA ON" if runtime.capture.screen_enabled else "👁 PANTALLA OFF", self)
        self.btn_screen.clicked.connect(self._toggle_screen)
        self.btn_screen.hide()
        self.btn_screen.setVisible(False)

        self.btn_cloud_screen = QPushButton("PANTALLA IA: OFF", self)
        self.btn_cloud_screen.setToolTip("Autoriza enviar imágenes de la pantalla al proveedor IA solo durante esta sesión.")
        self.btn_cloud_screen.clicked.connect(self._toggle_cloud_screen)
        self.btn_cloud_screen.hide()
        self.btn_cloud_screen.setVisible(False)

        self.btn_perc_pause = QPushButton(
            "▶ PERCEPCIÓN ACTIVA" if not runtime.perception.context_store.paused else "⏸ PERCEPCIÓN PAUSADA",
            self,
        )
        self.btn_perc_pause.clicked.connect(self._toggle_perception_pause)
        self.btn_perc_pause.hide()
        self.btn_perc_pause.setVisible(False)

        self.btn_compact = QPushButton("☁ MODO NUBE", self)
        self.btn_compact.setToolTip("Contrae el Centro de Misión a la nube flotante de Nova Agent.")
        self.btn_compact.clicked.connect(lambda: self.switch_to_compact(force_skydive=True))
        self.btn_compact.hide()
        self.btn_compact.setVisible(False)

        self._native_hidden_controls: tuple[QPushButton, ...] = (
            self.btn_mute,
            self.btn_noise_suppress,
            self.btn_call_audio,
            self.btn_screen,
            self.btn_cloud_screen,
            self.btn_perc_pause,
            self.btn_compact,
        )

        # Clean visible top toolbar: strictly the 4 essential controls.
        self.btn_skydive_silent = QPushButton(
            "Nova Agent · SOLO TEXTO"
            if bool(getattr(runtime.voice, "skydive_silent_mode", False))
            else "Nova Agent · VOZ"
        )
        self.btn_skydive_silent.setToolTip(
            "Nova Agent responde por texto. Usa el botón de micrófono para controlar la escucha."
        )
        self.btn_skydive_silent.clicked.connect(self._toggle_skydive_silent_mode)
        top_bar.addWidget(self.btn_skydive_silent)

        self.btn_mobile = QPushButton("📱 Celular")
        self.btn_mobile.setToolTip("Muestra los datos de enlace manual para conectar NOVA Android a esta laptop.")
        self.btn_mobile.clicked.connect(self._show_mobile_bridge_dialog)
        top_bar.addWidget(self.btn_mobile)

        self.btn_stop = QPushButton("■ DETENER (STOP)")
        self.btn_stop.setStyleSheet("background: #991b1b; border: 1px solid #ef4444; color: #ffffff; font-weight: bold;")
        self.btn_stop.clicked.connect(self._trigger_stop)
        top_bar.addWidget(self.btn_stop)

        self.btn_close_total = QPushButton("⏻ Cerrar Nova Agent")
        self.btn_close_total.setToolTip("Detiene voz, percepción y cierra Nova Agent por completo sin quedar en segundo plano.")
        self.btn_close_total.setStyleSheet("background: #450a0a; border: 1px solid #f87171; color: #fecaca; font-weight: bold;")
        self.btn_close_total.clicked.connect(self.close_cleanly)
        top_bar.addWidget(self.btn_close_total)

    def _populate_tabs(self) -> None:
        self.tabs.addTab(self._build_mission_tab(), "Centro de Misión")
        self.tabs.addTab(self._build_studio_flow_tab(), "Estudio Flow")
        self.tabs.addTab(self._build_approvals_tab(), "Aprobaciones (R2)")
        self.tabs.addTab(self._build_telemetry_and_audit_tab(), "Telemetría y Auditoría")
        self.tabs.addTab(self._build_memory_and_learning_tab(), "Memoria, Aprendizaje y Skills")
        self.tabs.addTab(self._build_permissions_tab(), "Permisos y Apps")
        self.tabs.addTab(self._build_trading_tab(), "Trading y Simulador")
        self.tabs.addTab(self._build_ecosystem_tab(), "Visión, Meet y Conectores")

    def _build_telemetry_and_audit_tab(self) -> QWidget:
        tab = QWidget()
        lay = QVBoxLayout(tab)
        lay.setContentsMargins(2, 2, 2, 2)
        self.sys_subtabs = QTabWidget()
        self.sys_subtabs.addTab(self._build_telemetry_tab(), "Telemetría y Proveedores")
        self.sys_subtabs.addTab(self._build_audit_tab(), "Auditoría y Rutinas")
        lay.addWidget(self.sys_subtabs)
        return tab

    def _build_studio_flow_tab(self) -> QWidget:
        tab = QWidget()
        self._tab_flow_studio = tab
        root = QVBoxLayout(tab)
        root.setContentsMargins(6, 6, 6, 6)
        root.setSpacing(10)

        # 1. Hero Header Card + Inline Refined Orb Preview
        hero = QFrame()
        hero.setObjectName("flowHeroCard")
        hero_lay = QHBoxLayout(hero)
        hero_lay.setContentsMargins(16, 14, 16, 14)
        hero_lay.setSpacing(16)

        hero_left = QVBoxLayout()
        hero_left.setSpacing(6)
        eyebrow = QLabel("ESTUDIO GOOGLE FLOW · DIRECTOR CINEMATOGRÁFICO VEO 3.1")
        eyebrow.setStyleSheet("color: #38bdf8; font-size: 11px; font-weight: 700; letter-spacing: 1px; background: transparent;")
        hero_left.addWidget(eyebrow)

        self.flow_title_lbl = QLabel("Sin proyecto activo en Estudio Flow")
        self.flow_title_lbl.setStyleSheet("color: #f8fafc; font-size: 20px; font-weight: 700; background: transparent;")
        self.flow_title_lbl.setWordWrap(True)
        hero_left.addWidget(self.flow_title_lbl)

        self.flow_subtitle_lbl = QLabel("Crea o selecciona un proyecto cinematográfico o anime para supervisar planos, continuidad y render.")
        self.flow_subtitle_lbl.setStyleSheet("color: #94a3b8; font-size: 12px; background: transparent;")
        self.flow_subtitle_lbl.setWordWrap(True)
        hero_left.addWidget(self.flow_subtitle_lbl)

        pills_row = QHBoxLayout()
        pills_row.setSpacing(8)
        self.flow_status_pill = QLabel("○ SIN PROYECTO")
        self.flow_status_pill.setStyleSheet(_make_pill_style("#94a3b8", "rgba(148, 163, 184, 0.12)"))
        self.flow_continuity_pill = QLabel("Continuidad: Sin auditar")
        self.flow_continuity_pill.setStyleSheet(_make_pill_style("#94a3b8", "rgba(148, 163, 184, 0.12)"))
        self.flow_worker_pill = QLabel("Motor: En espera")
        self.flow_worker_pill.setStyleSheet(_make_pill_style("#38bdf8", "rgba(56, 189, 248, 0.12)"))
        pills_row.addWidget(self.flow_status_pill)
        pills_row.addWidget(self.flow_continuity_pill)
        pills_row.addWidget(self.flow_worker_pill)
        pills_row.addStretch(1)
        hero_left.addLayout(pills_row)
        hero_lay.addLayout(hero_left, stretch=1)

        orb_card = QFrame()
        orb_card.setObjectName("flowOrbCard")
        orb_lay = QVBoxLayout(orb_card)
        orb_lay.setContentsMargins(12, 8, 12, 8)
        orb_lay.setSpacing(4)
        orb_lay.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.flow_orb_preview = _StudioOrbPreviewWidget(orb_card)
        orb_lay.addWidget(self.flow_orb_preview, alignment=Qt.AlignmentFlag.AlignCenter)
        self.flow_orb_state_lbl = QLabel("Orbe Nova Agent · En espera")
        self.flow_orb_state_lbl.setStyleSheet("color: #cbd5e1; font-size: 11px; font-weight: 600; background: transparent;")
        self.flow_orb_state_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        orb_lay.addWidget(self.flow_orb_state_lbl)
        hero_lay.addWidget(orb_card)
        root.addWidget(hero)

        # 2. Four KPI Metric Cards
        kpi_row = QHBoxLayout()
        kpi_row.setSpacing(10)

        # Card A: Progress
        card_prog, prog_lay = self._make_flow_metric_card("PROGRESO DE PLANOS")
        self.flow_progress_lbl = QLabel("0 / 0 planos")
        self.flow_progress_lbl.setStyleSheet("color: #f8fafc; font-size: 18px; font-weight: 700; background: transparent;")
        prog_lay.addWidget(self.flow_progress_lbl)
        self.flow_progress_bar = QProgressBar()
        self.flow_progress_bar.setObjectName("flowProgress")
        self.flow_progress_bar.setRange(0, 100)
        self.flow_progress_bar.setValue(0)
        self.flow_progress_bar.setTextVisible(False)
        prog_lay.addWidget(self.flow_progress_bar)
        self.flow_current_shot_lbl = QLabel("Plano actual: —")
        self.flow_current_shot_lbl.setStyleSheet("color: #94a3b8; font-size: 11px; background: transparent;")
        prog_lay.addWidget(self.flow_current_shot_lbl)
        kpi_row.addWidget(card_prog, stretch=1)

        # Card B: Continuity Grade
        card_cont, cont_lay = self._make_flow_metric_card("CONTINUIDAD CINEMATOGRÁFICA")
        self.flow_grade_lbl = QLabel("— · Sin auditar")
        self.flow_grade_lbl.setStyleSheet("color: #34d399; font-size: 18px; font-weight: 700; background: transparent;")
        cont_lay.addWidget(self.flow_grade_lbl)
        self.flow_issues_lbl = QLabel("Ejecuta auditoría para evaluar triple bloqueo")
        self.flow_issues_lbl.setStyleSheet("color: #94a3b8; font-size: 11px; background: transparent;")
        self.flow_issues_lbl.setWordWrap(True)
        cont_lay.addWidget(self.flow_issues_lbl)
        kpi_row.addWidget(card_cont, stretch=1)

        # Card C: Estimated Time
        card_eta, eta_lay = self._make_flow_metric_card("ESTIMACIÓN DE RENDER")
        self.flow_eta_lbl = QLabel("—")
        self.flow_eta_lbl.setStyleSheet("color: #fbbf24; font-size: 18px; font-weight: 700; background: transparent;")
        eta_lay.addWidget(self.flow_eta_lbl)
        self.flow_duration_lbl = QLabel("Referencia realista: ~35 s por clip")
        self.flow_duration_lbl.setStyleSheet("color: #94a3b8; font-size: 11px; background: transparent;")
        self.flow_duration_lbl.setWordWrap(True)
        eta_lay.addWidget(self.flow_duration_lbl)
        kpi_row.addWidget(card_eta, stretch=1)

        # Card D: Project URL
        card_url, url_lay = self._make_flow_metric_card("URL DEL PROYECTO")
        self.flow_url_lbl = QLabel(
            f"<a href='{_GOOGLE_FLOW_DEFAULT_URL}' style='color:#38bdf8; text-decoration:none;'>{_GOOGLE_FLOW_DEFAULT_URL}</a>"
        )
        self.flow_url_lbl.setOpenExternalLinks(True)
        self.flow_url_lbl.setTextInteractionFlags(Qt.TextInteractionFlag.TextBrowserInteraction)
        self.flow_url_lbl.setWordWrap(True)
        self.flow_url_lbl.setStyleSheet("font-size: 12px; font-weight: 600; background: transparent;")
        url_lay.addWidget(self.flow_url_lbl)
        self.flow_plan_path_lbl = QLabel("Plan local: —")
        self.flow_plan_path_lbl.setStyleSheet("color: #94a3b8; font-size: 11px; background: transparent;")
        self.flow_plan_path_lbl.setWordWrap(True)
        url_lay.addWidget(self.flow_plan_path_lbl)
        kpi_row.addWidget(card_url, stretch=1)

        root.addLayout(kpi_row)

        # 3. Quick Actions Bar
        actions_card = QFrame()
        actions_card.setObjectName("flowActionsCard")
        act_lay = QHBoxLayout(actions_card)
        act_lay.setContentsMargins(12, 10, 12, 10)
        act_lay.setSpacing(8)

        self.btn_flow_refresh = QPushButton("↻ Actualizar Estado")
        self.btn_flow_refresh.clicked.connect(lambda: self._refresh_flow_studio())

        self.btn_flow_audit = QPushButton("✦ Auditar Continuidad")
        self.btn_flow_audit.setStyleSheet(
            "background: #231942; border: 1px solid #8b5cf6; color: #ddd6fe; font-weight: 600;"
        )
        self.btn_flow_audit.clicked.connect(self._flow_audit_continuity_from_ui)

        self.btn_flow_repair = QPushButton("⚙ Reparar Continuidad")
        self.btn_flow_repair.setStyleSheet(
            "background: #0a362a; border: 1px solid #10b981; color: #a7f3d0; font-weight: 600;"
        )
        self.btn_flow_repair.clicked.connect(self._flow_repair_continuity_from_ui)

        self.btn_flow_resume = QPushButton("▶ Reanudar Producción")
        self.btn_flow_resume.setStyleSheet(
            "background: #0c3b5e; border: 1px solid #38bdf8; color: #e0f2fe; font-weight: 700;"
        )
        self.btn_flow_resume.clicked.connect(self._flow_resume_production_from_ui)

        self.btn_flow_pause = QPushButton("⏸ Pausar Producción")
        self.btn_flow_pause.setStyleSheet(
            "background: #422006; border: 1px solid #f59e0b; color: #fde68a; font-weight: 600;"
        )
        self.btn_flow_pause.clicked.connect(self._flow_pause_production_from_ui)

        for btn in (
            self.btn_flow_refresh,
            self.btn_flow_audit,
            self.btn_flow_repair,
            self.btn_flow_resume,
            self.btn_flow_pause,
        ):
            act_lay.addWidget(btn)
        act_lay.addStretch(1)
        root.addWidget(actions_card)

        # 4. Bottom Split: Recent Projects List & Continuity / Production Detail Log
        split = QSplitter(Qt.Orientation.Horizontal)

        left_card, left_lay = self._make_flow_metric_card("PROYECTOS EN ESTUDIO FLOW")
        self.flow_projects_list = QListWidget()
        self.flow_projects_list.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.flow_projects_list.setTextElideMode(Qt.TextElideMode.ElideRight)
        self.flow_projects_list.currentItemChanged.connect(self._on_flow_project_selected)
        left_lay.addWidget(self.flow_projects_list)

        right_card, right_lay = self._make_flow_metric_card("DIAGNÓSTICO DE CONTINUIDAD Y PLANOS")
        self.flow_detail_view = QTextEdit()
        self.flow_detail_view.setReadOnly(True)
        self.flow_detail_view.setFont(QFont("Consolas", 10))
        self.flow_detail_view.setPlaceholderText(
            "Aquí verás el informe de continuidad, reparaciones aplicadas y el desglose del proyecto Google Flow..."
        )
        right_lay.addWidget(self.flow_detail_view)

        split.addWidget(left_card)
        split.addWidget(right_card)
        split.setStretchFactor(0, 2)
        split.setStretchFactor(1, 3)
        root.addWidget(split, stretch=1)
        return tab

    @staticmethod
    def _make_flow_metric_card(title: str) -> tuple[QFrame, QVBoxLayout]:
        card = QFrame()
        card.setObjectName("flowCard")
        lay = QVBoxLayout(card)
        lay.setContentsMargins(12, 10, 12, 10)
        lay.setSpacing(5)
        lbl = QLabel(title)
        lbl.setStyleSheet("color: #64748b; font-size: 10px; font-weight: 700; letter-spacing: 0.8px; background: transparent;")
        lay.addWidget(lbl)
        return card, lay

    def _build_mission_tab(self) -> QWidget:
        tab_chat = QWidget()
        chat_lay = QVBoxLayout(tab_chat)
        self.chat_log = QTextEdit()
        self.chat_log.setReadOnly(True)
        chat_lay.addWidget(self.chat_log, stretch=3)

        self.evidence_box = QTextEdit()
        self.evidence_box.setReadOnly(True)
        self.evidence_box.setPlaceholderText("Plan DAG, pasos ejecutados y evidencia verificada...")
        chat_lay.addWidget(self.evidence_box, stretch=2)

        input_row = QHBoxLayout()
        self.prompt_input = QLineEdit()
        self.prompt_input.setPlaceholderText(
            "Escribe una orden o pregunta para Nova Agent (ej. 'Estado del hardware' o 'Abre notepad')..."
        )
        self.prompt_input.returnPressed.connect(self._send_prompt)
        input_row.addWidget(self.prompt_input)
        btn_send = QPushButton("Ejecutar Misión")
        btn_send.clicked.connect(self._send_prompt)
        input_row.addWidget(btn_send)
        chat_lay.addLayout(input_row)
        return tab_chat

    def _build_approvals_tab(self) -> QWidget:
        tab_apr = QWidget()
        apr_lay = QVBoxLayout(tab_apr)
        self.apr_list = QListWidget()
        apr_lay.addWidget(self.apr_list)
        apr_btns = QHBoxLayout()
        b_approve = QPushButton("✓ Aprobar Una Vez")
        b_approve.setStyleSheet("background: #065f46; border-color: #10b981; color: white;")
        b_approve.clicked.connect(lambda: self._decide_selected_approval(True))
        b_reject = QPushButton("✕ Rechazar")
        b_reject.setStyleSheet("background: #7f1d1d; border-color: #ef4444; color: white;")
        b_reject.clicked.connect(lambda: self._decide_selected_approval(False))
        apr_btns.addWidget(b_approve)
        apr_btns.addWidget(b_reject)
        apr_lay.addLayout(apr_btns)
        return tab_apr

    def _build_telemetry_tab(self) -> QWidget:
        tab_tel = QWidget()
        tel_lay = QVBoxLayout(tab_tel)
        self.tel_view = QTextEdit()
        self.tel_view.setReadOnly(True)
        tel_lay.addWidget(self.tel_view)
        btn_ref_tel = QPushButton("Actualizar Telemetría Real")
        btn_ref_tel.clicked.connect(self._refresh_telemetry)
        tel_lay.addWidget(btn_ref_tel)
        return tab_tel

    def _build_memory_and_learning_tab(self) -> QWidget:
        tab_mem = QWidget()
        mem_lay = QVBoxLayout(tab_mem)

        mem_top = QHBoxLayout()
        self.mem_search = QLineEdit()
        self.mem_search.setPlaceholderText("Buscar recuerdos, conocimiento aprendido o fragmentos RAG...")
        mem_top.addWidget(self.mem_search)
        b_mem_q = QPushButton("Buscar")
        b_mem_q.clicked.connect(self._refresh_memory)
        mem_top.addWidget(b_mem_q)
        mem_lay.addLayout(mem_top)

        learn_row = QHBoxLayout()
        self.learn_topic_in = QLineEdit()
        self.learn_topic_in.setPlaceholderText("Tema (ej. Regla Trading)")
        self.learn_text_in = QLineEdit()
        self.learn_text_in.setPlaceholderText("Enséñale a Nova Agent una nueva regla, dato o procedimiento...")
        b_learn_add = QPushButton("Aprender y Captar")
        b_learn_add.clicked.connect(self._learn_from_ui)
        b_deep_learn = QPushButton("Auto-Aprendizaje Profundo")
        b_deep_learn.clicked.connect(self._deep_learn_from_ui)
        b_deep_reason = QPushButton("Razonar / Investigar")
        b_deep_reason.clicked.connect(self._deep_research_from_ui)
        learn_row.addWidget(self.learn_topic_in, 1)
        learn_row.addWidget(self.learn_text_in, 3)
        learn_row.addWidget(b_learn_add)
        learn_row.addWidget(b_deep_learn)
        learn_row.addWidget(b_deep_reason)
        mem_lay.addLayout(learn_row)

        splitter = QSplitter(Qt.Orientation.Vertical)
        self.mem_list = QListWidget()
        splitter.addWidget(self.mem_list)
        splitter.addWidget(self._build_self_improve_panel())
        splitter.setStretchFactor(0, 2)
        splitter.setStretchFactor(1, 3)
        mem_lay.addWidget(splitter)
        return tab_mem

    def _build_self_improve_panel(self) -> QGroupBox:
        group = QGroupBox("Automejora Supervisada y Aprendizaje Continuo")
        self.si_group = group
        lay = QVBoxLayout(group)

        self.si_status_lbl = QLabel("Automejora Supervisada: listo (núcleo de seguridad inmutable)")
        self.si_status_lbl.setStyleSheet("color: #93c5fd; font-weight: normal;")
        self.si_status_lbl.setWordWrap(True)
        lay.addWidget(self.si_status_lbl)

        btn_row = QHBoxLayout()
        self.btn_si_cycle = QPushButton("Ejecutar ciclo de aprendizaje")
        self.btn_si_cycle.setToolTip("Audita código, patrones de fallo y genera o selecciona una propuesta supervisada.")
        self.btn_si_cycle.clicked.connect(self._run_self_improve_cycle_from_ui)

        self.btn_si_apply = QPushButton("Aprobar y Aplicar")
        self.btn_si_apply.setStyleSheet("background: #065f46; border-color: #10b981; color: white;")
        self.btn_si_apply.setToolTip("Autoriza explícitamente (R2) y aplica el parche seleccionado con verificación automática y respaldo.")
        self.btn_si_apply.clicked.connect(self._approve_and_apply_selected_proposal)

        self.btn_si_reject = QPushButton("Rechazar")
        self.btn_si_reject.setStyleSheet("background: #7f1d1d; border-color: #ef4444; color: white;")
        self.btn_si_reject.setToolTip("Descarta la propuesta pendiente seleccionada sin modificar archivos.")
        self.btn_si_reject.clicked.connect(self._reject_selected_proposal)

        self.btn_si_rollback = QPushButton("Revertir último cambio")
        self.btn_si_rollback.setStyleSheet("background: #78350f; border-color: #f59e0b; color: #fef3c7;")
        self.btn_si_rollback.setToolTip("Restaura desde respaldo (.bak) la mejora aplicada seleccionada o el último cambio aplicado.")
        self.btn_si_rollback.clicked.connect(self._rollback_last_self_improve)

        self.btn_si_refresh = QPushButton("Actualizar Propuestas")
        self.btn_si_refresh.clicked.connect(lambda: self._refresh_self_improve_proposals())

        for btn in (
            self.btn_si_cycle,
            self.btn_si_apply,
            self.btn_si_reject,
            self.btn_si_rollback,
            self.btn_si_refresh,
        ):
            btn_row.addWidget(btn)
        lay.addLayout(btn_row)

        detail_split = QSplitter(Qt.Orientation.Horizontal)
        self.si_proposals_list = QListWidget()
        self.si_proposals_list.currentItemChanged.connect(self._on_self_improve_proposal_selected)
        self.si_diff_preview = QTextEdit()
        self.si_diff_preview.setReadOnly(True)
        self.si_diff_preview.setFont(QFont("Consolas", 10))
        self.si_diff_preview.setPlaceholderText(
            "Selecciona una propuesta pendiente para ver el diff unificado y los detalles de verificación..."
        )
        detail_split.addWidget(self.si_proposals_list)
        detail_split.addWidget(self.si_diff_preview)
        detail_split.setStretchFactor(0, 2)
        detail_split.setStretchFactor(1, 3)
        lay.addWidget(detail_split)
        return group

    def _build_audit_tab(self) -> QWidget:
        tab_aud = QWidget()
        aud_lay = QVBoxLayout(tab_aud)
        self.aud_view = QTextEdit()
        self.aud_view.setReadOnly(True)
        aud_lay.addWidget(self.aud_view)
        aud_btns = QHBoxLayout()
        b_aud_ref = QPushButton("Refrescar Auditoría")
        b_aud_ref.clicked.connect(self._refresh_audit)
        b_cog_eval = QPushButton("Evaluar Nivel Cognitivo (v4.0)")
        b_cog_eval.clicked.connect(self._run_cognitive_eval_from_ui)
        aud_btns.addWidget(b_aud_ref)
        aud_btns.addWidget(b_cog_eval)
        aud_lay.addLayout(aud_btns)
        return tab_aud

    def _build_permissions_tab(self) -> QWidget:
        runtime = self.runtime
        tab_perm = QWidget()
        self._tab_perm = tab_perm
        perm_lay = QVBoxLayout(tab_perm)

        perm_res_row = QHBoxLayout()
        self._res_checks: dict[str, QCheckBox] = {}
        for rkey, rlabel in (
            ("screen", "Pantalla"),
            ("microphone", "Micrófono"),
            ("files", "Archivos"),
            ("keyboard_mouse", "Teclado/Ratón"),
            ("shell_commands", "Shell PS/CMD"),
            ("browser", "Chrome/Web"),
            ("trading_paper", "Trading Paper"),
        ):
            cb = QCheckBox(rlabel)
            cb.setChecked(runtime.persistent_permissions.is_resource_enabled(rkey))
            cb.stateChanged.connect(lambda state, k=rkey: self._on_resource_perm_changed(k, state != 0))
            self._res_checks[rkey] = cb
            perm_res_row.addWidget(cb)
        perm_lay.addLayout(perm_res_row)

        perm_grant_row = QHBoxLayout()
        self.perm_tool_combo = QComboBox()
        for sp in runtime.registry.list_specs():
            self.perm_tool_combo.addItem(f"{sp.name} [{sp.risk_level.value}]", sp.name)
        perm_grant_row.addWidget(self.perm_tool_combo)
        b_grant_perm = QPushButton("Conceder Permanente")
        b_grant_perm.clicked.connect(lambda: self._grant_selected_tool(None))
        b_grant_temp = QPushButton("Conceder 15 min")
        b_grant_temp.clicked.connect(lambda: self._grant_selected_tool(15))
        b_revoke_tool = QPushButton("Revocar")
        b_revoke_tool.clicked.connect(self._revoke_selected_tool)
        b_revoke_all = QPushButton("Revocar Todo")
        b_revoke_all.setStyleSheet("background: #7f1d1d; color: white;")
        b_revoke_all.clicked.connect(self._revoke_all_perms)
        perm_grant_row.addWidget(b_grant_perm)
        perm_grant_row.addWidget(b_grant_temp)
        perm_grant_row.addWidget(b_revoke_tool)
        perm_grant_row.addWidget(b_revoke_all)
        perm_lay.addLayout(perm_grant_row)

        app_row = QHBoxLayout()
        self.perm_app_input = QLineEdit()
        self.perm_app_input.setPlaceholderText("Añadir aplicación permitida (ej. calc.exe, code, chrome.exe)...")
        app_row.addWidget(self.perm_app_input)
        b_add_app = QPushButton("Permitir App")
        b_add_app.clicked.connect(self._add_allowed_app)
        app_row.addWidget(b_add_app)
        perm_lay.addLayout(app_row)

        skydive_cfg_row = QHBoxLayout()
        skydive_cfg_row.addWidget(QLabel("Atajo de Nova Agent"))
        self.skydive_hotkey_combo = QComboBox()
        for hk_key, hk_lbl in (
            ("ctrl+space", "Ctrl+Space"),
            ("alt+space", "Alt+Space"),
            ("ctrl+shift+space", "Ctrl+Shift+Space"),
        ):
            self.skydive_hotkey_combo.addItem(hk_lbl, hk_key)
        cur_hk = GlobalSkydiveHotkeyListener._normalize_summon_hotkey(
            str(getattr(runtime.voice, "skydive_hotkey", "ctrl+space") or "ctrl+space")
        )
        hk_idx = self.skydive_hotkey_combo.findData(cur_hk)
        if hk_idx >= 0:
            self.skydive_hotkey_combo.setCurrentIndex(hk_idx)
        self.skydive_hotkey_combo.currentIndexChanged.connect(self._on_skydive_hotkey_combo_changed)
        skydive_cfg_row.addWidget(self.skydive_hotkey_combo)

        self.skydive_instructions_input = QLineEdit(
            str(getattr(runtime.voice, "skydive_custom_instructions", "") or "").strip()[:600]
        )
        self.skydive_instructions_input.setPlaceholderText(
            "Instrucciones de Nova Agent (ej. 'Responde ultra breve en español')..."
        )
        skydive_cfg_row.addWidget(self.skydive_instructions_input, 2)
        b_save_instr = QPushButton("Guardar instrucciones")
        b_save_instr.clicked.connect(self._save_skydive_instructions_from_ui)
        skydive_cfg_row.addWidget(b_save_instr)
        perm_lay.addLayout(skydive_cfg_row)

        self.perm_view = QTextEdit()
        self.perm_view.setReadOnly(True)
        perm_lay.addWidget(self.perm_view)
        return tab_perm

    def _build_trading_tab(self) -> QWidget:
        tab_trd = QWidget()
        trd_lay = QVBoxLayout(tab_trd)
        trd_top = QHBoxLayout()
        self.trd_symbol = QLineEdit("BTC")
        trd_top.addWidget(QLabel("Activo:"))
        trd_top.addWidget(self.trd_symbol)
        for label, handler in (
            ("Analizar y Backtest", self._run_trading_preview),
            ("Decisión IA (Activo)", self._run_investment_decision),
            ("Escáner Global + Portafolio", self._run_global_scanner),
            ("Predicción Escenarios", self._run_scenario_prediction),
            ("Quant Predictivo (CVaR/Hurst)", self._run_quant_forecast_from_ui),
            ("Ejecutar Decisión en Paper", self._execute_ai_paper_decision),
            ("Reiniciar Paper $10,000", self._reset_paper_portfolio),
        ):
            btn = QPushButton(label)
            btn.clicked.connect(handler)
            trd_top.addWidget(btn)
        trd_lay.addLayout(trd_top)
        self.trd_view = QTextEdit()
        self.trd_view.setReadOnly(True)
        trd_lay.addWidget(self.trd_view)
        return tab_trd

    def _build_ecosystem_tab(self) -> QWidget:
        tab_eco = QWidget()
        eco_lay = QVBoxLayout(tab_eco)
        meet_bar = QHBoxLayout()
        self.meet_link_in = QLineEdit()
        self.meet_link_in.setPlaceholderText("Enlace o código Meet / Zoom / Teams / Jitsi (ej. abc-defg-hij)...")
        b_meet_join = QPushButton("Unir Nova Agent como Participante")
        b_meet_join.clicked.connect(self._join_meeting_from_ui)
        b_meet_acct = QPushButton("Cuenta Propia Nova Agent (Login)")
        b_meet_acct.clicked.connect(self._setup_agent_meet_account_from_ui)
        b_meet_mic = QPushButton("Alternar Mic")
        b_meet_mic.clicked.connect(self._toggle_meeting_mic_from_ui)
        b_meet_leave = QPushButton("Salir de Llamada")
        b_meet_leave.clicked.connect(self._leave_meeting_from_ui)
        meet_bar.addWidget(self.meet_link_in, 2)
        meet_bar.addWidget(b_meet_join)
        meet_bar.addWidget(b_meet_acct)
        meet_bar.addWidget(b_meet_mic)
        meet_bar.addWidget(b_meet_leave)
        eco_lay.addLayout(meet_bar)

        self.eco_view = QTextEdit()
        self.eco_view.setReadOnly(True)
        eco_lay.addWidget(self.eco_view)
        b_eco_ref = QPushButton("Refrescar Visión, Meet, Chrome e Integraciones")
        b_eco_ref.clicked.connect(self._refresh_ecosystem)
        eco_lay.addWidget(b_eco_ref)
        return tab_eco

    def _init_overlays_and_events(self) -> None:
        runtime = self.runtime
        self.compact_orb = CompactOrbWidget(
            runtime,
            on_expand=self.restore_from_compact,
            on_quit=self.close_cleanly,
            on_open_permissions=self._open_permissions_tab,
            on_toggle_mute=self._toggle_mute,
            on_toggle_pause=self._toggle_perception_pause,
            on_stop=self._trigger_stop,
        )
        self.agent_cursor = JarvisAgentCursorWidget(runtime)
        self.guidance_overlay = ScreenGuidanceOverlayWidget(
            runtime,
            ignored_hwnds_provider=self._nova_window_hwnds,
        )
        self.skydive_bar = SkydiveFloatingBarWidget(
            runtime,
            minimal_dock=bool(getattr(runtime.voice, "skydive_minimal_icon", True)),
            suppress_live_stream_card=True,
            on_exit_silent=lambda: self._set_skydive_silent_mode(False),
            on_submit_text=self._submit_skydive_bar_text,
            on_new_note=self._new_screen_note,
            on_open_panel=self.restore_from_compact,
            on_hotkey_changed=self._on_skydive_hotkey_changed,
            on_edit_instructions=self._show_skydive_instructions_dialog,
            on_toggle_cloud_screen=self._toggle_cloud_screen,
            on_quick_toggle_screen_ai=self._quick_toggle_screen_ai,
            on_cloud_screen_changed=self._refresh_cloud_screen_ui,
            keep_visible_in_voice_mode=self._should_keep_skydive_bar_visible_in_voice_mode,
        )
        init_hotkey = str(getattr(runtime.voice, "skydive_hotkey", "ctrl+space") or "ctrl+space")
        self._skydive_hotkey = GlobalSkydiveHotkeyListener(self, summon_hotkey=init_hotkey)
        self._skydive_hotkey.triggered.connect(self._on_global_skydive_hotkey, Qt.ConnectionType.QueuedConnection)
        self._skydive_hotkey.double_escape.connect(self._stop_visible_session, Qt.ConnectionType.QueuedConnection)
        self._skydive_hotkey.stop_triggered.connect(self._trigger_stop, Qt.ConnectionType.QueuedConnection)
        self._skydive_hotkey.toggle_input_triggered.connect(
            self.summon_skydive_bar, Qt.ConnectionType.QueuedConnection
        )
        self._skydive_hotkey.clear_guidance_triggered.connect(
            self._clear_guidance_marks, Qt.ConnectionType.QueuedConnection
        )
        self._skydive_hotkey.start()
        self._esc_stop_detector = DoubleEscapeStopDetector(window_s=1.0)
        self.indicator: DesktopIndicatorWidget | None = (
            DesktopIndicatorWidget(runtime) if indicator_enabled() else None
        )
        silent_boot = bool(getattr(runtime.voice, "skydive_silent_mode", False))
        if self.indicator is not None and not silent_boot:
            self.indicator.show()
        self.tray = self._setup_tray()
        if silent_boot:
            self._sync_skydive_silent_ui(True)
            runtime.event_bus.publish(
                "agent.skydive_bar",
                {"action": "show", "status": "Escuchando", "text": "", "user_initiated": True, "force_show": True},
            )
            self.skydive_bar.process_pending_events()

        self._voice_q: queue.Queue[dict[str, Any]] = queue.Queue()
        self._chat_pool = concurrent.futures.ThreadPoolExecutor(
            max_workers=2,
            thread_name_prefix="jarvis-ui-chat",
        )
        self._chat_result_q: queue.Queue[dict[str, Any]] = queue.Queue()
        self._pending_chat_futures: set[concurrent.futures.Future[Any]] = set()

        self._bg_pool = concurrent.futures.ThreadPoolExecutor(
            max_workers=2,
            thread_name_prefix="jarvis-ui-self-improve",
        )
        self._bg_result_q: queue.Queue[dict[str, Any]] = queue.Queue()
        self._pending_bg_futures: set[concurrent.futures.Future[Any]] = set()

        self._voice_sub_id: str | None = runtime.event_bus.subscribe(
            "voice.transcript",
            lambda _t, p: self._voice_q.put({"kind": "transcript", **p}),
        )
        self._voice_out_sub_id: str | None = runtime.event_bus.subscribe(
            "voice.active_output",
            lambda _t, p: self._voice_q.put({"kind": "active_output", **p}),
        )
        self._si_sub_id: str | None = runtime.event_bus.subscribe(
            "self_improve.",
            lambda t, p: self._voice_q.put({"kind": "self_improve_event", "topic": t, **p}),
        )
        self._flow_sub_id: str | None = runtime.event_bus.subscribe(
            "google_flow.progress",
            lambda t, p: self._voice_q.put({"kind": "flow_event", "topic": t, **(p if isinstance(p, dict) else {})}),
        )
        self._skydive_mode_sub_id: str | None = runtime.event_bus.subscribe(
            "agent.skydive_mode",
            lambda _t, p: self._voice_q.put({"kind": "skydive_mode", **(p if isinstance(p, dict) else {})}),
        )

        self._voice_timer = QTimer(self)
        self._voice_timer.timeout.connect(self._poll_voice_events)
        self._voice_timer.start(80)

    def _initial_refresh(self) -> None:
        self._refresh_telemetry_fast()
        if (
            os.environ.get("QT_QPA_PLATFORM") != "offscreen"
            and "PYTEST_CURRENT_TEST" not in os.environ
        ):
            threading.Thread(
                target=self._warm_full_telemetry_bg,
                daemon=True,
                name="nova-hw-telemetry-warm",
            ).start()
        self._refresh_memory()
        self._refresh_self_improve_proposals()
        self._refresh_permissions()
        self._refresh_trading()
        self._refresh_ecosystem()
        self._refresh_flow_studio()
        self._restore_chat_history()
        self._refresh_cloud_screen_ui()

    # ------------------------------------------------------------------ executor helper
    def _execute_ui_step(
        self,
        task_id: str,
        tool_name: str,
        arguments: dict[str, Any],
    ) -> tuple[Any, dict[str, Any]]:
        res, _, _ = self.runtime.executor.execute_step(
            task_id=task_id,
            step_id="s1",
            correlation_id="ui",
            tool_name=tool_name,
            arguments=arguments,
            mode=OperatingMode.OPERATOR,
        )
        out = res.output if isinstance(res.output, dict) else {}
        return res, out

    # ------------------------------------------------------------------ chat history & tray
    def _restore_chat_history(self) -> None:
        try:
            turns = self.runtime.store.get_recent_conversation_turns(limit=20)
        except Exception:
            turns = []
        if not turns:
            return
        self.chat_log.append("<i>— Conversación reciente restaurada de tu sesión anterior —</i>")
        for t in turns:
            spk = str(t.get("speaker") or "NOVA")
            txt = str(t.get("content") or "").strip()
            if txt:
                col = "#38bdf8" if spk == "Tú" else "#fbbf24"
                ch = str(t.get("channel") or "voice")
                tag = "voz" if ch == "voice" else ch
                self.chat_log.append(f"<b style='color:{col}'>{'Nova Agent' if spk == 'NOVA' else html.escape(spk)} ({html.escape(tag)}):</b> {html.escape(txt)}")

    def _setup_tray(self) -> QSystemTrayIcon:
        tray = QSystemTrayIcon(_build_orb_icon(), self)
        tray.setToolTip("Nova Agent — Abrir el Centro de Misión")
        menu = QMenu(self)
        act_show = menu.addAction("Abrir Centro de Mando")
        hk_label = self._format_hotkey_label(self._skydive_hotkey.summon_hotkey)
        act_sky_bar = menu.addAction(f"Escribir en Nova Agent ({hk_label})")
        self._tray_sky_bar_act = act_sky_bar
        act_sky_mode = menu.addAction("Alternar texto y voz en Nova Agent")
        act_cfg = menu.addAction("Configurar Permisos y Visión")
        self._tray_cloud_screen_act = menu.addAction("Compartir pantalla con IA: OFF")
        self._tray_cloud_screen_act.triggered.connect(self._toggle_cloud_screen)
        act_orb = menu.addAction("☁ Modo Nube Flotante")
        act_show_bar = menu.addAction("Mostrar barra")
        self._tray_show_bar_act = act_show_bar
        act_mute = menu.addAction("Silenciar / Activar Voz")
        act_noise = menu.addAction("🎧 Alternar Supresor de Ruido")
        act_ind = menu.addAction("Mostrar/Ocultar Rayita de Escritorio")
        act_cur = menu.addAction("Mostrar/Ocultar Cursor de Nova Agent")
        act_stop = menu.addAction("STOP de Emergencia")
        act_quit = menu.addAction("⏻ Cerrar Nova Agent por completo")
        act_show.triggered.connect(self.restore_from_compact)
        act_sky_bar.triggered.connect(self._on_global_skydive_hotkey)
        act_sky_mode.triggered.connect(self._toggle_skydive_silent_mode)
        act_cfg.triggered.connect(self._open_permissions_tab)
        act_orb.triggered.connect(lambda: self.switch_to_compact(force_skydive=True))
        act_show_bar.triggered.connect(self.summon_skydive_bar)
        act_mute.triggered.connect(self._toggle_mute)
        act_noise.triggered.connect(self._toggle_noise_suppression)
        act_ind.triggered.connect(self._toggle_indicator)
        act_cur.triggered.connect(self._toggle_agent_cursor)
        act_stop.triggered.connect(self._trigger_stop)
        act_quit.triggered.connect(self.close_cleanly)
        self._tray_menu = menu
        tray.setContextMenu(menu)
        tray.activated.connect(self._on_tray_activated)
        tray.show()
        return tray

    def _on_tray_activated(self, reason: QSystemTrayIcon.ActivationReason) -> None:
        if reason in (
            QSystemTrayIcon.ActivationReason.Trigger,
            QSystemTrayIcon.ActivationReason.DoubleClick,
        ):
            self.restore_from_compact()

    def _open_permissions_tab(self) -> None:
        self.restore_from_compact()
        if hasattr(self, "_tab_perm"):
            self.tabs.setCurrentWidget(self._tab_perm)

    def _should_keep_skydive_bar_visible_in_voice_mode(self) -> bool:
        return bool(
            self._compact_skydive_mode
            and not self.isVisible()
            and not self._closing
            and not self._resources_released
        )

    def summon_skydive_bar(self) -> bool:
        """Explicit user-initiated summon of the clean floating bar without reactivating revoked Screen AI."""
        if not self.isVisible():
            self._compact_skydive_mode = True
        self.compact_orb.hide()
        if getattr(self, "indicator", None) is not None:
            self.indicator.hide()
        ok = self.skydive_bar.summon_bar(user_initiated=True)
        self.skydive_bar.focus_inline_input()
        self._refresh_cloud_screen_ui()
        return ok

    def switch_to_compact(self, _checked: bool = False, *, force_skydive: bool = False) -> None:
        self.hide()
        if (
            force_skydive
            or (
                bool(getattr(self.runtime.voice, "skydive_silent_mode", False))
                and os.environ.get("QT_QPA_PLATFORM") != "offscreen"
            )
        ):
            self._compact_skydive_mode = True
            self.compact_orb.hide()
            if getattr(self, "indicator", None) is not None:
                self.indicator.hide()
            status = self.skydive_bar.live_state_label if hasattr(self, "skydive_bar") else "Escuchando"
            self.skydive_bar.summon_bar(user_initiated=True)
            self.runtime.event_bus.publish(
                "agent.skydive_bar",
                {"action": "show", "status": status, "text": "", "user_initiated": True, "force_show": True},
            )
            self.skydive_bar.process_pending_events()
            self._refresh_cloud_screen_ui()
            return
        self._compact_skydive_mode = False
        self.compact_orb.show()
        self.compact_orb.raise_()

    def _on_global_skydive_hotkey(self) -> None:
        self.summon_skydive_bar()

    @staticmethod
    def _format_hotkey_label(combo: str) -> str:
        mapping = {
            "ctrl+space": "Ctrl+Space",
            "alt+space": "Alt+Space",
            "ctrl+shift+space": "Ctrl+Shift+Space",
        }
        norm = GlobalSkydiveHotkeyListener._normalize_summon_hotkey(combo)
        return mapping.get(norm, "Ctrl+Space")

    def _on_skydive_hotkey_changed(self, combo: str) -> str:
        chosen = self._skydive_hotkey.set_summon_hotkey(combo)
        if hasattr(self, "skydive_hotkey_combo"):
            idx = self.skydive_hotkey_combo.findData(chosen)
            if idx >= 0 and self.skydive_hotkey_combo.currentIndex() != idx:
                self.skydive_hotkey_combo.blockSignals(True)
                self.skydive_hotkey_combo.setCurrentIndex(idx)
                self.skydive_hotkey_combo.blockSignals(False)
        if hasattr(self, "_tray_sky_bar_act") and self._tray_sky_bar_act is not None:
            self._tray_sky_bar_act.setText(
                f"Escribir en Nova Agent ({self._format_hotkey_label(chosen)})"
            )
        return chosen

    def _on_skydive_hotkey_combo_changed(self) -> None:
        combo = str(self.skydive_hotkey_combo.currentData() or "ctrl+space")
        voice = getattr(self.runtime, "voice", None)
        bus = getattr(self.runtime, "event_bus", None)
        if voice is not None and hasattr(voice, "set_skydive_hotkey"):
            chosen = str(voice.set_skydive_hotkey(combo, event_bus=bus) or combo)
        else:
            if voice is not None:
                voice.skydive_hotkey = GlobalSkydiveHotkeyListener._normalize_summon_hotkey(combo)
            chosen = GlobalSkydiveHotkeyListener._normalize_summon_hotkey(combo)
        self._on_skydive_hotkey_changed(chosen)

    def set_skydive_custom_instructions(self, text: str) -> str:
        clean = str(text or "").strip()[:600]
        voice = getattr(self.runtime, "voice", None)
        bus = getattr(self.runtime, "event_bus", None)
        if voice is not None and hasattr(voice, "set_skydive_custom_instructions"):
            saved = str(voice.set_skydive_custom_instructions(clean, event_bus=bus) or "")
        else:
            if voice is not None:
                voice.skydive_custom_instructions = clean
            saved = clean
        if hasattr(self, "skydive_instructions_input") and self.skydive_instructions_input.text() != saved:
            self.skydive_instructions_input.setText(saved)
        return saved

    def _save_skydive_instructions_from_ui(self) -> str:
        saved = self.set_skydive_custom_instructions(self.skydive_instructions_input.text())
        self.chat_log.append(
            "<i>[Nova Agent] Instrucciones personalizadas actualizadas.</i>"
            if saved
            else "<i>[Nova Agent] Instrucciones personalizadas limpiadas.</i>"
        )
        return saved

    def _show_skydive_instructions_dialog(self, *, text_override: str | None = None) -> str:
        if text_override is not None:
            return self.set_skydive_custom_instructions(text_override)
        cur = str(getattr(self.runtime.voice, "skydive_custom_instructions", "") or "").strip()[:600]
        if os.environ.get("QT_QPA_PLATFORM") == "offscreen":
            return cur
        dlg = QDialog(self)
        dlg.setWindowTitle("Instrucciones — Nova Agent")
        dlg.setMinimumWidth(460)
        lay = QVBoxLayout(dlg)
        lay.addWidget(QLabel("Indicaciones permanentes para Nova Agent (máx. 600 caracteres):"))
        editor = QTextEdit(dlg)
        editor.setPlainText(cur)
        editor.setMaximumHeight(140)
        lay.addWidget(editor)
        btn_row = QHBoxLayout()
        btn_save = QPushButton("Guardar")
        btn_cancel = QPushButton("Cancelar")
        btn_save.clicked.connect(dlg.accept)
        btn_cancel.clicked.connect(dlg.reject)
        btn_row.addStretch(1)
        btn_row.addWidget(btn_cancel)
        btn_row.addWidget(btn_save)
        lay.addLayout(btn_row)
        if dlg.exec() == int(QDialog.DialogCode.Accepted):
            return self.set_skydive_custom_instructions(editor.toPlainText())
        return cur

    @staticmethod
    def _clear_stale_visual_stop_for_fresh_prompt(text: str) -> None:
        """Clears stale prior STOP/pause flags when the user explicitly submits a new non-stop GUI/Skydive prompt."""
        clean = str(text or "").strip().lower()
        if not clean:
            return
        first_tok = clean.split()[0].rstrip(".,!?;:")
        if first_tok in {"detente", "para", "stop", "cancela", "aborta", "pausa", "pausar", "espera"}:
            return
        try:
            from jarvis.tools.visual_agent import clear_visual_pause, clear_visual_safety_stop

            clear_visual_safety_stop()
            clear_visual_pause()
        except Exception:
            pass

    def _new_screen_note(self) -> None:
        """Treat everything in this editor as literal text, never as a desktop command."""
        bar = self.skydive_bar
        dialog = QInputDialog(bar)
        dialog.setWindowTitle("Nova Agents · Anotación en pantalla")
        dialog.setLabelText("Texto de la anotación (hasta 220 caracteres)")
        dialog.setOkButtonText("Mostrar")
        dialog.setCancelButtonText("Cancelar")
        dialog.setMinimumWidth(380)
        field = dialog.findChild(QLineEdit)
        if field is not None:
            field.setMaxLength(220)
            field.setPlaceholderText("Ejemplo: Revisar el total antes de enviar")
        try:
            if dialog.exec() != QDialog.DialogCode.Accepted:
                return
            text = dialog.textValue().strip()
        finally:
            dialog.deleteLater()
        if not text or bar.is_paused or bar.live_state == "stopped":
            return
        result, output = self._execute_ui_step(
            f"ui_note_{time.monotonic_ns()}", "guide_on_screen",
            {"action": "show", "preferred_shape": "note", "text": text},
        )
        if not result.ok or not output.get("ok"):
            bar.controls.notice(output.get("summary_es") or "No se pudo mostrar la anotación. Revisa los permisos.")

    def _submit_skydive_bar_text(self, text: str) -> dict[str, Any] | None:
        clean = str(text or "").strip()
        if not clean:
            return {"ok": False}
        command = clean.casefold().strip(" .!?¡¿")
        lv = getattr(self.runtime, "live_voice", None)
        bar = self.skydive_bar
        if lv is not None and hasattr(lv, "submit_text_command"):
            if (
                command not in ("stop", "para", "detente", "cancela", "cancelar", "pausa", "pausar", "espera")
                and not bar.is_paused
                and bar.live_state != "stopped"
            ):
                overlay = getattr(self, "guidance_overlay", None)
                if overlay is not None and hasattr(overlay, "clear_live_reply_notes"):
                    overlay.clear_live_reply_notes(reason="new_query")
            result = lv.submit_text_command(clean)
            if isinstance(result, dict) and not result.get("ok"):
                return result
            self.chat_log.append(f"<b>Tú</b> {html.escape(clean)}")
            return result

        if command in ("stop", "para", "detente", "cancela", "cancelar"):
            bar._trigger_stop_action()
            return {"ok": True}
        if command in ("pausa", "pausar", "espera"):
            if not bar.is_paused and bar.live_state != "stopped":
                bar._toggle_pause_task_action()
            return {"ok": True}
        if bar.is_paused or bar.live_state == "stopped":
            if command in ("reanuda", "continúa", "continuar"):
                bar._toggle_pause_task_action()
                return {"ok": True}
            return {"ok": False, "paused": True}
        overlay = getattr(self, "guidance_overlay", None)
        if overlay is not None and hasattr(overlay, "clear_live_reply_notes"):
            overlay.clear_live_reply_notes(reason="new_query")
        self.chat_log.append(f"<b>Tú</b> {html.escape(clean)}")
        self._clear_stale_visual_stop_for_fresh_prompt(clean)
        turn = self.runtime.desktop_turns.begin(guide_only(self.runtime.voice))
        req = UserRequest(text=clean, source="skydive_bar", mode=self.runtime.session.mode)
        self.runtime.event_bus.publish("agent.skydive_bar", {"action": "user", "text": clean[-90:]})
        self.runtime.event_bus.publish("agent.thinking", {"active": True})

        def run():
            with bind_turn(turn):
                return self.runtime.orchestrator.run_mission(req)

        if os.environ.get("QT_QPA_PLATFORM") == "offscreen":
            try:
                task = run()
                if not turn.cancelled():
                    self._apply_chat_task_result(task)
            finally:
                self.runtime.event_bus.publish("agent.thinking", {"active": False})
            return {"ok": True}
        fut = self._chat_pool.submit(run)
        self._pending_chat_futures.add(fut)

        def _on_done(done_fut: concurrent.futures.Future[Any]) -> None:
            self._pending_chat_futures.discard(done_fut)
            if turn.cancelled():
                return
            self.runtime.event_bus.publish("agent.thinking", {"active": False})
            try:
                self._chat_result_q.put({"kind": "task", "task": done_fut.result(), "turn": turn})
            except Exception:
                self.runtime.event_bus.publish("agent.skydive_bar", {
                    "action": "text", "show_card": True,
                    "text": "No pude verificar la orden. Revisa el último cambio antes de repetirla.",
                })

        fut.add_done_callback(_on_done)
        return {"ok": True}

    def _show_mobile_bridge_dialog(self) -> None:
        from jarvis.api.routes import _discover_local_lan_ips

        lan_ips = _discover_local_lan_ips()
        port = int(self.runtime.config.api_port)
        lan_enabled = self.runtime.config.api_host in ("0.0.0.0", "::")
        urls = [f"http://{ip}:{port}" for ip in lan_ips] or [f"http://127.0.0.1:{port}"]
        state_line = (
            f"Puente Wi-Fi ACTIVO en 0.0.0.0:{port}"
            if lan_enabled
            else f"Solo local ({self.runtime.config.api_host}:{port}). Para enlazar desde tu celular, abre con Iniciar_NOVA_Puente_Movil.bat o main.py --lan-bridge."
        )
        dlg = QDialog(self)
        dlg.setWindowTitle("Puente Manual para NOVA Android")
        dlg.setMinimumWidth(460)
        lay = QVBoxLayout(dlg)
        lbl_state = QLabel(state_line)
        lbl_state.setWordWrap(True)
        lay.addWidget(lbl_state)
        lay.addWidget(QLabel("URL(s) de tu Laptop (ingresa una en Ajustes ⚙ de la app móvil):"))
        url_box = QLineEdit(urls[0])
        url_box.setReadOnly(True)
        lay.addWidget(url_box)
        if len(urls) > 1:
            extra_lbl = QLabel("Otras IP detectadas: " + ", ".join(urls[1:]))
            extra_lbl.setWordWrap(True)
            lay.addWidget(extra_lbl)
        lay.addWidget(QLabel("Token de acceso (X-Jarvis-Token):"))
        tok_box = QLineEdit(self.runtime.api_token)
        tok_box.setReadOnly(True)
        tok_box.setEchoMode(QLineEdit.EchoMode.PasswordEchoOnEdit)
        lay.addWidget(tok_box)
        btn_row = QHBoxLayout()
        btn_copy = QPushButton("Copiar URL y Token")
        btn_close = QPushButton("Cerrar")

        def _copy() -> None:
            QGuiApplication.clipboard().setText(f"URL={urls[0]}\nTOKEN={self.runtime.api_token}")
            btn_copy.setText("✓ Copiado")

        btn_copy.clicked.connect(_copy)
        btn_close.clicked.connect(dlg.accept)
        btn_row.addWidget(btn_copy)
        btn_row.addWidget(btn_close)
        lay.addLayout(btn_row)
        dlg.exec()

    def _toggle_indicator(self) -> None:
        if self.indicator is None:
            self.indicator = DesktopIndicatorWidget(self.runtime)
        if self.indicator.isVisible():
            self.indicator.hide()
        else:
            self.indicator.show()

    def _toggle_agent_cursor(self) -> None:
        self.agent_cursor.set_manual_visible(not self.agent_cursor.isVisible())

    def restore_from_compact(self) -> None:
        self._compact_skydive_mode = False
        self.compact_orb.hide()
        self.setWindowState(self.windowState() & ~Qt.WindowState.WindowMinimized)
        self.showNormal()
        self.raise_()
        self.activateWindow()

    # ------------------------------------------------------------------ event polling & cleanup
    def _drain_chat_results(self) -> bool:
        handled = False
        try:
            while True:
                item = self._chat_result_q.get_nowait()
                if item.get("turn") and item["turn"].cancelled():
                    continue
                if item.get("kind") == "task":
                    self._apply_chat_task_result(item.get("task"))
                elif item.get("kind") == "error":
                    self.chat_log.append(
                        f"<b style='color:#f87171'>Nova Agent [ERROR]:</b> {html.escape(str(item.get('error') or ''))}"
                    )
                handled = True
        except queue.Empty:
            pass
        return handled

    def _drain_bg_results(self) -> bool:
        handled = False
        try:
            while True:
                item = self._bg_result_q.get_nowait()
                if item.get("kind") == "self_improve_result":
                    self._handle_self_improve_result(
                        action=str(item.get("action") or ""),
                        ok=bool(item.get("ok")),
                        out=item.get("out") if isinstance(item.get("out"), dict) else {},
                        error=str(item.get("error") or ""),
                    )
                handled = True
        except queue.Empty:
            pass
        return handled

    def _poll_voice_events(self) -> None:
        updated = False
        si_updated = False
        flow_updated = False
        try:
            while True:
                ev = self._voice_q.get_nowait()
                kind = ev.get("kind")
                if kind == "active_output":
                    lbl = str(ev.get("voice_label") or ev.get("voice_name") or "").strip()
                    if lbl:
                        self.lbl_active_voice.setText(f"Voz activa: {lbl}")
                    continue
                if kind == "self_improve_event":
                    si_updated = True
                    continue
                if kind == "flow_event":
                    flow_updated = True
                    continue
                if kind == "skydive_mode":
                    silent_on = bool(ev.get("enabled"))
                    self._sync_skydive_silent_ui(silent_on)
                    continue
                if kind == "telemetry_ready":
                    self._refresh_telemetry()
                    continue
                spk = str(ev.get("speaker") or "NOVA")
                txt = str(ev.get("text") or "").strip()
                if txt:
                    col = "#38bdf8" if spk == "Tú" else ("#f59e0b" if ev.get("voice_source") == "fallback" else "#fbbf24")
                    v_lbl = str(ev.get("voice_label") or "").strip()
                    if v_lbl and spk != "Tú":
                        tag = v_lbl
                        self.lbl_active_voice.setText(f"Voz activa: {v_lbl}")
                    else:
                        tag = "voz"
                    self.chat_log.append(f"<b style='color:{col}'>{'Nova Agent' if spk == 'NOVA' else html.escape(spk)} ({html.escape(tag)}):</b> {html.escape(txt)}")
                    updated = True
        except queue.Empty:
            pass

        chat_handled = self._drain_chat_results()
        bg_handled = self._drain_bg_results()
        if si_updated and not bg_handled:
            self._refresh_self_improve_proposals()
        if flow_updated:
            self._refresh_flow_studio()
        if updated and not chat_handled:
            self._refresh_approvals()
            self._refresh_audit()

    def _release_ui_resources(self) -> None:
        if self._resources_released:
            return
        self._resources_released = True
        self._voice_timer.stop()
        for pool_attr, futs_attr in (
            ("_chat_pool", "_pending_chat_futures"),
            ("_bg_pool", "_pending_bg_futures"),
        ):
            pool = getattr(self, pool_attr, None)
            if pool is not None:
                try:
                    pool.shutdown(wait=False, cancel_futures=True)
                except Exception:
                    pass
            futs = getattr(self, futs_attr, None)
            if isinstance(futs, set):
                futs.clear()

        bus = getattr(self.runtime, "event_bus", None)
        if bus is not None and hasattr(bus, "unsubscribe"):
            for sub_attr in ("_voice_sub_id", "_voice_out_sub_id", "_si_sub_id", "_flow_sub_id", "_skydive_mode_sub_id"):
                sub_id = getattr(self, sub_attr, None)
                if sub_id is not None:
                    try:
                        bus.unsubscribe(sub_id)
                    except Exception:
                        pass
                    setattr(self, sub_attr, None)

        if hasattr(self, "_skydive_hotkey") and self._skydive_hotkey is not None:
            self._skydive_hotkey.stop()
        if self.indicator is not None:
            self.indicator.close()
        self.skydive_bar.close()
        self.guidance_overlay.close()
        self.agent_cursor.close()
        self.compact_orb.close()
        self.tray.hide()

    def _nova_window_hwnds(self) -> set[int]:
        hwnds: set[int] = set()
        candidates = (
            self,
            getattr(self, "skydive_bar", None),
            getattr(getattr(self, "skydive_bar", None), "composer", None),
            getattr(getattr(self, "skydive_bar", None), "task_pill", None),
            getattr(self, "guidance_overlay", None),
            getattr(self, "agent_cursor", None),
            getattr(self, "compact_orb", None),
            getattr(self, "indicator", None),
        )
        for widget in candidates:
            if widget is None or not hasattr(widget, "internalWinId"):
                continue
            try:
                wid = int(widget.internalWinId())
                if wid > 0:
                    hwnds.add(wid)
            except Exception:
                continue
        return hwnds

    def _clear_guidance_marks(self, reason: str = "hotkey") -> None:
        turns = getattr(self.runtime, "desktop_turns", None)
        if turns:
            turns.cancel_guide()
        if hasattr(self, "guidance_overlay") and self.guidance_overlay is not None:
            self.guidance_overlay.clear_guidance(reason=reason, notify_bus=False)
        bus = getattr(self.runtime, "event_bus", None)
        if bus is not None and hasattr(bus, "publish"):
            bus.publish("agent.guidance", {"action": "clear", "reason": reason})
        if hasattr(self, "skydive_bar") and self.skydive_bar is not None:
            self.skydive_bar.process_pending_events()

    def _stop_visible_session(self) -> None:
        bar = self.skydive_bar
        if bar.is_active and bar.isVisible() and bar.live_state != "stopped":
            self._trigger_stop()

    def _handle_escape_key(self) -> bool:
        bus = getattr(self.runtime, "event_bus", None)
        if not self._esc_stop_detector.handle_escape_key(event_bus=bus):
            return False
        self._trigger_stop(announced=True)
        return True

    def keyPressEvent(self, event) -> None:  # noqa: N802 - API de Qt
        if event.key() == Qt.Key.Key_Escape and not event.isAutoRepeat():
            if self._handle_escape_key():
                event.accept()
                return
        super().keyPressEvent(event)

    def closeEvent(self, event) -> None:  # noqa: N802 - API de Qt
        if os.environ.get("QT_QPA_PLATFORM") != "offscreen" and not self._closing:
            event.accept()
            self.close_cleanly()
            return
        self._release_ui_resources()
        super().closeEvent(event)

    def close_cleanly(self) -> None:
        if self._closing:
            return
        self._closing = True
        self._force_quit = True
        self.runtime.voice.set_muted(True)
        self._release_ui_resources()
        self.runtime.shutdown()
        try:
            pid_file = instance_pid_path(self.runtime.config.repo_root)
            if pid_file.exists() and pid_file.read_text(encoding="utf-8").strip() == str(os.getpid()):
                pid_file.unlink(missing_ok=True)
        except Exception:
            pass
        QApplication.quit()
        if os.environ.get("QT_QPA_PLATFORM") != "offscreen":
            killer = threading.Timer(2.5, os._exit, args=(0,))
            killer.daemon = True
            killer.start()

    # ------------------------------------------------------------------ top bar handlers
    def _on_mode_changed(self) -> None:
        mode = self.mode_combo.currentData()
        if isinstance(mode, OperatingMode):
            self.runtime.session.mode = mode
            self.chat_log.append(f"<i>[Sistema] Modo cambiado a: {mode.value}</i>")

    def _on_listen_mode_changed(self) -> None:
        lmode = str(self.listen_combo.currentData() or "continuous")
        self.runtime.voice.set_listen_mode(lmode)
        self.chat_log.append(f"<i>[Voz] Modo de escucha: {lmode}</i>")

    def _on_voice_changed(self) -> None:
        vid = str(self.voice_combo.currentData() or "Kore")
        if self.runtime.live_voice is not None and hasattr(self.runtime.live_voice, "switch_voice"):
            chosen = self.runtime.live_voice.switch_voice(vid)
        else:
            chosen = self.runtime.voice.set_voice_name(vid)
        self.lbl_active_voice.setText(f"Voz activa: Voz en vivo · {chosen}")
        self.chat_log.append(f"<i>[Voz] Voz principal seleccionada: {chosen}</i>")

    def _on_fallback_voice_changed(self) -> None:
        fbid = str(self.fallback_voice_combo.currentData() or "Microsoft Sabina Desktop")
        chosen_fb = self.runtime.voice.set_fallback_voice(fbid)
        self.chat_log.append(f"<i>[Voz] Voz de respaldo configurada: {chosen_fb}</i>")

    @staticmethod
    def _call_audio_label(mode: str) -> str:
        low = (mode or "auto").strip().lower()
        if low == "on":
            return "📞 LLAMADAS: SIEMPRE ON"
        if low == "off":
            return "📞 LLAMADAS: OFF"
        return "📞 LLAMADAS: AUTO"

    def _cycle_call_audio_mode(self) -> None:
        order = ("auto", "on", "off")
        cur = str(getattr(self.runtime.voice, "call_audio_mode", "auto") or "auto").lower()
        nxt = order[(order.index(cur) + 1) % len(order)] if cur in order else "auto"
        chosen = self.runtime.voice.set_call_audio_mode(nxt)
        self.btn_call_audio.setText(self._call_audio_label(chosen))
        if self.runtime.live_voice is not None:
            self.runtime.live_voice._sync_loopback_state(force=True)

    def _toggle_mute(self) -> None:
        new_state = not self.runtime.voice.gate.muted
        self.runtime.voice.set_muted(new_state)
        self.btn_mute.setText("🔇 SILENCIADO" if new_state else "🎙 VOZ ACTIVA")

    @staticmethod
    def _noise_suppress_label(enabled: bool) -> str:
        return "🎧 SUPRESOR RUIDO: ON" if enabled else "🎧 SUPRESOR RUIDO: OFF"

    def _toggle_noise_suppression(self) -> None:
        gate = getattr(self.runtime.voice, "gate", None)
        cur = bool(getattr(gate, "noise_suppression_enabled", True))
        new_state = not cur
        setter = getattr(gate, "set_noise_suppression", None)
        if callable(setter):
            try:
                res = setter(new_state)
                if isinstance(res, bool):
                    new_state = res
                else:
                    new_state = bool(getattr(gate, "noise_suppression_enabled", new_state))
            except Exception:
                new_state = bool(getattr(gate, "noise_suppression_enabled", new_state))
        elif gate is not None:
            try:
                gate.noise_suppression_enabled = new_state
            except Exception:
                pass
        self.btn_noise_suppress.setText(self._noise_suppress_label(new_state))
        if hasattr(self, "chat_log"):
            self.chat_log.append(
                f"<i>[Voz] Supresor de ruido de fondo: {'ACTIVO' if new_state else 'DESACTIVADO'}</i>"
            )

    def _sync_skydive_silent_ui(self, enabled: bool) -> None:
        if enabled:
            self.btn_skydive_silent.setText("Nova Agent · SOLO TEXTO")
            self.btn_skydive_silent.setStyleSheet(
                "background: #0c4a6e; border: 1px solid #38bdf8; color: #e0f2fe; font-weight: bold;"
            )
            self.lbl_active_voice.setText("Nova Agent · Solo texto")
            if getattr(self, "indicator", None) is not None and self.indicator.isVisible():
                self.indicator.hide()
            if getattr(self, "compact_orb", None) is not None and self.compact_orb.isVisible():
                self.compact_orb.hide()
        else:
            self.btn_skydive_silent.setText("Nova Agent · VOZ")
            self.btn_skydive_silent.setStyleSheet("")
            cur_v = str(getattr(self.runtime.voice, "voice_name", "Kore") or "Kore")
            self.lbl_active_voice.setText(f"Voz activa: {cur_v} (en vivo)")
            bar = getattr(self, "skydive_bar", None)
            if bar is not None:
                bar.process_pending_events()
            if self._should_keep_skydive_bar_visible_in_voice_mode():
                if getattr(self, "indicator", None) is not None and self.indicator.isVisible():
                    self.indicator.hide()
                if bar is not None and not bar.is_user_dismissed:
                    if not bar.is_active:
                        bar._activate(status="Escuchando", user_initiated=False)
                    elif not bar.isVisible():
                        bar._sync_geometry_and_visibility(should_show=True)
                return
            if (
                getattr(self, "indicator", None) is not None
                and indicator_enabled()
                and not self._closing
                and not self._resources_released
            ):
                self.indicator.show()
            if (
                not self.isVisible()
                and not self._closing
                and not self._resources_released
                and getattr(self, "compact_orb", None) is not None
                and (bar is None or (not bar.isVisible() and not bar.is_user_dismissed))
            ):
                self.compact_orb.show()
                self.compact_orb.raise_()

    def _set_skydive_silent_mode(self, enabled: bool) -> None:
        lv = getattr(self.runtime, "live_voice", None)
        if lv is not None and hasattr(lv, "set_skydive_silent_mode"):
            lv.set_skydive_silent_mode(enabled, source="ui")
        elif hasattr(self.runtime.voice, "set_skydive_silent_mode"):
            self.runtime.voice.set_skydive_silent_mode(
                enabled,
                event_bus=getattr(self.runtime, "event_bus", None),
                source="ui",
            )
        self._sync_skydive_silent_ui(bool(enabled))

    def _toggle_skydive_silent_mode(self) -> None:
        cur = bool(getattr(self.runtime.voice, "skydive_silent_mode", False))
        self._set_skydive_silent_mode(not cur)

    def _refresh_cloud_screen_ui(self) -> None:
        share = getattr(self.runtime, "screen_consent", None)
        enabled = bool(share and share.is_active())
        state = "ON" if enabled and self.runtime.router.screen_cloud_allowed() else ("BLOQUEADA" if enabled else "OFF")
        if hasattr(self, "btn_cloud_screen"):
            self.btn_cloud_screen.setText(f"PANTALLA IA: {state}")
        if hasattr(self, "btn_screen"):
            self.btn_screen.setText("👁 PANTALLA ON" if self.runtime.capture.screen_enabled else "👁 PANTALLA OFF")
        if hasattr(self, "btn_perc_pause"):
            self.btn_perc_pause.setText(
                "⏸ PERCEPCIÓN PAUSADA" if self.runtime.perception.context_store.paused else "▶ PERCEPCIÓN ACTIVA"
            )
        action = getattr(self, "_tray_cloud_screen_act", None)
        if action is not None:
            action.setText(f"Compartir pantalla con IA: {state}")
        if hasattr(self, "skydive_bar"):
            self.skydive_bar.refresh_screen_ai_indicator()

    def _quick_toggle_screen_ai(self) -> bool:
        """1-click Screen AI disable / explicit re-enable from the floating cloud widget."""
        share = getattr(self.runtime, "screen_consent", None)
        if share is None:
            return False
        if share.is_active():
            share.revoke()
            self.runtime.capture.screen_enabled = False
            self._refresh_cloud_screen_ui()
            return False
        if self.runtime.router.offline_only or self.runtime.voice.voice_control_state in ("paused", "stopped"):
            self._refresh_cloud_screen_ui()
            return False
        if not self.runtime.persistent_permissions.is_resource_enabled("screen"):
            self._refresh_cloud_screen_ui()
            return False
        prev_cap = bool(self.runtime.capture.screen_enabled)
        self.runtime.capture.screen_enabled = True
        if self.runtime.perception.context_store.paused:
            self.runtime.perception.resume()
        share.grant()
        if not self.runtime.router.screen_cloud_allowed():
            share.revoke()
            self.runtime.capture.screen_enabled = prev_cap
            self._refresh_cloud_screen_ui()
            return False
        self._refresh_cloud_screen_ui()
        return True

    def _revoke_cloud_screen(self) -> None:
        share = getattr(self.runtime, "screen_consent", None)
        if share is not None:
            share.revoke()
        self._refresh_cloud_screen_ui()

    def _toggle_cloud_screen(self, _checked: bool = False) -> None:
        share = getattr(self.runtime, "screen_consent", None)
        if share is None:
            return
        if share.is_active():
            self._revoke_cloud_screen()
            return
        if self.runtime.router.offline_only:
            QMessageBox.information(self, "Modo offline", "La pantalla no se enviará a la nube mientras Nova Agent esté en modo offline.")
            return
        if not self.runtime.capture.screen_enabled or not self.runtime.persistent_permissions.is_resource_enabled("screen"):
            QMessageBox.information(self, "Permiso de pantalla", "Activa primero la captura local de pantalla.")
            return
        choice = QMessageBox.question(
            self, "Compartir pantalla con IA",
            "¿Permitir que Nova Agent envíe imágenes de la pantalla y el contexto de la tarea al proveedor de IA durante esta sesión? "
            "No se habilita acceso general a otros datos privados. Puedes detenerlo desde esta opción, el botón STOP o al salir.",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, QMessageBox.StandardButton.No,
        )
        if choice != QMessageBox.StandardButton.Yes:
            return
        share.grant()
        if not self.runtime.router.screen_cloud_allowed():
            share.revoke()
            QMessageBox.information(self, "Pantalla IA bloqueada", "La política, la pausa o el presupuesto impiden compartir pantalla.")
        self._refresh_cloud_screen_ui()

    def _toggle_screen(self) -> None:
        self.runtime.capture.screen_enabled = not self.runtime.capture.screen_enabled
        if not self.runtime.capture.screen_enabled:
            self._revoke_cloud_screen()
        self.btn_screen.setText("👁 PANTALLA ON" if self.runtime.capture.screen_enabled else "👁 PANTALLA OFF")

    def _toggle_perception_pause(self) -> None:
        if self.runtime.perception.context_store.paused:
            self.runtime.perception.resume()
            self.btn_perc_pause.setText("▶ PERCEPCIÓN ACTIVA")
        else:
            self.runtime.perception.pause()
            self._revoke_cloud_screen()
            self.btn_perc_pause.setText("⏸ PERCEPCIÓN PAUSADA")
        self._refresh_cloud_screen_ui()

    def _trigger_stop(self, *, announced: bool = False) -> None:
        self._revoke_cloud_screen()
        self.runtime.capture.screen_enabled = False
        try:
            from jarvis.tools.visual_agent import trigger_visual_safety_stop

            trigger_visual_safety_stop(event_bus=None)
        except Exception:
            pass
        try:
            from jarvis.tools.windows_control import release_all_held_inputs

            release_all_held_inputs()
        except Exception:
            pass
        lv = getattr(self.runtime, "live_voice", None)
        if lv is None and hasattr(self.runtime.voice, "set_voice_control_state"):
            self.runtime.voice.set_voice_control_state("stopped")
        voice_op_was_active = False
        if lv is not None:
            voice_op_was_active = bool(
                getattr(lv, "_visual_op_inflight", False) or getattr(lv, "_local_text_inflight", False)
            )
            if hasattr(lv, "_visual_paused"):
                try:
                    lv._visual_paused = False
                except Exception:
                    pass
            if hasattr(lv, "stop_session"):
                try:
                    lv.stop_session(reason="Botón STOP presionado en GUI", source="desktop_gui")
                except Exception:
                    pass
            elif hasattr(lv, "interrupt_audio"):
                lv.interrupt_audio()
        self.runtime.perception.emergency_stop()
        self.btn_perc_pause.setText("⏸ PERCEPCIÓN PAUSADA")
        if hasattr(self, "guidance_overlay") and self.guidance_overlay is not None:
            self.guidance_overlay.clear_guidance(reason="safety_stop")
        res = self.runtime.orchestrator.stop_all("Botón STOP presionado en GUI")
        bus = getattr(self.runtime, "event_bus", None)
        if bus is not None and hasattr(bus, "publish"):
            if not announced:
                bus.publish("agent.safety_stop", {"source": "desktop_gui", "state": "stopped", "screen_revoked": True})
            bus.publish("agent.guidance", {"action": "clear", "reason": "safety_stop"})
        if hasattr(self, "skydive_bar"):
            self.skydive_bar.process_pending_events()
        self._refresh_cloud_screen_ui()
        cancelled_tasks = list(res.get("cancelled_tasks") or []) if isinstance(res, dict) else []
        cancelled_ops = list(res.get("cancelled_operations") or []) if isinstance(res, dict) else []
        if voice_op_was_active and not cancelled_ops:
            cancelled_ops.append("voice_visual_active")
            if "voice_visual_active" not in cancelled_tasks:
                cancelled_tasks.append("voice_visual_active")
        if cancelled_ops:
            self.chat_log.append(
                f"<b style='color:#f87171'>[STOP]</b> Tareas canceladas: {cancelled_tasks} "
                f"| Operaciones voz/visual canceladas: {cancelled_ops}"
            )
        else:
            self.chat_log.append(f"<b style='color:#f87171'>[STOP]</b> Tareas canceladas: {cancelled_tasks}")

    # ------------------------------------------------------------------ permissions
    def _on_resource_perm_changed(self, resource: str, enabled: bool) -> None:
        self.runtime.persistent_permissions.set_resource_permission(resource, enabled)
        if resource == "screen":
            self.runtime.capture.screen_enabled = enabled
            if not enabled:
                self._revoke_cloud_screen()
            self.btn_screen.setText("👁 PANTALLA ON" if enabled else "👁 PANTALLA OFF")
        elif resource == "microphone":
            self.runtime.voice.set_muted(not enabled)
            self.btn_mute.setText("🔇 SILENCIADO" if not enabled else "🎙 VOZ ACTIVA")
        self._refresh_permissions()

    def _grant_selected_tool(self, ttl_minutes: int | None) -> None:
        tname = str(self.perm_tool_combo.currentData() or "")
        try:
            self.runtime.persistent_permissions.grant_tool_permission(tname, ttl_minutes=ttl_minutes)
            self.chat_log.append(
                f"<i>[Permisos] Concedido '{tname}' ({'permanente' if not ttl_minutes else f'{ttl_minutes} min'}).</i>"
            )
        except ValueError as exc:
            self.chat_log.append(f"<span style='color:#f87171'>[Permisos] {exc}</span>")
        self._refresh_permissions()

    def _revoke_selected_tool(self) -> None:
        tname = str(self.perm_tool_combo.currentData() or "")
        self.runtime.persistent_permissions.revoke_tool_permission(tname)
        self._refresh_permissions()

    def _revoke_all_perms(self) -> None:
        self.runtime.persistent_permissions.revoke_all()
        self._refresh_permissions()

    def _add_allowed_app(self) -> None:
        app_name = self.perm_app_input.text().strip()
        if app_name:
            self.runtime.persistent_permissions.allow_application(app_name)
            self.perm_app_input.clear()
            self._refresh_permissions()

    def _refresh_permissions(self) -> None:
        snap = self.runtime.persistent_permissions.snapshot()
        lines = [
            f"Recursos activos: {snap['resources']}",
            f"Aplicaciones permitidas: {snap['allowed_applications']}",
            "\nPermisos por herramienta (persistentes / temporales):",
        ]
        for k, v in snap["tool_grants"].items():
            lines.append(f"  - {k}: scope={v['scope']} | expires={v['expires_at']}")
        if not snap["tool_grants"]:
            lines.append("  (ninguno extra otorgado todavía; aplican reglas base R0-R3)")
        self.perm_view.setPlainText("\n".join(lines))

    # ------------------------------------------------------------------ trading
    def _refresh_trading(self) -> None:
        rep = self.runtime.paper_trading.report()
        lines = [
            f"Modo: {rep['mode']} (sin dinero real)",
            f"Saldo Paper: ${rep['cash_usd']} USD | PnL Realizado: ${rep['realized_pnl']} USD",
            f"Posiciones abiertas: {rep['positions']}",
            f"Operaciones cerradas: {len(rep['closed_trades'])}",
        ]
        self.trd_view.setPlainText("\n".join(lines))

    def _reset_paper_portfolio(self) -> None:
        self.runtime.paper_trading.reset(10000.0)
        self._refresh_trading()

    def _run_trading_preview(self) -> None:
        sym = self.trd_symbol.text().strip() or "BTC"
        mkt = fetch_market_analysis(sym, interval="1d", range_period="6mo")
        if not mkt.get("ok"):
            self.trd_view.setPlainText(f"No se pudo consultar mercado para {sym}: {mkt.get('error')}")
            return
        bt = run_strategy_backtest(mkt["closes"])
        ind = mkt["indicators"]
        self.trd_view.setPlainText(
            f"Activo: {mkt['symbol']} | Precio: {ind['last_price']} | Tendencia: {ind['trend']} | RSI(14): {ind['rsi_14']}\n"
            f"Backtest EMA 9/21+RSI ({bt['candles']} velas): Retorno={bt['total_return_pct']}% vs Buy&Hold={bt['buy_and_hold_pct']}%\n"
            f"Max Drawdown: {bt['max_drawdown_pct']}% | Win Rate: {bt['win_rate_pct']}% | Trades: {bt['trades_count']}"
        )

    def _run_investment_decision(self, *, auto_execute_paper: bool = False) -> None:
        sym = self.trd_symbol.text().strip() or "BTC"
        res, out = self._execute_ui_step(
            "ui_trading_decision",
            "evaluate_investment_decision",
            {"symbol": sym, "risk_percent": 1.5, "auto_execute_paper": auto_execute_paper},
        )
        if not res.ok or not out.get("ok"):
            self.trd_view.setPlainText(
                f"No se pudo evaluar decisión para {sym}: {out.get('error') or (res.error.message if res.error else 'Error')}"
            )
            return
        lines = [
            f"VEREDICTO {out['symbol']}: {out['verdict']} | Score: {out['conviction_score']}/100 (Confianza {out['confidence_pct']}%)",
            f"Entrada: {out['entry_price']} | Stop Loss: {out['stop_loss']} | TP1: {out['take_profit_1']} | TP2: {out['take_profit_2']}",
            f"Capital sugerido: ${out['recommended_capital_usd']} USD | R:R {out['position_plan'].get('rr_ratio')}:1 | Sharpe: {out['risk_metrics'].get('sharpe_ratio')}",
            "Tesis cuantitativa:",
            *[f"  • {t}" for t in out.get("thesis", [])],
        ]
        if out.get("paper_execution"):
            lines.append(f"Ejecución Paper: {out['paper_execution']}")
        rep = self.runtime.paper_trading.report()
        lines.append(f"Portafolio Paper -> Cash: ${rep['cash_usd']} USD | Posiciones: {rep['positions']}")
        self.trd_view.setPlainText("\n".join(lines))

    def _run_quant_forecast_from_ui(self) -> None:
        sym = self.trd_symbol.text().strip() or "BTC"
        res, out = self._execute_ui_step(
            "ui_quant_forecast",
            "forecast_market_regime_and_risk",
            {"symbol": sym, "horizon_days": 21},
        )
        if not res.ok or not out.get("ok"):
            self.trd_view.setPlainText(
                f"No se pudo calcular pronóstico quant para {sym}: {out.get('error') or (res.error.message if res.error else 'Error')}"
            )
            return
        tr = out["tail_risk"]
        pp = out["position_plan"]
        pr = out["probabilities"]
        sc = out["scenarios"]
        self.trd_view.setPlainText(
            "\n".join([
                f"QUANT INSTITUCIONAL {out['symbol']} ({out['horizon_days']}d): {out['strategic_verdict']} (Score {out['conviction_score']}/100)",
                f"Hurst={out['hurst_exponent']} ({out['market_dynamics']}) | {out['volatility_regime']} ({out['annualized_volatility_pct']}% anual)",
                f"VaR95={tr['var_95_pct']}% | CVaR95={tr['cvar_95_pct']}% | CVaR99={tr['cvar_99_pct']}% | MaxDD={tr['max_expected_drawdown_pct']}%",
                f"Prob. Alcista={pr['prob_upside_pct']}% | Retorno esperado={pr['expected_return_pct']}% | Half-Kelly={pp['half_kelly_pct']}% (${pp['recommended_position_usd']})",
                f"Entrada={pp['entry_price']} | SL={pp['stop_loss']} | TP1={pp['take_profit_1']} | TP2={pp['take_profit_2']}",
                f"Escenario Alcista P85={sc['bull_breakout_p85']['target_price']} | Base P50={sc['base_trajectory_p50']['target_price']}",
            ])
        )

    def _run_global_scanner(self) -> None:
        cash = float(self.runtime.paper_trading.report().get("cash_usd") or 10000.0)
        res = scan_market_opportunities(capital_usd=cash)
        if not res.get("ok"):
            self.trd_view.setPlainText(f"Error en escáner global: {res.get('error')}")
            return
        lines = [
            f"Régimen de mercado: {res['market_regime']} | Activos analizados: {res['scanned_count']} | Capital: ${res['capital_usd']} USD",
            f"Mejor oportunidad: {res['top_pick']['symbol']} ({res['top_pick']['verdict']}, Score {res['top_pick']['conviction_score']})",
            "\nAsignación recomendada de portafolio:",
        ]
        for a in res.get("portfolio_allocation", []):
            lines.append(f"  - {a['symbol']}: {a['allocation_pct']}% (${a['amount_usd']} USD) — {a['verdict']}")
        lines.append("\nRanking completo:")
        for r in res.get("ranking", []):
            lines.append(
                f"  * {r['symbol']}: {r['verdict']} | Score {r['conviction_score']} | Sharpe {r['sharpe_ratio']} | Entrada {r['entry_price']}"
            )
        self.trd_view.setPlainText("\n".join(lines))

    def _execute_ai_paper_decision(self) -> None:
        self._run_investment_decision(auto_execute_paper=True)

    def _run_scenario_prediction(self) -> None:
        sym = self.trd_symbol.text().strip() or "BTC"
        res, out = self._execute_ui_step(
            "ui_scenario_prediction",
            "simulate_future_scenarios",
            {"symbol": sym, "horizon_days": 30},
        )
        if not res.ok or not out.get("ok"):
            self.trd_view.setPlainText(
                f"No se pudo simular escenarios para {sym}: {out.get('error') or (res.error.message if res.error else 'Error')}"
            )
            return
        bull, base, bear = out["bull_case"], out["base_case"], out["bear_case"]
        plan_if = out.get("if_then_plan") or {}
        lines = [
            f"DECISIÓN AUTÓNOMA {out['symbol']} ({out['horizon_days']}d): {out['own_decision']} | Score {out['conviction_score']}/100",
            f"Probabilidad ganancia: {out['prob_profit_pct']}% | TP antes SL: {out['prob_hit_tp_before_sl_pct']}% | EV: {out['expected_value_pct']}%",
            f"Escenario Alcista (P80): {bull['target_price']} ({bull['return_pct']}%) | {bull['catalyst']}",
            f"Escenario Base (P50): {base['target_price']} ({base['return_pct']}%) | Banda {base['band_p35_p65']}",
            f"Escenario Bajista (P20 / VaR95): {bear['target_price']} ({bear['return_pct']}%) | VaR95={bear['var95_price']} | SL={bear['invalidation_sl']}",
            f"Si rompe arriba: {plan_if.get('if_bull_breakout', '')}",
            f"Si retrocede: {plan_if.get('if_pullback', '')}",
            f"Si invalida: {plan_if.get('if_invalidation', '')}",
        ]
        self.trd_view.setPlainText("\n".join(lines))

    # ------------------------------------------------------------------ ecosystem & meetings
    def _refresh_ecosystem(self) -> None:
        mons = self.runtime.capture.list_monitors()
        profs = list_chrome_profiles()
        mp_st = self.runtime.meet_participant.status()
        perc_health = self.runtime.perception.health_snapshot()
        perc_summary = self.runtime.perception.context_store.compact_voice_summary()
        conns = self.runtime.integrations.list_status()
        tools = self.runtime.registry.list_specs()
        lines = [
            f"Visión pantalla: enabled={self.runtime.capture.screen_enabled} | last_ok={self.runtime.capture.last_capture_ok} | ventana='{self.runtime.capture.last_window_title}'",
            f"Percepción Continua v5.0: running={perc_health['running']} | paused={perc_health['paused']} | recuperaciones={perc_health['suspend_recoveries']} | backend={perc_health['vision_backends']['active_backend']}",
            perc_summary,
            f"Monitores detectados ({len(mons)}): {mons[:4]}",
            f"Perfiles Chrome descubiertos: {len(profs)}",
            f"Malla Multiagente Activa: {len(self.runtime.supervisor.specialists)} roles especializados (router único de baja RAM)",
            f"Participante Meet Autónomo: perfil='{mp_st['profile_dir']}' | sesion_guardada={mp_st['has_saved_profile_state']} | en_llamada={mp_st['is_active_in_call']} | integrantes={mp_st['participants']}",
            "\nConectores e Integraciones Modulares:",
        ]
        for c in conns:
            lines.append(
                f"  - {c['name']} [{c['category']}]: configured={c['configured']} (faltantes={c['missing_secrets']})"
            )
        lines.append(f"\nCatálogo de Herramientas ({len(tools)}):")
        for sp in tools:
            lines.append(f"  - [{sp.risk_level.value}] {sp.name}: {sp.description}")
        self.eco_view.setPlainText("\n".join(lines))

    def _join_meeting_from_ui(self) -> None:
        link = self.meet_link_in.text().strip()
        res, out = self._execute_ui_step(
            "ui_meet_join",
            "join_video_meeting",
            {
                "link_or_code": link,
                "as_participant": True,
                "participant_name": "NOVA",
                "mute_mic_on_join": False,
                "disable_cam_on_join": True,
            },
        )
        self.chat_log.append(
            f"<i>[Videollamada Participante] {out.get('platform', 'meet')}: estado={out.get('meeting_status', res.ok)}</i>"
        )

    def _setup_agent_meet_account_from_ui(self) -> None:
        _res, out = self._execute_ui_step(
            "ui_meet_acct",
            "setup_agent_meeting_account",
            {"url": "https://accounts.google.com"},
        )
        self.chat_log.append(
            f"<i>[Cuenta Propia Nova Agent] Perfil aislado abierto ({out.get('profile_dir', '')}). Inicia sesión una sola vez con la cuenta de Google del agente.</i>"
        )

    def _toggle_meeting_mic_from_ui(self) -> None:
        _res, out = self._execute_ui_step(
            "ui_meet_mic",
            "control_video_meeting",
            {"action": "toggle_mic"},
        )
        self.chat_log.append(f"<i>[Videollamada] Micrófono alternado ({out.get('method', 'ok')}).</i>")

    def _leave_meeting_from_ui(self) -> None:
        _res, out = self._execute_ui_step(
            "ui_meet_leave",
            "control_video_meeting",
            {"action": "leave"},
        )
        self.chat_log.append(f"<i>[Videollamada] Salida solicitada ({out.get('method', 'ok')}).</i>")

    # ------------------------------------------------------------------ chat & missions
    def _apply_chat_task_result(self, task: Any) -> None:
        if task is None:
            return
        resp_text = str(getattr(task, "response_text", "") or "")
        status_val = task.status.value if hasattr(task.status, "value") else str(task.status)
        self.chat_log.append(f"<b style='color:#fbbf24'>Nova Agent [{status_val}]:</b> {html.escape(resp_text)}")
        if self.runtime.live_voice is not None and not self.runtime.voice.gate.muted:
            self.runtime.live_voice.say_text(resp_text)
        elif (getattr(task, "source", "") == "skydive_bar" or
                bool(getattr(self.runtime.voice, "skydive_silent_mode", False))) and resp_text.strip():
            clean = resp_text.strip()[:420]
            req_txt = str(
                getattr(task, "user_text", "")
                or getattr(task, "instruction", "")
                or getattr(task, "goal", "")
                or ""
            )
            from jarvis.voice.live_session import classify_screen_note_eligibility

            elig = classify_screen_note_eligibility(
                req_txt,
                clean,
                had_tool_call=True,
                all_tools_ok=(status_val == "succeeded"),
                needs_user_notice=(status_val != "succeeded"),
                voice_mode_active=bool(
                    self.runtime.live_voice is not None
                    and not bool(getattr(self.runtime.voice, "skydive_silent_mode", False))
                    and not bool(getattr(self.runtime.voice.gate, "muted", False))
                ),
            )
            if elig["show"]:
                ttl_s = max(5.5, min(12.0, 4.5 + 0.04 * len(clean)))
                note_id = f"skydive_reply_typed_{int(time.monotonic() * 1000)}"
                self.runtime.event_bus.publish(
                    "agent.guidance",
                    {
                        "action": "show",
                        "note_id": note_id,
                        "localization_source": "skydive_live_reply",
                        "is_live_reply": True,
                        "keep_visible": False,
                        "ttl_seconds": ttl_s,
                        "replace_live_replies": True,
                        "annotations": [
                            {
                                "shape": "note",
                                "note_id": note_id,
                                "text": clean,
                                "streaming": False,
                                "keep_visible": False,
                                "ttl_seconds": ttl_s,
                                "localization_source": "skydive_live_reply",
                                "is_live_reply": True,
                            }
                        ],
                    },
                )
            self.runtime.event_bus.publish(
                "agent.skydive_bar",
                {
                    "action": "text",
                    "text": clean,
                    "streaming": False,
                    "show_card": False,
                    "suppress_card": True,
                },
            )
        self._render_task_evidence(task)
        self._refresh_approvals()
        self._refresh_audit()

    def wait_for_pending_chat(self, timeout_s: float = 10.0) -> bool:
        deadline = time.perf_counter() + max(0.05, float(timeout_s))
        while True:
            pending = [f for f in list(self._pending_chat_futures) if not f.done()]
            if not pending:
                self._drain_chat_results()
                return True
            if time.perf_counter() >= deadline:
                self._drain_chat_results()
                return False
            concurrent.futures.wait(pending, timeout=0.05, return_when=concurrent.futures.FIRST_COMPLETED)
            self._drain_chat_results()

    def wait_for_pending_background_tasks(self, timeout_s: float = 15.0) -> bool:
        deadline = time.perf_counter() + max(0.05, float(timeout_s))
        while True:
            pending = [f for f in list(self._pending_bg_futures) if not f.done()]
            if not pending:
                self._drain_bg_results()
                return True
            if time.perf_counter() >= deadline:
                self._drain_bg_results()
                return False
            concurrent.futures.wait(pending, timeout=0.05, return_when=concurrent.futures.FIRST_COMPLETED)
            self._drain_bg_results()

    def _send_prompt(self, _checked: bool = False, *, async_mode: bool | None = None) -> None:
        text = self.prompt_input.text().strip()
        if not text:
            return
        t0 = time.perf_counter()
        if self.runtime.voice.voice_control_state in ("paused", "stopped"):
            self.chat_log.append("Usa ▶ en la barra de Nova Agent para reanudar. Conservé el borrador.")
            return
        self.prompt_input.clear()
        self.chat_log.append(f"<b style='color:#38bdf8'>Tú:</b> {html.escape(text)}")
        self._clear_stale_visual_stop_for_fresh_prompt(text)
        req = UserRequest(text=text, source="gui", mode=self.runtime.session.mode)
        turn = self.runtime.desktop_turns.begin(guide_only(self.runtime.voice))

        def run_prompt():
            with bind_turn(turn):
                return self.runtime.orchestrator.run_mission(req)

        use_async = (os.environ.get("QT_QPA_PLATFORM") != "offscreen") if async_mode is None else bool(async_mode)
        profiler = getattr(self.runtime.voice, "async_profiler", None)

        if not use_async:
            task = run_prompt()
            if not turn.cancelled():
                self._apply_chat_task_result(task)
            if profiler is not None:
                profiler.record_ui_dispatch((time.perf_counter() - t0) * 1000.0)
            return

        fut = self._chat_pool.submit(run_prompt)
        self._pending_chat_futures.add(fut)
        if profiler is not None:
            profiler.set_active_async_tasks(len(self._pending_chat_futures))

        def _on_done(done_fut: concurrent.futures.Future[Any]) -> None:
            self._pending_chat_futures.discard(done_fut)
            if profiler is not None:
                profiler.set_active_async_tasks(len(self._pending_chat_futures))
            if turn.cancelled():
                return
            try:
                self._chat_result_q.put({"kind": "task", "task": done_fut.result(), "turn": turn})
            except Exception as exc:
                self._chat_result_q.put({"kind": "error", "error": f"{type(exc).__name__}: {str(exc)[:180]}"})

        fut.add_done_callback(_on_done)
        if profiler is not None:
            profiler.record_ui_dispatch((time.perf_counter() - t0) * 1000.0)

    def _render_task_evidence(self, task: Any) -> None:
        lines = [f"Misión: {task.task_id} | Estado: {task.status.value}"]
        if task.plan:
            for st in task.plan.steps:
                lines.append(
                    f"  - Paso {st.step_id} ({st.tool_name}): estado={st.status.value} | esperado={st.expected_outcome}"
                )
        for ev in task.evidence:
            lines.append(
                f"  ✓ Evidencia [{ev['tool_name']}]: verificado={ev['verified']} | estrategia={ev['verification_strategy']} | {ev['evidence']}"
            )
        self.evidence_box.setPlainText("\n".join(lines))

    # ------------------------------------------------------------------ approvals & telemetry
    def _refresh_approvals(self) -> None:
        self.apr_list.clear()
        for a in self.runtime.approvals.list_pending():
            item = QListWidgetItem(f"[{a.risk_level.value}] {a.tool_name} ({a.approval_id}) — {a.arguments_preview}")
            item.setData(Qt.ItemDataRole.UserRole, a.approval_id)
            self.apr_list.addItem(item)

    def _decide_selected_approval(self, approve: bool) -> None:
        item = self.apr_list.currentItem()
        if not item:
            return
        apr_id = item.data(Qt.ItemDataRole.UserRole)
        grant = self.runtime.approvals.decide(apr_id, approve=approve)
        if approve and grant:
            t = self.runtime.orchestrator.resume_with_approval(grant.task_id, grant.approval_id)
            if t:
                self.chat_log.append(f"<b style='color:#34d399'>[Aprobado]</b> {t.response_text}")
                self._render_task_evidence(t)
        self._refresh_approvals()

    def _refresh_telemetry_fast(self) -> None:
        hw_fast = collect_fast_world_facts()
        vm = psutil.virtual_memory()
        router = self.runtime.router
        if hasattr(router, "circuit_status_fast"):
            prov = router.circuit_status_fast()
        else:
            prov = router.circuit_status()
        gov = self.runtime.governor.snapshot()
        ha = gov["hardware_adaptation"]
        led = gov["cost_ledger"]
        lines = [
            f"OS: {platform.system()} {platform.release()} | CPU: cargando… ({psutil.cpu_percent(interval=None)}%)",
            f"RAM: {round(vm.available / (1024**3), 2)} GB libres / {round(vm.total / (1024**3), 2)} GB ({hw_fast['ram_used_pct']}%)",
            f"Disco C: {hw_fast['disk_free_gb']} GB libres",
            f"Gobernador Hardware/Costos: tier={ha['recommended_tier']} | max_workers={ha['max_concurrent_workers']} | ahorro={ha['energy_saver_mode']} | gasto=${led['estimated_usd']}/${gov['daily_usd_limit']} USD",
            "\nProveedores de Modelos:",
        ]
        for k, v in prov.items():
            lines.append(f"  - {k}: kind={v['kind']} | available={v['available']} | circuit={v['state']}")
        self.tel_view.setPlainText("\n".join(lines))

    def _warm_full_telemetry_bg(self) -> None:
        time.sleep(0.35)
        if self._closing or self._resources_released:
            return
        try:
            collect_real_hardware_telemetry()
        except Exception:
            return
        if not self._closing and not self._resources_released:
            self._voice_q.put({"kind": "telemetry_ready"})

    def _refresh_telemetry(self) -> None:
        hw = collect_real_hardware_telemetry()
        prov = self.runtime.router.circuit_status()
        gov = self.runtime.governor.snapshot()
        ha = gov["hardware_adaptation"]
        led = gov["cost_ledger"]
        lines = [
            f"OS: {hw['os']} | CPU: {hw['cpu']['name']} ({hw['cpu']['usage_percent']}%)",
            f"RAM: {hw['ram']['available_gb']} GB libres / {hw['ram']['total_gb']} GB ({hw['ram']['used_percent']}%)",
            f"Disco C: {hw['disk_c']['free_gb']} GB libres / {hw['disk_c']['total_gb']} GB",
            f"GPUs: {hw['gpu']['adapters']} | CUDA VRAM disponible: {hw['gpu']['cuda_vram_available']}",
            f"Sensor Térmico: available={hw['temperatures']['available']} | Batería: {hw['battery']}",
            f"Gobernador Hardware/Costos: tier={ha['recommended_tier']} | max_workers={ha['max_concurrent_workers']} | ahorro={ha['energy_saver_mode']} | gasto=${led['estimated_usd']}/${gov['daily_usd_limit']} USD",
            "\nProveedores de Modelos:",
        ]
        for k, v in prov.items():
            lines.append(f"  - {k}: kind={v['kind']} | available={v['available']} | circuit={v['state']}")
        self.tel_view.setPlainText("\n".join(lines))

    # ------------------------------------------------------------------ memory & learning
    def _refresh_memory(self) -> None:
        self.mem_list.clear()
        q = self.mem_search.text().strip()
        for m in self.runtime.store.query_memory(q, limit=25):
            self.mem_list.addItem(f"[{m.layer}] {m.key}: {m.content} (fuente={m.source})")
        q_low = q.lower()
        for s in self.runtime.hermes.list_skills():
            if not q_low or q_low in f"{s['name']} {s['description']}".lower():
                self.mem_list.addItem(
                    f"[SKILL v{s['version']}] {s['name']} — {s['description']} (usos={s['usage_count']})"
                )
        for p in self.runtime.hermes.profile.compact_summary(max_items=6):
            if not q_low or q_low in p.lower():
                self.mem_list.addItem(f"[PERFIL] {p}")

    def _learn_from_ui(self) -> None:
        txt = self.learn_text_in.text().strip()
        if not txt:
            return
        topic = self.learn_topic_in.text().strip()
        out = self.runtime.learning.learn(topic, txt, source="ui_taught")
        if out.get("ok"):
            self.learn_topic_in.clear()
            self.learn_text_in.clear()
            self.chat_log.append(f"<i>[Aprendizaje] Captado [{out['category']}]: {out['learned_preview']}</i>")
            self._refresh_memory()

    def _deep_learn_from_ui(self) -> None:
        txt = self.learn_text_in.text().strip()
        if not txt:
            return
        topic = self.learn_topic_in.text().strip()
        res, out = self._execute_ui_step(
            "ui_deep_learn",
            "deep_self_learn",
            {"topic": topic or txt[:48], "experience_or_text": txt, "domain": "general"},
        )
        if res.ok and out.get("ok"):
            self.learn_topic_in.clear()
            self.learn_text_in.clear()
            self.chat_log.append(
                f"<i>[Auto-Aprendizaje Profundo] Aristas={out.get('total_graph_edges')} | {out.get('core_principle', '')}</i>"
            )
            self._refresh_memory()

    def _deep_research_from_ui(self) -> None:
        q = self.learn_text_in.text().strip() or self.learn_topic_in.text().strip()
        if not q:
            return
        res, out = self._execute_ui_step(
            "ui_deep_reason",
            "deep_reason_world_model",
            {"problem_or_question": q, "domain": "general"},
        )
        if res.ok and out.get("ok"):
            self.chat_log.append(
                f"<b style='color:#38bdf8'>[Razonamiento Profundo ({out.get('confidence_pct')}%)]</b> {out.get('recommended_decision', '')}"
            )

    # ------------------------------------------------------------------ supervised self-improvement
    def _set_self_improve_busy(self, busy: bool, status_text: str | None = None) -> None:
        self._si_busy = busy
        for btn in (
            self.btn_si_cycle,
            self.btn_si_apply,
            self.btn_si_reject,
            self.btn_si_rollback,
            self.btn_si_refresh,
        ):
            btn.setEnabled(not busy)
        if status_text is not None:
            self.si_status_lbl.setText(status_text)

    def _format_proposal_preview(self, prop: dict[str, Any]) -> str:
        pid = str(prop.get("proposal_id") or "")
        status = str(prop.get("status") or "unknown")
        badge = _PROPOSAL_STATUS_BADGES.get(status, status.upper())
        target = str(prop.get("target_file") or "")
        goal = str(prop.get("improvement_goal") or "")
        source = str(prop.get("source") or "user_request")
        has_patch = bool(prop.get("has_concrete_patch"))
        lines = [
            f"Propuesta: {pid}  [{badge}]",
            f"Archivo:   {target}",
            f"Objetivo:  {goal}",
            f"Origen:    {source} | Parche concreto: {'Sí' if has_patch else 'No (conceptual)'}",
        ]
        if prop.get("created_at"):
            lines.append(f"Creada:    {prop['created_at']}")
        if prop.get("rejection_reason"):
            lines.append(f"Motivo rechazo: {prop['rejection_reason']}")
        if prop.get("verification_output"):
            lines.append(f"Verificación: {prop['verification_output']}")
        diff = str(prop.get("diff_preview") or "").strip()
        if diff:
            lines.append("\n--- Vista previa de diff ---")
            lines.append(diff)
        else:
            lines.append(
                "\n(Propuesta conceptual sin parche concreto todavía; requiere `patch_target` antes de aplicar.)"
            )
        return "\n".join(lines)

    def _on_self_improve_proposal_selected(
        self,
        current: QListWidgetItem | None,
        _previous: QListWidgetItem | None = None,
    ) -> None:
        if current is None:
            self.si_diff_preview.clear()
            return
        prop = current.data(Qt.ItemDataRole.UserRole)
        if isinstance(prop, dict):
            self.si_diff_preview.setPlainText(self._format_proposal_preview(prop))
        else:
            self.si_diff_preview.clear()

    def _selected_proposal(self) -> dict[str, Any] | None:
        item = self.si_proposals_list.currentItem()
        if item is None:
            return None
        data = item.data(Qt.ItemDataRole.UserRole)
        return data if isinstance(data, dict) else None

    def _find_first_proposal_with_status(self, status: str) -> dict[str, Any] | None:
        for idx in range(self.si_proposals_list.count()):
            it = self.si_proposals_list.item(idx)
            data = it.data(Qt.ItemDataRole.UserRole) if it is not None else None
            if isinstance(data, dict) and str(data.get("status") or "") == status:
                return data
        return None

    def _refresh_self_improve_proposals(
        self,
        *,
        select_proposal_id: str = "",
        preserve_status: bool = False,
    ) -> None:
        prev_selected = select_proposal_id
        if not prev_selected:
            cur = self._selected_proposal()
            if cur is not None:
                prev_selected = str(cur.get("proposal_id") or "")

        eng = getattr(self.runtime, "self_improver", None)
        if eng is None:
            self.si_proposals_list.clear()
            self.si_diff_preview.clear()
            self.si_status_lbl.setText("Automejora Supervisada no inicializada en este runtime.")
            return

        listing = eng.list_proposals()
        raw_proposals = list(listing.get("proposals") or [])
        pending = [p for p in reversed(raw_proposals) if p.get("status") == "pending_approval"]
        others = [p for p in reversed(raw_proposals) if p.get("status") != "pending_approval"]
        ordered = pending + others

        self.si_proposals_list.blockSignals(True)
        self.si_proposals_list.clear()
        target_row = -1
        for idx, prop in enumerate(ordered):
            pid = str(prop.get("proposal_id") or "")
            st = str(prop.get("status") or "")
            badge = _PROPOSAL_STATUS_BADGES.get(st, st.upper())
            patch_tag = " · parche" if prop.get("has_concrete_patch") else " · conceptual"
            target = str(prop.get("target_file") or "")
            goal = str(prop.get("improvement_goal") or "")[:64]
            item = QListWidgetItem(f"[{badge}{patch_tag}] {pid} — {target}: {goal}")
            item.setData(Qt.ItemDataRole.UserRole, dict(prop))
            self.si_proposals_list.addItem(item)
            if prev_selected and pid == prev_selected:
                target_row = idx
        self.si_proposals_list.blockSignals(False)

        if target_row < 0 and self.si_proposals_list.count() > 0:
            target_row = 0
        if target_row >= 0:
            self.si_proposals_list.setCurrentRow(target_row)
            self._on_self_improve_proposal_selected(self.si_proposals_list.item(target_row))
        else:
            self.si_diff_preview.setPlainText(
                "No hay propuestas de automejora registradas todavía. Pulsa 'Ejecutar ciclo de aprendizaje' para auditar y detectar mejoras."
            )

        if not self._si_busy and not preserve_status:
            self.si_status_lbl.setText(
                f"Automejora Supervisada: {listing.get('pending_count', 0)} pendiente(s), "
                f"{listing.get('applied_count', 0)} aplicada(s), "
                f"{listing.get('failure_signals_count', 0)} señal(es) de fallo | Núcleo de seguridad inmutable"
            )

    def _submit_self_improve_action(
        self,
        *,
        action: str,
        arguments: dict[str, Any],
        busy_label: str,
        async_mode: bool = True,
    ) -> None:
        if self._si_busy:
            return
        self._set_self_improve_busy(True, busy_label)
        payload = {"action": action, **arguments}

        def _worker() -> tuple[bool, dict[str, Any], str]:
            res, out = self._execute_ui_step(f"ui_si_{action}", "supervised_self_improve", payload)
            err = ""
            if not res.ok:
                err = res.error.message if res.error else str(out.get("reason") or out.get("error") or "Error")
            elif not out.get("ok") and not out.get("awaiting_user_permission"):
                err = str(out.get("reason") or out.get("error") or "Operación no completada")
            return bool(res.ok and out.get("ok")), out, err

        if not async_mode:
            try:
                ok, out, err = _worker()
            except Exception as exc:
                ok, out, err = False, {}, f"{type(exc).__name__}: {str(exc)[:180]}"
            self._handle_self_improve_result(action=action, ok=ok, out=out, error=err)
            return

        fut = self._bg_pool.submit(_worker)
        self._pending_bg_futures.add(fut)

        def _on_done(done_fut: concurrent.futures.Future[Any]) -> None:
            self._pending_bg_futures.discard(done_fut)
            try:
                ok, out, err = done_fut.result()
                self._bg_result_q.put(
                    {"kind": "self_improve_result", "action": action, "ok": ok, "out": out, "error": err}
                )
            except Exception as exc:
                self._bg_result_q.put(
                    {
                        "kind": "self_improve_result",
                        "action": action,
                        "ok": False,
                        "out": {},
                        "error": f"{type(exc).__name__}: {str(exc)[:180]}",
                    }
                )

        fut.add_done_callback(_on_done)

    def _handle_self_improve_result(
        self,
        *,
        action: str,
        ok: bool,
        out: dict[str, Any],
        error: str,
    ) -> None:
        self._set_self_improve_busy(False)
        select_pid = str(out.get("proposal_id") or "")
        if not select_pid and isinstance(out.get("proposal"), dict):
            select_pid = str(out["proposal"].get("proposal_id") or "")

        if action == "run_learning_and_improve_cycle" and ok:
            msg = (
                f"Ciclo completado: {out.get('files_scanned', 0)} archivos auditados, "
                f"{out.get('opportunities_count', 0)} oportunidades. {out.get('permission_prompt_es', '')}"
            ).strip()
            self.si_status_lbl.setText(msg)
            self.chat_log.append(f"<b style='color:#38bdf8'>[Automejora]</b> {html.escape(msg)}")
        elif action == "apply_upgrade" and ok:
            msg = f"✓ Mejora {select_pid} aplicada y verificada en '{out.get('target_file', '')}'."
            self.si_status_lbl.setText(msg)
            self.chat_log.append(f"<b style='color:#34d399'>[Automejora]</b> {html.escape(msg)}")
        elif action == "apply_upgrade" and out.get("rolled_back"):
            msg = f"⚠ Verificación falló en {select_pid}; archivo revertido automáticamente."
            self.si_status_lbl.setText(msg)
            self.chat_log.append(f"<b style='color:#f59e0b'>[Automejora]</b> {html.escape(msg)}")
        elif action == "reject_upgrade" and ok:
            msg = f"✕ Propuesta {select_pid} rechazada sin cambios."
            self.si_status_lbl.setText(msg)
            self.chat_log.append(f"<i>[Automejora] {html.escape(msg)}</i>")
        elif action == "rollback_upgrade" and ok:
            msg = f"↩ Cambio {select_pid} revertido en '{out.get('target_file', '')}'."
            self.si_status_lbl.setText(msg)
            self.chat_log.append(f"<b style='color:#fbbf24'>[Automejora]</b> {html.escape(msg)}")
        else:
            err_txt = error or str(out.get("reason") or out.get("error") or "No se pudo completar la acción.")
            self.si_status_lbl.setText(f"Aviso Automejora: {err_txt}")
            self.chat_log.append(f"<span style='color:#f87171'>[Automejora] {html.escape(err_txt)}</span>")

        self._refresh_self_improve_proposals(select_proposal_id=select_pid, preserve_status=True)
        self._refresh_memory()
        self._refresh_audit()

    def _run_self_improve_cycle_from_ui(self, _checked: bool = False, *, async_mode: bool = True) -> None:
        self._submit_self_improve_action(
            action="run_learning_and_improve_cycle",
            arguments={},
            busy_label="Ejecutando ciclo de aprendizaje continuo y auditoría supervisada...",
            async_mode=async_mode,
        )

    def _approve_and_apply_selected_proposal(
        self,
        _checked: bool = False,
        *,
        run_tests: bool = True,
        test_command: list[str] | None = None,
        async_mode: bool = True,
    ) -> None:
        prop = self._selected_proposal()
        if prop is None or prop.get("status") != "pending_approval":
            prop = self._find_first_proposal_with_status("pending_approval")
        if prop is None:
            self.si_status_lbl.setText("No hay ninguna propuesta pendiente para aprobar y aplicar.")
            return
        pid = str(prop.get("proposal_id") or "")
        args: dict[str, Any] = {"proposal_id": pid, "approved": True, "run_tests": bool(run_tests)}
        if test_command:
            args["test_command"] = list(test_command)
        self._submit_self_improve_action(
            action="apply_upgrade",
            arguments=args,
            busy_label=f"Aplicando y verificando propuesta {pid} con respaldo automático...",
            async_mode=async_mode,
        )

    def _reject_selected_proposal(
        self,
        _checked: bool = False,
        *,
        reason: str = "Rechazada desde panel de escritorio",
        async_mode: bool = True,
    ) -> None:
        prop = self._selected_proposal()
        if prop is None or prop.get("status") != "pending_approval":
            prop = self._find_first_proposal_with_status("pending_approval")
        if prop is None:
            self.si_status_lbl.setText("No hay ninguna propuesta pendiente para rechazar.")
            return
        pid = str(prop.get("proposal_id") or "")
        self._submit_self_improve_action(
            action="reject_upgrade",
            arguments={"proposal_id": pid, "reason": reason},
            busy_label=f"Rechazando propuesta {pid}...",
            async_mode=async_mode,
        )

    def _rollback_last_self_improve(
        self,
        _checked: bool = False,
        *,
        proposal_id: str = "",
        async_mode: bool = True,
    ) -> None:
        pid = (proposal_id or "").strip()
        if not pid:
            sel = self._selected_proposal()
            if sel is not None and sel.get("status") == "applied":
                pid = str(sel.get("proposal_id") or "")
        self._submit_self_improve_action(
            action="rollback_upgrade",
            arguments={"proposal_id": pid},
            busy_label="Revirtiendo último cambio aplicado desde respaldo (.bak)...",
            async_mode=async_mode,
        )

    # ------------------------------------------------------------------ Google Flow Studio
    def _selected_flow_project_slug(self) -> str:
        item = self.flow_projects_list.currentItem()
        if item is not None:
            data = item.data(Qt.ItemDataRole.UserRole)
            if isinstance(data, dict) and data.get("project_slug"):
                return str(data["project_slug"])
        return str(getattr(self, "_active_flow_slug", "") or "")

    def _load_plan_metadata(self, plan_path: str) -> dict[str, Any]:
        if not plan_path:
            return {}
        try:
            p = Path(plan_path)
            if p.is_file():
                loaded = json.loads(p.read_text(encoding="utf-8"))
                return loaded if isinstance(loaded, dict) else {}
        except Exception:
            pass
        return {}

    def _on_flow_project_selected(
        self,
        current: QListWidgetItem | None,
        _previous: QListWidgetItem | None = None,
    ) -> None:
        if current is None:
            return
        data = current.data(Qt.ItemDataRole.UserRole)
        if isinstance(data, dict) and data.get("project_slug"):
            self._refresh_flow_studio(project_slug=str(data["project_slug"]), refresh_list=False)

    def _sync_studio_orb_preview(self, *, worker_running: bool, production_status: str) -> None:
        orb_style = getattr(self.compact_orb, "orb_style", "orb")
        if worker_running or production_status in ("running", "starting", "in_progress"):
            state_key = "directing_flow"
            energy = 0.62
        else:
            state_key, _ = self.compact_orb.current_visual_state()
            energy = 0.44 if state_key != "idle" else 0.30
        label_es = _ORB_STATE_LABELS.get(state_key, "En espera")
        self.flow_orb_preview.set_visual_state(state_key, energy=energy, style=orb_style)
        self.flow_orb_state_lbl.setText(f"Orbe Nova Agent · {label_es}")

    def _refresh_flow_studio(
        self,
        *,
        project_slug: str = "",
        refresh_list: bool = True,
        detail_banner: str = "",
    ) -> dict[str, Any]:
        mgr = getattr(self.runtime, "google_flow_manager", None)
        if mgr is None:
            self.flow_title_lbl.setText("Estudio Google Flow no inicializado")
            self.flow_subtitle_lbl.setText("Este runtime no expone google_flow_manager.")
            self.flow_detail_view.setPlainText("Estudio Google Flow no disponible en este runtime.")
            self._sync_studio_orb_preview(worker_running=False, production_status="idle")
            return {"ok": False, "error": "google_flow_manager_missing"}

        target_slug = (project_slug or "").strip()
        if refresh_list:
            listing = mgr.list_projects()
            projects = list(listing.get("projects") or [])
            prev_slug = target_slug or self._selected_flow_project_slug()
            self.flow_projects_list.blockSignals(True)
            self.flow_projects_list.clear()
            sel_row = -1
            for idx, proj in enumerate(projects):
                slug = str(proj.get("project_slug") or "")
                title = str(proj.get("title") or slug or "Proyecto sin título")
                comp = int(proj.get("completed_shots") or 0)
                tot = int(proj.get("total_shots") or 0)
                grade, _, _ = _compute_continuity_badge(proj.get("continuity_score"))
                st = str(proj.get("production_status") or "planned")
                item = QListWidgetItem(f"[{grade}] {title}  ({comp}/{tot} · {st})")
                item.setData(Qt.ItemDataRole.UserRole, dict(proj))
                self.flow_projects_list.addItem(item)
                if prev_slug and slug == prev_slug:
                    sel_row = idx
            if sel_row < 0 and self.flow_projects_list.count() > 0:
                sel_row = 0
            if sel_row >= 0:
                self.flow_projects_list.setCurrentRow(sel_row)
                if not target_slug:
                    sel_data = self.flow_projects_list.item(sel_row).data(Qt.ItemDataRole.UserRole)
                    if isinstance(sel_data, dict):
                        target_slug = str(sel_data.get("project_slug") or "")
            self.flow_projects_list.blockSignals(False)

        status_data = mgr.get_status(target_slug)
        worker = status_data.get("active_worker") if isinstance(status_data.get("active_worker"), dict) else {}
        project = status_data.get("project") if isinstance(status_data.get("project"), dict) else None
        worker_running = bool(worker.get("running"))

        if worker_running:
            self.flow_worker_pill.setText("● Motor: Dirigiendo en Chrome")
            self.flow_worker_pill.setStyleSheet(_make_pill_style("#fbbf24", "rgba(251, 191, 36, 0.14)"))
        else:
            w_st = str(worker.get("status") or "idle")
            self.flow_worker_pill.setText(f"○ Motor: {w_st}")
            self.flow_worker_pill.setStyleSheet(_make_pill_style("#38bdf8", "rgba(56, 189, 248, 0.12)"))

        if not project:
            self._active_flow_slug = ""
            self.flow_title_lbl.setText("Sin proyecto activo en Estudio Flow")
            self.flow_subtitle_lbl.setText(
                "Solicita a Nova Agent crear un video o película cinematográfica en Google Flow para supervisarlo aquí."
            )
            self.flow_status_pill.setText("○ SIN PROYECTO")
            self.flow_status_pill.setStyleSheet(_make_pill_style("#94a3b8", "rgba(148, 163, 184, 0.12)"))
            self.flow_continuity_pill.setText("Continuidad: Sin auditar")
            self.flow_continuity_pill.setStyleSheet(_make_pill_style("#94a3b8", "rgba(148, 163, 184, 0.12)"))
            self.flow_progress_lbl.setText("0 / 0 planos")
            self.flow_progress_bar.setValue(0)
            self.flow_current_shot_lbl.setText("Plano actual: —")
            self.flow_grade_lbl.setText("— · Sin auditar")
            self.flow_issues_lbl.setText("Sin proyecto cargado todavía.")
            self.flow_eta_lbl.setText("—")
            self.flow_duration_lbl.setText("Referencia realista: ~35 s por clip")
            self.flow_url_lbl.setText(
                f"<a href='{_GOOGLE_FLOW_DEFAULT_URL}' style='color:#38bdf8; text-decoration:none;'>{_GOOGLE_FLOW_DEFAULT_URL}</a>"
            )
            self.flow_plan_path_lbl.setText("Plan local: —")
            if detail_banner:
                self.flow_detail_view.setPlainText(detail_banner)
            elif not self.flow_detail_view.toPlainText().strip():
                self.flow_detail_view.setPlainText(
                    "Estudio Google Flow listo.\n"
                    "No hay proyectos guardados aún. Crea un proyecto de cine o anime desde el Centro de Misión o por voz."
                )
            self._sync_studio_orb_preview(worker_running=worker_running, production_status="idle")
            return status_data

        slug = str(project.get("project_slug") or "")
        self._active_flow_slug = slug
        plan_path = str(project.get("plan_path") or "")
        plan_meta = self._load_plan_metadata(plan_path)

        title = str(project.get("title") or slug or "Proyecto Google Flow")
        proj_type = str(project.get("project_type") or plan_meta.get("project_type") or "cinema_film")
        style_lbl = str(plan_meta.get("style_label") or plan_meta.get("style") or proj_type)
        prod_status = str(project.get("production_status") or "planned")
        completed = int(project.get("completed_shots") or 0)
        total = max(0, int(project.get("total_shots") or 0))
        cur_shot = int(project.get("current_shot") or 0)
        duration_s = int(project.get("duration_seconds") or plan_meta.get("duration_seconds") or 0)
        clip_s = int(plan_meta.get("clip_seconds") or 8)

        pct = int(round((completed / total) * 100)) if total > 0 else 0
        self.flow_title_lbl.setText(title)
        self.flow_subtitle_lbl.setText(f"Slug: {slug}  ·  Tipo: {proj_type}  ·  Estilo: {style_lbl}")

        status_color_map = {
            "completed": ("✓ COMPLETADO", "#34d399", "rgba(52, 211, 153, 0.14)"),
            "running": ("● EN PRODUCCIÓN", "#38bdf8", "rgba(56, 189, 248, 0.16)"),
            "starting": ("● INICIANDO", "#38bdf8", "rgba(56, 189, 248, 0.16)"),
            "paused_partial": ("⏸ PAUSADO PARCIAL", "#fbbf24", "rgba(251, 191, 36, 0.14)"),
            "paused_for_user": ("⏸ ESPERANDO USUARIO", "#fbbf24", "rgba(251, 191, 36, 0.14)"),
            "cancelled": ("■ PAUSADO", "#f87171", "rgba(248, 113, 113, 0.14)"),
            "failed": ("✕ ERROR", "#f87171", "rgba(248, 113, 113, 0.14)"),
        }
        st_lbl, st_col, st_bg = status_color_map.get(
            prod_status.lower(),
            (f"◆ {prod_status.upper()}", "#a78bfa", "rgba(167, 139, 250, 0.14)"),
        )
        self.flow_status_pill.setText(st_lbl)
        self.flow_status_pill.setStyleSheet(_make_pill_style(st_col, st_bg))

        audit = project.get("continuity_audit") if isinstance(project.get("continuity_audit"), dict) else None
        if audit is None and isinstance(plan_meta.get("continuity_audit"), dict):
            audit = plan_meta["continuity_audit"]
        score = audit.get("continuity_score") if isinstance(audit, dict) else None
        grade, badge_txt, grade_col = _compute_continuity_badge(score)
        self.flow_continuity_pill.setText(f"Continuidad: {badge_txt}")
        self.flow_continuity_pill.setStyleSheet(_make_pill_style(grade_col, "rgba(15, 35, 62, 0.55)"))
        self.flow_grade_lbl.setText(badge_txt)
        self.flow_grade_lbl.setStyleSheet(
            f"color: {grade_col}; font-size: 18px; font-weight: 700; background: transparent;"
        )
        issues = list(audit.get("issues") or []) if isinstance(audit, dict) else []
        if audit is None:
            self.flow_issues_lbl.setText("Pulsa 'Auditar Continuidad' para evaluar consistencia.")
        elif not issues:
            self.flow_issues_lbl.setText("0 incidencias · Triple bloqueo Ingredients + transiciones verificadas")
        else:
            self.flow_issues_lbl.setText(f"{len(issues)} incidencia(s) detectada(s) · Usa 'Reparar Continuidad'")

        self.flow_progress_lbl.setText(f"{completed} / {total} planos")
        self.flow_progress_bar.setValue(max(0, min(100, pct)))
        self.flow_current_shot_lbl.setText(f"Plano actual: #{cur_shot or min(completed + 1, total)} · {pct}% completado")

        est_sec = project.get("estimated_render_seconds") or plan_meta.get("estimated_render_seconds")
        remaining = max(0, total - completed)
        if est_sec is None:
            est_sec = (remaining if remaining > 0 else total) * 35
        elif completed > 0 and total > 0 and remaining < total:
            est_sec = int(round(float(est_sec) * (remaining / total)))
        self.flow_eta_lbl.setText(_format_eta_seconds(est_sec))
        self.flow_duration_lbl.setText(
            f"Duración {duration_s}s ({clip_s}s/clip) · ~35s render por clip"
        )

        proj_url = str(
            project.get("project_url")
            or plan_meta.get("project_url")
            or plan_meta.get("studio_url")
            or _GOOGLE_FLOW_DEFAULT_URL
        ).strip()
        esc_url = html.escape(proj_url)
        self.flow_url_lbl.setText(
            f"<a href='{esc_url}' style='color:#38bdf8; text-decoration:none;'>{esc_url}</a>"
        )
        short_plan = Path(plan_path).parent.name + "/" + Path(plan_path).name if plan_path else "—"
        self.flow_plan_path_lbl.setText(f"Plan: {short_plan}")

        lines: list[str] = []
        if detail_banner:
            lines.append(detail_banner)
            lines.append("-" * 64)
        lines.extend([
            f"Proyecto:     {title} ({slug})",
            f"Estado:       {prod_status} | Planos: {completed}/{total} ({pct}%)",
            f"Continuidad:  {badge_txt} (grado {grade}) | Incidencias: {len(issues)}",
            f"Estimación:   {_format_eta_seconds(est_sec)} | Video: {duration_s}s ({clip_s}s/clip)",
            f"URL Studio:   {proj_url}",
        ])
        if issues:
            lines.append("\nIncidencias de continuidad detectadas:")
            for iss in issues[:8]:
                lines.append(f"  • {iss}")
        shots = list(plan_meta.get("shots") or [])
        if shots:
            lines.append(f"\nResumen de planos ({len(shots)}):")
            for sh in shots[:8]:
                snum = sh.get("shot_number", "?")
                smode = sh.get("flow_mode", "Frames to Video")
                sst = sh.get("status", "pending")
                snote = str(sh.get("title_es") or sh.get("director_notes_es") or "")[:72]
                lines.append(f"  [{snum:02d}] ({sst}) {smode} — {snote}")
            if len(shots) > 8:
                lines.append(f"  ... (+{len(shots) - 8} planos adicionales en el storyboard)")
        self.flow_detail_view.setPlainText("\n".join(lines))

        self._sync_studio_orb_preview(worker_running=worker_running, production_status=prod_status)
        return status_data

    def _flow_audit_continuity_from_ui(self) -> dict[str, Any]:
        mgr = getattr(self.runtime, "google_flow_manager", None)
        if mgr is None:
            return {"ok": False, "error": "google_flow_manager_missing"}
        slug = self._selected_flow_project_slug()
        out = mgr.audit_project_continuity(slug)
        if out.get("ok"):
            score = out.get("continuity_score")
            grade, badge_txt, _ = _compute_continuity_badge(score)
            issues = list(out.get("issues") or [])
            banner = f"✦ Auditoría completada: {badge_txt} (grado {grade}) · {len(issues)} incidencia(s)."
            self.chat_log.append(f"<b style='color:#a78bfa'>[Estudio Flow]</b> {html.escape(banner)}")
        else:
            err = str(out.get("error") or "No se pudo auditar la continuidad.")
            banner = f"⚠ Auditoría: {err}"
            self.chat_log.append(f"<span style='color:#f87171'>[Estudio Flow] {html.escape(err)}</span>")
        self._refresh_flow_studio(project_slug=slug, detail_banner=banner)
        return out

    def _flow_repair_continuity_from_ui(self) -> dict[str, Any]:
        mgr = getattr(self.runtime, "google_flow_manager", None)
        if mgr is None:
            return {"ok": False, "error": "google_flow_manager_missing"}
        slug = self._selected_flow_project_slug()
        repair_fn = getattr(mgr, "repair_project_continuity", None)
        if not callable(repair_fn):
            banner = "⚙ Auto-reparación de continuidad aún no está habilitada en google_flow_manager."
            self.flow_detail_view.setPlainText(banner)
            self.chat_log.append(f"<i style='color:#fbbf24'>[Estudio Flow] {html.escape(banner)}</i>")
            return {"ok": False, "error": "repair_project_continuity_unavailable"}

        out = repair_fn(slug)
        if out.get("ok"):
            before = out.get("before_score", "—")
            after = out.get("after_score", "—")
            fixed = int(out.get("fixed_count") or 0)
            fixes = list(out.get("fixes_applied") or [])
            banner = f"⚙ Continuidad reparada: {before}/100 → {after}/100 ({fixed} corrección(es))."
            if fixes:
                banner += "\n" + "\n".join(f"  ✓ {fx}" for fx in fixes[:6])
            self.chat_log.append(
                f"<b style='color:#34d399'>[Estudio Flow]</b> Continuidad reparada: {before} → {after}/100 ({fixed} ajustes)."
            )
        else:
            err = str(out.get("error") or "No se pudo reparar la continuidad.")
            banner = f"⚠ Reparación: {err}"
            self.chat_log.append(f"<span style='color:#f87171'>[Estudio Flow] {html.escape(err)}</span>")
        self._refresh_flow_studio(project_slug=slug, detail_banner=banner)
        return out

    def _flow_resume_production_from_ui(
        self,
        _checked: bool = False,
        *,
        dry_run: bool = False,
        run_in_background: bool = True,
    ) -> dict[str, Any]:
        mgr = getattr(self.runtime, "google_flow_manager", None)
        if mgr is None:
            return {"ok": False, "error": "google_flow_manager_missing"}
        slug = self._selected_flow_project_slug()
        out = mgr.start_or_resume_production(
            slug,
            dry_run=dry_run,
            run_in_background=run_in_background,
        )
        if out.get("ok"):
            mode_txt = "en curso" if out.get("already_running") else str(out.get("status") or "iniciada")
            banner = f"▶ Producción Google Flow ({slug or 'activo'}): {mode_txt}."
            self.chat_log.append(f"<b style='color:#38bdf8'>[Estudio Flow]</b> {html.escape(banner)}")
        else:
            err = str(out.get("error") or "No hay proyecto para reanudar.")
            banner = f"⚠ Reanudar: {err}"
            self.chat_log.append(f"<span style='color:#f87171'>[Estudio Flow] {html.escape(err)}</span>")
        self._refresh_flow_studio(project_slug=slug, detail_banner=banner)
        return out

    def _flow_pause_production_from_ui(self) -> dict[str, Any]:
        mgr = getattr(self.runtime, "google_flow_manager", None)
        if mgr is None:
            return {"ok": False, "error": "google_flow_manager_missing"}
        slug = self._selected_flow_project_slug()
        out = mgr.cancel_active()
        was_running = bool(out.get("was_running"))
        banner = (
            "⏸ Pausa solicitada para la producción activa en Google Flow."
            if was_running
            else "⏸ No había una producción activa en ejecución; estado en espera."
        )
        self.chat_log.append(f"<b style='color:#fbbf24'>[Estudio Flow]</b> {html.escape(banner)}")
        self._refresh_flow_studio(project_slug=slug, detail_banner=banner)
        return out

    # ------------------------------------------------------------------ audit & cognitive eval
    def _refresh_audit(self) -> None:
        lines = [
            f"{e.timestamp.isoformat()} | {e.category} | {e.action} | {e.risk_level.value} | {e.decision} | {e.details}"
            for e in self.runtime.audit.list_recent(40)
        ]
        self.aud_view.setPlainText("\n".join(lines))

    def _run_cognitive_eval_from_ui(self) -> None:
        res, out = self._execute_ui_step("ui_cog_eval", "evaluate_cognitive_maturity", {})
        if res.ok and out.get("ok"):
            axes = "\n".join(f"  • {k}: {v}/100" for k, v in (out.get("benchmark_axes") or {}).items())
            self.aud_view.setPlainText(
                f"EVALUACIÓN COGNITIVA Nova Agent v4.0\n"
                f"Nivel: {out.get('evolution_level')} | Score Global: {out.get('overall_score')}/100\n"
                f"Herramientas: {out.get('tools_registered')} | Roles Multiagente: {out.get('multiagent_roles')}\n\n"
                f"Ejes Verificados:\n{axes}\n\n"
                f"Brecha hacia L07 AGI: {out.get('gap_to_level_07_agi', '')}"
            )


def launch_desktop_ui(runtime: JarvisRuntime, *, compact: bool = True) -> int:
    if os.name == "nt" and os.environ.get("QT_QPA_PLATFORM") != "offscreen":
        try:
            import ctypes

            ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("NOVA.AutonomousAgent.v4")
        except Exception:
            pass
    app = QApplication.instance() or QApplication(sys.argv)
    app.setApplicationDisplayName("Nova Agent")
    app.setWindowIcon(_build_orb_icon())
    if os.environ.get("QT_QPA_PLATFORM") != "offscreen":
        app.setQuitOnLastWindowClosed(False)
        runtime.perception.start_background()
        # Activate pre-authorized Screen AI right after perception and BEFORE
        # LiveVoiceBridge + JarvisMainWindow so perception, microphone, and
        # screen_share_on_startup are active from millisecond 0 (zero startup modal).
        # The user can always revoke this session via the ⋯ menu, tray, STOP, or closing.
        runtime.activate_screen_sharing_on_startup()
        runtime.start_live_voice()
    else:
        runtime.activate_screen_sharing_on_startup()
    win = JarvisMainWindow(runtime)
    win._refresh_cloud_screen_ui()
    silent_skydive = bool(getattr(getattr(runtime, "voice", None), "skydive_silent_mode", False))
    if compact or silent_skydive:
        win.switch_to_compact(force_skydive=True)
    else:
        win.show()
    try:
        return int(app.exec())
    finally:
        win._release_ui_resources()
        runtime.shutdown()
