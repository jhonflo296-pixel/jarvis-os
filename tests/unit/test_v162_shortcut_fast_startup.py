from __future__ import annotations

import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

import pytest
from PySide6.QtWidgets import QApplication

import jarvis.voice.live_session as live_mod
from jarvis.app import build_runtime
from jarvis.ui.desktop import JarvisMainWindow

REPO_ROOT = Path(__file__).resolve().parents[2]


def _isolated_repo(tmp_path: Path, name: str) -> Path:
    root = tmp_path / name
    root.mkdir(parents=True, exist_ok=True)
    shutil.copytree(REPO_ROOT / "configs", root / "configs")
    return root


def test_v162_desktop_import_does_not_load_fastapi_or_routes() -> None:
    code = (
        f"import sys; sys.path.insert(0, r'{REPO_ROOT / 'src'}'); "
        "import jarvis.ui.desktop; "
        "print('ROUTES_LOADED=' + str('jarvis.api.routes' in sys.modules)); "
        "print('FASTAPI_LOADED=' + str('fastapi' in sys.modules))"
    )
    proc = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True)
    assert "ROUTES_LOADED=False" in proc.stdout
    assert "FASTAPI_LOADED=False" in proc.stdout


def test_v162_desktop_init_skips_blocking_provider_socket_probe(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    _app = QApplication.instance() or QApplication([])
    rt = build_runtime(_isolated_repo(tmp_path, "v162_no_probe"), offline=True)
    calls = {"circuit_status": 0, "is_available": 0}

    orig_cs = rt.router.circuit_status

    def _spy_cs() -> dict[str, dict[str, Any]]:
        calls["circuit_status"] += 1
        return orig_cs()

    monkeypatch.setattr(rt.router, "circuit_status", _spy_cs)
    for prov in rt.router.providers.values():
        def _spy_avail(_p: Any = prov) -> bool:
            calls["is_available"] += 1
            return False

        monkeypatch.setattr(prov, "is_available", _spy_avail)

    win = JarvisMainWindow(rt)
    try:
        assert calls["circuit_status"] == 0
        assert calls["is_available"] == 0
        txt = win.tel_view.toPlainText()
        assert "RAM:" in txt and "Disco C:" in txt and "Proveedores de Modelos:" in txt
        assert "comprobando…" in txt

        win._refresh_telemetry()
        assert calls["circuit_status"] == 1
        assert calls["is_available"] > 0
    finally:
        win.close()
        rt.shutdown()


def test_v162_start_live_voice_boots_bridge_on_background_thread(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rt = build_runtime(_isolated_repo(tmp_path, "v162_async_voice"), offline=True)
    try:
        rt.config.voice_enabled = True
        rt.config.offline_only = False
        monkeypatch.setattr(rt.persistent_permissions, "is_resource_enabled", lambda _r: True)
        rt.voice.devices = {"available": True}
        monkeypatch.setenv("QT_QPA_PLATFORM", "windows")

        started = threading.Event()
        caller_thread = threading.get_ident()
        seen: dict[str, Any] = {}

        class _FakeBridge:
            def __init__(self, runtime: Any, *, model: str, thinking_level: str) -> None:
                seen["init_thread"] = threading.get_ident()
                seen["model"] = model
                seen["thinking_level"] = thinking_level
                self.runtime = runtime

            def start(self) -> None:
                seen["start_thread"] = threading.get_ident()
                started.set()

            def stop(self) -> None:
                seen["stopped"] = True

        monkeypatch.setattr(live_mod, "LiveVoiceBridge", _FakeBridge)
        monkeypatch.setattr(rt.perception, "start_background", lambda: None)
        import jarvis.tools.visual_agent as vis_mod

        monkeypatch.setattr(vis_mod, "enable_persistent_uia_worker", lambda **_kw: True)

        t0 = time.perf_counter()
        ok = rt.start_live_voice()
        dt_ms = (time.perf_counter() - t0) * 1000.0
        assert ok is True
        assert dt_ms < 250.0
        assert started.wait(timeout=3.0)
        assert seen["init_thread"] != caller_thread
        assert seen["start_thread"] != caller_thread
        assert rt.live_voice is not None
    finally:
        rt.shutdown()
    assert seen.get("stopped") is True


def test_v162_shutdown_cancels_pending_live_voice_boot(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rt = build_runtime(_isolated_repo(tmp_path, "v162_cancel_boot"), offline=True)
    rt.config.voice_enabled = True
    rt.config.offline_only = False
    monkeypatch.setattr(rt.persistent_permissions, "is_resource_enabled", lambda _r: True)
    rt.voice.devices = {"available": True}
    monkeypatch.setenv("QT_QPA_PLATFORM", "windows")

    entered = threading.Event()
    release = threading.Event()
    started = {"n": 0}

    class _SlowBridge:
        def __init__(self, *_a: Any, **_kw: Any) -> None:
            entered.set()
            release.wait(timeout=2.0)

        def start(self) -> None:
            started["n"] += 1

        def stop(self) -> None:
            return None

    monkeypatch.setattr(live_mod, "LiveVoiceBridge", _SlowBridge)
    monkeypatch.setattr(rt.perception, "start_background", lambda: None)
    import jarvis.tools.visual_agent as vis_mod

    monkeypatch.setattr(vis_mod, "enable_persistent_uia_worker", lambda **_kw: True)

    assert rt.start_live_voice() is True
    assert entered.wait(timeout=2.0)
    rt.shutdown()
    release.set()
    boot_t = rt._live_voice_boot_thread
    if boot_t is not None:
        boot_t.join(timeout=2.0)
    assert started["n"] == 0
    assert rt.live_voice is None
