from __future__ import annotations

import collections
import json
import time
from pathlib import Path
from typing import Any

import numpy as np


def _l2_normalize(vec: np.ndarray) -> list[float]:
    norm = float(np.linalg.norm(vec))
    if norm <= 1e-9 or not np.isfinite(norm):
        return []
    return [float(x) for x in (vec / norm).tolist()]


def extract_voice_embedding(pcm16: bytes, sample_rate: int = 16000) -> list[float]:
    """
    Extracts a lightweight 24-dimensional spectral + pitch vocal embedding from 16-bit mono PCM.
    Includes 18 log-mel frequency bands (80..7200 Hz), spectral centroid, spread, rolloff (85%),
    zero-crossing rate, F0 pitch estimate (70..380 Hz), and voicing peak strength.
    """
    n_samples = len(pcm16) // 2
    if n_samples < 160:
        return []
    wav = np.frombuffer(pcm16[: n_samples * 2], dtype=np.int16).astype(np.float32) / 32768.0
    rms = float(np.sqrt(np.mean(wav * wav)))
    if rms < 0.002 or not np.isfinite(rms):
        return []

    wav = wav - float(np.mean(wav))
    win = np.hanning(n_samples).astype(np.float32)
    spec = np.abs(np.fft.rfft(wav * win))
    freqs = np.fft.rfftfreq(n_samples, d=1.0 / max(8000, int(sample_rate)))
    power = (spec * spec) + 1e-12
    total_power = float(np.sum(power))

    # 18 log-spaced mel-like bands covering 80 Hz -> 7200 Hz
    hi_hz = min(7200.0, float(sample_rate) * 0.45)
    edges = np.geomspace(80.0, max(160.0, hi_hz), 19)
    bands = np.zeros(18, dtype=np.float32)
    for idx in range(18):
        mask = (freqs >= edges[idx]) & (freqs < edges[idx + 1])
        if np.any(mask):
            bands[idx] = float(np.log1p(np.mean(power[mask]) * 1e4))
    bands = bands - float(np.mean(bands))

    # Spectral shape descriptors
    centroid_hz = float(np.sum(freqs * power) / total_power)
    spread_hz = float(np.sqrt(np.sum(((freqs - centroid_hz) ** 2) * power) / total_power))
    cum = np.cumsum(power)
    rolloff_idx = int(np.searchsorted(cum, 0.85 * total_power))
    rolloff_hz = float(freqs[min(rolloff_idx, len(freqs) - 1)])

    # Zero-crossing rate
    signs = wav >= 0
    zcr = float(np.mean(signs[1:] != signs[:-1])) if n_samples > 1 else 0.0

    # Autocorrelation F0 estimate in human speech range (70..380 Hz)
    min_lag = max(1, int(sample_rate / 380.0))
    max_lag = min(n_samples // 2, int(sample_rate / 70.0))
    f0_norm = 0.0
    voicing_strength = 0.0
    if max_lag > min_lag:
        ac_full = np.correlate(wav, wav, mode="full")[n_samples - 1 :]
        denom = float(ac_full[0]) + 1e-9
        seg = ac_full[min_lag : max_lag + 1] / denom
        if seg.size > 0:
            best_rel = int(np.argmax(seg))
            voicing_strength = float(max(0.0, min(1.0, seg[best_rel])))
            best_lag = min_lag + best_rel
            f0_hz = float(sample_rate) / float(max(1, best_lag))
            f0_norm = max(0.0, min(1.0, (f0_hz - 70.0) / 310.0))

    features = np.concatenate(
        [
            bands,
            np.array(
                [
                    min(1.0, centroid_hz / 4000.0) * 2.0,
                    min(1.0, spread_hz / 3000.0) * 1.5,
                    min(1.0, rolloff_hz / 6000.0) * 1.5,
                    zcr * 3.0,
                    f0_norm * 2.5,
                    voicing_strength * 2.0,
                ],
                dtype=np.float32,
            ),
        ]
    )
    return _l2_normalize(features)


def cosine_similarity(a: list[float], b: list[float]) -> float:
    if not a or not b or len(a) != len(b):
        return 0.0
    va = np.asarray(a, dtype=np.float32)
    vb = np.asarray(b, dtype=np.float32)
    denom = float(np.linalg.norm(va) * np.linalg.norm(vb))
    if denom <= 1e-9:
        return 0.0
    return float(np.dot(va, vb) / denom)


class OwnerVoiceBiometricProfile:
    """
    Lightweight local speaker verification protecting JARVIS against crowd speech:
    - Holds recent speech frames only in a RAM ring buffer (never saves raw audio).
    - Persists only the numerical 24-dim normalized spectral+pitch centroid JSON (`owner_voiceprint.json`).
    - When enabled & enrolled, prioritizes the owner's voice and suppresses other speakers.
    """

    def __init__(
        self,
        prefs_path: Path | None = None,
        *,
        threshold: float = 0.66,
        lock_seconds: float = 2.50,
    ) -> None:
        self._prefs_path = Path(prefs_path) if prefs_path is not None else None
        self.threshold = float(threshold)
        self.lock_seconds = float(lock_seconds)
        self.centroid: list[float] = []
        self.samples_count: int = 0
        self.enabled: bool = False
        self.owner_label: str = "Amo"
        self.owner_verified_until: float = 0.0
        self.last_similarity: float = 0.0
        self._recent_frames: collections.deque[bytes] = collections.deque(maxlen=160)
        self._eval_buf = bytearray()
        self._load()

    @property
    def enrolled(self) -> bool:
        return len(self.centroid) == 24

    def _load(self) -> None:
        if self._prefs_path is None or not self._prefs_path.exists():
            return
        try:
            data = json.loads(self._prefs_path.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                return
            vec = data.get("centroid")
            if isinstance(vec, list) and len(vec) == 24:
                self.centroid = [float(x) for x in vec]
                self.samples_count = int(data.get("samples_count") or 0)
                self.enabled = bool(data.get("enabled", True))
                self.threshold = float(data.get("threshold") or self.threshold)
                self.owner_label = str(data.get("owner_label") or "Amo")
        except Exception:
            pass

    def _save(self) -> None:
        if self._prefs_path is None:
            return
        try:
            self._prefs_path.parent.mkdir(parents=True, exist_ok=True)
            payload = {
                "owner_label": self.owner_label,
                "enabled": bool(self.enabled),
                "threshold": round(float(self.threshold), 4),
                "samples_count": int(self.samples_count),
                "centroid": [round(float(x), 6) for x in self.centroid],
                "updated_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
            }
            self._prefs_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        except Exception:
            pass

    def push_speech_frame(self, pcm16: bytes) -> None:
        if pcm16:
            self._recent_frames.append(bytes(pcm16))

    def enroll_from_frames(
        self,
        frames: list[bytes] | None = None,
        *,
        owner_label: str = "Amo",
    ) -> dict[str, Any]:
        src = list(frames) if frames is not None else list(self._recent_frames)
        if not src:
            return {
                "ok": False,
                "enrolled": self.enrolled,
                "error": "No hay suficiente audio reciente; habla 2-3 segundos e intenta nuevamente.",
            }

        # Group short 20ms frames into ~200ms analysis windows (6400 bytes @ 16kHz int16)
        raw_blob = b"".join(src)
        windows: list[bytes] = []
        win_bytes = 6400
        if len(raw_blob) < 3200:
            return {
                "ok": False,
                "enrolled": self.enrolled,
                "error": "Muestra vocal muy corta; habla una frase de 2 segundos para registrar tu voz.",
            }
        step = 3200
        for pos in range(0, max(1, len(raw_blob) - step + 1), step):
            chunk = raw_blob[pos : pos + win_bytes]
            if len(chunk) >= 1600:
                windows.append(chunk)

        embs: list[list[float]] = []
        for w in windows:
            vec = extract_voice_embedding(w)
            if len(vec) == 24:
                embs.append(vec)

        if len(embs) < 2:
            return {
                "ok": False,
                "enrolled": self.enrolled,
                "error": "No se detectaron suficientes segmentos claros de voz para crear tu huella vocal.",
            }

        mean_vec = np.mean(np.asarray(embs, dtype=np.float32), axis=0)
        norm_centroid = _l2_normalize(mean_vec)
        if len(norm_centroid) != 24:
            return {"ok": False, "enrolled": self.enrolled, "error": "Error normalizando vector vocal."}

        self.centroid = norm_centroid
        self.samples_count = len(embs)
        self.owner_label = (owner_label or "Amo").strip()[:40]
        self.enabled = True
        self.owner_verified_until = time.monotonic() + self.lock_seconds
        self.last_similarity = 1.0
        self._save()
        return {
            "ok": True,
            "enrolled": True,
            "enabled": True,
            "windows_used": len(embs),
            "threshold": self.threshold,
            "owner_label": self.owner_label,
        }

    def is_warming_up(self, *, now: float | None = None) -> bool:
        """True while accumulating the initial spectral window before rejecting an utterance onset."""
        if not self.enabled or not self.enrolled:
            return False
        ts = now if now is not None else time.monotonic()
        return len(self._eval_buf) < 3200 and ts > self.owner_verified_until

    def verify_frame(self, pcm16: bytes, *, now: float | None = None) -> tuple[bool, float]:
        if not self.enabled or not self.enrolled:
            return True, 1.0
        ts = now if now is not None else time.monotonic()
        in_lock = ts <= self.owner_verified_until
        if pcm16:
            self._eval_buf.extend(pcm16)
        if len(self._eval_buf) >= 3200:
            window = bytes(self._eval_buf[-6400:])
            emb = extract_voice_embedding(window)
            if len(emb) == 24:
                sim = cosine_similarity(emb, self.centroid)
                self.last_similarity = sim
                eff_threshold = max(0.52, self.threshold - 0.14) if in_lock else self.threshold
                if sim >= eff_threshold:
                    self.owner_verified_until = ts + self.lock_seconds
                    del self._eval_buf[:-3200]
                    return True, sim
            del self._eval_buf[:-3200]

        if in_lock:
            return True, self.last_similarity
        return False, self.last_similarity

    def set_enabled(self, enabled: bool) -> bool:
        self.enabled = bool(enabled)
        self._eval_buf.clear()
        self.owner_verified_until = 0.0
        self._save()
        return self.enabled

    def set_threshold(self, threshold: float) -> float:
        self.threshold = max(0.55, min(0.95, float(threshold)))
        self._save()
        return self.threshold

    def reset(self) -> None:
        self.centroid = []
        self.samples_count = 0
        self.enabled = False
        self.owner_verified_until = 0.0
        self.last_similarity = 0.0
        self._eval_buf.clear()
        self._recent_frames.clear()
        if self._prefs_path is not None and self._prefs_path.exists():
            try:
                self._prefs_path.unlink(missing_ok=True)
            except Exception:
                pass

    def status(self) -> dict[str, Any]:
        return {
            "enrolled": self.enrolled,
            "enabled": bool(self.enabled and self.enrolled),
            "owner_label": self.owner_label,
            "threshold": round(float(self.threshold), 3),
            "samples_count": int(self.samples_count),
            "last_similarity": round(float(self.last_similarity), 3),
        }
