from __future__ import annotations

from pathlib import Path

import pytest
from PySide6.QtWidgets import QApplication
from scripts.compare_skydive_runs import compare
from scripts.skydive_playground import BenchmarkWindow, scenario, summarize


@pytest.mark.parametrize("index", range(1, 21))
def test_each_synthetic_task_checks_the_expected_state(index):
    app = QApplication.instance() or QApplication([])
    fixture = scenario(index)
    try:
        assert not fixture.passed(), fixture.instruction
        fixture.sample_solution()
        app.processEvents()
        assert fixture.passed(), fixture.instruction
    finally:
        fixture.widget.close()
        fixture.widget.deleteLater()
        app.processEvents()


def test_benchmark_records_verified_and_skipped_tasks(tmp_path: Path):
    import json

    app = QApplication.instance() or QApplication([])
    output = tmp_path / "run.json"
    win = BenchmarkWindow("NOVA", output)
    try:
        win.start_next()
        win.fixture.sample_solution()
        win.tick()
        win.start_next()
        win.finish(False, "skipped")
        report = json.loads(output.read_text(encoding="utf-8"))
        assert report["summary"]["attempted"] == 2
        assert report["summary"]["successes"] == 1
        assert report["records"][0]["task_id"] == "T01" and report["records"][0]["reason"] == "verified"
        assert report["records"][1]["reason"] == "skipped"
    finally:
        win.close()
        app.processEvents()


def test_comparison_does_not_treat_incomplete_or_failed_task_as_speed_win():
    def run(agent, rows):
        return {"agent": agent, "suite": "skydive-local-ui-v1", "records": rows}

    a = run(
        "NOVA",
        [
            {"task_id": "T01", "passed": True, "elapsed_ms": 400},
            {"task_id": "T02", "passed": False, "elapsed_ms": 10},
        ],
    )
    b = run(
        "Skydive",
        [
            {"task_id": "T01", "passed": True, "elapsed_ms": 200},
            {"task_id": "T02", "passed": True, "elapsed_ms": 100},
        ],
    )
    result = compare(a, b)
    assert result["both_verified"] == 1 and not result["complete_comparison"]
    assert result["median_first_time_over_second"] == 2.0
    assert summarize(a["records"])["success_rate"] == 0.5

def test_pilot_runs_only_three_identical_selection_tasks(tmp_path):
    import json

    app = QApplication.instance() or QApplication([])
    win = BenchmarkWindow("NOVA", tmp_path / "pilot.json", tasks=(6, 9, 16))
    try:
        for task in ("T06", "T09", "T16"):
            win.start_next()
            assert win.fixture.id == task
            win.fixture.sample_solution()
            win.tick()
        assert not win.next_btn.isEnabled()
        report = json.loads(win.output.read_text(encoding="utf-8"))
        assert report["planned_tasks"] == ["T06", "T09", "T16"]
        assert report["suite"] == "skydive-local-ui-v14"
        assert report["summary"]["successes"] == 3
    finally:
        win.close()
        app.processEvents()
