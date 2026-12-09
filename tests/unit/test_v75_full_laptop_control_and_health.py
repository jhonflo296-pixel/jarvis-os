from __future__ import annotations

import os
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import psutil
import pytest

from jarvis.app import build_runtime
from jarvis.core.contracts import OperatingMode
from jarvis.voice.live_session import (
    LIVE_FAST_TOOLS,
    VOICE_LIVE_COMPACT_INSTRUCTION,
    LiveVoiceBridge,
)


def _isolated_repo(tmp_path: Path, name: str = "jarvis_v75") -> Path:
    repo_src = Path(__file__).resolve().parents[2]
    tmp_repo = tmp_path / name
    tmp_repo.mkdir(parents=True, exist_ok=True)
    shutil.copytree(repo_src / "configs", tmp_repo / "configs")
    os.environ["QT_QPA_PLATFORM"] = "offscreen"
    return tmp_repo


def test_evaluate_laptop_health_real_telemetry_and_grouped_processes(tmp_path: Path) -> None:
    rt = build_runtime(_isolated_repo(tmp_path, "v75_health"), offline=True)
    try:
        res, _status, apr = rt.executor.execute_step(
            task_id="t_health",
            step_id="s1",
            correlation_id="c1",
            tool_name="evaluate_laptop_health",
            arguments={"include_startup": True, "top_limit": 8},
            mode=OperatingMode.OPERATOR,
        )
        assert res.ok is True and apr is None and res.verified is True
        out: dict[str, Any] = res.output
        assert out["ok"] is True
        assert 5 <= int(out["health_score"]) <= 100
        assert out["status"] in ("Óptimo", "Moderado", "Sobrecargado")
        assert "cpu" in out["hardware"] and "ram" in out["hardware"] and "disk_c" in out["hardware"]
        assert isinstance(out["foreground_apps"], list)
        assert isinstance(out["background_apps"], list)
        assert isinstance(out["startup_apps"], list)
        assert "visible_windows_count" in out["taskbar"]
        assert isinstance(out["summary_es"], str) and len(out["summary_es"]) > 20
    finally:
        rt.shutdown()


def test_manage_background_apps_panels_startup_protection_and_safe_close(tmp_path: Path) -> None:
    rt = build_runtime(_isolated_repo(tmp_path, "v75_manage"), offline=True)
    try:
        # 1. Read-only inspections
        for act in ("list_background", "list_startup", "taskbar_state"):
            r, _, _ = rt.executor.execute_step(
                task_id=f"t_{act}",
                step_id="s1",
                correlation_id="c1",
                tool_name="manage_background_apps",
                arguments={"action": act},
                mode=OperatingMode.OPERATOR,
            )
            assert r.ok is True and r.output["ok"] is True

        # 2. Native Windows panel resolution (dry_run=True)
        expected_panels = [
            ("administrador de tareas", "taskmgr.exe"),
            ("barra de tareas", "ms-settings:taskbar"),
            ("aplicaciones de inicio", "ms-settings:startupapps"),
            ("panel de control", "control.exe"),
            ("monitor de recursos", "perfmon.exe|/res"),
        ]
        for query, expected_target in expected_panels:
            rp, _, _ = rt.executor.execute_step(
                task_id="t_panel",
                step_id="s1",
                correlation_id="c1",
                tool_name="manage_background_apps",
                arguments={"action": "open_panel", "target": query, "dry_run": True},
                mode=OperatingMode.OPERATOR,
            )
            assert rp.ok is True and rp.output["ok"] is True
            assert rp.output["target"] == expected_target

            ro, _, _ = rt.executor.execute_step(
                task_id="t_open_focus",
                step_id="s2",
                correlation_id="c1",
                tool_name="open_or_focus_app",
                arguments={"app_name": f"el {query}" if "barra" not in query else f"la {query}", "dry_run": True},
                mode=OperatingMode.OPERATOR,
            )
            assert ro.ok is True and ro.output["ok"] is True

        # 3. Disallowed hotkeys fail safely, allowed navigation hotkeys resolve cleanly (dry_run=True)
        r_bad_hk, _, _ = rt.executor.execute_step(
            task_id="t_hk_bad",
            step_id="s1",
            correlation_id="c1",
            tool_name="manage_background_apps",
            arguments={"action": "hotkey", "target": "alt+f4", "dry_run": True},
            mode=OperatingMode.OPERATOR,
        )
        assert r_bad_hk.output["ok"] is False and r_bad_hk.output["blocked"] is True

        r_ok_hk, _, _ = rt.executor.execute_step(
            task_id="t_hk_ok",
            step_id="s1",
            correlation_id="c1",
            tool_name="manage_background_apps",
            arguments={"action": "hotkey", "target": "ctrl+shift+esc", "dry_run": True},
            mode=OperatingMode.OPERATOR,
        )
        assert r_ok_hk.output["ok"] is True

        # 4. Critical Windows processes MUST remain strictly protected against closing
        for crit in ("explorer.exe", "svchost.exe", "lsass.exe", "csrss.exe"):
            rc, _, _ = rt.executor.execute_step(
                task_id="t_prot",
                step_id="s1",
                correlation_id="c1",
                tool_name="manage_background_apps",
                arguments={"action": "close_app", "target": crit, "dry_run": False},
                mode=OperatingMode.OPERATOR,
            )
            assert rc.output["ok"] is False and rc.output.get("blocked") is True

        # 5. Closing an uncritical user subprocess by PID terminates and verifies PID absence cleanly
        dummy = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
        try:
            time.sleep(0.15)
            assert psutil.pid_exists(dummy.pid)
            r_close, _, _ = rt.executor.execute_step(
                task_id="t_close_dummy",
                step_id="s1",
                correlation_id="c1",
                tool_name="manage_background_apps",
                arguments={"action": "close_app", "target": str(dummy.pid), "dry_run": False},
                mode=OperatingMode.OPERATOR,
            )
            assert r_close.ok is True and r_close.output["ok"] is True
            assert dummy.pid in r_close.output["closed_pids"]
            assert not psutil.pid_exists(dummy.pid)
        finally:
            if psutil.pid_exists(dummy.pid):
                dummy.kill()
            dummy.wait(timeout=2)

        # 6. Startup disable/enable dry_run against a real Run entry (when present) or clean not-found response
        rs_dis, _, _ = rt.executor.execute_step(
            task_id="t_startup_dis",
            step_id="s1",
            correlation_id="c1",
            tool_name="manage_background_apps",
            arguments={"action": "disable_startup", "target": "__nonexistent_startup_probe__", "dry_run": True},
            mode=OperatingMode.OPERATOR,
        )
        assert rs_dis.output["ok"] is False and rs_dis.output["found"] is False

        r_st, _, _ = rt.executor.execute_step(
            task_id="t_st_list",
            step_id="s1",
            correlation_id="c1",
            tool_name="manage_background_apps",
            arguments={"action": "list_startup"},
            mode=OperatingMode.OPERATOR,
        )
        hkcu_entries = [e for e in r_st.output["startup_apps"] if e.get("source") == "HKCU_Run"]
        if hkcu_entries:
            sample_name = hkcu_entries[0]["name"]
            r_dry_dis, _, _ = rt.executor.execute_step(
                task_id="t_st_dry",
                step_id="s1",
                correlation_id="c1",
                tool_name="manage_background_apps",
                arguments={"action": "disable_startup", "target": sample_name, "dry_run": True},
                mode=OperatingMode.OPERATOR,
            )
            assert r_dry_dis.output["ok"] is True and r_dry_dis.output["dry_run"] is True and r_dry_dis.output["reversible"] is True
    finally:
        rt.shutdown()


def test_planner_fast_paths_for_laptop_control_and_background_apps(tmp_path: Path) -> None:
    rt = build_runtime(_isolated_repo(tmp_path, "v75_plan"), offline=True)
    try:
        cases = [
            ("evalúa mi laptop y ve el consumo", "evaluate_laptop_health", {}),
            ("abre el administrador de tareas", "manage_background_apps", {"action": "open_panel"}),
            ("qué aplicaciones hay en segundo plano", "manage_background_apps", {"action": "list_background"}),
            ("muestra la barra de tareas", "manage_background_apps", {"action": "taskbar_state"}),
            ("desactiva Spotify del inicio", "manage_background_apps", {"action": "disable_startup", "target": "Spotify"}),
        ]
        for prompt, exp_tool, exp_args in cases:
            intent = rt.planner.classify_intent(prompt)
            assert intent.requires_tools is True
            plan = rt.planner.build_plan("p_test", prompt, {})
            assert len(plan.steps) == 1
            assert plan.steps[0].tool_name == exp_tool
            for k, v in exp_args.items():
                assert plan.steps[0].arguments.get(k) == v
    finally:
        rt.shutdown()


@pytest.mark.asyncio
async def test_live_voice_bridge_laptop_control_tool_dispatch_and_prompt_budgets(tmp_path: Path) -> None:
    assert len(LIVE_FAST_TOOLS) <= 8
    assert "control_laptop_system" in [t.name for t in LIVE_FAST_TOOLS]
    assert "control_laptop_system" in VOICE_LIVE_COMPACT_INSTRUCTION
    assert len(VOICE_LIVE_COMPACT_INSTRUCTION) < 4000

    rt = build_runtime(_isolated_repo(tmp_path, "v75_voice"), offline=True)
    bridge = LiveVoiceBridge(rt, model="gemini-3.8-live")
    try:
        r_eval = await bridge._run_voice_tool_body("control_laptop_system", {"action": "evaluate_laptop"})
        assert r_eval["ok"] is True and "health_score" in r_eval and "background_apps" in r_eval

        r_bg = await bridge._run_voice_tool_body("control_laptop_system", {"action": "list_background"})
        assert r_bg["ok"] is True and isinstance(r_bg["background_apps"], list)

        r_tb = await bridge._run_voice_tool_body("control_laptop_system", {"action": "taskbar_state"})
        assert r_tb["ok"] is True and "visible_windows_count" in r_tb

        r_pan = await bridge._run_voice_tool_body(
            "control_laptop_system",
            {"action": "open_panel", "target": "administrador de tareas", "dry_run": True},
        )
        assert r_pan["ok"] is True and r_pan["target"] == "taskmgr.exe"
    finally:
        bridge.stop()
        rt.shutdown()
