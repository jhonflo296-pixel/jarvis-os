"""Autoaprendizaje de atajos comunes por aplicación (v153).

Mantiene un catálogo base seguro de atajos frecuentes y aprende/actualiza
combinaciones exitosas por aplicación y orden del usuario, con persistencia
atómica en JSON, despromoción automática ante fallos repetidos y bloqueo
estricto de combinaciones peligrosas.
"""

from __future__ import annotations

import json
import os
import re
import tempfile
import threading
import time
import unicodedata
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

__all__ = [
    "BLOCKED_LEARNABLE_HOTKEYS",
    "DEFAULT_COMMON_SHORTCUTS",
    "LearnedShortcut",
    "ShortcutSuggestion",
    "normalize_app_key",
    "normalize_intent_key",
    "normalize_hotkey",
    "ShortcutAutoLearner",
]

_NON_ALNUM_RE = re.compile(r"[^a-z0-9]+")

_FILLER_PHRASES = (
    "por favor",
    "en pantalla",
    "ahora mismo",
    "rapido",
    "rápido",
    "enseguida",
    "de una vez",
    "nova",
    "oye",
)

_MODIFIER_ORDER = ("ctrl", "shift", "alt", "win")
_MODIFIER_ALIASES = {
    "control": "ctrl",
    "ctl": "ctrl",
    "ctrl": "ctrl",
    "shift": "shift",
    "mayus": "shift",
    "mayusc": "shift",
    "alt": "alt",
    "meta": "win",
    "super": "win",
    "windows": "win",
    "win": "win",
}

BLOCKED_LEARNABLE_HOTKEYS: frozenset[str] = frozenset(
    {
        "alt+f4",
        "ctrl+alt+del",
        "ctrl+alt+delete",
        "win+l",
        "shift+del",
        "shift+delete",
        "ctrl+shift+q",
    }
)

DEFAULT_COMMON_SHORTCUTS: dict[str, dict[str, str]] = {
    "global": {
        "guardar": "ctrl+s",
        "guarda": "ctrl+s",
        "save": "ctrl+s",
        "copiar": "ctrl+c",
        "copia": "ctrl+c",
        "copy": "ctrl+c",
        "pegar": "ctrl+v",
        "pega": "ctrl+v",
        "paste": "ctrl+v",
        "cortar": "ctrl+x",
        "cut": "ctrl+x",
        "deshacer": "ctrl+z",
        "undo": "ctrl+z",
        "rehacer": "ctrl+y",
        "redo": "ctrl+y",
        "seleccionar todo": "ctrl+a",
        "select all": "ctrl+a",
        "buscar": "ctrl+f",
        "find": "ctrl+f",
        "imprimir": "ctrl+p",
        "print": "ctrl+p",
    },
    "chrome": {
        "nueva pestana": "ctrl+t",
        "new tab": "ctrl+t",
        "cerrar pestana": "ctrl+w",
        "close tab": "ctrl+w",
        "reabrir pestana": "ctrl+shift+t",
        "barra de direcciones": "ctrl+l",
        "recargar": "ctrl+r",
        "reload": "ctrl+r",
        "nueva ventana": "ctrl+n",
        "historial": "ctrl+h",
        "descargas": "ctrl+j",
    },
    "youtube": {
        "pantalla completa": "f",
        "fullscreen": "f",
        "subtitulos": "c",
        "captions": "c",
        "pausar video": "k",
        "reanudar video": "k",
        "silenciar video": "m",
        "modo cine": "t",
    },
    "vscode": {
        "paleta de comandos": "ctrl+shift+p",
        "command palette": "ctrl+shift+p",
        "abrir archivo": "ctrl+p",
        "terminal": "ctrl+`",
        "panel lateral": "ctrl+b",
        "buscar en archivos": "ctrl+shift+f",
    },
    "word": {
        "nuevo documento": "ctrl+n",
        "negrita": "ctrl+b",
        "cursiva": "ctrl+i",
        "subrayado": "ctrl+u",
        "reemplazar": "ctrl+h",
    },
    "excel": {
        "nuevo libro": "ctrl+n",
        "filtro": "ctrl+shift+l",
        "reemplazar": "ctrl+h",
        "ir a": "ctrl+g",
    },
    "powerpoint": {
        "nueva presentacion": "ctrl+n",
        "nueva diapositiva": "ctrl+m",
        "presentar": "f5",
    },
    "notepad": {
        "nuevo archivo": "ctrl+n",
        "reemplazar": "ctrl+h",
    },
    "capcut": {
        "dividir clip": "ctrl+b",
        "reproducir": "space",
        "pausar": "space",
    },
}

_APP_PATTERNS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("youtube", ("youtube", "youtu.be")),
    ("vscode", ("visual studio code", "vscode", "code.exe")),
    ("excel", ("excel", "excel.exe")),
    ("powerpoint", ("powerpoint", "powerpnt.exe")),
    ("word", ("microsoft word", "winword.exe", " - word")),
    ("notepad", ("bloc de notas", "notepad", "notepad.exe")),
    ("capcut", ("capcut", "capcut.exe")),
    ("explorer", ("explorador de archivos", "file explorer", "explorer.exe")),
    ("chrome", ("google chrome", "chrome.exe", "chrome", "msedge", "firefox", "brave")),
)


def _strip_accents_lower(text: str) -> str:
    if not text:
        return ""
    decomposed = unicodedata.normalize("NFKD", str(text))
    return "".join(ch for ch in decomposed if not unicodedata.combining(ch)).lower()


def normalize_app_key(
    window_title: str = "",
    process_name: str = "",
    target_app: str = "",
) -> str:
    """Normaliza la aplicación activa a una clave estable de perfil de atajos."""
    combined = " ".join(
        part for part in (target_app, window_title, process_name) if str(part or "").strip()
    )
    low = _strip_accents_lower(combined)
    if not low:
        return "global"
    for app_key, tokens in _APP_PATTERNS:
        if any(tok in low for tok in tokens):
            return app_key
    raw_first = _NON_ALNUM_RE.sub(" ", _strip_accents_lower(target_app or process_name)).strip()
    if raw_first:
        return raw_first.split()[0]
    return "global"


def normalize_intent_key(text: str) -> str:
    """Normaliza una orden natural a una clave compacta y comparable."""
    low = _strip_accents_lower(text)
    if not low:
        return ""
    for phrase in _FILLER_PHRASES:
        p_norm = _strip_accents_lower(phrase)
        low = low.replace(p_norm, " ")
    return _NON_ALNUM_RE.sub(" ", low).strip()


def normalize_hotkey(combo: str) -> str:
    """Normaliza una combinación de teclas (ej. ``Shift + Ctrl + P`` -> ``ctrl+shift+p``)."""
    raw = str(combo or "").strip().lower()
    if not raw:
        return ""
    parts = [p.strip() for p in re.split(r"[+\s]+", raw) if p.strip()]
    if not parts:
        return ""
    mods: set[str] = set()
    keys: list[str] = []
    for part in parts:
        canon_mod = _MODIFIER_ALIASES.get(part)
        if canon_mod:
            mods.add(canon_mod)
        else:
            keys.append("del" if part == "delete" else part)
    if not keys:
        return ""
    ordered = [m for m in _MODIFIER_ORDER if m in mods] + keys
    return "+".join(ordered)


@dataclass
class LearnedShortcut:
    """Registro persistente de un atajo aprendido y su historial de resultados."""

    app_key: str
    intent_key: str
    hotkey: str
    success_count: int = 0
    failure_count: int = 0
    source: str = "learned"
    last_used_at: float = 0.0

    @property
    def success_rate(self) -> float:
        total = self.success_count + self.failure_count
        if total <= 0:
            return 0.0
        return self.success_count / float(total)


@dataclass(frozen=True)
class ShortcutSuggestion:
    """Sugerencia lista para inyectar al bucle visual o mostrar al usuario."""

    app_key: str
    intent_key: str
    hotkey: str
    confidence: float
    source: str
    success_count: int
    hint_es: str


def _is_demoted(entry: LearnedShortcut) -> bool:
    return entry.failure_count >= 2 and entry.success_rate < 0.50


def _intent_matches(query_norm: str, entry_intent: str) -> tuple[bool, float]:
    """Devuelve ``(coincide, factor_coincidencia)`` para coincidencia exacta o por frase."""
    if not query_norm or not entry_intent:
        return False, 0.0
    if query_norm == entry_intent:
        return True, 1.0
    padded_q = f" {query_norm} "
    padded_e = f" {entry_intent} "
    if padded_e in padded_q:
        return True, 0.94
    e_tokens = set(entry_intent.split())
    q_tokens = set(query_norm.split())
    if len(e_tokens) >= 2 and e_tokens.issubset(q_tokens):
        return True, 0.88
    return False, 0.0


class ShortcutAutoLearner:
    """Motor seguro para hilos que aprende, puntúa, despromociona y sugiere atajos comunes."""

    def __init__(self, *, storage_path: Path | None = None) -> None:
        self._lock = threading.Lock()
        self._storage_path = Path(storage_path) if storage_path is not None else None
        self._entries: dict[tuple[str, str], LearnedShortcut] = {}
        if self._storage_path is not None:
            self._load_locked()

    def _load_locked(self) -> None:
        if self._storage_path is None or not self._storage_path.exists():
            return
        try:
            raw = json.loads(self._storage_path.read_text(encoding="utf-8"))
        except Exception:
            return
        items = raw.get("shortcuts") if isinstance(raw, dict) else None
        if not isinstance(items, list):
            return
        for item in items:
            if not isinstance(item, dict):
                continue
            app_k = str(item.get("app_key") or "global").strip().lower() or "global"
            intent_k = normalize_intent_key(str(item.get("intent_key") or ""))
            hk = normalize_hotkey(str(item.get("hotkey") or ""))
            if not intent_k or not hk or hk in BLOCKED_LEARNABLE_HOTKEYS:
                continue
            self._entries[(app_k, intent_k)] = LearnedShortcut(
                app_key=app_k,
                intent_key=intent_k,
                hotkey=hk,
                success_count=max(0, int(item.get("success_count") or 0)),
                failure_count=max(0, int(item.get("failure_count") or 0)),
                source=str(item.get("source") or "learned"),
                last_used_at=float(item.get("last_used_at") or 0.0),
            )

    def _save_locked(self) -> None:
        if self._storage_path is None:
            return
        self._storage_path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "version": 1,
            "shortcuts": [asdict(entry) for entry in self._entries.values()],
        }
        fd, tmp_name = tempfile.mkstemp(
            dir=str(self._storage_path.parent),
            prefix="shortcuts_",
            suffix=".tmp",
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(payload, fh, ensure_ascii=False, indent=2)
            os.replace(tmp_name, self._storage_path)
        except Exception:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass

    def record_outcome(
        self,
        *,
        app_key: str,
        intent: str,
        hotkey: str,
        succeeded: bool,
        source: str = "learned",
    ) -> bool:
        """Registra el resultado de un atajo; rechaza combinaciones peligrosas o vacías."""
        norm_hk = normalize_hotkey(hotkey)
        if not norm_hk or norm_hk in BLOCKED_LEARNABLE_HOTKEYS:
            return False
        norm_intent = normalize_intent_key(intent)
        if not norm_intent:
            return False
        norm_app = str(app_key or "global").strip().lower() or "global"
        now_ts = time.time()

        with self._lock:
            key = (norm_app, norm_intent)
            entry = self._entries.get(key)
            if entry is None or entry.hotkey != norm_hk:
                entry = LearnedShortcut(
                    app_key=norm_app,
                    intent_key=norm_intent,
                    hotkey=norm_hk,
                    success_count=0,
                    failure_count=0,
                    source=source,
                    last_used_at=now_ts,
                )
                self._entries[key] = entry
            if succeeded:
                entry.success_count += 1
            else:
                entry.failure_count += 1
            entry.last_used_at = now_ts
            self._save_locked()
        return True

    def suggest(
        self,
        *,
        goal: str,
        window_title: str = "",
        process_name: str = "",
        target_app: str = "",
        min_confidence: float = 0.65,
    ) -> ShortcutSuggestion | None:
        """Sugiere el mejor atajo seguro (aprendido por app > aprendido global > base por app > base global)."""
        norm_goal = normalize_intent_key(goal)
        if not norm_goal:
            return None
        app_key = normalize_app_key(window_title, process_name, target_app)

        with self._lock:
            entries_snapshot = list(self._entries.values())

        def _pick_learned(target_app_key: str) -> ShortcutSuggestion | None:
            best: tuple[float, int, ShortcutSuggestion] | None = None
            for entry in entries_snapshot:
                if entry.app_key != target_app_key:
                    continue
                if entry.hotkey in BLOCKED_LEARNABLE_HOTKEYS:
                    continue
                if _is_demoted(entry) or entry.success_count < 1 or entry.success_rate < 0.60:
                    continue
                matched, factor = _intent_matches(norm_goal, entry.intent_key)
                if not matched:
                    continue
                bonus = min(0.12, 0.03 * entry.success_count)
                conf = min(0.98, round((0.72 + bonus) * entry.success_rate * factor + (0.06 if entry.success_count >= 2 else 0.0), 3))
                if conf < min_confidence:
                    continue
                sugg = ShortcutSuggestion(
                    app_key=entry.app_key,
                    intent_key=entry.intent_key,
                    hotkey=entry.hotkey,
                    confidence=conf,
                    source=entry.source,
                    success_count=entry.success_count,
                    hint_es=(
                        f"Atajo aprendido para '{entry.app_key}': prueba hotkey='{entry.hotkey}' "
                        f"({entry.success_count} éxitos, confianza {conf:.2f})."
                    ),
                )
                rank = (conf, entry.success_count, sugg)
                if best is None or (rank[0], rank[1]) > (best[0], best[1]):
                    best = rank
            return best[2] if best is not None else None

        # 1. Atajo aprendido específico de la app
        if app_key != "global":
            picked = _pick_learned(app_key)
            if picked is not None:
                return picked

        # 2. Atajo aprendido global
        picked_global = _pick_learned("global")
        if picked_global is not None:
            return picked_global

        # 3. Catálogo base específico de la app
        def _pick_default(target_app_key: str, base_conf: float) -> ShortcutSuggestion | None:
            catalog = DEFAULT_COMMON_SHORTCUTS.get(target_app_key) or {}
            best: tuple[int, float, ShortcutSuggestion] | None = None
            for intent_key, hotkey in catalog.items():
                norm_hk = normalize_hotkey(hotkey)
                if not norm_hk or norm_hk in BLOCKED_LEARNABLE_HOTKEYS:
                    continue
                matched, factor = _intent_matches(norm_goal, intent_key)
                if not matched:
                    continue
                conf = round(base_conf * factor, 3)
                if conf < min_confidence:
                    continue
                sugg = ShortcutSuggestion(
                    app_key=target_app_key,
                    intent_key=intent_key,
                    hotkey=norm_hk,
                    confidence=conf,
                    source="default",
                    success_count=0,
                    hint_es=(
                        f"Atajo común sugerido ({target_app_key}): prueba hotkey='{norm_hk}' "
                        f"para '{intent_key}'."
                    ),
                )
                # Prefer longer/more specific intent phrase matches.
                rank = (len(intent_key.split()), conf, sugg)
                if best is None or (rank[0], rank[1]) > (best[0], best[1]):
                    best = rank
            return best[2] if best is not None else None

        if app_key != "global":
            def_app = _pick_default(app_key, 0.82)
            if def_app is not None:
                return def_app

        # 4. Catálogo base global
        return _pick_default("global", 0.76)

    def top_shortcuts(self, app_key: str = "", limit: int = 8) -> list[dict[str, Any]]:
        """Lista los atajos aprendidos confiables más usados ordenados por éxito."""
        norm_app = str(app_key or "").strip().lower()
        with self._lock:
            candidates = [
                entry
                for entry in self._entries.values()
                if (not norm_app or entry.app_key == norm_app)
                and not _is_demoted(entry)
                and entry.success_count > 0
                and entry.hotkey not in BLOCKED_LEARNABLE_HOTKEYS
            ]
        candidates.sort(key=lambda e: (e.success_count, e.success_rate, e.last_used_at), reverse=True)
        out: list[dict[str, Any]] = []
        for entry in candidates[: max(1, int(limit))]:
            out.append(
                {
                    "app_key": entry.app_key,
                    "intent_key": entry.intent_key,
                    "hotkey": entry.hotkey,
                    "success_count": entry.success_count,
                    "failure_count": entry.failure_count,
                    "success_rate": round(entry.success_rate, 3),
                    "source": entry.source,
                }
            )
        return out
