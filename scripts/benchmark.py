"""Reproducible hardware, RAG recall@k, startup, and local/Gemini latency benchmark."""
from __future__ import annotations

import json
import os
import sys
import tempfile
import time
from pathlib import Path

import psutil

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "src"))

from jarvis.app import build_runtime  # noqa: E402
from jarvis.core.contracts import UserRequest  # noqa: E402
from jarvis.memory.ingestion import RagIngestionPipeline  # noqa: E402
from jarvis.memory.retrieval import HybridRagRetriever  # noqa: E402
from jarvis.memory.store import SQLiteMemoryStore  # noqa: E402
from jarvis.security.sandbox import PathSandbox  # noqa: E402


def run_benchmark() -> dict:
    proc = psutil.Process(os.getpid())
    t_boot0 = time.perf_counter()
    rt = build_runtime(REPO_ROOT, offline=True)
    boot_ms = round((time.perf_counter() - t_boot0) * 1000.0, 2)

    try:
        # 1. Measure local planning + verified execution latencies (5 runs)
        latencies: list[float] = []
        for _ in range(5):
            t0 = time.perf_counter()
            res = rt.orchestrator.run_mission(UserRequest(text="Consulta estado del hardware", source="bench"))
            assert res.status.value == "succeeded"
            latencies.append(round((time.perf_counter() - t0) * 1000.0, 2))
        latencies_sorted = sorted(latencies)
        p50_local = latencies_sorted[len(latencies_sorted) // 2]
        p95_local = latencies_sorted[-1]

        # 2. Measure RAG recall@3 on 5-document reference corpus
        with tempfile.TemporaryDirectory() as td:
            tp = Path(td)
            ws = tp / "corpus"
            ws.mkdir()
            docs = {
                "d1.md": ("El servidor FastAPI enlaza exclusivamente en 127.0.0.1 con autenticación X-Jarvis-Token.", "127.0.0.1 token X-Jarvis-Token"),
                "d2.md": ("SQLite WAL mantiene el modo journal_mode=WAL y tabla virtual FTS5.", "SQLite WAL FTS5"),
                "d3.md": ("Windows DPAPI cifra los secretos locales mediante win32crypt.CryptProtectData.", "DPAPI win32crypt CryptProtectData"),
                "d4.md": ("El motor AdaptiveVoiceGate suprime el eco durante la salida de voz.", "AdaptiveVoiceGate suprime eco"),
                "d5.md": ("La evaluación de permisos R2 requiere params_sha256 y expiración válida.", "permisos R2 params_sha256"),
            }
            store = SQLiteMemoryStore(tp / "bench.db")
            try:
                ing = RagIngestionPipeline(store, PathSandbox(allowed_roots=[ws]))
                ret = HybridRagRetriever(store)
                for fname, (txt, _q) in docs.items():
                    f = ws / fname
                    f.write_text(txt, encoding="utf-8")
                    ing.ingest_file(f)

                hits_at_3 = 0
                rag_lats: list[float] = []
                for fname, (_txt, query) in docs.items():
                    t_r0 = time.perf_counter()
                    out = ret.search(query, top_k=3)
                    rag_lats.append(round((time.perf_counter() - t_r0) * 1000.0, 2))
                    if any(Path(h["path"]).name == fname for h in out["hits"]):
                        hits_at_3 += 1
                recall_at_3 = round(hits_at_3 / len(docs), 3)
            finally:
                store.close()

        # 3. Optional real Gemini ping (without exposing key)
        gemini_probe: dict = {"tested": False}
        rt_net = build_runtime(REPO_ROOT, offline=False)
        try:
            gprov = rt_net.router.providers["gemini"]
            if gprov.is_available():
                g_res = gprov.generate("Responde solo: OK", timeout_s=10.0)
                gemini_probe = {
                    "tested": True,
                    "ok": bool(g_res.get("ok")),
                    "latency_ms": g_res.get("latency_ms"),
                    "error": g_res.get("error"),
                }
        finally:
            rt_net.shutdown()

        rss_mb = round(proc.memory_info().rss / (1024 * 1024), 2)
        return {
            "timestamp": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "runtime_boot_ms": boot_ms,
            "process_rss_mb": rss_mb,
            "local_mission_latency_ms": {"samples": latencies, "p50": p50_local, "p95": p95_local},
            "rag_benchmark": {"corpus_size": len(docs), "recall_at_3": recall_at_3, "query_latencies_ms": rag_lats},
            "gemini_cloud_probe": gemini_probe,
        }
    finally:
        rt.shutdown()


if __name__ == "__main__":
    print(json.dumps(run_benchmark(), ensure_ascii=False, indent=2))
