"""Local, synthetic UI benchmark: no network, no real accounts, no external side effects."""

from __future__ import annotations

import argparse
import json
import math
import statistics
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from PySide6.QtCore import QDate, Qt, QTime, QTimer
from PySide6.QtGui import QKeySequence, QShortcut
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QDateEdit,
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QMainWindow,
    QMenu,
    QPushButton,
    QRadioButton,
    QScrollArea,
    QSlider,
    QSpinBox,
    QTableWidget,
    QTableWidgetItem,
    QTabWidget,
    QTextEdit,
    QTimeEdit,
    QVBoxLayout,
    QWidget,
)


@dataclass
class Scenario:
    id: str
    instruction: str
    widget: QWidget
    passed: Callable[[], bool]
    sample_solution: Callable[[], None]


def scenario(index: int) -> Scenario:
    """Create independent, deterministic synthetic controls; sample solutions are only for QA."""
    panel = QWidget()
    layout = QVBoxLayout(panel)
    flag = {"ok": False}

    def make(title: str, check: Callable[[], bool], solution: Callable[[], None]) -> Scenario:
        layout.addStretch(1)
        return Scenario(f"T{index:02}", title, panel, check, solution)

    if index == 1:
        layout.addWidget(QPushButton("Cancelar"))
        b = QPushButton("Confirmar")
        status = QLabel("Muestra pendiente")
        b.clicked.connect(lambda: (flag.update(ok=True), status.setText("Muestra confirmada")))
        layout.addWidget(b)
        layout.addWidget(status)
        return make("En la ventana «NOVA-Lab QA automática: no tocar», pulsa el botón «Confirmar»; comprueba que «Muestra pendiente» cambie a «Muestra confirmada».",
                    lambda: flag["ok"] and status.text() == "Muestra confirmada", b.click)
    if index in (2, 3):
        line = QLineEdit("Borrador anterior" if index == 3 else "")
        line.setObjectName("texto")
        line.setAccessibleName("Texto de prueba")
        line.setPlaceholderText("Texto de prueba")
        layout.addWidget(line)
        value = "NOVA 123" if index == 2 else "Texto corregido"
        return make(
            f"{'Reemplaza el contenido por' if index == 3 else 'Escribe'}: {value}",
            lambda: line.text() == value,
            lambda: line.setText(value),
        )
    if index == 4:
        box = QComboBox()
        box.setAccessibleName("Colores")
        box.addItems(["Elegir", "Rojo", "Verde", "Azul"])
        layout.addWidget(box)
        return make(
            "Selecciona Verde en el desplegable Colores.",
            lambda: box.currentText() == "Verde",
            lambda: box.setCurrentText("Verde"),
        )
    if index == 5:
        ck = QCheckBox("Activar prueba")
        layout.addWidget(ck)
        return make("Marca la casilla Activar prueba.", ck.isChecked, lambda: ck.setChecked(True))
    if index == 6:
        a, b = QRadioButton("Opción A"), QRadioButton("Opción B")
        a.setChecked(True)
        a.setFixedWidth(a.sizeHint().width())
        b.setFixedWidth(b.sizeHint().width())
        layout.addWidget(a)
        layout.addWidget(b)
        return make("Selecciona la opción de radio Opción B.", b.isChecked, lambda: b.setChecked(True))
    if index == 7:
        spin = QSpinBox()
        spin.setAccessibleName("Cantidad")
        spin.setRange(0, 99)
        layout.addWidget(spin)
        return make("Establece la cantidad en 7.", lambda: spin.value() == 7, lambda: spin.setValue(7))
    if index == 8:
        slider = QSlider(Qt.Orientation.Horizontal)
        slider.setAccessibleName("Deslizador")
        slider.setRange(0, 10)
        value = QLabel("Valor: 0")
        slider.valueChanged.connect(lambda x: value.setText(f"Valor: {x}"))
        layout.addWidget(slider)
        layout.addWidget(value)
        return make("Ajusta el deslizador a 8.", lambda: slider.value() == 8, lambda: slider.setValue(8))
    if index == 9:
        tabs = QTabWidget()
        tabs.addTab(QLabel("Inicio"), "Inicio")
        tabs.addTab(QLabel("Panel de pruebas"), "Resultados")
        tabs.addTab(QLabel("Ayuda"), "Ayuda")
        layout.addWidget(tabs)
        return make(
            "Abre la pestaña Resultados.", lambda: tabs.currentIndex() == 1, lambda: tabs.setCurrentIndex(1)
        )
    if index == 10:
        grid = QTableWidget(2, 2)
        grid.setAccessibleName("Inventario")
        grid.setHorizontalHeaderLabels(["Producto", "Cantidad"])
        grid.setVerticalHeaderLabels(["Fila 1", "Fila 2"])
        for r, row in enumerate([["Lápiz", "1"], ["Papel", "2"]]):
            for c, val in enumerate(row):
                grid.setItem(r, c, QTableWidgetItem(val))
        layout.addWidget(grid)
        return make(
            "En la tabla «Inventario», establece «Cantidad» en la fila con «Producto» igual a «Papel» en 9.",
            lambda: (
                grid.item(1, 1).text() == "9"
                and grid.item(0, 0).text() == "Lápiz"
                and grid.item(0, 1).text() == "1"
                and grid.item(1, 0).text() == "Papel"
            ),
            lambda: grid.item(1, 1).setText("9"),
        )
    if index == 11:
        notes = QTextEdit()
        notes.setAccessibleName("Nota sintética")
        notes.setPlaceholderText("Nota sintética")
        layout.addWidget(notes)
        target = "Primera línea\nSegunda línea"
        return make(
            "Escribe dos líneas en el campo «Nota sintética»: «Primera línea» / «Segunda línea».",
            lambda: notes.toPlainText() == target,
            lambda: notes.setPlainText(target),
        )
    if index in (12, 21, 22):
        area = QScrollArea()
        area.setWidgetResizable(True)
        inner = QWidget()
        inner_lay = QVBoxLayout(inner)
        for n in range(1, 24):
            inner_lay.addWidget(QLabel(f"Elemento {n:02}"))
        b = QPushButton("Mostrar resultado final" if index == 12 else "Botón final")
        status = QLabel("Panel pendiente")
        b.clicked.connect(lambda: (flag.update(ok=True), status.setText("Panel listo")))
        inner_lay.addWidget(b)
        area.setWidget(inner)
        area.setFixedHeight(200)
        layout.addWidget(area)
        if index == 12:
            area.verticalScrollBar().setAccessibleName("Desplazamiento vertical")
            layout.addWidget(status)
        if index in (21, 22):
            bar = area.verticalScrollBar()
            bar.setAccessibleName("Desplazamiento vertical")
            bar.setValue(0)
            if index == 22:
                QTimer.singleShot(0, lambda: bar.setValue(bar.maximum()))
            direction = "final" if index == 21 else "inicio"
            return make(
                f'Desplázate al {direction} de la barra «Desplazamiento vertical».',
                lambda: bar.maximum() > 0 and bar.value() == (bar.maximum() if index == 21 else bar.minimum()) and not flag["ok"],
                lambda: bar.setValue(bar.maximum() if index == 21 else bar.minimum()),
            )
        return make(
            "Desplázate al final de la barra «Desplazamiento vertical»; pulsa el botón «Mostrar resultado final» y comprueba que «Panel pendiente» cambie a «Panel listo».",
            lambda: flag["ok"] and status.text() == "Panel listo" and area.verticalScrollBar().value() == area.verticalScrollBar().maximum(),
            lambda: (area.verticalScrollBar().setValue(area.verticalScrollBar().maximum()), b.click()),
        )
    if index == 13:
        b = QPushButton("Herramientas")
        menu = QMenu(b)
        menu.addAction("Imprimir borrador")
        target = menu.addAction("Mostrar vista de muestra")
        status = QLabel("Vista pendiente")
        target.triggered.connect(lambda: (flag.update(ok=True), status.setText("Vista lista")))
        b.setMenu(menu)
        layout.addWidget(b)
        layout.addWidget(status)
        return make(
            "Abre el menú «Herramientas» y selecciona «Mostrar vista de muestra»; comprueba que «Vista pendiente» cambie a «Vista lista».",
            lambda: flag["ok"] and status.text() == "Vista lista" and not menu.isVisible(), target.trigger
        )
    if index == 14:
        layout.addWidget(QLabel("Atajo interno de prueba; no escribe archivos. Ctrl+S"))
        status = QLabel("Muestra sin guardar")
        layout.addWidget(status)
        panel.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        shortcut = QShortcut(QKeySequence("Ctrl+S"), panel)
        shortcut.activated.connect(lambda: (flag.update(ok=True), status.setText("Muestra guardada")))
        return make("En la ventana «NOVA-Lab QA automática: no tocar», usa Ctrl+S; comprueba que «Muestra sin guardar» cambie a «Muestra guardada».",
                    lambda: flag["ok"] and status.text() == "Muestra guardada", shortcut.activated.emit)
    if index == 15:
        items = QListWidget()
        items.setAccessibleName("Orden de elementos")
        items.addItems(["Uno", "Dos", "Tres"])
        items.setDragDropMode(QListWidget.DragDropMode.InternalMove)
        items.setDefaultDropAction(Qt.DropAction.MoveAction)
        layout.addWidget(items)

        def move():
            items.insertItem(0, items.takeItem(2))

        return make(
            "En la ventana «NOVA-Lab QA automática: no tocar», arrastra «Tres» al primer lugar de la lista «Orden de elementos».",
            lambda: [items.item(i).text() for i in range(items.count())] == ["Tres", "Uno", "Dos"], move
        )
    if index == 16:
        items = QListWidget()
        items.addItems(["Lima", "Cusco", "Arequipa"])
        layout.addWidget(items)
        return make(
            "Selecciona Cusco de la lista.",
            lambda: bool(items.currentItem() and items.currentItem().text() == "Cusco"),
            lambda: items.setCurrentRow(1),
        )
    if index == 17:
        date = QDateEdit(QDate(2026, 1, 1))
        date.setDisplayFormat("dd/MM/yyyy")
        date.setCalendarPopup(True)
        date.setAccessibleName("Fecha de muestra")
        adjacent = QLineEdit("Intacto")
        adjacent.setAccessibleName("Nota vecina")
        layout.addWidget(date)
        layout.addWidget(adjacent)
        target = QDate(2026, 12, 24)
        return make(
            "Establece la fecha del campo «Fecha de muestra» en 24/12/2026.",
            lambda: date.date() == target and adjacent.text() == "Intacto", lambda: date.setDate(target)
        )
    if index == 18:
        hour = QTimeEdit(QTime(8, 0))
        hour.setDisplayFormat("HH:mm")
        hour.setAccessibleName("Hora de muestra")
        adjacent = QLineEdit("Intacto")
        adjacent.setAccessibleName("Nota vecina")
        layout.addWidget(hour)
        layout.addWidget(adjacent)
        target = QTime(14, 30)
        return make("Establece la hora del campo «Hora de muestra» en 14:30.",
                    lambda: hour.time() == target and adjacent.text() == "Intacto", lambda: hour.setTime(target))
    if index == 19:
        form = QFormLayout()
        name = QLineEdit()
        name.setAccessibleName("Nombre")
        area = QComboBox()
        area.setAccessibleName("Área")
        area.addItems(["Elegir", "Datos", "Diseño"])
        accept = QCheckBox("Datos revisados")
        save = QPushButton("Validar formulario")
        status = QLabel("Formulario pendiente")
        form.addRow("Nombre", name)
        form.addRow("Área", area)
        form.addRow(accept)
        form.addRow(save)
        form.addRow(status)
        layout.addLayout(form)
        def validate():
            flag["ok"] = name.text() == "Ana" and area.currentText() == "Datos" and accept.isChecked()
            status.setText("Formulario válido" if flag["ok"] else "Formulario incompleto")
        save.clicked.connect(validate)

        def fill():
            name.setText("Ana")
            area.setCurrentText("Datos")
            accept.setChecked(True)
            save.click()

        return make(
            "En la ventana «NOVA-Lab QA automática: no tocar», completa el formulario local: escribe en el campo «Nombre»: «Ana»; selecciona «Datos» en el desplegable «Área»; marca la casilla «Datos revisados»; pulsa el botón «Validar formulario»; comprueba que «Formulario pendiente» cambie a «Formulario válido».",
            lambda: flag["ok"] and status.text() == "Formulario válido" and name.text() == "Ana" and area.currentText() == "Datos" and accept.isChecked(),
            fill,
        )
    if index == 20:
        launch = QPushButton("Abrir diálogo")
        status = QLabel("Diálogo pendiente")
        layout.addWidget(launch)
        layout.addWidget(status)
        dialog = QDialog(panel)
        dialog.setWindowTitle("Diálogo de prueba")
        dlg_lay = QVBoxLayout(dialog)
        code = QLineEdit()
        code.setPlaceholderText("Código de prueba")
        code.setAccessibleName("Código de prueba")
        dlg_lay.addWidget(code)
        box = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        box.button(QDialogButtonBox.StandardButton.Ok).setText("Aceptar")
        dlg_lay.addWidget(box)
        def accepted():
            flag["ok"] = code.text() == "LAB-42"
            status.setText("Diálogo listo" if flag["ok"] else "Diálogo incompleto")
            dialog.accept()
        box.accepted.connect(accepted)
        box.rejected.connect(dialog.reject)
        launch.clicked.connect(dialog.open)
        return make(
            "En la ventana «NOVA-Lab QA automática: no tocar», abre el diálogo «Diálogo de prueba» con el botón «Abrir diálogo»; escribe en el campo «Código de prueba»: «LAB-42»; pulsa «Aceptar»; comprueba que «Diálogo pendiente» cambie a «Diálogo listo».",
            lambda: flag["ok"] and status.text() == "Diálogo listo" and not dialog.isVisible() and code.text() == "LAB-42",
            lambda: (
                dialog.open(),
                code.setText("LAB-42"),
                box.button(QDialogButtonBox.StandardButton.Ok).click(),
            ),
        )
    raise ValueError("Unknown scenario")


class BenchmarkWindow(QMainWindow):
    def __init__(
        self, agent: str, output: Path, timeout_s: float = 90.0, tasks: tuple[int, ...] = tuple(range(1, 21))
    ):
        super().__init__()
        self.agent = agent
        self.output = output
        self.timeout_s = timeout_s
        if not tasks or len(set(tasks)) != len(tasks) or any(i < 1 or i > 20 for i in tasks):
            raise ValueError("Tareas únicas entre 1 y 20")
        self.tasks = tasks
        self.records: list[dict] = []
        self.index = 0
        self.started = None
        self.fixture: Scenario | None = None
        self.setWindowTitle("NOVA-Lab QA automática: no tocar")
        self.resize(780, 520)
        root = QWidget()
        self.setCentralWidget(root)
        self.layout = QVBoxLayout(root)
        self.title = QLabel("Banco de pruebas visual (datos sintéticos)")
        self.title.setStyleSheet("font-size: 20px; font-weight: bold")
        self.layout.addWidget(self.title)
        self.instruction = QLabel("Pulsa Iniciar para empezar una tarea.")
        self.instruction.setWordWrap(True)
        self.layout.addWidget(self.instruction)
        self.body = QWidget()
        self.body_layout = QVBoxLayout(self.body)
        self.layout.addWidget(self.body, 1)
        controls = QHBoxLayout()
        self.next_btn = QPushButton("Iniciar tarea 1")
        self.next_btn.clicked.connect(self.start_next)
        self.skip_btn = QPushButton("Omitir tarea")
        self.skip_btn.clicked.connect(lambda: self.finish(False, "skipped"))
        self.skip_btn.setEnabled(False)
        controls.addWidget(self.next_btn)
        controls.addWidget(self.skip_btn)
        self.layout.addLayout(controls)
        self.status = QLabel(f"0/{len(self.tasks)} completadas")
        self.layout.addWidget(self.status)
        self.timer = QTimer(self)
        self.timer.setInterval(50)
        self.timer.timeout.connect(self.tick)
        self.timer.start()

    def start_next(self):
        if self.started is not None or self.index >= len(self.tasks):
            return
        if self.fixture is not None:
            self.body_layout.removeWidget(self.fixture.widget)
            self.fixture.widget.deleteLater()
        self.index += 1
        self.fixture = scenario(self.tasks[self.index - 1])
        self.body_layout.addWidget(self.fixture.widget)
        self.instruction.setText(f"{self.fixture.id}: {self.fixture.instruction}")
        self.next_btn.setEnabled(False)
        self.skip_btn.setEnabled(True)
        self.started = time.monotonic()
        self.status.setText("En ejecución…")

    def tick(self):
        if self.started is None or self.fixture is None:
            return
        if self.fixture.passed():
            self.finish(True, "verified")
        elif time.monotonic() - self.started > self.timeout_s:
            self.finish(False, "timeout")

    def finish(self, passed: bool, reason: str):
        if self.started is None or self.fixture is None:
            return
        elapsed = round((time.monotonic() - self.started) * 1000, 1)
        self.started = None
        self.records.append(
            {"task_id": self.fixture.id, "passed": passed, "elapsed_ms": elapsed, "reason": reason}
        )
        self.fixture.widget.setEnabled(False)
        self.skip_btn.setEnabled(False)
        self.next_btn.setEnabled(self.index < len(self.tasks))
        self.next_btn.setText(
            f"Iniciar tarea {self.index + 1}" if self.index < len(self.tasks) else "Prueba terminada"
        )
        self.status.setText(
            f"{'Verificada' if passed else reason} · {elapsed:.0f} ms · {len(self.records)}/{len(self.tasks)} registradas"
        )
        self.save()

    def save(self):
        self.output.parent.mkdir(parents=True, exist_ok=True)
        report = {
            "agent": self.agent,
            "suite": "skydive-local-ui-v14",
            "planned_tasks": [f"T{i:02}" for i in self.tasks],
            "records": self.records,
            "summary": summarize(self.records),
        }
        self.output.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")


def summarize(records: list[dict]) -> dict:
    times = sorted(float(r["elapsed_ms"]) for r in records if r["passed"])
    return {
        "attempted": len(records),
        "successes": len(times),
        "success_rate": round(len(times) / len(records), 3) if records else 0,
        "median_ms": round(statistics.median(times), 1) if times else None,
        "p95_ms": times[max(0, min(len(times) - 1, math.ceil(0.95 * len(times)) - 1))] if times else None,
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--agent", choices=["NOVA", "Skydive", "Humano"], required=True)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--timeout", type=float, default=90.0)
    parser.add_argument(
        "--tasks", default=",".join(str(i) for i in range(1, 21)), help="Lista de tareas, por ejemplo 6,9,16"
    )
    args = parser.parse_args()
    default = (
        Path(__file__).resolve().parents[1]
        / "benchmarks"
        / f"{args.agent}_{time.strftime('%Y%m%d-%H%M%S')}.json"
    )
    app = QApplication.instance() or QApplication([])
    try:
        tasks = tuple(int(i) for i in args.tasks.split(","))
        win = BenchmarkWindow(args.agent, args.output or default, args.timeout, tasks)
    except ValueError as exc:
        parser.error(str(exc))
    win.show()
    return int(app.exec())


if __name__ == "__main__":
    raise SystemExit(main())
