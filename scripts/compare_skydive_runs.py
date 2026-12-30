"""Compare synthetic visual benchmark runs; no external data or network."""

from __future__ import annotations

import argparse
import json
import statistics
from pathlib import Path
from typing import Any

if __package__:
    from scripts.skydive_playground import summarize
else:
    from skydive_playground import summarize


def compare(a: dict[str, Any], b: dict[str, Any]) -> dict[str, Any]:
    if a.get("suite") != b.get("suite"):
        raise ValueError("Los informes usan suites diferentes")
    first = {r["task_id"]: r for r in a["records"]}
    second = {r["task_id"]: r for r in b["records"]}
    matched = sorted(first.keys() & second.keys())
    joint = [key for key in matched if first[key]["passed"] and second[key]["passed"]]
    ratios = [
        float(first[key]["elapsed_ms"]) / float(second[key]["elapsed_ms"])
        for key in joint
        if float(second[key]["elapsed_ms"]) > 0
    ]
    return {
        "suite": a["suite"],
        "first_agent": a["agent"],
        "second_agent": b["agent"],
        "matched_tasks": len(matched),
        "both_verified": len(joint),
        "complete_comparison": len(matched) == 20,
        "first": summarize([first[k] for k in matched]),
        "second": summarize([second[k] for k in matched]),
        "median_first_time_over_second": round(statistics.median(ratios), 3) if ratios else None,
        "interpretation": "Ratios above 1 mean first slower; only mutually successful tasks enter speed comparison.",
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("first", type=Path)
    parser.add_argument("second", type=Path)
    args = parser.parse_args()
    a = json.loads(args.first.read_text(encoding="utf-8"))
    b = json.loads(args.second.read_text(encoding="utf-8"))
    print(json.dumps(compare(a, b), ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
