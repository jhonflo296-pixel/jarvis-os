from __future__ import annotations

import json
import os
import tempfile
import threading
import time
from pathlib import Path
from typing import Any


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
    fd, tmp_name = tempfile.mkstemp(prefix=".gov_", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(raw)
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except Exception:
            pass
        raise


WORKLOAD_PLACEMENT_TABLE: list[dict[str, str]] = [
    {"workload": "Reconocimiento de voz (Whisper / VAD)", "location": "Local"},
    {"workload": "Síntesis de voz fallback (SAPI / Edge-TTS)", "location": "Local"},
    {"workload": "Memoria persistente (SQLite WAL + GraphRAG)", "location": "Local"},
    {"workload": "Automatización Windows / Chrome / Meet", "location": "Local"},
    {"workload": "RAG Híbrido (FTS5 + Vectores 384d)", "location": "Local"},
    {"workload": "Bases de conocimiento y Causal World Graph", "location": "Local"},
    {"workload": "RL Contextual Bandit & Neuro-Simbólico AST/NumPy", "location": "Local"},
    {"workload": "Orquestación multiagente (25+ roles en 1 router)", "location": "Local"},
    {"workload": "Voz Live full-duplex y Visión de alta complejidad", "location": "Nube (Gemini)"},
    {"workload": "Investigación académica avanzada (arXiv + Crossref)", "location": "Híbrida (Local + Nube)"},
]


class HardwareAndCostGovernor:
    """
    Optimizes JARVIS v4.0 execution for consumer laptops (e.g. 12th Gen i5-1235U, 7.68 GB RAM):
    - Monitors live RAM, CPU, and battery state before fanning out parallel workers.
    - Tracks daily estimated API tokens and USD spend with hard budget cap fallback to local_offline.
    """

    def __init__(self, *, data_dir: Path, daily_usd_limit: float = 5.0) -> None:
        self.data_dir = Path(data_dir)
        self.ledger_path = self.data_dir / "api_cost_ledger.json"
        self.daily_usd_limit = max(0.1, float(daily_usd_limit))
        self._lock = threading.Lock()
        self._ledger: dict[str, Any] | None = None

    def _today_str(self) -> str:
        return time.strftime("%Y-%m-%d")

    def _ensure_ledger(self) -> dict[str, Any]:
        today = self._today_str()
        if self._ledger is not None and self._ledger.get("date") == today:
            return self._ledger
        if self.ledger_path.exists():
            try:
                loaded = json.loads(self.ledger_path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict) and loaded.get("date") == today:
                    self._ledger = loaded
                    return self._ledger
            except Exception:
                pass
        self._ledger = {
            "date": today,
            "calls": 0,
            "input_tokens_est": 0,
            "output_tokens_est": 0,
            "estimated_usd": 0.0,
            "by_provider": {},
        }
        return self._ledger

    def _probe_hardware(self) -> dict[str, Any]:
        try:
            import psutil

            vm = psutil.virtual_memory()
            cpu_pct = float(psutil.cpu_percent(interval=None))
            bat = psutil.sensors_battery()
            return {
                "ram_total_gb": round(vm.total / (1024**3), 2),
                "ram_available_gb": round(vm.available / (1024**3), 2),
                "ram_used_pct": round(float(vm.percent), 1),
                "cpu_usage_pct": round(cpu_pct, 1),
                "battery_pct": int(bat.percent) if bat else None,
                "power_plugged": bool(bat.power_plugged) if bat else True,
            }
        except Exception:
            return {
                "ram_total_gb": 0.0,
                "ram_available_gb": 0.0,
                "ram_used_pct": 50.0,
                "cpu_usage_pct": 10.0,
                "battery_pct": None,
                "power_plugged": True,
            }

    def is_budget_exceeded(self) -> bool:
        with self._lock:
            led = self._ensure_ledger()
            return float(led.get("estimated_usd", 0.0)) >= self.daily_usd_limit

    def recommend_execution_tier(self, *, complexity: str = "medium", sensitivity: str = "workspace") -> dict[str, Any]:
        hw = self._probe_hardware()
        ram_pct = float(hw.get("ram_used_pct") or 0.0)
        bat_pct = hw.get("battery_pct")
        plugged = bool(hw.get("power_plugged", True))

        energy_saver = (bat_pct is not None and bat_pct < 25 and not plugged) or ram_pct > 88.0
        max_workers = 1 if (ram_pct > 88.0 or (bat_pct is not None and bat_pct < 20 and not plugged)) else (2 if ram_pct > 75.0 else 4)

        sens_low = (sensitivity or "workspace").strip().lower()
        comp_low = (complexity or "medium").strip().lower()

        if sens_low == "private" or self.is_budget_exceeded():
            tier = "local"
            reason = "Datos privados o límite diario de presupuesto alcanzado: ejecución estrictamente local."
        elif comp_low in ("high", "scientific", "complex") and not energy_saver:
            tier = "hybrid"
            reason = "Complejidad alta: orquestación/memoria local combinada con razonamiento en la nube."
        elif comp_low == "low" or energy_saver:
            tier = "local"
            reason = "Baja complejidad o modo ahorro RAM/batería activo: procesamiento local rápido."
        else:
            tier = "hybrid"
            reason = "Modo balanceado local-primero con respaldo nube bajo demanda."

        return {
            "recommended_tier": tier,
            "reason": reason,
            "max_concurrent_workers": max_workers,
            "energy_saver_mode": energy_saver,
            "hardware": hw,
            "budget_exceeded": self.is_budget_exceeded(),
        }

    def record_api_usage(self, *, provider: str, input_chars: int, output_chars: int) -> dict[str, Any]:
        in_tok = max(1, int(round(max(0, input_chars) / 4.0)))
        out_tok = max(0, int(round(max(0, output_chars) / 4.0)))
        # Conservative cost estimate per 1M tokens for lightweight/cloud calls (0 for purely local providers)
        is_local = provider in ("local_offline", "local_heuristic")
        usd = 0.0 if is_local else ((in_tok * 0.0000001) + (out_tok * 0.0000004))

        with self._lock:
            led = self._ensure_ledger()
            led["calls"] = int(led.get("calls", 0)) + 1
            led["input_tokens_est"] = int(led.get("input_tokens_est", 0)) + in_tok
            led["output_tokens_est"] = int(led.get("output_tokens_est", 0)) + out_tok
            led["estimated_usd"] = round(float(led.get("estimated_usd", 0.0)) + usd, 6)
            bp = led.setdefault("by_provider", {})
            bp[provider] = int(bp.get(provider, 0)) + 1
            _atomic_write_json(self.ledger_path, led)
            return dict(led)

    def snapshot(self) -> dict[str, Any]:
        rec = self.recommend_execution_tier(complexity="medium", sensitivity="workspace")
        with self._lock:
            led = dict(self._ensure_ledger())
        return {
            "daily_usd_limit": self.daily_usd_limit,
            "cost_ledger": led,
            "hardware_adaptation": rec,
            "workload_placement": WORKLOAD_PLACEMENT_TABLE,
        }
