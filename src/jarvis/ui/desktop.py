from __future__ import annotations

import math
import sys
from typing import Any

from PySide6.QtCore import Qt, QTimer
from PySide6.QtGui import QColor, QIcon, QPainter, QPen, QPixmap
from PySide6.QtWidgets import (
    QApplication,
    QComboBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMainWindow,
    QMenu,
    QPushButton,
    QSystemTrayIcon,
    QTabWidget,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

from jarvis.app import JarvisRuntime
from jarvis.core.contracts import OperatingMode, UserRequest
from jarvis.tools.hardware import collect_real_hardware_telemetry


def _build_orb_icon() -> QIcon:
    pm = QPixmap(64, 64)
    pm.fill(Qt.GlobalColor.transparent)
    p = QPainter(pm)
    p.setRenderHint(QPainter.RenderHint.Antialiasing)
    p.setPen(QPen(QColor("#38bdf8"), 4))
    p.setBrush(QColor("#041024"))
    p.drawEllipse(6, 6, 52, 52)
    p.setPen(QPen(QColor("#fbbf24"), 3))
    p.drawEllipse(18, 18, 28, 28)
    p.end()
    return QIcon(pm)


class CompactOrbWidget(QWidget):
    """Frameless floating 3D holographic orb (draggable compact mode, NO heavy GPU usage)."""

    def __init__(self, runtime: JarvisRuntime, on_expand: Any, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.runtime = runtime
        self.on_expand = on_expand
        self.phase = 0.0
        self._drag_offset = None

        self.setWindowTitle("JARVIS — Orbe Compacto")
        self.setWindowFlags(Qt.WindowType.FramelessWindowHint | Qt.WindowType.Tool)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.resize(240, 240)

        self._timer = QTimer(self)
        self._timer.timeout.connect(self._tick)
        self._timer.start(45)

    def _tick(self) -> None:
        self.phase += 0.06
        self.update()

    def mousePressEvent(self, event) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self._drag_offset = event.globalPosition().toPoint() - self.pos()
        elif event.button() == Qt.MouseButton.RightButton:
            self.on_expand()

    def mouseMoveEvent(self, event) -> None:
        if self._drag_offset is not None and event.buttons() & Qt.MouseButton.LeftButton:
            self.move(event.globalPosition().toPoint() - self._drag_offset)

    def mouseDoubleClickEvent(self, _event) -> None:
        self.on_expand()

    def paintEvent(self, _event) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        cx, cy = self.width() / 2.0, self.height() / 2.0

        # Subtle floating dark core
        p.setPen(QPen(QColor(56, 189, 248, 90), 1.5))
        p.setBrush(QColor(4, 15, 32, 210))
        p.drawEllipse(int(cx - 46), int(cy - 46), 92, 92)

        # 3D projected wireframe latitude/longitude rings
        r = 76.0
        for ring_idx in range(3):
            tilt = self.phase * (0.7 + ring_idx * 0.25)
            col = QColor("#38bdf8") if ring_idx % 2 == 0 else QColor("#fbbf24")
            p.setPen(QPen(col, 2.0))
            pts = []
            for k in range(42):
                a = (k / 41.0) * math.tau + tilt
                rx = math.cos(a) * r
                ry = math.sin(a) * r * (0.45 if ring_idx != 1 else 0.78)
                ang = ring_idx * 1.05 + self.phase * 0.3
                px = cx + rx * math.cos(ang) - ry * math.sin(ang)
                py = cy + rx * math.sin(ang) + ry * math.cos(ang)
                pts.append((px, py))
            for i in range(len(pts) - 1):
                p.drawLine(int(pts[i][0]), int(pts[i][1]), int(pts[i + 1][0]), int(pts[i + 1][1]))

        p.setPen(QColor("#e0f2fe"))
        p.drawText(0, int(cy + 88), self.width(), 24, Qt.AlignmentFlag.AlignCenter, f"JARVIS · {self.runtime.session.mode.value.upper()}")
        p.end()


class JarvisMainWindow(QMainWindow):
    """JARVIS v2.0 Operational Desktop Command Center (High-Contrast PySide6)."""

    def __init__(self, runtime: JarvisRuntime) -> None:
        super().__init__()
        self.runtime = runtime
        self.setWindowTitle("JARVIS v2.0 — Operador Digital Autónomo")
        self.setWindowIcon(_build_orb_icon())
        self.resize(1060, 720)

        self.setStyleSheet("""
            QMainWindow, QWidget { background-color: #060d1a; color: #e2f1ff; font-family: 'Segoe UI', sans-serif; font-size: 13px; }
            QTabWidget::pane { border: 1px solid #1e3a5f; border-radius: 6px; padding: 6px; }
            QTabBar::tab { background: #0b192e; color: #94a3b8; padding: 8px 16px; border-top-left-radius: 6px; border-top-right-radius: 6px; margin-right: 2px; }
            QTabBar::tab:selected { background: #0f294a; color: #38bdf8; font-weight: bold; border-bottom: 2px solid #38bdf8; }
            QTextEdit, QListWidget, QLineEdit, QComboBox { background: #091528; border: 1px solid #1e3a5f; border-radius: 6px; padding: 6px; color: #f1f5f9; }
            QPushButton { background: #0c2748; border: 1px solid #1e4976; border-radius: 6px; padding: 7px 14px; color: #bae6fd; font-weight: bold; }
            QPushButton:hover { background: #143d6b; }
        """)

        central = QWidget()
        self.setCentralWidget(central)
        root_lay = QVBoxLayout(central)

        # Top operational governance & emergency bar
        top_bar = QHBoxLayout()
        title_lbl = QLabel("◈ JARVIS v2.0")
        title_lbl.setStyleSheet("color: #38bdf8; font-size: 16px; font-weight: bold;")
        top_bar.addWidget(title_lbl)

        self.mode_combo = QComboBox()
        for m in OperatingMode:
            self.mode_combo.addItem(m.value.upper(), m)
        self.mode_combo.setCurrentText(runtime.session.mode.value.upper())
        self.mode_combo.currentIndexChanged.connect(self._on_mode_changed)
        top_bar.addWidget(QLabel("Modo:"))
        top_bar.addWidget(self.mode_combo)

        self.btn_mute = QPushButton("🎙 VOZ ACTIVA" if not runtime.voice.gate.muted else "🔇 SILENCIADO")
        self.btn_mute.clicked.connect(self._toggle_mute)
        top_bar.addWidget(self.btn_mute)

        self.btn_screen = QPushButton("👁 PANTALLA ON" if runtime.capture.screen_enabled else "👁 PANTALLA OFF")
        self.btn_screen.clicked.connect(self._toggle_screen)
        top_bar.addWidget(self.btn_screen)

        self.btn_compact = QPushButton("⚛ MODO ORBE")
        self.btn_compact.clicked.connect(self.switch_to_compact)
        top_bar.addWidget(self.btn_compact)

        self.btn_stop = QPushButton("■ DETENER (STOP)")
        self.btn_stop.setStyleSheet("background: #991b1b; border: 1px solid #ef4444; color: #ffffff; font-weight: bold;")
        self.btn_stop.clicked.connect(self._trigger_stop)
        top_bar.addWidget(self.btn_stop)
        root_lay.addLayout(top_bar)

        # Operational Tabs
        self.tabs = QTabWidget()
        root_lay.addWidget(self.tabs)

        # Tab 1: Mission & Verification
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
        self.prompt_input.setPlaceholderText("Escribe una orden o pregunta para JARVIS (ej. 'Estado del hardware' o 'Abre notepad')...")
        self.prompt_input.returnPressed.connect(self._send_prompt)
        input_row.addWidget(self.prompt_input)
        btn_send = QPushButton("Ejecutar Misión")
        btn_send.clicked.connect(self._send_prompt)
        input_row.addWidget(btn_send)
        chat_lay.addLayout(input_row)
        self.tabs.addTab(tab_chat, "Centro de Misión")

        # Tab 2: R2 Approvals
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
        self.tabs.addTab(tab_apr, "Aprobaciones (R2)")

        # Tab 3: Real Telemetry & Providers
        tab_tel = QWidget()
        tel_lay = QVBoxLayout(tab_tel)
        self.tel_view = QTextEdit()
        self.tel_view.setReadOnly(True)
        tel_lay.addWidget(self.tel_view)
        btn_ref_tel = QPushButton("Actualizar Telemetría Real")
        btn_ref_tel.clicked.connect(self._refresh_telemetry)
        tel_lay.addWidget(btn_ref_tel)
        self.tabs.addTab(tab_tel, "Telemetría y Proveedores")

        # Tab 4: Memory & RAG Explorer
        tab_mem = QWidget()
        mem_lay = QVBoxLayout(tab_mem)
        mem_top = QHBoxLayout()
        self.mem_search = QLineEdit()
        self.mem_search.setPlaceholderText("Buscar recuerdos o fragmentos RAG...")
        mem_top.addWidget(self.mem_search)
        b_mem_q = QPushButton("Buscar")
        b_mem_q.clicked.connect(self._refresh_memory)
        mem_top.addWidget(b_mem_q)
        mem_lay.addLayout(mem_top)
        self.mem_list = QListWidget()
        mem_lay.addWidget(self.mem_list)
        self.tabs.addTab(tab_mem, "Memoria y RAG")

        # Tab 5: Audit & Schedules
        tab_aud = QWidget()
        aud_lay = QVBoxLayout(tab_aud)
        self.aud_view = QTextEdit()
        self.aud_view.setReadOnly(True)
        aud_lay.addWidget(self.aud_view)
        b_aud_ref = QPushButton("Refrescar Auditoría")
        b_aud_ref.clicked.connect(self._refresh_audit)
        aud_lay.addWidget(b_aud_ref)
        self.tabs.addTab(tab_aud, "Auditoría y Rutinas")

        self.compact_orb = CompactOrbWidget(runtime, on_expand=self.restore_from_compact)
        self.tray = self._setup_tray()
        self._refresh_telemetry()
        self._refresh_memory()

    def _setup_tray(self) -> QSystemTrayIcon:
        tray = QSystemTrayIcon(_build_orb_icon(), self)
        menu = QMenu()
        act_show = menu.addAction("Abrir Centro de Mando")
        act_orb = menu.addAction("Modo Orbe 3D Compacto")
        act_stop = menu.addAction("STOP de Emergencia")
        act_quit = menu.addAction("Salir de JARVIS")
        act_show.triggered.connect(self.restore_from_compact)
        act_orb.triggered.connect(self.switch_to_compact)
        act_stop.triggered.connect(self._trigger_stop)
        act_quit.triggered.connect(self.close_cleanly)
        tray.setContextMenu(menu)
        tray.show()
        return tray

    def switch_to_compact(self) -> None:
        self.hide()
        self.compact_orb.show()

    def restore_from_compact(self) -> None:
        self.compact_orb.hide()
        self.show()
        self.raise_()
        self.activateWindow()

    def close_cleanly(self) -> None:
        self.compact_orb.close()
        self.tray.hide()
        self.runtime.shutdown()
        QApplication.quit()

    def _on_mode_changed(self) -> None:
        mode = self.mode_combo.currentData()
        if isinstance(mode, OperatingMode):
            self.runtime.session.mode = mode
            self.chat_log.append(f"<i>[Sistema] Modo cambiado a: {mode.value}</i>")

    def _toggle_mute(self) -> None:
        new_state = not self.runtime.voice.gate.muted
        self.runtime.voice.set_muted(new_state)
        self.btn_mute.setText("🔇 SILENCIADO" if new_state else "🎙 VOZ ACTIVA")

    def _toggle_screen(self) -> None:
        self.runtime.capture.screen_enabled = not self.runtime.capture.screen_enabled
        self.btn_screen.setText("👁 PANTALLA ON" if self.runtime.capture.screen_enabled else "👁 PANTALLA OFF")

    def _trigger_stop(self) -> None:
        res = self.runtime.orchestrator.stop_all("Botón STOP presionado en GUI")
        self.chat_log.append(f"<b style='color:#f87171'>[STOP]</b> Tareas canceladas: {res['cancelled_tasks']}")

    def _send_prompt(self) -> None:
        text = self.prompt_input.text().strip()
        if not text:
            return
        self.prompt_input.clear()
        self.chat_log.append(f"<b style='color:#38bdf8'>Tú:</b> {text}")
        req = UserRequest(text=text, source="gui", mode=self.runtime.session.mode)
        task = self.runtime.orchestrator.run_mission(req)
        self.chat_log.append(f"<b style='color:#fbbf24'>JARVIS [{task.status.value}]:</b> {task.response_text}")
        self._render_task_evidence(task)
        self._refresh_approvals()
        self._refresh_audit()

    def _render_task_evidence(self, task: Any) -> None:
        lines = [f"Misión: {task.task_id} | Estado: {task.status.value}"]
        if task.plan:
            for st in task.plan.steps:
                lines.append(f"  - Paso {st.step_id} ({st.tool_name}): estado={st.status.value} | esperado={st.expected_outcome}")
        for ev in task.evidence:
            lines.append(
                f"  ✓ Evidencia [{ev['tool_name']}]: verificado={ev['verified']} | estrategia={ev['verification_strategy']} | {ev['evidence']}"
            )
        self.evidence_box.setPlainText("\n".join(lines))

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

    def _refresh_telemetry(self) -> None:
        hw = collect_real_hardware_telemetry()
        prov = self.runtime.router.circuit_status()
        lines = [
            f"OS: {hw['os']} | CPU: {hw['cpu']['name']} ({hw['cpu']['usage_percent']}%)",
            f"RAM: {hw['ram']['available_gb']} GB libres / {hw['ram']['total_gb']} GB ({hw['ram']['used_percent']}%)",
            f"Disco C: {hw['disk_c']['free_gb']} GB libres / {hw['disk_c']['total_gb']} GB",
            f"GPUs: {hw['gpu']['adapters']} | CUDA VRAM disponible: {hw['gpu']['cuda_vram_available']}",
            f"Sensor Térmico: available={hw['temperatures']['available']} | Batería: {hw['battery']}",
            "\nProveedores de Modelos:",
        ]
        for k, v in prov.items():
            lines.append(f"  - {k}: kind={v['kind']} | available={v['available']} | circuit={v['state']}")
        self.tel_view.setPlainText("\n".join(lines))

    def _refresh_memory(self) -> None:
        self.mem_list.clear()
        q = self.mem_search.text().strip()
        for m in self.runtime.store.query_memory(q, limit=25):
            self.mem_list.addItem(f"[{m.layer}] {m.key}: {m.content} (fuente={m.source})")

    def _refresh_audit(self) -> None:
        lines = [
            f"{e.timestamp.isoformat()} | {e.category} | {e.action} | {e.risk_level.value} | {e.decision} | {e.details}"
            for e in self.runtime.audit.list_recent(40)
        ]
        self.aud_view.setPlainText("\n".join(lines))


def launch_desktop_ui(runtime: JarvisRuntime, *, compact: bool = False) -> int:
    app = QApplication.instance() or QApplication(sys.argv)
    win = JarvisMainWindow(runtime)
    if compact:
        win.switch_to_compact()
    else:
        win.show()
    try:
        return int(app.exec())
    finally:
        runtime.shutdown()
