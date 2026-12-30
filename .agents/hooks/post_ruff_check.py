from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path


def main() -> None:
    try:
        payload = json.load(sys.stdin)
    except Exception:
        print("{}")
        return

    tool_args = payload.get("toolCall", {}).get("args", {}) or {}
    raw_path = str(tool_args.get("Path") or tool_args.get("path") or "").strip()
    if not raw_path.lower().endswith(".py"):
        print("{}")
        return

    target = Path(raw_path)
    if not target.exists():
        print("{}")
        return

    try:
        proc = subprocess.run(
            [sys.executable, "-m", "ruff", "check", str(target)],
            capture_output=True,
            text=True,
            timeout=12,
        )
        if proc.returncode != 0:
            summary = (proc.stdout or proc.stderr or "").strip()[:1200]
            print(json.dumps({
                "overwriteResult": (
                    f"[HOOK nova-ruff-post-check] Archivo editado ({target.name}), "
                    f"pero ruff reportó advertencias/errores:\n{summary}"
                )
            }))
            return
    except Exception:
        pass
    print("{}")


if __name__ == "__main__":
    main()
