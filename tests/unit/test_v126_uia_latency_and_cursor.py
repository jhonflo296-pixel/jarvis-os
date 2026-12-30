"""Tests for NOVA v126: UIA worker latency optimizations and own virtual cursor."""

from __future__ import annotations

import io
import json
import queue
import shutil
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication

from jarvis.app import build_runtime
from jarvis.perception.uia_worker import PersistentUIAWorker
from jarvis.ui.agent_cursor import JarvisAgentCursorWidget

REPO_ROOT = Path(__file__).resolve().parents[2]


def _make_fake_worker() -> tuple[PersistentUIAWorker, list[dict]]:
    w = PersistentUIAWorker()
    sent: list[dict] = []

    class _FakeStdin(io.StringIO):
        def write(self, s: str) -> int:
            sent.append(json.loads(s))
            return len(s)

        def flush(self) -> None:
            return None

    w._proc = SimpleNamespace(stdin=_FakeStdin(), poll=lambda: None)  # type: ignore[assignment]
    w._messages = queue.Queue()
    return w, sent


def test_v126_uia_worker_read_cache_and_invalidation() -> None:
    w, sent = _make_fake_worker()
    w._messages.put({"id": 1, "items": [{"name": "OK"}]})

    r1 = w.query(100, 1280, 720, 0, 0, 20, timeout_s=0.5)
    assert r1 == [{"name": "OK"}]
    assert len(sent) == 1

    # Immediate repeat hits cache with zero extra IPC round-trip
    r2 = w.query(100, 1280, 720, 0, 0, 20, timeout_s=0.5)
    assert r2 == [{"name": "OK"}]
    assert len(sent) == 1
    assert w.stats()["cache_hits"] == 1

    # Explicit invalidation forces a fresh query
    w.invalidate_cache(100)
    w._messages.put({"id": 2, "items": [{"name": "Fresh"}]})
    r3 = w.query(100, 1280, 720, 0, 0, 20, timeout_s=0.5)
    assert r3 == [{"name": "Fresh"}]
    assert len(sent) == 2


def test_v126_uia_worker_drains_stale_responses_and_adaptive_backoff() -> None:
    w, _sent = _make_fake_worker()
    # Stale message id=0 arrives ahead of expected id=1
    w._messages.put({"id": 0, "items": [{"name": "stale"}]})
    w._messages.put({"id": 1, "items": [{"name": "current"}]})

    res = w.query(200, 1280, 720, 0, 0, 20, timeout_s=0.5)
    assert res == [{"name": "current"}]
    assert w.stats()["stale_drained"] == 1
    assert w.stats()["restarts"] == 0

    # Adaptive backoff starts at BASE_BACKOFF_S (0.5s), not flat 3.0s
    t0 = time.monotonic()
    with w._lock:
        w._record_failure_locked(timed_out=True)
        delay = w._backoff_until - t0
    assert 0.4 <= delay <= 0.7
    assert w.stats()["timeouts"] == 1


def test_v126_nova_has_own_click_through_virtual_cursor(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    _app = QApplication.instance() or QApplication([])
    root = tmp_path / "v126_cursor"
    root.mkdir(parents=True, exist_ok=True)
    shutil.copytree(REPO_ROOT / "configs", root / "configs")
    rt = build_runtime(root, offline=True)
    cursor = JarvisAgentCursorWidget(rt)
    try:
        assert cursor.windowTitle() == "Nova Agent — Cursor visual"
        assert cursor.testAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents) is True
        assert cursor.testAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating) is True
        assert bool(cursor.windowFlags() & Qt.WindowType.WindowTransparentForInput) is True
        assert bool(cursor.windowFlags() & Qt.WindowType.WindowDoesNotAcceptFocus) is True
        cursor.set_show_label_pill(True)
        assert cursor.show_label_pill is True
    finally:
        cursor.close()
        rt.shutdown()
