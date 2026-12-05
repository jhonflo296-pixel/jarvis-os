from __future__ import annotations

import os
import shutil
from pathlib import Path

from fastapi.testclient import TestClient

from jarvis.api.routes import create_api_app
from jarvis.app import build_runtime
from jarvis.core.contracts import TaskStatus, UserRequest
from jarvis.voice.live_session import LiveVoiceBridge


def test_voice_and_chat_history_persists_across_full_app_restart(tmp_path: Path) -> None:
    repo_src = Path(__file__).resolve().parents[2]
    tmp_repo = tmp_path / "jarvis_persist_repo"
    tmp_repo.mkdir(parents=True, exist_ok=True)
    shutil.copytree(repo_src / "configs", tmp_repo / "configs")

    os.environ["QT_QPA_PLATFORM"] = "offscreen"
    from PySide6.QtWidgets import QApplication

    from jarvis.ui.desktop import JarvisMainWindow

    _app = QApplication.instance() or QApplication([])

    # Session 1: voice dialogue + CLI mission persisted, then full shutdown
    rt1 = build_runtime(tmp_repo, offline=True)
    try:
        assert rt1.store.schema_version == 2
        bridge1 = LiveVoiceBridge(rt1)
        try:
            in_buf = ["Hola Jarvis, estábamos viendo comprar acciones de Nvidia en 132 dólares"]
            out_buf = ["Claro, analizamos el soporte de Nvidia en 132 dólares con stop loss en 126."]
            bridge1._persist_voice_buffers(in_buf, out_buf)
            assert in_buf == [] and out_buf == []
        finally:
            bridge1.stop()

        t_cli = rt1.orchestrator.run_mission(
            UserRequest(text="Consulta el estado del hardware", source="cli")
        )
        assert t_cli.status == TaskStatus.SUCCEEDED
    finally:
        rt1.shutdown()

    # Session 2: brand new JarvisRuntime opened on same DB after full restart
    rt2 = build_runtime(tmp_repo, offline=True)
    try:
        assert rt2.store.schema_version == 2
        turns = rt2.store.get_recent_conversation_turns(limit=20)
        assert len(turns) >= 4
        assert any("Nvidia en 132 dólares" in t["content"] for t in turns)

        ctx_block = rt2.store.format_recent_dialogue_context(limit=18)
        assert "Nvidia en 132 dólares" in ctx_block

        # Desktop UI restores previous voice & chat transcript automatically on open
        win = JarvisMainWindow(rt2)
        try:
            restored_html = win.chat_log.toPlainText()
            assert "Conversación reciente restaurada" in restored_html
            assert "Nvidia en 132 dólares" in restored_html
        finally:
            win._voice_timer.stop()
            rt2.event_bus.unsubscribe(win._voice_sub_id)
            if win.indicator is not None:
                win.indicator.close()
            win.agent_cursor.close()
            win.compact_orb.close()
            win.tray.hide()

        # Asking after restart "what were we talking about?" recalls the exact voice discussion
        t_recall = rt2.orchestrator.run_mission(
            UserRequest(text="¿Sabes de qué estábamos hablando hace un rato sobre Nvidia?")
        )
        assert t_recall.status == TaskStatus.SUCCEEDED
        assert "132 dólares" in t_recall.response_text

        # Loopback API /v1/conversations returns restored & searchable turns
        client = TestClient(create_api_app(rt2))
        headers = {"X-Jarvis-Token": rt2.api_token}
        r_all = client.get("/v1/conversations", headers=headers)
        assert r_all.status_code == 200 and len(r_all.json()["turns"]) >= 4
        r_q = client.get("/v1/conversations?q=Nvidia", headers=headers)
        assert r_q.status_code == 200 and any("132 dólares" in x["content"] for x in r_q.json()["turns"])
    finally:
        rt2.shutdown()
