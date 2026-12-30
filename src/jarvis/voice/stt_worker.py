"""Private local PCM recognition worker. No microphone, UI, network, or persistence."""
from __future__ import annotations

import base64
import importlib.util
import json
import os
import re
import sys
import threading
import unicodedata
from collections.abc import Callable
from pathlib import Path
from typing import Any

SPANISH_STT_INITIAL_PROMPT: str = (
    "NOVA, Skydive, Google Chrome, Bloc de notas, Calculadora, "
    "pantalla, escribe, señala, pausa, detente, reanuda, YouTube."
)

_DEFAULT_WHISPER_CANDIDATES: tuple[str, ...] = ("base", "small", "tiny")

_HALLUCINATION_PHRASES: tuple[str, ...] = (
    "gracias por ver",
    "gracias por mirar",
    "gracias por vernos",
    "gracias por acompanarnos",
    "gracias por escucharnos",
    "gracias por tu atencion",
    "gracias por su atencion",
    "gracias por haber visto",
    "gracias por visitar",
    "subtitulos realizados por",
    "subtitulos hechos por",
    "subtitulos por",
    "subtitulado por",
    "traduccion por",
    "comunidad de amara",
    "amara org",
    "thank you for watching",
    "thanks for watching",
    "subtitles by",
    "nos vemos en el proximo video",
    "hasta el proximo video",
    "no olvides suscribirte",
    "activa la campanita",
    "dale like",
    "like and subscribe",
)

_HALLUCINATION_SUBSCRIBE_RE = re.compile(
    r"^(?:por\s+favor\s+|recuerda\s+)?suscrib(?:ete|anse|irte)"
    r"(?:\s+(?:al?\s+(?:mi\s+)?canal|y\s+dale\s+(?:a\s+)?like|para\s+mas\s+videos?))*$",
    flags=re.IGNORECASE,
)

_BRACKETED_NON_SPEECH_RE = re.compile(
    r"^[\s\[\(\<\{\*♪♫\-–—\.\,\!\?\¡\¿:;\"'«»]*"
    r"(?:[\[\(\<\{][^\]\)\>\}]{1,40}[\]\)\>\}]|♪[^♪]{0,40}♪)"
    r"(?:[\s\,\.\!\?\-–—:;]*"
    r"(?:[\[\(\<\{][^\]\)\>\}]{1,40}[\]\)\>\}]|♪[^♪]{0,40}♪))*"
    r"[\s\[\(\<\{\*♪♫\-–—\.\,\!\?\¡\¿:;\"'«»]*$",
    flags=re.IGNORECASE,
)

_FILLER_SYLLABLES: frozenset[str] = frozenset(
    {
        "eh",
        "em",
        "emm",
        "um",
        "umm",
        "uh",
        "uhh",
        "ah",
        "ahh",
        "oh",
        "ohh",
        "hm",
        "hmm",
        "mm",
        "mmm",
        "la",
        "na",
        "da",
        "ta",
        "ba",
        "pa",
        "ma",
        "ka",
        "ga",
        "ra",
        "ha",
        "he",
    }
)


def _fold_stt_text(text: str) -> str:
    nfkd = unicodedata.normalize("NFKD", str(text or ""))
    no_marks = "".join(ch for ch in nfkd if not unicodedata.combining(ch))
    return re.sub(r"\s+", " ", no_marks).strip().lower()


def _recommended_cpu_threads() -> int:
    return min(4, max(2, int(os.cpu_count() or 2)))


def _default_hf_hub_cache_root(cache_root: Path | None = None) -> Path:
    if cache_root is not None:
        return Path(cache_root)
    hf_hub = (
        os.environ.get("HF_HUB_CACHE", "").strip()
        or os.environ.get("HUGGINGFACE_HUB_CACHE", "").strip()
    )
    if hf_hub:
        return Path(hf_hub)
    hf_home = os.environ.get("HF_HOME", "").strip()
    if hf_home:
        return Path(hf_home) / "hub"
    return Path.home() / ".cache" / "huggingface" / "hub"


def _is_whisper_model_cached(model_name: str, hub_root: Path) -> bool:
    clean = str(model_name or "").strip()
    if not clean:
        return False
    try:
        direct = Path(clean)
        if direct.is_dir() and ((direct / "model.bin").is_file() or (direct / "config.json").is_file()):
            return True
    except OSError:
        pass

    roots = [hub_root]
    try:
        if hub_root.name.lower() != "hub" and (hub_root / "hub").is_dir():
            roots.append(hub_root / "hub")
    except OSError:
        pass

    for root in roots:
        repo_dir = root / f"models--Systran--faster-whisper-{clean}"
        try:
            if not repo_dir.is_dir():
                continue
            blobs = repo_dir / "blobs"
            has_incomplete = False
            if blobs.is_dir():
                has_incomplete = any(b.name.endswith(".incomplete") for b in blobs.iterdir())
            snapshots = repo_dir / "snapshots"
            if snapshots.is_dir():
                for snap in snapshots.iterdir():
                    if not snap.is_dir():
                        continue
                    if (snap / "model.bin").is_file():
                        return True
                    if not has_incomplete and (snap / "config.json").is_file():
                        return True
            if (repo_dir / "model.bin").is_file():
                return True
        except OSError:
            continue
    return False


def resolve_best_cached_whisper_model(
    preferred: str | None = None,
    cache_root: Path | None = None,
) -> str:
    """Selects the best locally cached Faster-Whisper model without ever triggering downloads.

    Priority:
    1. Explicit `NOVA_WHISPER_MODEL` environment variable if set.
    2. Explicit `preferred` model if provided and locally cached.
    3. Cached local HuggingFace models in speed+Spanish-accuracy order: `"base"` -> `"small"` -> `"tiny"`.
    4. Safe offline fallback `"tiny"` (`local_files_only=True` stays enforced).
    """
    env_model = os.environ.get("NOVA_WHISPER_MODEL", "").strip()
    if env_model:
        return env_model

    hub_root = _default_hf_hub_cache_root(cache_root)

    pref = str(preferred or "").strip()
    if pref and pref.lower() != "auto" and _is_whisper_model_cached(pref, hub_root):
        return pref

    for candidate in _DEFAULT_WHISPER_CANDIDATES:
        if _is_whisper_model_cached(candidate, hub_root):
            return candidate

    return "tiny"


def _filter_whisper_hallucination(text: str) -> str:
    """Drops classic Whisper silence/noise hallucinations while preserving real voice commands."""
    clean = re.sub(r"\s+", " ", str(text or "")).strip()
    if not clean:
        return ""
    if _BRACKETED_NON_SPEECH_RE.match(clean):
        return ""
    folded = _fold_stt_text(clean)
    words = re.findall(r"[0-9a-z]+", folded)
    if not words:
        return ""
    norm_phrase = " ".join(words)
    for marker in _HALLUCINATION_PHRASES:
        if marker in norm_phrase:
            return ""
    if _HALLUCINATION_SUBSCRIBE_RE.match(norm_phrase):
        return ""
    prompt_norm = " ".join(re.findall(r"[0-9a-z]+", _fold_stt_text(SPANISH_STT_INITIAL_PROMPT)))
    if len(words) >= 5 and norm_phrase in prompt_norm:
        return ""
    if all(w in _FILLER_SYLLABLES for w in words):
        return ""
    if len(words) >= 4 and len(set(words)) == 1:
        return ""
    if len(words) >= 6 and len(words) % 2 == 0:
        pair = (words[0], words[1])
        if all((words[i], words[i + 1]) == pair for i in range(0, len(words), 2)):
            return ""
    if len(words) == 1 and len(words[0]) == 1 and not words[0].isdigit():
        return ""
    return clean


def _build_transcribe_kwargs(*, language: str, duration_s: float) -> dict[str, Any]:
    short = float(duration_s) <= 6.0
    kwargs: dict[str, Any] = {
        "language": None if language == "auto" else language,
        "vad_filter": False,
        "beam_size": 2 if short else 3,
        "best_of": 1,
        "condition_on_previous_text": False,
    }
    if language == "es":
        kwargs["initial_prompt"] = SPANISH_STT_INITIAL_PROMPT
    return kwargs


def should_warmup_local_stt(*, stt: Any = None) -> bool:
    """Returns True only when safe and useful to warm local offline STT in background."""
    if os.environ.get("QT_QPA_PLATFORM", "").strip().lower() == "offscreen":
        return False
    if os.environ.get("NOVA_DISABLE_STT_WARMUP", "").strip().lower() in ("1", "true", "yes"):
        return False
    if stt is not None and hasattr(stt, "is_available"):
        try:
            return bool(stt.is_available())
        except Exception:
            return False
    return importlib.util.find_spec("faster_whisper") is not None


def warmup_stt_async(
    stt: Any,
    *,
    language: str = "es",
    sample_rate: int = 16000,
    on_done: Callable[[bool], None] | None = None,
) -> threading.Thread | None:
    """Starts a non-blocking daemon thread to warm local offline STT in worker RAM.

    Never blocks startup; returns None immediately when `QT_QPA_PLATFORM=offscreen`,
    `faster_whisper` is missing, or `stt` has no `transcribe_pcm16` callable.
    """
    if stt is None or not callable(getattr(stt, "transcribe_pcm16", None)):
        if callable(on_done):
            try:
                on_done(False)
            except Exception:
                pass
        return None
    if not should_warmup_local_stt(stt=stt):
        if callable(on_done):
            try:
                on_done(False)
            except Exception:
                pass
        return None

    sr = max(8000, min(48000, int(sample_rate)))
    lang = str(language or "es")
    if lang not in {"es", "en", "pt", "auto"}:
        lang = "es"

    def _warm() -> None:
        ok = False
        try:
            # 200ms silent PCM16 warms the isolated worker process and model weights in RAM
            # without network access, disk persistence, microphone access, or UI coupling.
            silent = b"\x00" * (sr // 5 * 2)
            stt.transcribe_pcm16(silent, sample_rate=sr, language=lang)
            ok = True
        except Exception:
            ok = False
        if callable(on_done):
            try:
                on_done(ok)
            except Exception:
                pass

    worker = threading.Thread(target=_warm, daemon=True, name="nova-stt-warmup")
    worker.start()
    return worker


def main():
    os.environ["HF_HUB_OFFLINE"] = "1"
    os.environ["TRANSFORMERS_OFFLINE"] = "1"
    cpu_threads = _recommended_cpu_threads()
    os.environ.setdefault("OMP_NUM_THREADS", str(cpu_threads))
    import numpy as np
    from faster_whisper import WhisperModel

    raw_arg = sys.argv[1].strip() if len(sys.argv) >= 2 and sys.argv[1].strip() else None
    name = resolve_best_cached_whisper_model(preferred=raw_arg)
    model = None

    def _ensure_model() -> Any:
        nonlocal model
        if model is None:
            model = WhisperModel(
                name,
                device="cpu",
                compute_type="int8",
                local_files_only=True,
                cpu_threads=cpu_threads,
                num_workers=1,
            )
        return model

    print(json.dumps({"ready": True, "model": name}), flush=True)
    for line in sys.stdin:
        req = None
        try:
            if len(line) > 8_000_000:
                raise ValueError("request too large")
            req = json.loads(line)
            if req.get("warmup") is True:
                _ensure_model()
                print(json.dumps({"id": req.get("id"), "warmed": True, "text": ""}), flush=True)
                continue
            sample_rate = int(req["sample_rate"])
            language = str(req["language"])
            if not 8000 <= sample_rate <= 48000 or language not in {"es", "en", "pt", "auto"}:
                raise ValueError("invalid format")
            pcm = base64.b64decode(req["pcm"], validate=True)
            if not pcm or len(pcm) % 2 or len(pcm) > sample_rate * 2 * 60:
                raise ValueError("invalid audio length")
            active_model = _ensure_model()
            arr = np.frombuffer(pcm, dtype=np.int16).astype(np.float32) / 32768.0
            if not np.any(arr):
                # Pure silence (e.g. background model warm-up): model is now warm in RAM, avoid decoding hallucinations.
                print(json.dumps({"id": req["id"], "text": ""}, ensure_ascii=False), flush=True)
                continue
            if sample_rate != 16000:
                size = max(1, round(len(arr) * 16000 / sample_rate))
                arr = np.interp(
                    np.arange(size, dtype=np.float64) * sample_rate / 16000,
                    np.arange(len(arr), dtype=np.float64),
                    arr,
                ).astype(np.float32)
            duration_s = len(arr) / 16000.0
            segments, _ = active_model.transcribe(
                arr,
                **_build_transcribe_kwargs(language=language, duration_s=duration_s),
            )
            raw_text = " ".join(str(seg.text or "").strip() for seg in segments).strip()
            text = _filter_whisper_hallucination(raw_text)
            print(json.dumps({"id": req["id"], "text": text}, ensure_ascii=False), flush=True)
        except Exception:
            print(
                json.dumps({"id": req.get("id") if isinstance(req, dict) else None, "error": "local_recognition_failed"}),
                flush=True,
            )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
