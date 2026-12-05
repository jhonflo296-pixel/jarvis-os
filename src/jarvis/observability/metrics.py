from __future__ import annotations

import math
import threading
import time
from collections import defaultdict, deque


class MetricsRegistry:
    """Collects real latency percentiles (p50/p95), token counts, and error counters."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._timings_ms: dict[str, deque[float]] = defaultdict(lambda: deque(maxlen=500))
        self._counters: dict[str, int] = defaultdict(int)
        self._started_at = time.monotonic()

    def record_latency(self, bucket: str, duration_ms: float) -> None:
        with self._lock:
            self._timings_ms[bucket].append(max(0.0, float(duration_ms)))

    def incr(self, counter: str, amount: int = 1) -> None:
        with self._lock:
            self._counters[counter] += amount

    @staticmethod
    def _percentile(sorted_vals: list[float], pct: float) -> float:
        if not sorted_vals:
            return 0.0
        idx = min(len(sorted_vals) - 1, max(0, math.ceil((pct / 100.0) * len(sorted_vals)) - 1))
        return round(sorted_vals[idx], 2)

    def snapshot(self) -> dict[str, object]:
        with self._lock:
            timings: dict[str, dict[str, float | int]] = {}
            for k, dq in self._timings_ms.items():
                vals = sorted(dq)
                timings[k] = {
                    "count": len(vals),
                    "p50_ms": self._percentile(vals, 50.0),
                    "p95_ms": self._percentile(vals, 95.0),
                }
            return {
                "uptime_s": round(time.monotonic() - self._started_at, 2),
                "timings": timings,
                "counters": dict(self._counters),
            }
