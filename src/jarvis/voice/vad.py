from __future__ import annotations

import array
import math
import threading
import time
from collections import deque
from typing import Any

try:
    import numpy as np
except Exception:  # pragma: no cover - optional fallback when numpy is unavailable
    np = None  # type: ignore[assignment]

_SCIPY_UNLOADED = object()
scipy_signal: Any = _SCIPY_UNLOADED
_SCIPY_LOAD_LOCK = threading.Lock()


def _get_scipy_signal() -> Any:
    global scipy_signal
    if scipy_signal is _SCIPY_UNLOADED:
        with _SCIPY_LOAD_LOCK:
            if scipy_signal is _SCIPY_UNLOADED:
                try:
                    from scipy import signal as _sig

                    scipy_signal = _sig
                except Exception:  # pragma: no cover - optional fallback
                    scipy_signal = None
    return scipy_signal

_STFT_WIN = 320  # 20 ms @ 16 kHz
_STFT_HOP = 160  # 10 ms hop (50% overlap -> exact COLA with periodic sqrt-Hann)
_STFT_NFFT = 512  # radix-2 zero-padded FFT (31.25 Hz bins, zero circular wrap-around)
_MIN_RING_LEN = 24  # 240 ms minimum-statistics floor window
_HP1_POLE = 0.945
_HP2_CUTOFF_HZ = 85.0


def _butter2_highpass_coeffs(
    cutoff_hz: float,
    sample_rate: int,
) -> tuple[tuple[float, float, float], tuple[float, float, float]]:
    """Closed-form 2nd-order Butterworth high-pass biquad via bilinear transform (no scipy required)."""
    sr = max(8000.0, float(sample_rate))
    fc = max(20.0, min(float(cutoff_hz), sr * 0.45))
    wc = math.tan(math.pi * fc / sr)
    k2 = wc * wc
    s2 = math.sqrt(2.0) * wc
    norm = 1.0 / (1.0 + s2 + k2)
    b = (norm, -2.0 * norm, norm)
    a = (1.0, 2.0 * (k2 - 1.0) * norm, (1.0 - s2 + k2) * norm)
    return b, a


def _build_vocal_passband_mask(n_fft: int, sample_rate: int) -> Any:
    """
    Gentle 80 Hz - 7400 Hz vocal passband shaping mask:
    - Strongly attenuates DC, sub-bass rumble, and 50/60 Hz AC hum (< 80 Hz).
    - Leaves 105 Hz - 7400 Hz completely transparent (1.0).
    - Uses a mild 0.86 taper at 7400 - 8000 Hz so Spanish sibilants (/s/, /ch/, /f/) and
      Nyquist test energy stay intact without harsh ultrasonic hiss.
    """
    n_bins = n_fft // 2 + 1
    sr = max(8000.0, float(sample_rate))
    bin_hz = sr / float(n_fft)
    vals = [1.0] * n_bins
    for k in range(n_bins):
        f = k * bin_hz
        if f < 45.0:
            vals[k] = 0.02
        elif f < 80.0:
            ratio = (f - 45.0) / 35.0
            vals[k] = 0.02 + 0.16 * (ratio * ratio)
        elif f < 105.0:
            t_r = (f - 80.0) / 25.0
            vals[k] = 0.18 + 0.82 * (0.5 - 0.5 * math.cos(math.pi * t_r))
        elif f > 7400.0 and sr >= 15000.0:
            span = max(sr * 0.5 - 7400.0, 1.0)
            t_r = min(1.0, (f - 7400.0) / span)
            vals[k] = 1.0 - 0.14 * t_r
    if np is not None:
        return np.asarray(vals, dtype=np.float32)
    return vals


def rms_int16(raw: bytes) -> float:
    if not raw:
        return 0.0
    n = len(raw) // 2
    if n <= 0:
        return 0.0
    if np is not None:
        arr = np.frombuffer(raw, dtype="<i2", count=n).astype(np.float64)
        val = float(np.sqrt(np.mean(arr * arr)))
        return val if math.isfinite(val) else 0.0
    samples = array.array("h")
    samples.frombytes(raw[: n * 2])
    total = sum(s * s for s in samples)
    return math.sqrt(total / n)


class AdaptiveVoiceGate:
    """
    VAD + Real-Time Spectral Wiener/Ephraim-Malah Noise Suppressor + Echo Suppression +
    Vocal High-Pass/Passband + Barge-in controller:
    - Never stores raw audio unless explicitly permitted (`save_raw_audio=False`).
    - Attenuates stationary fan/AC hum/room/broadband background noise before audio reaches Live STT.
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
        noise_suppression: bool = True,
        noise_suppression_strength: float = 0.78,
        sample_rate: int = 16000,
    ) -> None:
        self._base_floor = float(base_floor)
        self.ambient_floor = float(base_floor)
        self.min_speech_rms = float(min_speech_rms)
        self.barge_in_rms = barge_in_rms
        self.tail_seconds = tail_seconds
        self.barge_in_frames_required = max(1, int(barge_in_frames_required))
        self.hangover_seconds = max(0.0, float(hangover_seconds))
        self.echo_coupling = max(0.0, float(echo_coupling))
        self.max_echo_barge_in_rms = float(max_echo_barge_in_rms) if max_echo_barge_in_rms is not None else None
        self.sample_rate = max(8000, int(sample_rate))

        strength = float(noise_suppression_strength)
        if not math.isfinite(strength):
            strength = 0.78
        self.noise_suppression_enabled = bool(noise_suppression)
        self.noise_suppression_strength = max(0.0, min(1.0, strength))

        self.is_speaking = False
        self.last_tts_ts = 0.0
        self.mic_muted: bool = False
        self.speaker_muted: bool = False
        # Telemetría ligera para el indicador de escritorio y lip-sync del holograma (0.0 - 1.0)
        self.level = 0.0
        self.output_level = 0.0
        self.last_user_ts = 0.0
        self.last_frame_ts = 0.0
        self._hp_x = 0.0
        self._hp_y = 0.0
        self._hp2_z1 = 0.0
        self._hp2_z2 = 0.0
        self._hp2_zi: Any = None
        self._b_hp2, self._a_hp2 = _butter2_highpass_coeffs(_HP2_CUTOFF_HZ, self.sample_rate)

        self._barge_streak = 0
        self._echo_ref_rms = 0.0
        self._echo_ref_ts = 0.0
        self._non_vocal_rejected = 0
        self._barge_in_count = 0
        self._echo_suppressed_frames = 0
        self._noise_suppressed_frames = 0
        self._noise_reduction_db = 0.0
        self._ns_adapt_frames = 0
        self._quiet_hangover_frames = 0
        self._fast_endpoint_closures = 0

        # Spectral Wiener / Ephraim-Malah state (lazily initialized on first frame, cleared by reset())
        self._noise_psd: Any = None
        self._smooth_psd: Any = None
        self._min_psd_ring: Any = None
        self._min_psd_idx = 0
        self._prev_gain: Any = None
        self._prev_post_snr: Any = None
        self._ola_in: Any = None
        self._ola_tail: Any = None
        self._py_noise_power = 0.0
        self._py_prev_gain = 1.0

        # Precomputed STFT window, passband mask, frequency bin slices, and oversubtraction profile
        self._n_bins = _STFT_NFFT // 2 + 1
        bin_hz = float(self.sample_rate) / float(_STFT_NFFT)
        self._hum_end_bin = max(1, min(self._n_bins, int(round(90.0 / bin_hz))))
        v_start = max(self._hum_end_bin, int(round(125.0 / bin_hz)))
        v_end = max(v_start + 4, min(self._n_bins - 1, int(round(3800.0 / bin_hz))))
        self._vocal_slice = slice(v_start, v_end)
        self._sibilant_slice = slice(v_end, self._n_bins)
        self._sib_protect_bin = max(v_start, min(self._n_bins - 1, int(round(3500.0 / bin_hz))))
        span = max(4, v_end - v_start)
        step = max(2, span // 4)
        self._subband_slices: tuple[tuple[int, int], ...] = (
            (v_start, min(v_end, v_start + step)),
            (min(v_end, v_start + step), min(v_end, v_start + 2 * step)),
            (min(v_end, v_start + 2 * step), min(v_end, v_start + 3 * step)),
            (min(v_end, v_start + 3 * step), v_end),
        )
        self._window: Any = (
            np.sin(math.pi * np.arange(_STFT_WIN, dtype=np.float32) / float(_STFT_WIN))
            if np is not None
            else None
        )
        self._window_energy = (
            float(np.sum(self._window * self._window)) if self._window is not None else float(_STFT_WIN) * 0.5
        )
        self._passband_mask: Any = _build_vocal_passband_mask(_STFT_NFFT, self.sample_rate)
        self._oversub_vec: Any = None
        self._refresh_oversub_vec()

        self._preroll_lock = threading.Lock()
        self._preroll: deque[bytes] = deque(maxlen=18)  # 360 ms @ 20 ms frames (RAM-only, never persisted)
        self._speech_active = False

    @property
    def muted(self) -> bool:
        """Backward-compatible microphone mute property (decoupled from `speaker_muted`)."""
        return bool(self.mic_muted)

    @muted.setter
    def muted(self, value: bool) -> None:
        self.mic_muted = bool(value)

    def _refresh_oversub_vec(self) -> None:
        if np is None:
            self._oversub_vec = None
            return
        strength = self.noise_suppression_strength
        vec = np.full(self._n_bins, 1.0 + 0.55 * strength, dtype=np.float32)
        # Keep Spanish sibilants (/s/, /ch/, /f/) crisp with gentle high-band over-subtraction
        vec[self._sib_protect_bin :] = 1.0 + 0.15 * strength
        self._oversub_vec = vec

    def set_noise_suppression(self, enabled: bool, strength: float | None = None) -> None:
        """Enables/disables real-time spectral noise suppression and optionally updates strength [0.0, 1.0]."""
        was_enabled = self.noise_suppression_enabled
        self.noise_suppression_enabled = bool(enabled)
        if strength is not None:
            try:
                val = float(strength)
                if math.isfinite(val):
                    self.noise_suppression_strength = max(0.0, min(1.0, val))
                    self._refresh_oversub_vec()
            except (TypeError, ValueError):
                pass
        if self.noise_suppression_enabled and not was_enabled:
            self._ola_in = None
            self._ola_tail = None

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
        if np is not None:
            arr = np.frombuffer(raw_pcm16, dtype="<i2", count=n).astype(np.float64)
            peak = float(np.max(np.abs(arr)))
            rms = float(np.sqrt(np.mean(arr * arr)))
            neg = arr < 0.0
            crossings = int(np.count_nonzero(neg[:-1] != neg[1:]))
            crest = peak / max(rms, 1.0)
            zcr = float(crossings) / float(n - 1)
            return crest, zcr
        samples = array.array("h")
        samples.frombytes(raw_pcm16[: n * 2])
        peak_i = 0
        crossings = 0
        prev = samples[0]
        sq_sum = 0.0
        for s in samples:
            a = -s if s < 0 else s
            if a > peak_i:
                peak_i = a
            sq_sum += s * s
            if (prev < 0 <= s) or (prev >= 0 > s):
                crossings += 1
            prev = s
        rms = math.sqrt(sq_sum / n)
        crest = float(peak_i) / max(rms, 1.0)
        zcr = float(crossings) / float(n - 1)
        return crest, zcr

    def telemetry(self) -> dict[str, float | int | bool]:
        with self._preroll_lock:
            preroll_n = len(self._preroll)
        nr_db = self._noise_reduction_db if math.isfinite(self._noise_reduction_db) else 0.0
        strength = self.noise_suppression_strength if math.isfinite(self.noise_suppression_strength) else 0.78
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
            "mic_muted": self.mic_muted,
            "speaker_muted": self.speaker_muted,
            "noise_suppression_enabled": self.noise_suppression_enabled,
            "noise_suppression_strength": round(strength, 3),
            "noise_suppressed_frames": self._noise_suppressed_frames,
            "noise_reduction_db": round(nr_db, 2),
            "fast_endpoint_closures": self._fast_endpoint_closures,
        }

    def reset(self) -> None:
        """Cleanly resets transient VAD and spectral noise suppressor state without clearing cumulative counters."""
        self._hp_x = 0.0
        self._hp_y = 0.0
        self._hp2_z1 = 0.0
        self._hp2_z2 = 0.0
        self._hp2_zi = None
        self._barge_streak = 0
        self._speech_active = False
        self._quiet_hangover_frames = 0
        self.level = 0.0
        self._noise_psd = None
        self._smooth_psd = None
        self._min_psd_ring = None
        self._min_psd_idx = 0
        self._prev_gain = None
        self._prev_post_snr = None
        self._ola_in = None
        self._ola_tail = None
        self._ns_adapt_frames = 0
        self._noise_reduction_db = 0.0
        self._py_noise_power = 0.0
        self._py_prev_gain = 1.0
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

    def _ensure_spectral_state_np(self) -> None:
        """Initializes or repairs numpy spectral arrays with strict finiteness guarantees."""
        assert np is not None
        base_rms = max(15.0, min(self._base_floor, self.ambient_floor))
        if not math.isfinite(base_rms):
            base_rms = 34.0
        init_psd = float((base_rms * base_rms) * self._window_energy * 0.35)

        if self._noise_psd is None or not isinstance(self._noise_psd, np.ndarray) or self._noise_psd.shape != (self._n_bins,) or not bool(np.all(np.isfinite(self._noise_psd))):
            self._noise_psd = np.full(self._n_bins, init_psd, dtype=np.float32)
            self._smooth_psd = self._noise_psd.copy()
            self._min_psd_ring = np.tile(self._noise_psd, (_MIN_RING_LEN, 1))
            self._min_psd_idx = 0
            self._ns_adapt_frames = 0
        if self._smooth_psd is None or not isinstance(self._smooth_psd, np.ndarray) or not bool(np.all(np.isfinite(self._smooth_psd))):
            self._smooth_psd = self._noise_psd.copy()
        if self._min_psd_ring is None or not isinstance(self._min_psd_ring, np.ndarray) or not bool(np.all(np.isfinite(self._min_psd_ring))):
            self._min_psd_ring = np.tile(self._noise_psd, (_MIN_RING_LEN, 1))
            self._min_psd_idx = 0
        if self._prev_gain is None or not isinstance(self._prev_gain, np.ndarray) or self._prev_gain.shape != (self._n_bins,) or not bool(np.all(np.isfinite(self._prev_gain))):
            self._prev_gain = np.ones(self._n_bins, dtype=np.float32)
        if self._prev_post_snr is None or not isinstance(self._prev_post_snr, np.ndarray) or self._prev_post_snr.shape != (self._n_bins,) or not bool(np.all(np.isfinite(self._prev_post_snr))):
            self._prev_post_snr = np.ones(self._n_bins, dtype=np.float32)
        if self._ola_in is None or not isinstance(self._ola_in, np.ndarray) or self._ola_in.shape != (_STFT_HOP,) or not bool(np.all(np.isfinite(self._ola_in))):
            self._ola_in = np.zeros(_STFT_HOP, dtype=np.float32)
        if self._ola_tail is None or not isinstance(self._ola_tail, np.ndarray) or self._ola_tail.shape != (_STFT_HOP,) or not bool(np.all(np.isfinite(self._ola_tail))):
            self._ola_tail = np.zeros(_STFT_HOP, dtype=np.float32)
        if self._oversub_vec is None:
            self._refresh_oversub_vec()

    def _apply_vocal_hpf_np(self, x_f64: Any) -> Any:
        """Applies existing 1st-order HPF (updating `_hp_x`, `_hp_y`) + 85 Hz Butterworth vocal cleanup."""
        assert np is not None
        px = self._hp_x if math.isfinite(self._hp_x) else 0.0
        py = self._hp_y if math.isfinite(self._hp_y) else 0.0
        if not math.isfinite(self._hp2_z1):
            self._hp2_z1 = 0.0
        if not math.isfinite(self._hp2_z2):
            self._hp2_z2 = 0.0

        sig = _get_scipy_signal()
        if sig is not None:
            z1 = np.array([_HP1_POLE * py - px], dtype=np.float64)
            hp1, _ = sig.lfilter((1.0, -1.0), (1.0, -_HP1_POLE), x_f64, zi=z1)
            self._hp_x = float(x_f64[-1]) if len(x_f64) > 0 else 0.0
            self._hp_y = float(hp1[-1]) if len(hp1) > 0 else 0.0
            if not math.isfinite(self._hp_x):
                self._hp_x = 0.0
            if not math.isfinite(self._hp_y):
                self._hp_y = 0.0

            if self._hp2_zi is None or not bool(np.all(np.isfinite(self._hp2_zi))):
                self._hp2_zi = np.array([self._hp2_z1, self._hp2_z2], dtype=np.float64)
            hp2, zi_next = sig.lfilter(self._b_hp2, self._a_hp2, hp1, zi=self._hp2_zi)
            if bool(np.all(np.isfinite(zi_next))):
                self._hp2_zi = zi_next
                self._hp2_z1 = float(zi_next[0])
                self._hp2_z2 = float(zi_next[1])
            else:
                self._hp2_zi = np.zeros(2, dtype=np.float64)
                self._hp2_z1 = 0.0
                self._hp2_z2 = 0.0
            out = hp2.astype(np.float32)
            if not bool(np.all(np.isfinite(out))):
                out = np.nan_to_num(out, nan=0.0, posinf=0.0, neginf=0.0)
            return out

        # Pure-Python/NumPy biquad fallback when scipy is unavailable
        b0, b1, b2 = self._b_hp2
        _, a1, a2 = self._a_hp2
        z1_f = self._hp2_z1
        z2_f = self._hp2_z2
        out_list = [0.0] * len(x_f64)
        for i, xv in enumerate(x_f64.tolist()):
            y1 = xv - px + _HP1_POLE * py
            px, py = xv, y1
            y2 = b0 * y1 + z1_f
            z1_f = b1 * y1 - a1 * y2 + z2_f
            z2_f = b2 * y1 - a2 * y2
            out_list[i] = y2
        self._hp_x = px if math.isfinite(px) else 0.0
        self._hp_y = py if math.isfinite(py) else 0.0
        self._hp2_z1 = z1_f if math.isfinite(z1_f) else 0.0
        self._hp2_z2 = z2_f if math.isfinite(z2_f) else 0.0
        return np.asarray(out_list, dtype=np.float32)

    def _compute_wiener_gain_np(
        self,
        mag2: Any,
        *,
        update_noise: bool,
    ) -> tuple[Any, float, bool]:
        """Computes per-bin Ephraim-Malah / Wiener gain, vocal-band SNR (dB), and broadband-noise flag."""
        assert np is not None
        strength = self.noise_suppression_strength
        xi_h1 = 12.0
        min_gain_speech = max(0.14, 1.0 - 0.88 * strength)
        min_gain_noise = max(0.08, min_gain_speech * 0.62)

        # Energy-weighted subband spectral flatness (flattens 1/f pink tilt & catches low-passed fan noise)
        num = 0.0
        den = 1e-10
        for a_idx, b_idx in self._subband_slices:
            if b_idx <= a_idx:
                continue
            sb = mag2[a_idx:b_idx]
            e_sb = float(np.sum(sb))
            m_sb = e_sb / float(b_idx - a_idx)
            if m_sb > 1e-8:
                sfm_sb = float(np.exp(np.mean(np.log(sb))) / m_sb)
                num += e_sb * sfm_sb
                den += e_sb
        ew_sfm = num / den

        v_energy = float(np.sum(mag2[self._vocal_slice]))
        s_energy = float(np.sum(mag2[self._sibilant_slice]))
        sib_ratio = s_energy / (v_energy + s_energy + 1e-10)
        is_bb_noise = (ew_sfm >= 0.45) and (sib_ratio < 0.72)

        noise_psd = self._noise_psd
        post_snr = mag2 / (noise_psd + 1e-10)
        glrt = np.minimum(post_snr * (xi_h1 / (1.0 + xi_h1)), 28.0)
        spp = 1.0 / (1.0 + (1.0 + xi_h1) * np.exp(-glrt))

        if update_noise:
            self._smooth_psd = 0.75 * self._smooth_psd + 0.25 * mag2
            self._min_psd_ring[self._min_psd_idx] = self._smooth_psd
            self._min_psd_idx = (self._min_psd_idx + 1) % _MIN_RING_LEN

            if is_bb_noise:
                # Rapid adaptation to stationary white/pink/fan/room noise
                alpha_up = 0.28 if self._ns_adapt_frames < 12 else 0.16
                noise_psd = (1.0 - alpha_up) * noise_psd + alpha_up * mag2
            else:
                # Speech-presence-probability gated update: freezes on speech harmonics
                alpha_bin = 0.03 * np.square(1.0 - spp)
                alpha_bin = np.where(mag2 < noise_psd, np.maximum(alpha_bin, 0.08), alpha_bin)
                noise_psd = (1.0 - alpha_bin) * noise_psd + alpha_bin * mag2

                # Running minimum-statistics floor catches narrowband stationary drones while idle
                # without ever eroding tonal/harmonic speech (even when denoise_frame() is called directly)
                if (not self._speech_active) and (ew_sfm >= 0.36) and self._ns_adapt_frames >= _MIN_RING_LEN // 2:
                    min_floor = np.min(self._min_psd_ring, axis=0) * 1.35
                    min_alpha = 0.08 * (1.0 - 0.85 * spp)
                    # Allow faster drone tracking on sub-160 Hz AC/fan motor fundamentals
                    low_drone_end = min(self._n_bins, max(self._hum_end_bin + 2, 6))
                    min_alpha[:low_drone_end] = 0.08
                    noise_psd = np.where(
                        min_floor > noise_psd,
                        (1.0 - min_alpha) * noise_psd + min_alpha * min_floor,
                        noise_psd,
                    )

            # Sub-vocal AC hum / rumble bins (< 90 Hz) always adapt freely
            hum_end = self._hum_end_bin
            noise_psd[:hum_end] = 0.75 * noise_psd[:hum_end] + 0.25 * mag2[:hum_end]
            noise_psd = np.maximum(noise_psd, 1e-6).astype(np.float32)
            self._noise_psd = noise_psd

            # Refresh a-posteriori SNR & SPP after noise estimate update
            post_snr = mag2 / (noise_psd + 1e-10)
            glrt = np.minimum(post_snr * (xi_h1 / (1.0 + xi_h1)), 28.0)
            spp = 1.0 / (1.0 + (1.0 + xi_h1) * np.exp(-glrt))

        # Decision-directed a-priori SNR (Ephraim & Malah) + soft Wiener gain
        inst_snr = np.maximum(post_snr - self._oversub_vec, 0.0)
        xi = 0.90 * (self._prev_gain * self._prev_gain) * self._prev_post_snr + 0.10 * inst_snr
        xi = np.maximum(xi, 1e-6)
        wiener = xi / (xi + 1.0)

        bin_floor = min_gain_noise + (min_gain_speech - min_gain_noise) * spp
        gain_pre = np.clip(wiener, bin_floor, 1.0).astype(np.float32)

        # Mild frequency smoothing across vocal interior bins eliminates musical noise tones
        gain_sm = gain_pre.copy()
        hum_end = self._hum_end_bin
        if self._n_bins - hum_end > 2:
            gain_sm[hum_end:-1] = (
                0.15 * gain_pre[hum_end - 1 : -2]
                + 0.70 * gain_pre[hum_end:-1]
                + 0.15 * gain_pre[hum_end + 1 :]
            )
        gain = (gain_sm * self._passband_mask).astype(np.float32)

        self._prev_gain = gain_pre
        self._prev_post_snr = np.minimum(post_snr, 80.0).astype(np.float32)

        # Vocal + sibilant band SNR estimate (dB)
        v_noise = float(np.sum(noise_psd[self._vocal_slice])) + 1e-10
        s_noise = float(np.sum(noise_psd[self._sibilant_slice])) + 1e-10
        v_snr = v_energy / v_noise
        s_snr = s_energy / s_noise
        v_post = post_snr[self._vocal_slice]
        top_k = min(8, len(v_post))
        top_v = float(np.mean(np.partition(v_post, -top_k)[-top_k:])) if top_k > 0 else 0.0
        eff_snr = max(
            v_snr,
            s_snr if sib_ratio > 0.55 else 0.0,
            (top_v * 0.35) if not is_bb_noise else 0.0,
        )
        vocal_snr_db = 10.0 * math.log10(max(eff_snr, 1e-6))
        return gain, vocal_snr_db, is_bb_noise

    def _run_spectral_suppressor_py(
        self,
        raw_pcm16: bytes,
        *,
        update_noise: bool,
    ) -> tuple[list[float], float, float, bool]:
        """Pure-Python fallback when numpy is not installed: HPF + 85Hz Butterworth + adaptive Wiener gate."""
        n = len(raw_pcm16) // 2
        if n <= 0:
            return [], 0.0, 0.0, False
        samples = array.array("h")
        samples.frombytes(raw_pcm16[: n * 2])

        px = self._hp_x if math.isfinite(self._hp_x) else 0.0
        py = self._hp_y if math.isfinite(self._hp_y) else 0.0
        z1 = self._hp2_z1 if math.isfinite(self._hp2_z1) else 0.0
        z2 = self._hp2_z2 if math.isfinite(self._hp2_z2) else 0.0
        b0, b1, b2 = self._b_hp2
        _, a1, a2 = self._a_hp2

        in_sq = 0.0
        hp_sq = 0.0
        hp_out = [0.0] * n
        for i in range(n):
            xv = float(samples[i])
            in_sq += xv * xv
            y1 = xv - px + _HP1_POLE * py
            px, py = xv, y1
            y2 = b0 * y1 + z1
            z1 = b1 * y1 - a1 * y2 + z2
            z2 = b2 * y1 - a2 * y2
            hp_out[i] = y2
            hp_sq += y2 * y2
        self._hp_x = px if math.isfinite(px) else 0.0
        self._hp_y = py if math.isfinite(py) else 0.0
        self._hp2_z1 = z1 if math.isfinite(z1) else 0.0
        self._hp2_z2 = z2 if math.isfinite(z2) else 0.0

        in_rms = math.sqrt(in_sq / n)
        frame_p = hp_sq / n
        if self._py_noise_power <= 0.0 or not math.isfinite(self._py_noise_power):
            base = max(15.0, min(self._base_floor, self.ambient_floor))
            self._py_noise_power = (base * base) * 0.5
        if update_noise and (frame_p <= self._py_noise_power * 2.2 or not self._speech_active):
            alpha = 0.16 if frame_p < self._py_noise_power * 2.2 else 0.04
            self._py_noise_power = (1.0 - alpha) * self._py_noise_power + alpha * frame_p
        post_snr = frame_p / max(self._py_noise_power, 1e-6)
        min_gain = max(0.08, (1.0 - 0.88 * self.noise_suppression_strength) * 0.70)
        xi = 0.90 * (self._py_prev_gain * self._py_prev_gain) * max(post_snr, 1e-4) + 0.10 * max(post_snr - 1.3, 0.0)
        gain = max(min_gain, min(1.0, xi / (xi + 1.0)))
        self._py_prev_gain = gain
        self._noise_psd = [self._py_noise_power]
        self._prev_gain = [gain]

        denoised = [v * gain for v in hp_out]
        out_rms = math.sqrt(sum(v * v for v in denoised) / n)
        if in_rms > 1.0:
            inst_db = max(0.0, min(40.0, 20.0 * math.log10(in_rms / max(out_rms, 1e-3))))
            self._noise_reduction_db = (
                inst_db if self._ns_adapt_frames == 0 else (0.85 * self._noise_reduction_db + 0.15 * inst_db)
            )
        self._ns_adapt_frames += 1
        self._noise_suppressed_frames += 1
        vocal_snr_db = 10.0 * math.log10(max(post_snr, 1e-6))
        return denoised, out_rms, vocal_snr_db, False

    def _run_spectral_suppressor(
        self,
        raw_pcm16: bytes,
        *,
        update_noise: bool = True,
    ) -> tuple[Any, float, float, bool]:
        """
        Runs vocal HPF + real-time STFT Wiener/Ephraim-Malah noise suppression.
        Returns `(denoised_samples_float, denoised_rms, vocal_snr_db, is_broadband_noise)`.
        """
        n = len(raw_pcm16) // 2
        if n <= 0:
            return (np.zeros(0, dtype=np.float32) if np is not None else []), 0.0, 0.0, False
        if np is None:
            return self._run_spectral_suppressor_py(raw_pcm16, update_noise=update_noise)

        self._ensure_spectral_state_np()
        x_f64 = np.frombuffer(raw_pcm16, dtype="<i2", count=n).astype(np.float64)
        in_rms = float(np.sqrt(np.mean(x_f64 * x_f64)))
        hp = self._apply_vocal_hpf_np(x_f64)

        if n >= _STFT_WIN and (n % _STFT_HOP == 0):
            # Standard streaming 50%-overlap-add STFT (20 ms window, 10 ms hop -> exact COLA)
            out = np.empty(n, dtype=np.float32)
            n_hops = n // _STFT_HOP
            snr_sum = 0.0
            bb_votes = 0
            win = self._window
            for h_idx in range(n_hops):
                cur = hp[h_idx * _STFT_HOP : (h_idx + 1) * _STFT_HOP]
                blk = np.concatenate((self._ola_in, cur))
                self._ola_in = cur
                spec = np.fft.rfft(blk * win, n=_STFT_NFFT)
                mag2 = (spec.real * spec.real + spec.imag * spec.imag).astype(np.float32) + 1e-10
                gain, hop_snr_db, hop_bb = self._compute_wiener_gain_np(mag2, update_noise=update_noise)
                snr_sum += hop_snr_db
                if hop_bb:
                    bb_votes += 1
                y_win = np.fft.irfft(spec * gain, n=_STFT_NFFT)[:_STFT_WIN].astype(np.float32) * win
                out[h_idx * _STFT_HOP : (h_idx + 1) * _STFT_HOP] = self._ola_tail + y_win[:_STFT_HOP]
                self._ola_tail = y_win[_STFT_HOP:]

            vocal_snr_db = snr_sum / float(n_hops)
            is_broadband_noise = bb_votes >= ((n_hops + 1) // 2)
            # Exclude cold-start 10ms OLA lead-in zeros on very first frame so onset/dB measurement is exact
            eval_seg = out[_STFT_HOP:] if (self._ns_adapt_frames == 0 and n >= _STFT_WIN) else out
            denoised_rms = float(np.sqrt(np.mean(eval_seg * eval_seg)))
        elif n >= 8:
            # Short or non-160-multiple frame: zero-latency padded spectral block without disturbing OLA tail
            out = np.empty(n, dtype=np.float32)
            snr_sum = 0.0
            bb_votes = 0
            chunks = 0
            for start in range(0, n, _STFT_WIN):
                seg = hp[start : start + _STFT_WIN]
                seg_len = len(seg)
                scale = math.sqrt(self._window_energy / max(float(seg_len), 1.0))
                spec = np.fft.rfft(seg * scale, n=_STFT_NFFT)
                mag2 = (spec.real * spec.real + spec.imag * spec.imag).astype(np.float32) + 1e-10
                gain, hop_snr_db, hop_bb = self._compute_wiener_gain_np(mag2, update_noise=update_noise)
                snr_sum += hop_snr_db
                if hop_bb:
                    bb_votes += 1
                chunks += 1
                out[start : start + seg_len] = (
                    np.fft.irfft(spec * gain, n=_STFT_NFFT)[:seg_len].astype(np.float32) / max(scale, 1e-6)
                )
            vocal_snr_db = snr_sum / float(max(chunks, 1))
            is_broadband_noise = bb_votes >= ((chunks + 1) // 2)
            denoised_rms = float(np.sqrt(np.mean(out * out)))
        else:
            # Ultra-short frame (< 8 samples): HPF only
            out = hp
            denoised_rms = float(np.sqrt(np.mean(out * out)))
            vocal_snr_db = 0.0
            is_broadband_noise = False

        if not math.isfinite(denoised_rms):
            denoised_rms = 0.0
            out = np.zeros(n, dtype=np.float32)
        if not math.isfinite(vocal_snr_db):
            vocal_snr_db = 0.0

        if in_rms > 1.0:
            inst_db = max(0.0, min(40.0, 20.0 * math.log10(in_rms / max(denoised_rms, 1e-3))))
            if self._ns_adapt_frames == 0 or not math.isfinite(self._noise_reduction_db):
                self._noise_reduction_db = inst_db
            else:
                self._noise_reduction_db = 0.85 * self._noise_reduction_db + 0.15 * inst_db

        self._ns_adapt_frames += 1
        self._noise_suppressed_frames += 1
        return out, denoised_rms, vocal_snr_db, is_broadband_noise

    def denoise_frame(self, raw_pcm16: bytes, *, update_noise: bool = True) -> bytes:
        """
        Applies real-time vocal passband + spectral Wiener noise suppression without AGC or VAD gating.
        Safe on empty, 1-byte, or odd-byte buffers (returns exact `2 * (len // 2)` bytes).
        """
        if not raw_pcm16 or len(raw_pcm16) < 2:
            return b""
        n = len(raw_pcm16) // 2
        if not self.noise_suppression_enabled:
            return raw_pcm16[: n * 2]
        denoised_f, _rms, _snr, _bb = self._run_spectral_suppressor(raw_pcm16, update_noise=update_noise)
        if np is not None and isinstance(denoised_f, np.ndarray):
            clipped = np.clip(np.rint(denoised_f), -32768.0, 32767.0).astype("<i2")
            return clipped.tobytes()
        out_arr = array.array("h", [0] * len(denoised_f))
        for i, v in enumerate(denoised_f):
            iv = int(round(v))
            out_arr[i] = 32767 if iv > 32767 else (-32768 if iv < -32768 else iv)
        return out_arr.tobytes()

    def _compute_agc_gain(self, rms: float, vocal_snr_db: float | None = None) -> float:
        safe_rms = rms if math.isfinite(rms) and rms > 0.0 else 1.0
        max_gain = 2.6 if self.ambient_floor > 110.0 else 4.2
        base_gain = min(max_gain, max(1.35, 4800.0 / max(safe_rms, 1.0)))
        snr_scale = 1.0
        if safe_rms < (self.ambient_floor * 1.65):
            snr_scale = max(0.68, min(1.0, (safe_rms - self.ambient_floor * 0.70) / max(self.min_speech_rms, 1.0)))
        gain = base_gain * snr_scale
        if vocal_snr_db is not None and math.isfinite(vocal_snr_db) and vocal_snr_db < 3.5:
            # Prevent AGC pumping/breathing on residual stationary noise during low-SNR hangover tails
            quiet_blend = max(0.0, min(1.0, (vocal_snr_db - 0.5) / 3.0))
            gain = 0.85 + (gain - 0.85) * quiet_blend
        return gain

    def _apply_agc_float(
        self,
        samples_f: Any,
        rms: float,
        *,
        vocal_snr_db: float | None = None,
    ) -> bytes:
        gain = self._compute_agc_gain(rms, vocal_snr_db=vocal_snr_db)
        if np is not None and isinstance(samples_f, np.ndarray):
            if samples_f.size == 0:
                return b""
            scaled = np.clip(np.rint(samples_f * float(gain)), -32768.0, 32767.0).astype("<i2")
            return scaled.tobytes()
        n = len(samples_f)
        if n <= 0:
            return b""
        out_arr = array.array("h", [0] * n)
        for i, v in enumerate(samples_f):
            iv = int(v * gain)
            out_arr[i] = 32767 if iv > 32767 else (-32768 if iv < -32768 else iv)
        return out_arr.tobytes()

    def _apply_hp_agc(self, raw_pcm16: bytes, rms: float) -> bytes:
        n = len(raw_pcm16) // 2
        if n <= 0:
            return b""
        gain = self._compute_agc_gain(rms)
        samples = array.array("h")
        samples.frombytes(raw_pcm16[: n * 2])
        px = self._hp_x if math.isfinite(self._hp_x) else 0.0
        py = self._hp_y if math.isfinite(self._hp_y) else 0.0
        for i in range(len(samples)):
            x = float(samples[i])
            y = x - px + _HP1_POLE * py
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
        if self.mic_muted or not raw_pcm16 or len(raw_pcm16) < 2:
            self.level = 0.0
            self.last_frame_ts = ts
            self._clear_preroll()
            self._speech_active = False
            self._quiet_hangover_frames = 0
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
            if self.noise_suppression_enabled:
                denoised_b, d_rms_b, snr_b, _ = self._run_spectral_suppressor(raw_pcm16, update_noise=False)
                filtered_candidate = self._apply_agc_float(denoised_b, max(d_rms_b, 1.0), vocal_snr_db=snr_b)
            else:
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
            self._quiet_hangover_frames = 0
            return filtered_candidate, True, True

        self._barge_streak = 0

        crest, zcr = self._signal_stats(raw_pcm16)
        if (
            not self._speech_active
            and rms >= self.min_speech_rms
            and ((crest > 5.4 and zcr > 0.25) or crest > 7.2)
            and rms < 2400.0
        ):
            self._non_vocal_rejected += 1
            return b"\x00" * len(raw_pcm16), False, False

        denoised_f: Any = None
        vocal_snr_db: float | None = None
        is_stationary_noise = False
        if self.noise_suppression_enabled:
            denoised_f, denoised_rms, vocal_snr_db, is_broadband_noise = self._run_spectral_suppressor(
                raw_pcm16,
                update_noise=True,
            )
            self.level = min(1.0, denoised_rms / 3200.0)
            vad_rms = denoised_rms
            is_stationary_noise = is_broadband_noise or (self._ns_adapt_frames >= 6 and vocal_snr_db < 3.5)
        else:
            vad_rms = rms

        if vad_rms < self.ambient_floor * 1.35 or is_stationary_noise:
            self.ambient_floor = max(22.0, min(170.0, self.ambient_floor * 0.94 + vad_rms * 0.06))

        thresh = max(self.min_speech_rms, self.ambient_floor * 1.25)
        speech_energy_ok = (vad_rms >= thresh) and (not (self.noise_suppression_enabled and is_stationary_noise))
        if speech_energy_ok:
            self.last_user_ts = ts
            self._speech_active = True
            self._quiet_hangover_frames = 0
            if denoised_f is not None:
                return self._apply_agc_float(denoised_f, vad_rms, vocal_snr_db=vocal_snr_db), True, False
            return self._apply_hp_agc(raw_pcm16, vad_rms), True, False

        if self.last_user_ts > 0.0 and (ts - self.last_user_ts) <= self.hangover_seconds:
            is_deep_quiet_or_noise = (
                vad_rms < max(12.0, self.ambient_floor * 0.55)
                or (
                    self.noise_suppression_enabled
                    and is_stationary_noise
                    and vocal_snr_db is not None
                    and vocal_snr_db < 1.5
                )
            )
            if is_deep_quiet_or_noise:
                self._quiet_hangover_frames += 1
                fast_close_s = min(self.hangover_seconds, 0.20)
                if self._quiet_hangover_frames >= 8 and (ts - self.last_user_ts) >= fast_close_s:
                    self._speech_active = False
                    self._quiet_hangover_frames = 0
                    self._fast_endpoint_closures += 1
                    self.last_user_ts = 0.0
                    return b"\x00" * len(raw_pcm16), False, False
            else:
                self._quiet_hangover_frames = 0
            if denoised_f is not None:
                return (
                    self._apply_agc_float(denoised_f, max(vad_rms, self.ambient_floor), vocal_snr_db=vocal_snr_db),
                    True,
                    False,
                )
            return self._apply_hp_agc(raw_pcm16, max(vad_rms, self.ambient_floor)), True, False

        self._speech_active = False
        self._quiet_hangover_frames = 0
        if vad_rms >= max(18.0, self.ambient_floor * 0.85) and not is_stationary_noise:
            if denoised_f is not None:
                self._append_preroll(
                    self._apply_agc_float(denoised_f, max(vad_rms, self.ambient_floor), vocal_snr_db=vocal_snr_db)
                )
            else:
                self._append_preroll(self._apply_hp_agc(raw_pcm16, max(vad_rms, self.ambient_floor)))
        return b"\x00" * len(raw_pcm16), False, False
