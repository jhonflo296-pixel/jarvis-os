from __future__ import annotations

import shutil
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

import jarvis.core.orchestrator as orch_mod
from jarvis.app import build_runtime
from jarvis.core.contracts import (
    DataSensitivity,
    OperatingMode,
    Plan,
    PlanStep,
    TaskState,
    TaskStatus,
    UserRequest,
)
from jarvis.core.router import ModelRouter
from jarvis.core.state import CancellationToken
from jarvis.memory.store import SQLiteMemoryStore
from jarvis.tools import windows as win_mod
from jarvis.tools import windows_control as wctrl_mod


def _isolated_repo(tmp_path: Path, name: str) -> Path:
    repo_src = Path(__file__).resolve().parents[2]
    tmp_repo = tmp_path / name
    tmp_repo.mkdir(parents=True, exist_ok=True)
    shutil.copytree(repo_src / "configs", tmp_repo / "configs")
    return tmp_repo


def _mock_app_launchers(monkeypatch: pytest.MonkeyPatch) -> tuple[list[list[str]], list[str]]:
    """Patch subprocess.Popen and os.startfile so zero real OS windows ever spawn."""
    popen_calls: list[list[str]] = []
    startfile_calls: list[str] = []
    fake_pids: set[int] = set()
    next_pid = [91000]

    def _fake_popen(cmd: Any, **_kwargs: Any) -> SimpleNamespace:
        argv = [str(c) for c in cmd] if isinstance(cmd, (list, tuple)) else [str(cmd)]
        popen_calls.append(argv)
        pid = next_pid[0]
        next_pid[0] += 1
        fake_pids.add(pid)
        return SimpleNamespace(pid=pid)

    def _fake_startfile(path: str, *_args: Any, **_kwargs: Any) -> None:
        startfile_calls.append(str(path))

    monkeypatch.setattr(win_mod.subprocess, "Popen", _fake_popen)
    monkeypatch.setattr(win_mod.time, "sleep", lambda _s: None)
    monkeypatch.setattr(win_mod.psutil, "pid_exists", lambda pid: int(pid) in fake_pids)
    monkeypatch.setattr(win_mod.os, "startfile", _fake_startfile, raising=False)

    monkeypatch.setattr(wctrl_mod.subprocess, "Popen", _fake_popen)
    monkeypatch.setattr(wctrl_mod.os, "startfile", _fake_startfile, raising=False)
    return popen_calls, startfile_calls


def _isolate_windows_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> dict[str, Path]:
    """Isolate Windows Desktop / OneDrive / Start Menu environment variables inside tmp_path."""
    wctrl_mod.clear_start_apps_cache()
    monkeypatch.setattr(wctrl_mod, "_windows_shgetfolderpath", lambda _csidl: None)
    for var in ("OneDrive", "OneDriveCommercial", "OneDriveConsumer"):
        monkeypatch.delenv(var, raising=False)

    user_dir = tmp_path / "user"
    pub_dir = tmp_path / "public"
    appdata_dir = tmp_path / "appdata"
    progdata_dir = tmp_path / "progdata"
    localapp_dir = tmp_path / "localapp"
    pf_dir = tmp_path / "pf"
    pf86_dir = tmp_path / "pf86"
    sysroot_dir = tmp_path / "windows"

    dirs = {
        "user": user_dir,
        "user_desktop": user_dir / "Desktop",
        "public_desktop": pub_dir / "Desktop",
        "user_start_menu": appdata_dir / "Microsoft" / "Windows" / "Start Menu" / "Programs",
        "common_start_menu": progdata_dir / "Microsoft" / "Windows" / "Start Menu" / "Programs",
        "local_programs": localapp_dir / "Programs",
        "system32": sysroot_dir / "System32",
    }
    for d in (
        dirs["user_desktop"],
        dirs["public_desktop"],
        dirs["user_start_menu"],
        dirs["common_start_menu"],
        dirs["local_programs"],
        pf_dir,
        pf86_dir,
        dirs["system32"],
    ):
        d.mkdir(parents=True, exist_ok=True)

    monkeypatch.setenv("USERPROFILE", str(user_dir))
    monkeypatch.setenv("PUBLIC", str(pub_dir))
    monkeypatch.setenv("APPDATA", str(appdata_dir))
    monkeypatch.setenv("PROGRAMDATA", str(progdata_dir))
    monkeypatch.setenv("LOCALAPPDATA", str(localapp_dir))
    monkeypatch.setenv("PROGRAMFILES", str(pf_dir))
    monkeypatch.setenv("PROGRAMFILES(X86)", str(pf86_dir))
    monkeypatch.setenv("SYSTEMROOT", str(sysroot_dir))
    monkeypatch.setenv("PATH", str(tmp_path / "empty_bin"))
    return dirs


class _CountingCloudProvider:
    name = "counting_cloud"
    kind = "cloud"
    supports_web_search = True

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    def is_available(self) -> bool:
        return True

    def generate(
        self,
        prompt: str,
        *,
        system: str = "",
        json_schema: dict[str, Any] | None = None,
        enable_web_search: bool = False,
        **_kwargs: Any,
    ) -> dict[str, Any]:
        self.calls.append(
            {
                "prompt": prompt,
                "system": system,
                "json_schema": json_schema,
                "enable_web_search": enable_web_search,
            }
        )
        if json_schema is not None:
            return {
                "ok": True,
                "provider": self.name,
                "model": "mock-cloud",
                "json": {"goal": "unexpected", "steps": []},
                "text": '{"steps": []}',
            }
        return {
            "ok": True,
            "provider": self.name,
            "model": "mock-cloud",
            "text": "Respuesta conversacional directa sin modificar archivos ni ejecutar acciones.",
        }


def test_v100_e2e_exact_literal_notepad_negation_never_writes_nota_jarvis(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tmp_repo = _isolated_repo(tmp_path, "e2e_notepad_exact")
    rt = build_runtime(tmp_repo, offline=True)
    try:
        popen_calls, startfile_calls = _mock_app_launchers(monkeypatch)
        sentinel_note = tmp_repo / "data" / "workspace" / "nota_jarvis.txt"
        assert not sentinel_note.exists()

        # 1) When nota_jarvis.txt does not exist: must NOT be created
        task = rt.orchestrator.run_mission(
            UserRequest(
                text="Abre Bloc de notas, sin escribir ni guardar nada.",
                source="cli",
                mode=OperatingMode.OPERATOR,
                sensitivity=DataSensitivity.WORKSPACE,
            )
        )
        assert task.status == TaskStatus.SUCCEEDED
        assert task.plan is not None
        tool_names = [s.tool_name for s in task.plan.steps]
        assert tool_names == ["open_application"]
        assert "write_text_file" not in tool_names
        assert "open_workspace_document" not in tool_names
        assert popen_calls == [["notepad.exe"]]
        assert startfile_calls == []
        assert not sentinel_note.exists()

        # 2) When nota_jarvis.txt already exists: must NOT be overwritten
        sentinel_note.parent.mkdir(parents=True, exist_ok=True)
        sentinel_note.write_text("CONTENIDO ORIGINAL INTACTO", encoding="utf-8")
        popen_calls.clear()

        task2 = rt.orchestrator.run_mission(
            UserRequest(
                text="Abre Bloc de notas, sin escribir ni guardar nada.",
                source="cli",
                mode=OperatingMode.OPERATOR,
                sensitivity=DataSensitivity.WORKSPACE,
            )
        )
        assert task2.status == TaskStatus.SUCCEEDED
        assert task2.plan is not None
        assert [s.tool_name for s in task2.plan.steps] == ["open_application"]
        assert popen_calls == [["notepad.exe"]]
        assert sentinel_note.read_text(encoding="utf-8") == "CONTENIDO ORIGINAL INTACTO"
    finally:
        rt.shutdown()


@pytest.mark.parametrize(
    ("prompt", "expected_exe"),
    [
        ("Abre Bloc de notas, no escribas ningún archivo", "notepad.exe"),
        ("Abre la calculadora sin escribir ni guardar nada", "calc.exe"),
        ("Solo abre Bloc de notas, no modifiques nada", "notepad.exe"),
    ],
)
def test_v100_e2e_negated_app_variants_execute_only_app_launch(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    prompt: str,
    expected_exe: str,
) -> None:
    tmp_repo = _isolated_repo(tmp_path, f"e2e_variant_{expected_exe.replace('.', '_')}")
    rt = build_runtime(tmp_repo, offline=True)
    try:
        popen_calls, _startfile_calls = _mock_app_launchers(monkeypatch)
        sentinel_note = tmp_repo / "data" / "workspace" / "nota_jarvis.txt"

        task = rt.orchestrator.run_mission(
            UserRequest(
                text=prompt,
                source="cli",
                mode=OperatingMode.OPERATOR,
                sensitivity=DataSensitivity.WORKSPACE,
            )
        )
        assert task.status == TaskStatus.SUCCEEDED
        assert task.plan is not None
        tool_names = [s.tool_name for s in task.plan.steps]
        assert tool_names == ["open_application"]
        assert popen_calls == [[expected_exe]]
        assert not sentinel_note.exists()
    finally:
        rt.shutdown()


@pytest.mark.parametrize(
    "prompt",
    [
        (
            "¿Qué capacidades y configuración tienes actualmente para ver la pantalla, "
            "conversar por voz y controlar aplicaciones? ¿Qué falta o se puede mejorar "
            "para acercarte a un asistente como Skydive? Responde sin cambiar nada."
        ),
        (
            "Solo responde: ¿qué ajustes recomiendas para mejorar tu conversación y "
            "tu control del escritorio? No ejecutes acciones ni cambies nada."
        ),
    ],
)
def test_v100_e2e_consultations_answer_conversationally_with_single_llm_call_and_zero_tools(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    prompt: str,
) -> None:
    tmp_repo = _isolated_repo(tmp_path, "e2e_consultation")
    rt = build_runtime(tmp_repo, offline=True)
    try:
        cloud = _CountingCloudProvider()
        web_calls: list[str] = []
        monkeypatch.setattr(
            orch_mod,
            "_web_search_fast_http",
            lambda q, **_kw: web_calls.append(q) or {"ok": True, "results": []},
        )
        rt.router = ModelRouter({"counting_cloud": cloud}, priority=["counting_cloud"], offline_only=False)
        rt.orchestrator.router = rt.router
        rt.planner.router = rt.router

        workspace_dir = tmp_repo / "data" / "workspace"
        before_files = set(workspace_dir.rglob("*")) if workspace_dir.exists() else set()

        task = rt.orchestrator.run_mission(
            UserRequest(
                text=prompt,
                source="cli",
                mode=OperatingMode.OPERATOR,
                sensitivity=DataSensitivity.WORKSPACE,
            )
        )
        after_files = set(workspace_dir.rglob("*")) if workspace_dir.exists() else set()

        assert task.status == TaskStatus.SUCCEEDED
        assert task.plan is not None
        assert task.plan.steps == []
        assert task.step_results == {}
        assert task.completed_steps == []
        assert len(cloud.calls) == 1
        assert cloud.calls[0]["json_schema"] is None
        assert cloud.calls[0]["enable_web_search"] is False
        assert web_calls == []
        assert "Misión completada" not in task.response_text
        assert after_files == before_files
    finally:
        rt.shutdown()


def test_v100_e2e_desktop_onedrive_shortcut_launch_and_known_folder_resolution(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tmp_repo = _isolated_repo(tmp_path, "e2e_onedrive_desktop")
    _isolate_windows_env(monkeypatch, tmp_path)

    od_root = tmp_path / "OneDrive"
    od_desktop = od_root / "Escritorio"
    od_desktop.mkdir(parents=True, exist_ok=True)
    lnk = od_desktop / "MiAppCustom.lnk"
    lnk.write_bytes(b"SYNTHETIC-LNK-ONEDRIVE")

    monkeypatch.setattr(wctrl_mod, "_windows_shgetfolderpath", lambda csidl: od_desktop if csidl == 0x10 else None)
    monkeypatch.setenv("OneDrive", str(od_root))
    monkeypatch.setattr(wctrl_mod, "_enum_visible_windows", lambda: [])
    monkeypatch.setattr(wctrl_mod, "_list_windows_start_apps", lambda **_kw: [])
    monkeypatch.setattr(wctrl_mod, "_discover_uwp_apps_from_winreg", lambda: [])

    rt = build_runtime(tmp_repo, offline=True)
    try:
        _popen_calls, startfile_calls = _mock_app_launchers(monkeypatch)
        monkeypatch.setattr(wctrl_mod.os, "name", "nt")

        # 1) Desktop known-folder resolution honors redirected OneDrive\Escritorio
        desktop_paths = wctrl_mod._desktop_search_paths()
        assert desktop_paths[0] == od_desktop
        folder_res = wctrl_mod._open_or_focus_known_folder("Escritorio", [], dry_run=True, has_override=True)
        assert folder_res is not None
        assert folder_res["folder_path"] == str(od_desktop)

        # 2) End-to-end orchestrator launches redirected OneDrive\Escritorio .lnk via open_or_focus_app
        task = rt.orchestrator.run_mission(
            UserRequest(
                text="Abre el acceso directo de MiAppCustom que tengo en mi escritorio, sin modificar nada",
                source="cli",
                mode=OperatingMode.OPERATOR,
                sensitivity=DataSensitivity.WORKSPACE,
            )
        )
        assert task.status == TaskStatus.SUCCEEDED
        assert task.plan is not None
        assert [s.tool_name for s in task.plan.steps] == ["open_or_focus_app"]
        assert startfile_calls == [str(lnk)]
    finally:
        rt.shutdown()


def test_v100_e2e_safety_stop_command_and_stop_all_preserved(tmp_path: Path) -> None:
    tmp_repo = _isolated_repo(tmp_path, "e2e_stop")
    rt = build_runtime(tmp_repo, offline=True)
    try:
        # Active running task registered in session + cancellation token
        active = TaskState(
            correlation_id="corr_stop_e2e",
            source="cli",
            scope="workspace",
            goal="tarea larga en curso",
            status=TaskStatus.RUNNING,
        )
        token = CancellationToken()
        rt.orchestrator.session.tasks[active.task_id] = active
        rt.orchestrator._tokens[active.task_id] = token

        # 1) Direct stop_all() cancels active task and trips token
        stop_res = rt.orchestrator.stop_all()
        assert stop_res["stopped"] is True
        assert active.task_id in stop_res["cancelled_tasks"]
        assert token.is_cancelled() is True
        assert rt.orchestrator.session.tasks[active.task_id].status == TaskStatus.CANCELLED

        # 2) Spoken/typed "detente" through run_mission cancels another running task safely
        active2 = TaskState(
            correlation_id="corr_stop_e2e_2",
            source="voice",
            scope="workspace",
            goal="otra tarea en curso",
            status=TaskStatus.RUNNING,
        )
        token2 = CancellationToken()
        rt.orchestrator.session.tasks[active2.task_id] = active2
        rt.orchestrator._tokens[active2.task_id] = token2

        detente_task = rt.orchestrator.run_mission(
            UserRequest(
                text="detente",
                source="voice",
                mode=OperatingMode.OPERATOR,
                sensitivity=DataSensitivity.WORKSPACE,
            )
        )
        assert detente_task.status == TaskStatus.CANCELLED
        assert token2.is_cancelled() is True
        assert rt.orchestrator.session.tasks[active2.task_id].status == TaskStatus.CANCELLED
    finally:
        rt.shutdown()


def test_v100_e2e_latency_budgets_fastpath_desktop_and_sqlite(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tmp_repo = _isolated_repo(tmp_path, "e2e_latency")
    dirs = _isolate_windows_env(monkeypatch, tmp_path)
    (dirs["system32"] / "notepad.exe").write_bytes(b"MZ")
    (dirs["user_desktop"] / "FastApp.lnk").write_bytes(b"LNK")

    rt = build_runtime(tmp_repo, offline=True)
    try:
        # 1) Deterministic fast-path planning < 5 ms (warm)
        rt.planner.try_fast_build_plan("warm_0", "Abre Bloc de notas, sin escribir ni guardar nada.")
        n_plan = 50
        t0 = time.perf_counter()
        for i in range(n_plan):
            plan = rt.planner.try_fast_build_plan(f"fast_{i}", "Abre Bloc de notas, sin escribir ni guardar nada.")
            assert plan is not None
            assert [s.tool_name for s in plan.steps] == ["open_application"]
        avg_plan_ms = ((time.perf_counter() - t0) * 1000.0) / n_plan
        assert avg_plan_ms < 5.0, f"Deterministic fast-path planning too slow: {avg_plan_ms:.3f} ms"

        # 2) Warm Desktop / known-app resolution < 5 ms
        assert wctrl_mod._resolve_installed_app_launch_target("Bloc de notas", start_apps_override=[]) is not None
        assert wctrl_mod._resolve_installed_app_launch_target("FastApp", start_apps_override=[]) is not None
        n_app = 50
        t1 = time.perf_counter()
        for _ in range(n_app):
            res_np = wctrl_mod._resolve_installed_app_launch_target("Bloc de notas", start_apps_override=[])
            res_lnk = wctrl_mod._resolve_installed_app_launch_target("FastApp", start_apps_override=[])
            assert res_np is not None and res_lnk is not None
        avg_app_ms = ((time.perf_counter() - t1) * 1000.0) / (n_app * 2)
        assert avg_app_ms < 5.0, f"Warm Desktop/known-app resolution too slow: {avg_app_ms:.3f} ms"

        # 3) SQLite load_unfinished_tasks with 150 tasks < 10 ms
        store = SQLiteMemoryStore(tmp_path / "e2e_150_tasks.db")
        try:
            for idx in range(150):
                st = TaskState(
                    task_id=f"done_{idx:03d}",
                    correlation_id=f"c_{idx}",
                    source="cli",
                    scope="workspace",
                    goal=f"Tarea completada {idx}",
                    status=TaskStatus.SUCCEEDED,
                    plan=Plan(
                        task_id=f"done_{idx:03d}",
                        goal=f"Tarea completada {idx}",
                        steps=[PlanStep(step_id="s1", title="Paso", tool_name="open_application", arguments={"app": "notepad"})],
                    ),
                    completed_steps=["s1"],
                    response_text="ok " * 60,
                )
                store.save_task(st)
            for idx in range(3):
                st_u = TaskState(
                    task_id=f"interrupted_{idx}",
                    correlation_id=f"cu_{idx}",
                    source="cli",
                    scope="workspace",
                    goal=f"Tarea interrumpida {idx}",
                    status=TaskStatus.INTERRUPTED,
                )
                store.save_task(st_u)

            # Warm SQLite page cache then measure
            assert len(store.load_unfinished_tasks(limit=10)) == 3
            t2 = time.perf_counter()
            unfinished = store.load_unfinished_tasks(limit=10)
            load_unfinished_ms = (time.perf_counter() - t2) * 1000.0
            assert len(unfinished) == 3
            assert all(t.status == TaskStatus.INTERRUPTED for t in unfinished)
            assert load_unfinished_ms < 10.0, f"load_unfinished_tasks(150 tasks) too slow: {load_unfinished_ms:.3f} ms"
        finally:
            store.close()
    finally:
        rt.shutdown()
