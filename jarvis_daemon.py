"""Puente compatible v2.0 para el acceso directo del Escritorio."""
from __future__ import annotations

import os
import sys
import tempfile

_LOG_PATH = os.path.join(tempfile.gettempdir(), "jarvis_v2_runtime.log")
if sys.stdout is None:
    sys.stdout = open(_LOG_PATH, "a", encoding="utf-8", buffering=1)
if sys.stderr is None:
    sys.stderr = open(_LOG_PATH, "a", encoding="utf-8", buffering=1)

from main import main  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(main(["--compact"]))
