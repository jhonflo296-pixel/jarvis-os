from __future__ import annotations

import array
import math
import threading
import time
from collections import deque


def rms_int16(raw: bytes) -> float:
    if not raw:
        return 0.0
    n = len(raw) // 2
    if n <= 0:
        return 0.0
    samples = array.array("h")
    samples.frombytes(raw[: n * 2])
    total = sum(s * s for s in samples)
    return math.sqrt(total / n)


class AdaptiveVoiceGate:
    """
    VAD + Echo Suppression + High-pass filter + Barge-in controller:
    - Never stores raw audio unless explicitly permitted (`save_raw_audio=False`).
    - Suppresses speaker bleed while TTS is playing (`is_speaking=True` + tail_s) unless strong barge-in occurs.
    """

    def __init__(
        self,
        *,
        base_floor: float = 65.0,
        min_speech_rms: float = 95.0,
        barge_in_rms: float = 1350.0,
        tail_seconds: float = 0.25,
        barge_in_frames_required: int = 1,
        hangover_seconds: float = 0.30,
        echo_coupling: float = 0.07,
        max_echo_barge_in_rms: float | None = None,
    ) -> None:
        self.ambient_floor = base_floor
        self.min_speech_rms = float(min_speech_rms)
        self.barge_in_rms = barge_in_rms
        self.tail_seconds = tail_seconds
        self.barge_in_frames_required = max(1, int(barge_in_frames_required))
        self.hangover_seconds = max(0.0, float(hangover_seconds))
        self.echo_coupling = max(0.0, float(echo_coupling))
        self.max_echo_barge_in_rms = float(max_echo_barge_in_rms) if max_echo_barge_in_rms is not None else None
        self.is_speaking = False
        self.last_tts_ts = 0.0
        self.muted = False
        # Telemetría ligera para el indicador de escritorio y lip-sync del holograma (0.0 - 1.0)
        self.level = 0.0
        self.output_level = 0.0
        self.last_user_ts = 0.0
        self.last_frame_ts = 0.0
        self._hp_x = 0.0
        self._hp_y = 0.0
        self._barge_streak = 0
        self._echo_ref_rms = 0.0
        self._echo_ref_ts = 0.0
        self._non_vocal_rejected = 0
        self._barge_in_count = 0
        self._echo_suppressed_frames = 0
        self._preroll_lock = threading.Lock()
        self._preroll: deque[bytes] = deque(maxlen=18)  # 360 ms @ 20 ms frames (RAM-only, never persisted)
        self._speech_active = False

    def feed_playback_reference(self, pcm16: bytes, *, now: float | None = None) -> None:
        """Feeds recent loudspeaker playback audio so AEC/echo suppression scales with real output volume."""
        if not pcm16:
            return
        ts = now if now is not None else time.monotonic()
        ref_rms = rms_int16(pcm16)
        new_out_lvl = min(1.0, ref_rms / 3800.0)
        self.output_level = max(new_out_lvl, self.output_level * 0.55)
        if self._echo_ref_ts <= 0.0 or (ts - self._echo_ref_ts) >= 0.35 or ref_rms > self._echo_ref_rms:
            # Fast attack on playback onset / louder speaker peaks; slower decay on tails
            self._echo_ref_rms = ref_rms
        else:
            self._echo_ref_rms = (self._echo_ref_rms * 0.65) + (ref_rms * 0.35)
        self._echo_ref_ts = ts

    @staticmethod
    def _signal_stats(raw_pcm16: bytes) -> tuple[float, float]:
        """Returns `(crest_factor, zero_crossing_rate)` for impulsive non-vocal noise rejection."""
        n = len(raw_pcm16) // 2
        if n <= 1:
            return 1.0, 0.0
        samples = array.array("h")
        samples.frombytes(raw_pcm16[: n * 2])
        peak = 0
        crossings = 0
        prev = samples[0]
        sq_sum = 0.0
        for s in samples:
            a = -s if s < 0 else s
            if a > peak:
                peak = a
            sq_sum += s * s
            if (prev < 0 <= s) or (prev >= 0 > s):
                crossings += 1
            prev = s
        rms = math.sqrt(sq_sum / n)
        crest = float(peak) / max(rms, 1.0)
        zcr = float(crossings) / float(n - 1)
        return crest, zcr

    def telemetry(self) -> dict[str, float | int | bool]:
        with self._preroll_lock:
            preroll_n = len(self._preroll)
        return {
            "ambient_floor_rms": round(self.ambient_floor, 2),
            "echo_ref_rms": round(self._echo_ref_rms, 2),
            "barge_in_rms": float(self.barge_in_rms),
            "echo_coupling": float(self.echo_coupling),
            "non_vocal_rejected": self._non_vocal_rejected,
            "barge_in_count": self._barge_in_count,
            "echo_suppressed_frames": self._echo_suppressed_frames,
            "preroll_frames_buffered": preroll_n,
            "is_speaking": self.is_speaking,
            "output_level": round(self.output_level, 3),
            "muted": self.muted,
        }

    def reset(self) -> None:
        """Cleanly resets transient VAD filter/streak state without clearing cumulative counters."""
        self._hp_x = 0.0
        self._hp_y = 0.0
        self._barge_streak = 0
        self._speech_active = False
        self.level = 0.0
        with self._preroll_lock:
            self._preroll.clear()

    def drain_preroll(self) -> list[bytes]:
        """Returns buffered pre-onset PCM frames so the very first word on barge-in/onset is preserved."""
        with self._preroll_lock:
            frames = list(self._preroll)
            self._preroll.clear()
        return frames

    def _append_preroll(self, frame: bytes) -> None:
        with self._preroll_lock:
            self._preroll.append(frame)

    def _clear_preroll(self) -> None:
        with self._preroll_lock:
            self._preroll.clear()

    def _apply_hp_agc(self, raw_pcm16: bytes, rms: float) -> bytes:
        n = len(raw_pcm16) // 2
        if n <= 0:
            return b""
        safe_rms = rms if math.isfinite(rms) and rms > 0.0 else 1.0
        max_gain = 2.6 if self.ambient_floor > 110.0 else 4.2
        base_gain = min(max_gain, max(1.35, 4800.0 / max(safe_rms, 1.0)))
        snr_scale = 1.0
        if safe_rms < (self.ambient_floor * 1.65):
            snr_scale = max(0.68, min(1.0, (safe_rms - self.ambient_floor * 0.70) / max(self.min_speech_rms, 1.0)))
        gain = base_gain * snr_scale
        samples = array.array("h")
        samples.frombytes(raw_pcm16[: n * 2])
        px = self._hp_x if math.isfinite(self._hp_x) else 0.0
        py = self._hp_y if math.isfinite(self._hp_y) else 0.0
        for i in range(len(samples)):
            x = float(samples[i])
            y = x - px + 0.945 * py
            px, py = x, y
            v = int(y * gain)
            samples[i] = 32767 if v > 32767 else (-32768 if v < -32768 else v)
        self._hp_x, self._hp_y = px, py
        return samples.tobytes()

    def process_frame(self, raw_pcm16: bytes, *, now: float | None = None) -> tuple[bytes, bool, bool]:
        """
        Returns `(filtered_pcm, speech_detected, barge_in_triggered)`.
        """
        ts = now if now is not None else time.monotonic()
        if self.muted or not raw_pcm16 or len(raw_pcm16) < 2:
            self.level = 0.0
            self.last_frame_ts = ts
            self._clear_preroll()
            self._speech_active = False
            return b"\x00" * (len(raw_pcm16) if raw_pcm16 else 0), False, False

        rms = rms_int16(raw_pcm16)
        self.level = min(1.0, rms / 3200.0)
        self.last_frame_ts = ts

        # Self-voice echo suppression while TTS active or within acoustic tail
        if self.is_speaking or (ts - self.last_tts_ts) < self.tail_seconds:
            effective_barge_in = self.barge_in_rms
            if self._echo_ref_ts > 0.0 and (ts - self._echo_ref_ts) < 0.35:
                echo_est = self._echo_ref_rms * self.echo_coupling
                if self.max_echo_barge_in_rms is not None:
                    echo_est = min(echo_est, self.max_echo_barge_in_rms)
                effective_barge_in = max(effective_barge_in, echo_est)

            crest, zcr = self._signal_stats(raw_pcm16)
            if rms >= self.min_speech_rms and ((crest > 5.0 and zcr > 0.28) or crest > 6.5 or zcr > 0.40):
                # Reject coughs, desk knocks, and sharp impulsive transients during JARVIS speech
                self._barge_streak = 0
                self._non_vocal_rejected += 1
                self._clear_preroll()
                return b"\x00" * len(raw_pcm16), False, False

            if rms < effective_barge_in:
                self._barge_streak = 0
                self._echo_suppressed_frames += 1
                return b"\x00" * len(raw_pcm16), False, False
            self._barge_streak += 1
            filtered_candidate = self._apply_hp_agc(raw_pcm16, rms)
            if self._barge_streak < self.barge_in_frames_required:
                self._append_preroll(filtered_candidate)
                return b"\x00" * len(raw_pcm16), False, False
            # Sustained user barge-in detected -> stop TTS & clear echo tail immediately
            self._barge_streak = 0
            self._barge_in_count += 1
            self.is_speaking = False
            self.last_tts_ts = 0.0
            self.last_user_ts = ts
            self._speech_active = True
            return filtered_candidate, True, True

        self._barge_streak = 0

        crest, zcr = self._signal_stats(raw_pcm16)
        if not self._speech_active and rms >= self.min_speech_rms and ((crest > 7.5 and zcr > 0.38) or crest > 8.8) and rms < 2200.0:
            self._non_vocal_rejected += 1
            return b"\x00" * len(raw_pcm16), False, False

        if rms < self.ambient_floor * 1.35:
            self.ambient_floor = max(22.0, min(170.0, self.ambient_floor * 0.94 + rms * 0.06))

        thresh = max(self.min_speech_rms, self.ambient_floor * 1.25)
        if rms >= thresh:
            self.last_user_ts = ts
            self._speech_active = True
            return self._apply_hp_agc(raw_pcm16, rms), True, False

        if self.last_user_ts > 0.0 and (ts - self.last_user_ts) <= self.hangover_seconds:
            return self._apply_hp_agc(raw_pcm16, max(rms, self.ambient_floor)), True, False

        self._speech_active = False
        if rms >= max(18.0, self.ambient_floor * 0.85):
            self._append_preroll(self._apply_hp_agc(raw_pcm16, max(rms, self.ambient_floor)))
        return b"\x00" * len(raw_pcm16), False, False
