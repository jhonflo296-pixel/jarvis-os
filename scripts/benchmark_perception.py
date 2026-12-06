from __future__ import annotations

import json
import sys
import time
from pathlib import Path

import psutil

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from jarvis.app import build_runtime  # noqa: E402


def _pct(values: list[float], q: float) -> float:
    if not values:
        return 0.0
    arr = sorted(values)
    return round(arr[int(q * (len(arr) - 1))], 2)


def main() -> int:
    rt = build_runtime(REPO_ROOT, offline=True)
    proc = psutil.Process()
    ram_before_mb = round(proc.memory_info().rss / (1024**2), 2)
    try:
        focus_ms: list[float] = []
        browser_ms: list[float] = []
        vision_ms: list[float] = []
        telemetry_ms: list[float] = []

        # Warmup once
        rt.perception.window_tracker.reconcile_once(source="warmup")
        rt.perception.browser_adapter.inspect_context(include_tab_strip=False)
        rt.perception.vision_service.capture_once(source="warmup")
        rt.perception.telemetry_service.sample_live_telemetry()

        for i in range(12):
            t0 = time.perf_counter()
            rt.perception.window_tracker.reconcile_once(source=f"bench_{i}")
            focus_ms.append((time.perf_counter() - t0) * 1000.0)

            t1 = time.perf_counter()
            rt.perception.browser_adapter.inspect_context(include_tab_strip=False)
            browser_ms.append((time.perf_counter() - t1) * 1000.0)

            t2 = time.perf_counter()
            rt.perception.telemetry_service.sample_live_telemetry()
            telemetry_ms.append((time.perf_counter() - t2) * 1000.0)

        for i in range(6):
            t3 = time.perf_counter()
            rt.perception.vision_service.capture_once(source=f"bench_vis_{i}")
            vision_ms.append((time.perf_counter() - t3) * 1000.0)

        t4 = time.perf_counter()
        inv = rt.perception.telemetry_service.collect_full_inventory(include_software=True, refresh_static=True)
        inv_ms = round((time.perf_counter() - t4) * 1000.0, 2)

        ram_after_mb = round(proc.memory_info().rss / (1024**2), 2)
        report = {
            "hardware": {
                "os": inv["windows"].get("edition") or inv["windows"].get("system"),
                "cpu": inv["cpu"].get("name"),
                "ram_total_gb": inv["ram"].get("total_gb"),
            },
            "focus_reconcile_ms": {"samples": len(focus_ms), "p50": _pct(focus_ms, 0.5), "p95": _pct(focus_ms, 0.95)},
            "browser_context_ms": {"samples": len(browser_ms), "p50": _pct(browser_ms, 0.5), "p95": _pct(browser_ms, 0.95)},
            "telemetry_sample_ms": {"samples": len(telemetry_ms), "p50": _pct(telemetry_ms, 0.5), "p95": _pct(telemetry_ms, 0.95)},
            "vision_capture_ms": {"samples": len(vision_ms), "p50": _pct(vision_ms, 0.5), "p95": _pct(vision_ms, 0.95)},
            "full_inventory_cold_ms": inv_ms,
            "installed_software_count": inv["installed_software_count"],
            "process_ram_mb": {"before": ram_before_mb, "after": ram_after_mb, "delta_mb": round(ram_after_mb - ram_before_mb, 2)},
        }
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0
    finally:
        rt.shutdown()


if __name__ == "__main__":
    raise SystemExit(main())
