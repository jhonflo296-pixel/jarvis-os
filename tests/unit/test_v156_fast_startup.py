from __future__ import annotations

import ast
import shutil
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from PySide6.QtWidgets import QApplication

import jarvis.tools.google_flow_anime as flow_mod
import jarvis.tools.hardware as hw_mod
import jarvis.tools.meetings as meet_mod
import jarvis.tools.trading as trd_mod
import jarvis.tools.visual_agent as vis_mod
import jarvis.voice.vad as vad_mod
from jarvis.app import build_runtime
from jarvis.core.http_lazy import LazyHttpxClient
from jarvis.ui.desktop import JarvisMainWindow

REPO_ROOT = Path(__file__).resolve().parents[2]


def _isolated_repo(tmp_path: Path, name: str) -> Path:
    root = tmp_path / name
    root.mkdir(parents=True, exist_ok=True)
    shutil.copytree(REPO_ROOT / "configs", root / "configs")
    return root


def test_v156_lazy_httpx_client_behavior_and_wiring(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    created = {"n": 0, "closed": 0}

    class _DummyClient:
        def post(self, url: str, **_kw: Any) -> dict[str, Any]:
            return {"ok": True, "url": url}

        def close(self) -> None:
            created["closed"] += 1

    def _factory() -> _DummyClient:
        created["n"] += 1
        return _DummyClient()

    lazy = LazyHttpxClient(_factory)
    assert lazy.is_initialized is False
    assert created["n"] == 0

    # Monkeypatching an explicit method MUST NOT initialize the underlying client
    monkeypatch.setattr(lazy, "post", lambda url, **_kw: {"stub": url})
    assert lazy.is_initialized is False
    assert created["n"] == 0
    assert lazy.post("https://example.com") == {"stub": "https://example.com"}
    assert lazy.is_initialized is False

    # Restore and verify real call initializes exactly once
    monkeypatch.undo()
    assert lazy.post("https://example.com") == {"ok": True, "url": "https://example.com"}
    assert lazy.is_initialized is True
    assert created["n"] == 1
    lazy.close()
    assert lazy.is_initialized is False
    assert created["closed"] == 1

    # Verify all 5 eager HTTP clients use LazyHttpxClient
    assert isinstance(vis_mod._VISION_HTTP, LazyHttpxClient)
    assert isinstance(flow_mod._FLOW_HTTP, LazyHttpxClient)
    assert isinstance(meet_mod._MEETING_HTTP, LazyHttpxClient)
    assert isinstance(trd_mod._MARKET_HTTP, LazyHttpxClient)
    rt = build_runtime(_isolated_repo(tmp_path, "v156_lazy"), offline=True)
    try:
        learner = getattr(rt.inquiry_engine, "autonomous_learner", None)
        if learner is not None:
            assert isinstance(learner._http, LazyHttpxClient)
    finally:
        rt.shutdown()


def test_v156_vad_does_not_import_scipy_signal_at_import_time(monkeypatch: pytest.MonkeyPatch) -> None:
    code = (
        "import sys; sys.path.insert(0, r'" + str(REPO_ROOT / "src") + "'); "
        "import jarvis.voice.vad; "
        "print('SCIPY_SIGNAL_LOADED=' + str('scipy.signal' in sys.modules))"
    )
    proc = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True)
    assert "SCIPY_SIGNAL_LOADED=False" in proc.stdout

    # Normal usage works and monkeypatching scipy_signal=None still exercises fallback cleanly
    gate = vad_mod.AdaptiveVoiceGate(base_floor=34.0, min_speech_rms=42.0)
    pcm = b"\x00\x00" * 320
    out, sp, _lvl = gate.process_frame(pcm, now=1.0)
    assert len(out) == len(pcm) and isinstance(sp, bool)

    monkeypatch.setattr(vad_mod, "scipy_signal", None)
    gate_fb = vad_mod.AdaptiveVoiceGate(base_floor=34.0, min_speech_rms=42.0)
    out_fb, sp_fb, _lvl_fb = gate_fb.process_frame(pcm, now=2.0)
    assert len(out_fb) == len(pcm) and isinstance(sp_fb, bool)


def test_v156_desktop_init_skips_blocking_wmi_and_keeps_manual_refresh(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    _app = QApplication.instance() or QApplication([])
    rt = build_runtime(_isolated_repo(tmp_path, "v156_ui_hw"), offline=True)
    calls = {"full": 0}

    def _spy_full() -> dict[str, Any]:
        calls["full"] += 1
        return {
            "os": "Windows 11",
            "cpu": {"name": "Test CPU", "usage_percent": 12.0},
            "ram": {"available_gb": 8.0, "total_gb": 16.0, "used_percent": 50.0},
            "disk_c": {"free_gb": 100.0, "total_gb": 500.0},
            "gpu": {"adapters": ["Test GPU"], "cuda_vram_available": False},
            "temperatures": {"available": False},
            "battery": {"available": False},
        }

    import jarvis.ui.desktop as desk_mod

    monkeypatch.setattr(desk_mod, "collect_real_hardware_telemetry", _spy_full)
    monkeypatch.setattr(hw_mod, "collect_real_hardware_telemetry", _spy_full)

    win = JarvisMainWindow(rt)
    try:
        assert calls["full"] == 0
        txt = win.tel_view.toPlainText()
        assert "RAM:" in txt and "Disco C:" in txt and "Proveedores de Modelos:" in txt

        # Explicit full refresh still calls collect_real_hardware_telemetry
        win._refresh_telemetry()
        assert calls["full"] == 1
        assert "Test CPU" in win.tel_view.toPlainText()

        # telemetry_ready queue event triggers refresh safely
        win._voice_q.put({"kind": "telemetry_ready"})
        win._poll_voice_events()
        assert calls["full"] == 2
        _ = SimpleNamespace()
    finally:
        win.close()
        rt.shutdown()


def test_v156_main_moves_uvicorn_and_create_api_app_inside_serve_api() -> None:
    tree = ast.parse((REPO_ROOT / "main.py").read_text(encoding="utf-8"), filename="main.py")
    main_fn = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "main")

    def _walk_without_nested_defs(node: ast.AST):
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                continue
            yield child
            yield from _walk_without_nested_defs(child)

    direct_imports = [
        n for n in _walk_without_nested_defs(main_fn) if isinstance(n, (ast.Import, ast.ImportFrom))
    ]
    for imp in direct_imports:
        if isinstance(imp, ast.Import):
            assert all(a.name != "uvicorn" for a in imp.names)
        else:
            assert imp.module != "jarvis.api.routes"

    serve_fn = next(
        n for n in ast.walk(main_fn) if isinstance(n, ast.FunctionDef) and n.name == "_serve_api"
    )
    serve_imports = [n for n in ast.walk(serve_fn) if isinstance(n, (ast.Import, ast.ImportFrom))]
    assert any(isinstance(i, ast.Import) and any(a.name == "uvicorn" for a in i.names) for i in serve_imports)
    assert any(
        isinstance(i, ast.ImportFrom) and i.module == "jarvis.api.routes" for i in serve_imports
    )
