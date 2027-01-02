from __future__ import annotations

import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

import pytest

import jarvis.tools.audio_control as audio_mod
import jarvis.tools.files as files_mod
import jarvis.tools.timers as timers_mod
import jarvis.tools.windows_control as wc
from jarvis.app import build_runtime
from jarvis.core.contracts import OperatingMode, RiskLevel
from jarvis.core.state import BoundedEventBus, ResourceLockManager
from jarvis.execution.executor import SafeToolExecutor
from jarvis.observability.metrics import MetricsRegistry
from jarvis.security.approvals import ApprovalManager
from jarvis.security.audit import AuditLog
from jarvis.security.policy import DeterministicPolicyEngine
from jarvis.security.sandbox import PathSandbox
from jarvis.tools.registry import InMemoryToolRegistry

REPO_ROOT = Path(__file__).resolve().parents[2]


def _isolated_repo(tmp_path: Path, name: str) -> Path:
    root = tmp_path / name
    root.mkdir(parents=True, exist_ok=True)
    shutil.copytree(REPO_ROOT / "configs", root / "configs")
    return root


def _make_file_env(tmp_path: Path) -> tuple[Path, Path, InMemoryToolRegistry, SafeToolExecutor]:
    ws = tmp_path / "ws"
    ws.mkdir()
    versions = tmp_path / "versions"
    sb = PathSandbox(allowed_roots=[ws], excluded_roots=[])
    reg = InMemoryToolRegistry()
    files_mod.register_file_tools(reg, sandbox=sb, versions_dir=versions)
    policy = DeterministicPolicyEngine(
        sandbox=sb,
        approvals=ApprovalManager(),
        protected_processes={"explorer.exe"},
    )
    exe = SafeToolExecutor(
        registry=reg,
        policy=policy,
        locks=ResourceLockManager(),
        audit=AuditLog(),
        event_bus=BoundedEventBus(),
        metrics=MetricsRegistry(),
    )
    return ws, versions, reg, exe


def test_windows_control_horizontal_scroll_and_toolspec(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    calls: list[dict[str, Any]] = []

    def _fake_wheel(delta: int, **kwargs: Any) -> dict[str, Any]:
        calls.append({"delta": delta, **kwargs})
        return {"ok": True, "horizontal": bool(kwargs.get("horizontal")), "delta": delta}

    class _FakeUser32:
        def GetCursorPos(self, ref: Any) -> int:
            ref._obj.x = 120
            ref._obj.y = 240
            return 1

    class _FakeWindll:
        user32 = _FakeUser32()

    monkeypatch.setattr(wc.os, "name", "nt")
    monkeypatch.setattr(wc.ctypes, "windll", _FakeWindll())
    monkeypatch.setattr(wc, "send_mouse_wheel", _fake_wheel)
    monkeypatch.setattr(wc, "_read_pointer_position", lambda: (120, 240))

    reg = InMemoryToolRegistry()
    wc.register_advanced_windows_tools(reg, workspace_root=tmp_path)
    tool = reg.get("keyboard_mouse_action")
    assert tool is not None
    spec = tool.spec
    assert "middle_click" in spec.description
    assert "drag" in spec.description
    assert "horizontal" in spec.parameters_schema
    assert "to_x" in spec.parameters_schema
    assert "to_y" in spec.parameters_schema
    assert "scroll_delta" in spec.parameters_schema

    out_h = tool.handler({"action": "scroll", "scroll_delta": 240, "horizontal": True, "x": 100, "y": 200})
    out_v = tool.handler({"action": "scroll", "scroll_delta": -120})
    assert out_h["ok"] is True and out_h["details"]["horizontal"] is True
    assert out_v["ok"] is True and out_v["details"]["horizontal"] is False
    assert calls[0]["horizontal"] is True and calls[0]["delta"] == 240
    assert calls[1]["horizontal"] is False and calls[1]["delta"] == -120


def test_file_tools_create_copy_move_rename_and_sandbox(tmp_path: Path) -> None:
    ws, versions, reg, exe = _make_file_env(tmp_path)
    outside = tmp_path / "outside.txt"
    outside.write_text("secret", encoding="utf-8")

    for name in ("create_directory", "move_file", "copy_file", "rename_file"):
        spec = reg.get_spec(name)
        assert spec is not None and spec.risk_level == RiskLevel.R1

    mkdir_t = reg.get("create_directory")
    copy_t = reg.get("copy_file")
    move_t = reg.get("move_file")
    rename_t = reg.get("rename_file")
    assert mkdir_t and copy_t and move_t and rename_t

    # create_directory
    d = ws / "a" / "b"
    r_mk = mkdir_t.handler({"path": str(d)})
    assert r_mk["ok"] is True and r_mk["created"] is True and d.is_dir()
    assert mkdir_t.verifier({"path": str(d)}, r_mk).verified is True
    r_mk2 = mkdir_t.handler({"path": str(d)})
    assert r_mk2["ok"] is True and r_mk2["already_existed"] is True
    assert mkdir_t.handler({"path": ""})["ok"] is False

    # copy_file
    src = ws / "orig.txt"
    src.write_text("hola mundo", encoding="utf-8")
    dst = d / "copia.txt"
    r_cp = copy_t.handler({"path": str(src), "target_path": str(dst)})
    assert r_cp["ok"] is True and dst.read_text(encoding="utf-8") == "hola mundo"
    assert copy_t.verifier({}, r_cp).verified is True

    # conflict check without overwrite, then overwrite with backup
    src.write_text("version 2", encoding="utf-8")
    r_cp_conflict = copy_t.handler({"path": str(src), "target_path": str(dst)})
    assert r_cp_conflict["ok"] is False and r_cp_conflict["code"] == "conflict"
    r_cp_ow = copy_t.handler({"path": str(src), "target_path": str(dst), "overwrite": True})
    assert r_cp_ow["ok"] is True and dst.read_text(encoding="utf-8") == "version 2"
    assert r_cp_ow["backup_path"] and Path(r_cp_ow["backup_path"]).read_text(encoding="utf-8") == "hola mundo"
    assert Path(r_cp_ow["backup_path"]).parent == versions
    assert copy_t.handler({"path": str(d), "target_path": str(ws / "x")})["ok"] is False
    assert copy_t.handler({"path": str(src), "target_path": str(src)})["ok"] is False

    # move_file (including conflict + overwrite backup + moving dir into itself rejected)
    moved_dst = ws / "moved.txt"
    moved_dst.write_text("old moved", encoding="utf-8")
    assert move_t.handler({"path": str(dst), "target_path": str(moved_dst)})["code"] == "conflict"
    r_mv = move_t.handler({"path": str(dst), "target_path": str(moved_dst), "overwrite": True})
    assert r_mv["ok"] is True and not dst.exists() and moved_dst.read_text(encoding="utf-8") == "version 2"
    assert move_t.verifier({}, r_mv).verified is True
    assert r_mv["backup_path"] and Path(r_mv["backup_path"]).read_text(encoding="utf-8") == "old moved"
    assert move_t.handler({"path": str(ws / "a"), "target_path": str(ws / "a" / "b" / "nested")})["ok"] is False

    # rename_file (including invalid separators/traversal rejected)
    assert rename_t.handler({"path": str(moved_dst), "new_name": "../escape.txt"})["code"] == "invalid_name"
    assert rename_t.handler({"path": str(moved_dst), "new_name": "sub/escape.txt"})["code"] == "invalid_name"
    r_rn = rename_t.handler({"path": str(moved_dst), "new_name": "renombrado.txt"})
    assert r_rn["ok"] is True and not moved_dst.exists() and (ws / "renombrado.txt").is_file()
    assert rename_t.verifier({}, r_rn).verified is True

    # Sandbox escape blocked both directly and via SafeToolExecutor (R3)
    assert mkdir_t.handler({"path": str(tmp_path / "escape_dir")})["code"] == "sandbox_violation"
    assert copy_t.handler({"path": str(outside), "target_path": str(ws / "in.txt")})["code"] == "sandbox_violation"
    assert copy_t.handler({"path": str(ws / "renombrado.txt"), "target_path": str(tmp_path / "out.txt")})["code"] == "sandbox_violation"
    assert move_t.handler({"path": str(ws / "renombrado.txt"), "target_path": str(tmp_path / "out2.txt")})["code"] == "sandbox_violation"
    res_exec, _, _ = exe.execute_step(
        task_id="t_v166",
        step_id="s1",
        correlation_id="c_v166",
        tool_name="move_file",
        arguments={"path": str(ws / "renombrado.txt"), "target_path": str(tmp_path / "out3.txt")},
        mode=OperatingMode.OPERATOR,
    )
    assert not res_exec.ok and res_exec.error is not None
    assert res_exec.error.context.get("risk_level") == RiskLevel.R3.value


def test_audio_control_tools_and_no_heavy_imports(monkeypatch: pytest.MonkeyPatch) -> None:
    code = (
        f"import sys; sys.path.insert(0, r'{REPO_ROOT / 'src'}'); "
        "import jarvis.tools.audio_control; import jarvis.tools.timers; "
        "bad = [m for m in ('httpx','numpy','sounddevice','fastapi','google.genai') if m in sys.modules]; "
        "print('HEAVY=' + ','.join(bad))"
    )
    proc = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True)
    assert "HEAVY=\n" in proc.stdout or proc.stdout.strip() == "HEAVY="

    reg = InMemoryToolRegistry()
    audio_mod.register_audio_control_tools(reg)
    assert reg.get_spec("get_audio_state").risk_level == RiskLevel.R0
    assert reg.get_spec("set_master_volume").risk_level == RiskLevel.R1
    assert reg.get_spec("media_transport_control").risk_level == RiskLevel.R1

    monkeypatch.setattr(
        audio_mod,
        "probe_windows_audio_state",
        lambda sample_ms=0: {"ok": True, "supported": True, "master_volume_pct": 55, "master_muted": False, "sample_ms": sample_ms},
    )
    monkeypatch.setattr(
        audio_mod,
        "set_system_audio_state",
        lambda **kw: {"ok": True, "master_volume_pct": kw.get("volume_pct", 55), "master_muted": bool(kw.get("mute", False))},
    )
    get_t = reg.get("get_audio_state")
    set_t = reg.get("set_master_volume")
    media_t = reg.get("media_transport_control")
    assert get_t and set_t and media_t

    st = get_t.handler({"sample_ms": 0})
    assert st["ok"] is True and st["master_volume_pct"] == 55
    assert get_t.verifier({}, st).verified is True

    assert set_t.handler({})["ok"] is False
    assert set_t.handler({"volume_pct": "loud"})["ok"] is False
    sv = set_t.handler({"volume_pct": 40, "mute": False})
    assert sv["ok"] is True and sv["master_volume_pct"] == 40
    assert set_t.verifier({}, sv).verified is True

    md = media_t.handler({"action": "play_pause", "dry_run": True})
    assert md["ok"] is True and md["action"] == "play_pause" and md["dry_run"] is True
    assert media_t.verifier({}, md).verified is True

    monkeypatch.setattr(audio_mod.os, "name", "posix")
    mh = media_t.handler({"action": "next", "dry_run": False})
    assert mh["ok"] is True and mh["supported"] is False
    assert media_t.verifier({}, mh).verified is True


def test_nonblocking_timers_emit_list_cancel_and_validate() -> None:
    bus = BoundedEventBus()
    fired_events: list[tuple[str, dict[str, Any]]] = []
    done = threading.Event()

    def _on_evt(topic: str, payload: dict[str, Any]) -> None:
        fired_events.append((topic, payload))
        done.set()

    bus.subscribe("agent.timer_done", _on_evt)
    reg = InMemoryToolRegistry()
    mgr = timers_mod.register_timer_tools(reg, event_bus=bus)

    start_t = reg.get("start_nonblocking_timer")
    list_t = reg.get("list_timers")
    cancel_t = reg.get("cancel_timer")
    assert start_t and list_t and cancel_t

    # Validation checks
    assert start_t.handler({"seconds": 0})["ok"] is False
    assert start_t.handler({"seconds": -5})["ok"] is False
    assert start_t.handler({"seconds": float("nan")})["ok"] is False
    assert start_t.handler({"seconds": 86401})["ok"] is False

    # Non-blocking start returns immediately and fires on event_bus
    t0 = time.monotonic()
    res = start_t.handler({"seconds": 0.12, "label": "Café", "note": "Revisar taza"})
    elapsed = time.monotonic() - t0
    assert res["ok"] is True and elapsed < 0.08
    assert start_t.verifier({}, res).verified is True

    listed = list_t.handler({})
    assert listed["ok"] is True and listed["count"] == 1
    assert listed["timers"][0]["timer_id"] == res["timer_id"]
    assert list_t.verifier({}, listed).verified is True

    assert done.wait(timeout=2.0) is True
    assert len(fired_events) == 1
    topic, payload = fired_events[0]
    assert topic == "agent.timer_done"
    assert payload["timer_id"] == res["timer_id"]
    assert payload["label"] == "Café"
    assert payload["note"] == "Revisar taza"
    assert list_t.handler({})["count"] == 0

    # Cancel before firing prevents event publication
    fired_events.clear()
    done.clear()
    res2 = start_t.handler({"seconds": 0.25, "label": "Cancelar"})
    c_res = cancel_t.handler({"timer_id": res2["timer_id"]})
    assert c_res["ok"] is True and c_res["cancelled"] is True
    assert cancel_t.verifier({}, c_res).verified is True
    assert cancel_t.handler({"timer_id": res2["timer_id"]})["ok"] is False
    assert done.wait(timeout=0.35) is False
    assert fired_events == []
    assert mgr.cancel_all() == 0


def test_runtime_registers_v166_tools_and_cancels_timers_on_shutdown(tmp_path: Path) -> None:
    rt = build_runtime(_isolated_repo(tmp_path, "v166_runtime"), offline=True)
    events: list[tuple[str, dict[str, Any]]] = []
    rt.event_bus.subscribe("agent.timer_done", lambda t, p: events.append((t, p)))
    try:
        names = {spec.name for spec in rt.registry.list_specs()}
        for expected in (
            "create_directory",
            "move_file",
            "copy_file",
            "rename_file",
            "get_audio_state",
            "set_master_volume",
            "media_transport_control",
            "start_nonblocking_timer",
            "list_timers",
            "cancel_timer",
        ):
            assert expected in names, f"Missing tool: {expected}"

        start_t = rt.registry.get("start_nonblocking_timer")
        assert start_t is not None
        r = start_t.handler({"seconds": 0.3, "label": "Apagado"})
        assert r["ok"] is True
        assert rt.registry.get("list_timers").handler({})["count"] == 1
    finally:
        rt.shutdown()

    time.sleep(0.4)
    assert events == []
