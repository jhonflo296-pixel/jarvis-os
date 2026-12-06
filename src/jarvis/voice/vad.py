from __future__ import annotations

import array
import math
import time


def rms_int16(raw: bytes) -> float:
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
    ) -> None:
        self.ambient_floor = base_floor
        self.min_speech_rms = float(min_speech_rms)
        self.barge_in_rms = barge_in_rms
        self.tail_seconds = tail_seconds
        self.barge_in_frames_required = max(1, int(barge_in_frames_required))
        self.hangover_seconds = max(0.0, float(hangover_seconds))
        self.is_speaking = False
        self.last_tts_ts = 0.0
        self.muted = False
        # Telemetría ligera para el indicador de escritorio (0.0 - 1.0)
        self.level = 0.0
        self.last_user_ts = 0.0
        self.last_frame_ts = 0.0
        self._hp_x = 0.0
        self._hp_y = 0.0
        self._barge_streak = 0

    def _apply_hp_agc(self, raw_pcm16: bytes, rms: float) -> bytes:
        gain = min(3.8, max(1.5, 5000.0 / max(rms, 1.0)))
        samples = array.array("h")
        samples.frombytes(raw_pcm16)
        px, py = self._hp_x, self._hp_y
        for i in range(len(samples)):
            x = float(samples[i])
            y = x - px + 0.935 * py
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
        if self.muted or not raw_pcm16:
            self.level = 0.0
            self.last_frame_ts = ts
            return b"\x00" * len(raw_pcm16), False, False

        rms = rms_int16(raw_pcm16)
        self.level = min(1.0, rms / 3200.0)
        self.last_frame_ts = ts

        # Self-voice echo suppression while TTS active or within acoustic tail
        if self.is_speaking or (ts - self.last_tts_ts) < self.tail_seconds:
            if rms < self.barge_in_rms:
                self._barge_streak = 0
                return b"\x00" * len(raw_pcm16), False, False
            self._barge_streak += 1
            if self._barge_streak < self.barge_in_frames_required:
                return b"\x00" * len(raw_pcm16), False, False
            # Sustained user barge-in detected -> stop TTS & clear echo tail immediately
            self._barge_streak = 0
            self.is_speaking = False
            self.last_tts_ts = 0.0
            self.last_user_ts = ts
            return self._apply_hp_agc(raw_pcm16, rms), True, True

        self._barge_streak = 0

        if rms < self.ambient_floor * 1.35:
            self.ambient_floor = max(28.0, min(190.0, self.ambient_floor * 0.94 + rms * 0.06))

        thresh = max(self.min_speech_rms, self.ambient_floor * 1.50)
        if rms >= thresh:
            self.last_user_ts = ts
            return self._apply_hp_agc(raw_pcm16, rms), True, False

        if self.last_user_ts > 0.0 and (ts - self.last_user_ts) <= self.hangover_seconds:
            return self._apply_hp_agc(raw_pcm16, max(rms, self.ambient_floor)), True, False

        return b"\x00" * len(raw_pcm16), False, False
