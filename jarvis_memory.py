import json
import re
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

import httpx

BASE_DIR = Path(__file__).parent.resolve()
MEMORY_FILE = BASE_DIR / "jarvis_memory.json"


DEFAULT_MEMORY: Dict[str, Any] = {
    "user_name": "",
    "preferences": {},
    "learned_facts": [],
    "recent_conversations": [],
    "updated_at": "",
}


class PersistentJarvisMemory:
    """
    Long-term persistent neural memory & continuous learning store on disk (jarvis_memory.json).
    Remembers user's name, preferences, taught rules/skills, and recent conversation episodes
    across restarts and PC reboots.
    """

    def __init__(self, api_key: str = "") -> None:
        self.api_key = api_key
        self._lock = threading.Lock()
        self.data: Dict[str, Any] = self._load()

    def _load(self) -> Dict[str, Any]:
        if MEMORY_FILE.exists():
            try:
                raw = json.loads(MEMORY_FILE.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    merged = dict(DEFAULT_MEMORY)
                    merged.update(raw)
                    return merged
            except Exception:
                pass
        return json.loads(json.dumps(DEFAULT_MEMORY))

    def _save(self) -> None:
        self.data["updated_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
        try:
            MEMORY_FILE.write_text(
                json.dumps(self.data, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
        except Exception:
            pass

    def remember(self, category: str, key: str, value: str) -> Dict[str, Any]:
        cat = (category or "fact").strip().lower()
        k = (key or "").strip()
        v = (value or "").strip()
        if not v:
            return {"ok": False, "error": "Valor vacío"}

        with self._lock:
            if cat in ("name", "nombre", "user_name") or k.lower() in ("nombre", "name", "usuario"):
                self.data["user_name"] = v
            elif cat in ("preference", "preferencia", "gusto", "config"):
                self.data.setdefault("preferences", {})[k or "general"] = v
            else:
                facts: List[Dict[str, str]] = self.data.setdefault("learned_facts", [])
                entry_txt = f"{k}: {v}" if k else v
                # Deduplicate or update existing key
                updated = False
                for item in facts:
                    if k and item.get("key", "").lower() == k.lower():
                        item["value"] = v
                        item["ts"] = time.strftime("%Y-%m-%d %H:%M")
                        updated = True
                        break
                    if item.get("value", "").lower() == entry_txt.lower():
                        updated = True
                        break
                if not updated:
                    facts.append(
                        {
                            "category": cat,
                            "key": k or "aprendizaje",
                            "value": v,
                            "ts": time.strftime("%Y-%m-%d %H:%M"),
                        }
                    )
                if len(facts) > 120:
                    self.data["learned_facts"] = facts[-120:]
            self._save()
        return {"ok": True, "stored": {"category": cat, "key": k, "value": v}, "user_name": self.data.get("user_name", "")}

    def forget(self, query: str) -> Dict[str, Any]:
        q = (query or "").strip().lower()
        if not q:
            return {"ok": False, "error": "Consulta vacía"}
        removed = 0
        with self._lock:
            if q in ("nombre", "mi nombre", "name"):
                self.data["user_name"] = ""
                removed += 1
            prefs = self.data.get("preferences", {})
            for pk in list(prefs.keys()):
                if q in pk.lower() or q in str(prefs[pk]).lower():
                    del prefs[pk]
                    removed += 1
            facts = self.data.get("learned_facts", [])
            kept = [
                f for f in facts
                if q not in f.get("key", "").lower() and q not in f.get("value", "").lower()
            ]
            removed += len(facts) - len(kept)
            self.data["learned_facts"] = kept
            self._save()
        return {"ok": True, "removed_items": removed}

    def search(self, query: str = "") -> Dict[str, Any]:
        q = (query or "").strip().lower()
        with self._lock:
            if not q:
                return {
                    "user_name": self.data.get("user_name", ""),
                    "preferences": self.data.get("preferences", {}),
                    "learned_facts": self.data.get("learned_facts", [])[-25:],
                    "recent_conversations": self.data.get("recent_conversations", [])[-8:],
                }
            matched_prefs = {
                k: v for k, v in self.data.get("preferences", {}).items()
                if q in k.lower() or q in str(v).lower()
            }
            matched_facts = [
                f for f in self.data.get("learned_facts", [])
                if q in f.get("key", "").lower() or q in f.get("value", "").lower() or q in f.get("category", "").lower()
            ]
            return {
                "user_name": self.data.get("user_name", ""),
                "matched_preferences": matched_prefs,
                "matched_facts": matched_facts[-20:],
            }

    def log_turn_and_autolearn_async(self, user_text: str, jarvis_text: str) -> None:
        u = (user_text or "").strip()
        j = (jarvis_text or "").strip()
        if not u and not j:
            return

        # 1. Instant regex capture for explicit Spanish name introductions (0ms)
        if u:
            m = re.search(
                r"\b(?:me llamo|mi nombre es|ll[aá]mame|soy)\s+([A-ZÁÉÍÓÚÑa-záéíóúñ]{2,22})\b",
                u,
                flags=re.IGNORECASE,
            )
            if m:
                candidate = m.group(1).strip()
                stopwords = {"yo", "el", "un", "una", "tu", "jefe", "nuevo", "aqui", "aquí", "bien", "como"}
                if candidate.lower() not in stopwords:
                    self.remember("name", "nombre", candidate.capitalize())

        with self._lock:
            convs: List[Dict[str, str]] = self.data.setdefault("recent_conversations", [])
            # Only store meaningful exchanges (ignore 1-word ambient noise fragments)
            if (len(u.split()) >= 2 and len(u) >= 6) or (len(j.split()) >= 3 and len(u) >= 3):
                convs.append(
                    {
                        "ts": time.strftime("%Y-%m-%d %H:%M"),
                        "user": u[:200],
                        "jarvis": j[:200],
                    }
                )
                if len(convs) > 20:
                    self.data["recent_conversations"] = convs[-20:]
            self._save()

        # 2. Background LLM continuous learning extractor for facts, tastes, skills & instructions
        if len(u) >= 8 and self.api_key:
            threading.Thread(
                target=self._extract_facts_background,
                args=(u, j),
                daemon=True,
            ).start()

    def _extract_facts_background(self, user_text: str, jarvis_text: str) -> None:
        prompt = (
            "Analiza este diálogo entre el usuario y su asistente J.A.R.V.I.S.\n"
            f"Usuario: {user_text}\n"
            f"JARVIS: {jarvis_text}\n\n"
            "Si el usuario mencionó su nombre, gustos, preferencias, costumbres, proyectos, apodos o le enseñó "
            "algo nuevo que J.A.R.V.I.S. deba recordar para el futuro, devuelve SOLO un JSON válido con formato:\n"
            '{"user_name": "nombre o vacío", "items": [{"category": "preference|skill|fact", "key": "clave corta", "value": "dato aprendido"}]}\n'
            'Si no hay nada nuevo que guardar a largo plazo, devuelve exactamente: {"user_name": "", "items": []}'
        )
        try:
            with httpx.Client(timeout=7.0) as client:
                r = client.post(
                    "https://generativelanguage.googleapis.com/v1/interactions",
                    headers={"x-goog-api-key": self.api_key, "Content-Type": "application/json"},
                    json={
                        "model": "gemini-3.1-flash-lite",
                        "store": False,
                        "input": [{"type": "user_input", "content": [{"type": "text", "text": prompt}]}],
                    },
                )
                if r.status_code != 200:
                    return
                txt = ""
                for step in r.json().get("steps") or []:
                    if step.get("type") == "model_output":
                        for c in step.get("content") or []:
                            if c.get("type") == "text":
                                txt += c.get("text", "")
                m = re.search(r"\{.*\}", txt, flags=re.DOTALL)
                if not m:
                    return
                parsed = json.loads(m.group(0))
                uname = str(parsed.get("user_name") or "").strip()
                if uname:
                    self.remember("name", "nombre", uname)
                for it in parsed.get("items") or []:
                    if isinstance(it, dict) and it.get("value"):
                        self.remember(
                            str(it.get("category") or "fact"),
                            str(it.get("key") or "aprendizaje"),
                            str(it.get("value")),
                        )
        except Exception:
            pass

    def build_prompt_context(self) -> str:
        with self._lock:
            uname = self.data.get("user_name", "")
            prefs = self.data.get("preferences", {})
            facts = self.data.get("learned_facts", [])[-30:]
            recent = self.data.get("recent_conversations", [])[-6:]

        lines = ["\nMEMORIA PERSISTENTE A LARGO PLAZO DE J.A.R.V.I.S. (CARGADA DESDE DISCO):"]
        if uname:
            lines.append(f"- NOMBRE DEL USUARIO: {uname} (Dirígete a él por su nombre con naturalidad cuando corresponda).")
        else:
            lines.append(
                "- NOMBRE DEL USUARIO: Aún no registrado. Si te dice su nombre o si surge natural en la charla, "
                "pregúntaselo brevemente y guárdalo de inmediato con `remember_knowledge(category='name', key='nombre', value=...)`."
            )

        if prefs:
            prefs_str = "; ".join(f"{k}: {v}" for k, v in prefs.items())
            lines.append(f"- PREFERENCIAS Y GUSTOS APRENDIDOS: {prefs_str}")

        if facts:
            lines.append("- CONOCIMIENTOS, REGLAS Y COSAS NUEVAS APRENDIDAS:")
            for f in facts:
                lines.append(f"  * [{f.get('key', 'dato')}]: {f.get('value', '')}")

        if recent:
            lines.append("- CONTEXTO RECIENTE DE CHARLAS ANTERIORES:")
            for r in recent:
                if r.get("user"):
                    lines.append(f"  * Usuario dijo: '{r['user']}' -> Respondiste: '{r.get('jarvis', '')}'")

        return "\n".join(lines)
