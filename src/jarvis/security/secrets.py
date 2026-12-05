from __future__ import annotations

import base64
import json
import os
import threading
from pathlib import Path

try:
    import win32crypt
except ImportError:
    win32crypt = None


class DPAPISecretStore:
    """
    Windows DPAPI encrypted secret store (`data/secrets.dpapi`).
    Falls back to environment variables for read-only lookup without storing plaintext secrets on disk.
    """

    def __init__(self, vault_path: Path) -> None:
        self.vault_path = vault_path
        self._lock = threading.Lock()
        self.vault_path.parent.mkdir(parents=True, exist_ok=True)

    def _read_all(self) -> dict[str, str]:
        if not self.vault_path.exists():
            return {}
        try:
            blob = base64.b64decode(self.vault_path.read_bytes())
            if win32crypt is None:
                return {}
            _desc, plain = win32crypt.CryptUnprotectData(blob, None, None, None, 0)
            data = json.loads(plain.decode("utf-8"))
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}

    def _write_all(self, secrets_map: dict[str, str]) -> None:
        if win32crypt is None:
            raise RuntimeError("win32crypt (DPAPI) no está disponible para cifrar secretos localmente.")
        raw = json.dumps(secrets_map, ensure_ascii=False).encode("utf-8")
        protected = win32crypt.CryptProtectData(raw, "JARVIS_V2_DPAPI", None, None, None, 0)
        tmp = self.vault_path.with_suffix(".tmp")
        tmp.write_bytes(base64.b64encode(protected))
        os.replace(tmp, self.vault_path)

    def set_secret(self, name: str, value: str) -> None:
        key = name.strip()
        if not key:
            raise ValueError("Nombre de secreto vacío")
        with self._lock:
            store = self._read_all()
            store[key] = value
            self._write_all(store)

    def get_secret(self, name: str) -> str | None:
        key = name.strip()
        with self._lock:
            store = self._read_all()
            if key in store and store[key]:
                return store[key]
        env_val = os.environ.get(key)
        return env_val if env_val else None

    def delete_secret(self, name: str) -> bool:
        key = name.strip()
        with self._lock:
            store = self._read_all()
            if key not in store:
                return False
            del store[key]
            self._write_all(store)
            return True

    def list_secret_names(self) -> list[str]:
        with self._lock:
            return sorted(self._read_all().keys())
