from __future__ import annotations

import array
import math
import time

import numpy as np
import pytest

import jarvis.voice.vad as vad_mod
from jarvis.voice.vad import AdaptiveVoiceGate, rms_int16

SR = 16000
FRAME_SAMPLES = 320  # 20 ms @ 16 kHz


def _to_pcm16(samples: np.ndarray) -> bytes:
    return np.clip(np.rint(samples), -32768.0, 32767.0).astype("<i2").tobytes()


def _make_pink_noise(n_samples: int, target_rms: float, seed: int = 11) -> np.ndarray:
    rng = np.random.default_rng(seed)
    spec = np.fft.rfft(rng.normal(0.0, 1.0, n_samples))
    freqs = np.fft.rfftfreq(n_samples, d=1.0 / SR)
    spec[1:] /= np.sqrt(np.maximum(freqs[1:], 30.0))
    spec[0] = 0.0
    pink = np.fft.irfft(spec, n=n_samples)
    cur_rms = float(np.sqrt(np.mean(pink * pink))) + 1e-9
    return pink * (target_rms / cur_rms)


def _make_fan_noise(n_samples: int, seed: int = 23) -> np.ndarray:
    rng = np.random.default_rng(seed)
    t = np.arange(n_samples, dtype=np.float64) / float(SR)
    spec = np.fft.rfft(rng.normal(0.0, 1.0, n_samples))
    freqs = np.fft.rfftfreq(n_samples, d=1.0 / SR)
    spec /= 1.0 + (freqs / 900.0) ** 2
    spec[0] = 0.0
    turbulence = np.fft.irfft(spec, n=n_samples)
    turbulence *= 220.0 / (float(np.sqrt(np.mean(turbulence * turbulence))) + 1e-9)
    return turbulence + 260.0 * np.sin(2.0 * np.pi * 60.0 * t) + 120.0 * np.sin(2.0 * np.pi * 120.0 * t)


def _make_spanish_vowel(n_samples: int, target_rms: float = 600.0, f0: float = 190.0) -> np.ndarray:
    t = np.arange(n_samples, dtype=np.float64) / float(SR)
    sig = np.zeros(n_samples, dtype=np.float64)
    for k in range(1, 13):
        sig += (1.0 / (k**0.7)) * np.sin(2.0 * np.pi * (f0 * k) * t + float(k))
    cur_rms = float(np.sqrt(np.mean(sig * sig))) + 1e-9
    return sig * (target_rms / cur_rms)


def _harmonic_band_snr_db(pcm16: bytes, f0: float = 190.0, n_harmonics: int = 12) -> float:
    """Computes in-frame harmonic speech power vs non-harmonic noise floor power (dB)."""
    arr = np.frombuffer(pcm16, dtype="<i2").astype(np.float64)
    n_fft = len(arr)
    win = np.hanning(n_fft)
    spec = np.fft.rfft(arr * win, n=n_fft)
    mag2 = spec.real * spec.real + spec.imag * spec.imag
    freqs = np.fft.rfftfreq(n_fft, d=1.0 / SR)
    harm_mask = np.zeros_like(freqs, dtype=bool)
    for k in range(1, n_harmonics + 1):
        harm_mask |= np.abs(freqs - (f0 * k)) <= 35.0
    noise_mask = (~harm_mask) & (freqs >= 50.0) & (freqs <= 7400.0)
    sig_pow = float(np.sum(mag2[harm_mask])) + 1e-9
    noise_pow = float(np.sum(mag2[noise_mask])) + 1e-9
    return 10.0 * math.log10(sig_pow / noise_pow)


def test_v91_stationary_hum_and_broadband_noise_attenuation_and_zero_false_triggers() -> None:
    n_frames = 80
    total = n_frames * FRAME_SAMPLES
    t = np.arange(total, dtype=np.float64) / float(SR)
    rng = np.random.default_rng(101)

    scenarios = {
        "hum60_plus_pink": 380.0 * np.sin(2.0 * np.pi * 60.0 * t) + _make_pink_noise(total, 240.0, seed=12),
        "white_broadband": rng.normal(0.0, 260.0, total),
        "fan_60_120_turbulence": _make_fan_noise(total, seed=31),
        "pure_60hz_hum": 500.0 * np.sin(2.0 * np.pi * 60.0 * t),
    }

    for name, sig in scenarios.items():
        # 1. End-to-end process_frame: zero false speech triggers after adaptation & telemetry reports >= 10 dB
        gate = AdaptiveVoiceGate(base_floor=34.0, min_speech_rms=42.0)
        false_triggers_after_adapt = 0
        for idx in range(n_frames):
            frame = _to_pcm16(sig[idx * FRAME_SAMPLES : (idx + 1) * FRAME_SAMPLES])
            out, speech, barge = gate.process_frame(frame, now=1.0 + idx * 0.02)
            assert barge is False
            if idx >= 20:
                if speech:
                    false_triggers_after_adapt += 1
                assert out == b"\x00" * len(frame), f"{name} leaked audio on frame {idx}"

        assert false_triggers_after_adapt == 0, f"{name} falsely triggered VAD {false_triggers_after_adapt} times"
        tel = gate.telemetry()
        assert tel["noise_suppressed_frames"] == n_frames
        assert tel["noise_reduction_db"] >= 10.0, f"{name} noise_reduction_db too low: {tel['noise_reduction_db']}"

        # 2. Direct pre-gate denoise_frame: verify physical >= 10 dB RMS attenuation on adapted steady-state noise
        gate_raw = AdaptiveVoiceGate(base_floor=34.0, min_speech_rms=42.0)
        in_rmss: list[float] = []
        out_rmss: list[float] = []
        for idx in range(n_frames):
            frame = _to_pcm16(sig[idx * FRAME_SAMPLES : (idx + 1) * FRAME_SAMPLES])
            denoised = gate_raw.denoise_frame(frame)
            assert len(denoised) == len(frame)
            if idx >= 40:
                in_rmss.append(rms_int16(frame))
                out_rmss.append(rms_int16(denoised))
        atten_db = 20.0 * math.log10(float(np.mean(in_rmss)) / max(float(np.mean(out_rmss)), 1e-6))
        assert atten_db >= 10.0, f"{name} physical attenuation {atten_db:.2f} dB < 10 dB"


def test_v91_speech_plus_stationary_noise_preserves_voice_and_boosts_snr() -> None:
    noise_frames = 50
    speech_frames = 40
    tail_frames = 25
    total_frames = noise_frames + speech_frames + tail_frames
    total = total_frames * FRAME_SAMPLES
    t = np.arange(total, dtype=np.float64) / float(SR)

    noise_sig = 360.0 * np.sin(2.0 * np.pi * 60.0 * t) + _make_pink_noise(total, 230.0, seed=44)
    speech_sig = _make_spanish_vowel(total, target_rms=620.0, f0=190.0)

    # Measure direct spectral denoiser SNR boost (speech+noise power vs adapted noise power)
    gate_den = AdaptiveVoiceGate(base_floor=34.0, min_speech_rms=42.0)
    noise_in_p, noise_out_p = [], []
    sp_in_p, sp_out_p = [], []
    for idx in range(noise_frames + speech_frames):
        sl = slice(idx * FRAME_SAMPLES, (idx + 1) * FRAME_SAMPLES)
        raw_arr = noise_sig[sl] if idx < noise_frames else (noise_sig[sl] + speech_sig[sl])
        frame = _to_pcm16(raw_arr)
        den = gate_den.denoise_frame(frame)
        if 35 <= idx < noise_frames:
            noise_in_p.append(rms_int16(frame) ** 2)
            noise_out_p.append(rms_int16(den) ** 2)
        elif idx >= noise_frames + 5:
            sp_in_p.append(rms_int16(frame) ** 2)
            sp_out_p.append(rms_int16(den) ** 2)

    in_snr_db = 10.0 * math.log10(max(float(np.mean(sp_in_p)) - float(np.mean(noise_in_p)), 1.0) / float(np.mean(noise_in_p)))
    out_snr_db = 10.0 * math.log10(max(float(np.mean(sp_out_p)) - float(np.mean(noise_out_p)), 1.0) / float(np.mean(noise_out_p)))
    assert out_snr_db - in_snr_db >= 10.0, f"Expected >=10 dB SNR boost, got {in_snr_db:.2f} -> {out_snr_db:.2f} dB"
    # Speech energy stays strong & intelligible (no over-suppression)
    assert math.sqrt(float(np.mean(sp_out_p))) >= 380.0

    # End-to-end process_frame comparison: noise_suppression=True vs False
    gate_on = AdaptiveVoiceGate(base_floor=34.0, min_speech_rms=42.0, noise_suppression=True)
    gate_off = AdaptiveVoiceGate(base_floor=34.0, min_speech_rms=42.0, noise_suppression=False)

    speech_detected_count = 0
    on_pcm_chunks: list[bytes] = []
    off_pcm_chunks: list[bytes] = []
    raw_pcm_chunks: list[bytes] = []
    tail_speech_flags: list[bool] = []

    for idx in range(total_frames):
        sl = slice(idx * FRAME_SAMPLES, (idx + 1) * FRAME_SAMPLES)
        in_speech_seg = noise_frames <= idx < (noise_frames + speech_frames)
        raw_arr = (noise_sig[sl] + speech_sig[sl]) if in_speech_seg else noise_sig[sl]
        frame = _to_pcm16(raw_arr)
        ts = 10.0 + idx * 0.02

        out_on, sp_on, _ = gate_on.process_frame(frame, now=ts)
        out_off, _sp_off, _ = gate_off.process_frame(frame, now=ts)

        if in_speech_seg:
            if sp_on:
                speech_detected_count += 1
            if idx >= noise_frames + 5:
                raw_pcm_chunks.append(frame)
                on_pcm_chunks.append(out_on)
                off_pcm_chunks.append(out_off)
        elif idx >= noise_frames + speech_frames + 18:
            # After 360 ms (> 300 ms hangover), stationary noise alone must close the turn cleanly
            tail_speech_flags.append(sp_on)

    assert speech_detected_count >= speech_frames - 2
    assert tail_speech_flags and all(f is False for f in tail_speech_flags)

    raw_h_snr = _harmonic_band_snr_db(b"".join(raw_pcm_chunks))
    on_h_snr = _harmonic_band_snr_db(b"".join(on_pcm_chunks))
    off_h_snr = _harmonic_band_snr_db(b"".join(off_pcm_chunks))
    assert on_h_snr > raw_h_snr + 6.0, f"Expected output harmonic SNR boost: raw={raw_h_snr:.2f}, on={on_h_snr:.2f}"
    assert on_h_snr > off_h_snr + 5.0, f"Expected suppressed SNR > bypassed SNR: on={on_h_snr:.2f}, off={off_h_snr:.2f}"


def test_v91_spanish_sibilants_and_soft_speech_preserved_with_noise_suppression() -> None:
    gate = AdaptiveVoiceGate(base_floor=34.0, min_speech_rms=42.0, noise_suppression=True)

    # 1. Soft Spanish syllable (~78 RMS) on cold start
    t = np.arange(FRAME_SAMPLES, dtype=np.float64) / float(SR)
    soft_voice = _to_pcm16(155.0 * 0.5 * (np.sin(2.0 * np.pi * 180.0 * t) + np.sin(2.0 * np.pi * 360.0 * t)))
    out_soft, sp_soft, bi_soft = gate.process_frame(soft_voice, now=1.00)
    assert sp_soft is True and bi_soft is False and len(out_soft) == 640 and rms_int16(out_soft) > 50.0

    # 2. Nyquist sibilant during speech and from fresh idle
    nyq_sib = array.array("h", [340 if (i % 2 == 0) else -340 for i in range(FRAME_SAMPLES)]).tobytes()
    out_sib, sp_sib, _ = gate.process_frame(nyq_sib, now=1.02)
    assert sp_sib is True and out_sib != b"\x00" * 640 and gate.telemetry()["non_vocal_rejected"] == 0

    gate_idle = AdaptiveVoiceGate(base_floor=34.0, min_speech_rms=42.0, noise_suppression=True)
    out_sib_idle, sp_sib_idle, _ = gate_idle.process_frame(nyq_sib, now=2.00)
    assert sp_sib_idle is True and out_sib_idle != b"\x00" * 640 and gate_idle.telemetry()["non_vocal_rejected"] == 0

    # 3. Natural Spanish /s/ fricative (4.0 - 7.4 kHz bandpass noise) during speech
    rng = np.random.default_rng(77)
    s_spec = np.fft.rfft(rng.normal(0.0, 1.0, FRAME_SAMPLES))
    s_freqs = np.fft.rfftfreq(FRAME_SAMPLES, d=1.0 / SR)
    s_spec[(s_freqs < 4000.0) | (s_freqs > 7400.0)] = 0.0
    fric = np.fft.irfft(s_spec, n=FRAME_SAMPLES)
    fric *= 260.0 / (float(np.sqrt(np.mean(fric * fric))) + 1e-9)
    out_fric, sp_fric, _ = gate.process_frame(_to_pcm16(fric), now=1.04)
    assert sp_fric is True and rms_int16(out_fric) > 100.0


def test_v91_toggle_reset_and_telemetry_contract() -> None:
    gate = AdaptiveVoiceGate(base_floor=34.0, min_speech_rms=42.0)
    tel0 = gate.telemetry()
    for key in (
        "noise_suppression_enabled",
        "noise_suppression_strength",
        "noise_suppressed_frames",
        "noise_reduction_db",
    ):
        assert key in tel0
    assert tel0["noise_suppression_enabled"] is True
    assert tel0["noise_suppression_strength"] == 0.78
    assert tel0["noise_suppressed_frames"] == 0
    assert tel0["noise_reduction_db"] == 0.0

    # Feed noise frames to build PSD & EMA telemetry
    pink = _make_pink_noise(FRAME_SAMPLES * 25, 250.0, seed=55)
    for idx in range(25):
        frame = _to_pcm16(pink[idx * FRAME_SAMPLES : (idx + 1) * FRAME_SAMPLES])
        gate.process_frame(frame, now=1.0 + idx * 0.02)

    assert gate._noise_psd is not None
    assert gate._prev_gain is not None
    assert gate._ola_tail is not None
    tel_adapted = gate.telemetry()
    assert tel_adapted["noise_suppressed_frames"] == 25
    assert tel_adapted["noise_reduction_db"] > 0.0 and math.isfinite(float(tel_adapted["noise_reduction_db"]))

    # Disable noise suppression -> spectral suppressor bypassed cleanly
    gate.set_noise_suppression(False)
    assert gate.telemetry()["noise_suppression_enabled"] is False
    sample_frame = _to_pcm16(pink[:FRAME_SAMPLES])
    assert gate.denoise_frame(sample_frame) == sample_frame
    before_count = gate.telemetry()["noise_suppressed_frames"]
    gate.process_frame(sample_frame, now=3.0)
    assert gate.telemetry()["noise_suppressed_frames"] == before_count

    # Re-enable with custom strength + ignore NaN strength safely
    gate.set_noise_suppression(True, strength=0.90)
    assert gate.telemetry()["noise_suppression_enabled"] is True
    assert gate.telemetry()["noise_suppression_strength"] == 0.9
    gate.set_noise_suppression(True, strength=float("nan"))
    assert gate.telemetry()["noise_suppression_strength"] == 0.9
    gate.set_noise_suppression(True, strength=2.5)
    assert gate.telemetry()["noise_suppression_strength"] == 1.0

    # reset() clears spectral PSD / prev_gain / OLA state and EMA dB without wiping cumulative frame counter
    gate.reset()
    assert gate._noise_psd is None
    assert gate._prev_gain is None
    assert gate._ola_tail is None
    tel_reset = gate.telemetry()
    assert tel_reset["noise_reduction_db"] == 0.0
    assert tel_reset["noise_suppressed_frames"] == 25


def test_v91_odd_bytes_short_frames_nan_recovery_and_fallbacks(monkeypatch: pytest.MonkeyPatch) -> None:
    gate = AdaptiveVoiceGate(base_floor=40.0, min_speech_rms=50.0)

    # Empty, 1-byte, ultra-short, short, non-multiple, and odd-byte frames
    assert gate.process_frame(b"", now=1.0) == (b"", False, False)
    assert gate.process_frame(b"\x01", now=1.01) == (b"\x00", False, False)
    assert gate.denoise_frame(b"\x01") == b""

    for n_samp in (2, 16, 80, 160, 250):
        t = np.arange(n_samp, dtype=np.float64) / float(SR)
        tone = _to_pcm16(900.0 * np.sin(2.0 * np.pi * 440.0 * t))
        odd = tone + b"\x55"
        out_even, _sp_e, _ = gate.process_frame(tone, now=2.0 + n_samp * 0.001)
        assert len(out_even) == n_samp * 2
        out_odd, _sp_o, _ = gate.process_frame(odd, now=3.0 + n_samp * 0.001)
        assert len(out_odd) in (n_samp * 2, len(odd))
        assert len(gate.denoise_frame(odd)) == n_samp * 2

    # Inject NaN / Inf into every internal filter & spectral state -> must recover to finite cleanly
    valid_tone = _to_pcm16(1200.0 * np.sin(2.0 * np.pi * 440.0 * np.arange(FRAME_SAMPLES) / float(SR)))
    gate.process_frame(valid_tone, now=4.0)
    gate._hp_x = float("nan")
    gate._hp_y = float("inf")
    gate._hp2_z1 = float("nan")
    gate._hp2_z2 = float("-inf")
    gate._noise_reduction_db = float("nan")
    gate._noise_psd[:] = float("nan")
    gate._prev_gain[:] = float("inf")
    gate._ola_tail[:] = float("nan")

    out_rec, sp_rec, _ = gate.process_frame(valid_tone + b"\x7f", now=4.02)
    assert sp_rec is True and len(out_rec) == FRAME_SAMPLES * 2
    assert math.isfinite(gate._hp_x) and math.isfinite(gate._hp_y)
    assert bool(np.all(np.isfinite(gate._noise_psd)))
    assert bool(np.all(np.isfinite(gate._prev_gain)))
    assert bool(np.all(np.isfinite(gate._ola_tail)))
    for v in gate.telemetry().values():
        if isinstance(v, float):
            assert math.isfinite(v)

    # NumPy-only fallback (scipy unavailable)
    monkeypatch.setattr(vad_mod, "scipy_signal", None)
    gate_np_only = AdaptiveVoiceGate(base_floor=34.0, min_speech_rms=42.0)
    out_np, sp_np, _ = gate_np_only.process_frame(valid_tone, now=5.0)
    assert sp_np is True and len(out_np) == FRAME_SAMPLES * 2 and rms_int16(out_np) > 100.0

    # Pure-Python fallback (both numpy and scipy unavailable)
    monkeypatch.setattr(vad_mod, "np", None)
    gate_py = AdaptiveVoiceGate(base_floor=34.0, min_speech_rms=42.0)
    hum60 = array.array("h", [int(450 * math.sin(2.0 * math.pi * 60.0 * i / SR)) for i in range(FRAME_SAMPLES)]).tobytes()
    for idx in range(20):
        den_hum = gate_py.denoise_frame(hum60)
        assert len(den_hum) == FRAME_SAMPLES * 2
    assert rms_int16(den_hum) < rms_int16(hum60) * 0.25
    out_py, sp_py, _ = gate_py.process_frame(valid_tone, now=6.0)
    assert sp_py is True and len(out_py) == FRAME_SAMPLES * 2
    assert gate_py.telemetry()["noise_suppressed_frames"] >= 21


def test_v91_realtime_per_frame_latency_budget() -> None:
    n_frames = 200
    total = n_frames * FRAME_SAMPLES
    sig = _make_spanish_vowel(total, target_rms=550.0) + _make_pink_noise(total, 200.0, seed=99)
    frames = [_to_pcm16(sig[i * FRAME_SAMPLES : (i + 1) * FRAME_SAMPLES]) for i in range(n_frames)]

    gate = AdaptiveVoiceGate(base_floor=34.0, min_speech_rms=42.0)
    # Warm up caches / JIT / allocations
    for idx in range(10):
        gate.process_frame(frames[idx], now=0.1 + idx * 0.02)

    t0 = time.perf_counter()
    for idx in range(n_frames):
        gate.process_frame(frames[idx], now=1.0 + idx * 0.02)
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    ms_per_frame = elapsed_ms / float(n_frames)
    assert ms_per_frame < 3.0, f"Per-frame latency {ms_per_frame:.3f} ms exceeded 3.0 ms budget"
