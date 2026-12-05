from __future__ import annotations

import os
from pathlib import Path

from fastapi.testclient import TestClient

from jarvis.api.routes import create_api_app
from jarvis.app import build_runtime


def test_api_requires_token_validates_origin_and_covers_all_endpoints(tmp_path: Path) -> None:
    rt = build_runtime(Path(__file__).resolve().parents[2], offline=True)
    ws_dir = rt.config.repo_root / "data" / "workspace"
    ws_dir.mkdir(parents=True, exist_ok=True)
    tmp_target = ws_dir / "api_delete_target.txt"
    tmp_target.write_text("temporal para api", encoding="utf-8")

    try:
        app = create_api_app(rt)
        client = TestClient(app)

        # Unauthenticated request MUST fail with 401
        r_noauth = client.get("/v1/health")
        assert r_noauth.status_code == 401

        # Foreign Origin MUST fail with 403
        r_origin = client.get(
            "/v1/health",
            headers={"X-Jarvis-Token": rt.api_token, "Origin": "https://evil.example.com"},
        )
        assert r_origin.status_code == 403

        headers = {"X-Jarvis-Token": rt.api_token}
        assert client.get("/v1/health", headers=headers).status_code == 200
        assert "hardware" in client.get("/v1/telemetry", headers=headers).json()
        caps = client.get("/v1/capabilities", headers=headers).json()
        assert len(caps["tools"]) >= 10

        # Execute verified mission & query status
        r_mis = client.post("/v1/missions", headers=headers, json={"text": "Consulta estado del hardware"})
        assert r_mis.status_code == 200
        body = r_mis.json()
        assert body["status"] == "succeeded"
        assert body["evidence"][0]["verified"] is True
        assert client.get(f"/v1/missions/{body['task_id']}", headers=headers).status_code == 200
        assert client.get("/v1/missions/nonexistent_id", headers=headers).status_code == 404

        # Approvals R2 endpoint: create pending approval via delete_file, test reject AND approve
        r_del1 = client.post("/v1/missions", headers=headers, json={"text": f"elimina '{tmp_target}'"})
        apr1 = r_del1.json()["pending_approval"]
        assert apr1 is not None and len(client.get("/v1/approvals", headers=headers).json()) >= 1
        r_rej = client.post(f"/v1/approvals/{apr1['approval_id']}/decide", headers=headers, json={"approve": False})
        assert r_rej.status_code == 200 and r_rej.json()["decided"] == "rejected"
        assert tmp_target.exists()  # Criterion C: rejected -> NOT executed

        r_del2 = client.post("/v1/missions", headers=headers, json={"text": f"elimina '{tmp_target}'"})
        apr2 = r_del2.json()["pending_approval"]
        r_acc = client.post(f"/v1/approvals/{apr2['approval_id']}/decide", headers=headers, json={"approve": True})
        assert r_acc.status_code == 200 and r_acc.json()["task"]["status"] == "succeeded"
        assert not tmp_target.exists()

        # Memory CRUD endpoints
        r_mem_post = client.post("/v1/memory", headers=headers, json={"key": "api_k", "content": "api_val"})
        rec_id = r_mem_post.json()["stored"]["record_id"]
        assert any(m["key"] == "api_k" for m in client.get("/v1/memory?q=api_k", headers=headers).json())
        assert client.delete(f"/v1/memory/{rec_id}", headers=headers).json()["deleted"] is True

        # Schedules CRUD endpoints
        r_sch = client.post("/v1/schedules", headers=headers, json={"name": "test_sched", "delay_seconds": 60})
        jid = r_sch.json()["job_id"]
        assert any(j["job_id"] == jid for j in client.get("/v1/schedules", headers=headers).json())
        assert client.delete(f"/v1/schedules/{jid}", headers=headers).json()["deleted"] is True

        # Audit & STOP endpoints
        assert len(client.get("/v1/audit", headers=headers).json()) >= 1
        assert client.post("/v1/stop", headers=headers).json()["stopped"] is True
    finally:
        if tmp_target.exists():
            tmp_target.unlink()
        rt.shutdown()


def test_pyside6_ui_instantiates_offscreen_and_toggles_stop_and_compact() -> None:
    os.environ["QT_QPA_PLATFORM"] = "offscreen"
    from PySide6.QtWidgets import QApplication

    from jarvis.ui.desktop import JarvisMainWindow

    rt = build_runtime(Path(__file__).resolve().parents[2], offline=True)
    app = QApplication.instance() or QApplication([])
    try:
        win = JarvisMainWindow(rt)
        win.prompt_input.setText("Consulta estado del hardware")
        win._send_prompt()
        assert "VERIFICADO" in win.evidence_box.toPlainText().upper()

        win._toggle_mute()
        win._toggle_screen()
        win._refresh_memory()
        win._refresh_audit()

        win.switch_to_compact()
        assert win.compact_orb.isVisible() is True
        win.restore_from_compact()
        assert win.compact_orb.isVisible() is False

        win._trigger_stop()
        assert "[STOP]" in win.chat_log.toPlainText()
        win.tray.hide()
        win.compact_orb.close()
        win.close()
        app.processEvents()
    finally:
        rt.shutdown()
