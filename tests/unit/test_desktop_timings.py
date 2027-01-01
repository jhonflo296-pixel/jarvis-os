"""Unit tests for desktop per-stage JSONL timing logger (measurement only)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from jarvis.observability.desktop_timings import (
    STAGE_NAMES,
    record_desktop_stage_timing,
)
from jarvis.tools.registry import InMemoryToolRegistry
from jarvis.tools.visual_agent import register_visual_agent_tools


def test_desktop_timings_writes_jsonl_redacts_secrets_and_tolerates_io_errors(
    tmp_path: Path,
) -> None:
    log_file = tmp_path / "logs" / "desktop_timings.jsonl"
    rec = record_desktop_stage_timing(
        session_id="sess_1",
        step=2,
        action="click",
        status="ok",
        window_title="App token=supersecret1234",
        screen_changed=True,
        model_source="vlm",
        error_code="",
        dry_run=False,
        stages_ms={
            "input": 42.349,
            "localization": 185.7,
            "model": 1120.4,
            "action": 95.1,
            "verification": 240.8,
        },
        log_path=log_file,
    )
    assert log_file.is_file()
    lines = log_file.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1
    parsed = json.loads(lines[0])
    assert set(parsed["stages_ms"].keys()) == set(STAGE_NAMES)
    assert parsed["total_ms"] == round(sum(parsed["stages_ms"].values()), 2)
    assert "supersecret1234" not in lines[0]
    assert "[REDACTED]" in parsed["window_title"]
    assert rec["total_ms"] == parsed["total_ms"]

    # I/O error (path points to a directory) must never raise
    bad_path = tmp_path / "is_a_dir"
    bad_path.mkdir()
    safe_rec = record_desktop_stage_timing(
        session_id="sess_err",
        step=1,
        action="click",
        status="ok",
        stages_ms={"input": 1.0},
        log_path=bad_path,
    )
    assert safe_rec["session_id"] == "sess_err"


def test_operate_screen_and_web_records_all_five_stages(tmp_path: Path, monkeypatch) -> None:
    log_file = tmp_path / "desktop_timings.jsonl"
    monkeypatch.setenv("NOVA_DESKTOP_TIMINGS_LOG", str(log_file))

    class _FakeCapture:
        screen_enabled = True

        def capture_screen(self, **_kw: Any) -> dict[str, Any]:
            return {
                "ok": True,
                "jpeg_bytes": b"fake-jpeg",
                "width": 1280,
                "height": 720,
                "monitor_left": 0,
                "monitor_top": 0,
                "window_title": "Demo Window",
                "screen_changed": True,
            }

        def is_window_excluded(self, _title: str) -> bool:
            return False

    class _FakeSecrets:
        def get_secret(self, _key: str) -> str:
            return "test-key"

    reg = InMemoryToolRegistry()
    register_visual_agent_tools(
        reg,
        capture_service=_FakeCapture(),
        secrets=_FakeSecrets(),
        event_bus=None,
        data_dir=tmp_path,
    )
    tool = reg.get("operate_screen_and_web")
    assert tool is not None
    res = tool.handler(
        {
            "action": "run",
            "goal": "Haz clic en Aceptar",
            "dry_run": True,
            "max_steps": 2,
            "override_steps": [
                {
                    "ok": True,
                    "status": "continue",
                    "action": "click",
                    "x_norm": 500,
                    "y_norm": 500,
                    "element_label": "Aceptar",
                    "thought": "Clic de prueba",
                },
                {
                    "ok": True,
                    "status": "completed",
                    "action": "done",
                    "thought": "Listo",
                },
            ],
        }
    )
    assert res["ok"] is True
    assert log_file.is_file()
    rows = [json.loads(line) for line in log_file.read_text(encoding="utf-8").splitlines()]
    assert len(rows) >= 2
    for row in rows:
        assert set(row["stages_ms"].keys()) == set(STAGE_NAMES)
        assert row["total_ms"] == round(sum(row["stages_ms"].values()), 2)
    assert rows[0]["action"] == "click"
    assert rows[0]["model_source"] == "override"
    assert rows[-1]["action"] == "done"
