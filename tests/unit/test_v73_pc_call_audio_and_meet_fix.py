from __future__ import annotations

import asyncio
import math
import os
import shutil
import time
from pathlib import Path
from typing import Any

import numpy as np
import pytest
from fastapi.testclient import TestClient

from jarvis.api.routes import create_api_app
from jarvis.app import build_runtime
from jarvis.tools.meet_participant import JARVIS_WEBRTC_BRIDGE_JS
from jarvis.voice.live_session import LiveVoiceBridge
from jarvis.voice.loopback import (
    FRAME_BYTES_20MS,
    WindowsWasapiLoopbackCapture,
    convert_and_resample_to_pcm16_16k,
    detect_active_pc_call,
    mix_pcm16_frames,
)
from jarvis.voice.vad import rms_int16


def _isolated_repo(tmp_path: Path) -> Path:
    repo_src = Path(__file__).resolve().parents[2]
    tmp_repo = tmp_path / "jarvis_v73"
    tmp_repo.mkdir(parents=True, exist_ok=True)
    shutil.copytree(repo_src / "configs", tmp_repo / "configs")
    return tmp_repo


def _make_voice_tone_pcm16(samples: int = 320, freq_hz: float = 340.0, amp: float = 4200.0) -> bytes:
    t = np.arange(samples, dtype=np.float64) / 16000.0
    sig = np.round(np.sin(2.0 * math.pi * freq_hz * t) * amp).astype(np.int16)
    return sig.tobytes()


def test_wasapi_resampler_and_saturation_safe_mixer() -> None:
    # 20 ms @ 48 kHz stereo float32 (960 frames * 2 channels) -> 320 samples @ 16 kHz mono int16
    sr = 48000
    n_frames = 960
    t = np.arange(n_frames, dtype=np.float32) / float(sr)
    tone = (np.sin(2.0 * math.pi * 400.0 * t) * 0.25).astype(np.float32)
    stereo = np.stack([tone, tone], axis=1)
    out = convert_and_resample_to_pcm16_16k(
        stereo.tobytes(),
        channels=2,
        sample_rate=sr,
        bits_per_sample=32,
        is_float=True,
    )
    assert len(out) == FRAME_BYTES_20MS
    assert rms_int16(out) > 4000.0

    # Saturation-safe mixing must clamp instead of wrapping int16
    pos = np.full(320, 25000, dtype=np.int16).tobytes()
    neg = np.full(320, -25000, dtype=np.int16).tobytes()
    mixed_pos = np.frombuffer(mix_pcm16_frames(pos, pos), dtype=np.int16)
    mixed_neg = np.frombuffer(mix_pcm16_frames(neg, neg), dtype=np.int16)
    assert int(mixed_pos[0]) == 32767
    assert int(mixed_neg[0]) == -32768


def test_pc_call_window_detection() -> None:
    assert detect_active_pc_call(["Visual Studio Code", "Bloc de notas"]) == (False, "")
    ok_meet, app_meet = detect_active_pc_call(["Meet - abc-defg-hij - Google Chrome"])
    assert ok_meet is True and app_meet == "Google Meet"
    ok_zoom, app_zoom = detect_active_pc_call(["Zoom Meeting"])
    assert ok_zoom is True and app_zoom == "Zoom"
    ok_tab, app_tab = detect_active_pc_call([], active_tab_url="https://meet.google.com/abc-defg-hij")
    assert ok_tab is True and app_tab == "Google Meet"


def test_loopback_mixing_and_self_echo_suppression(tmp_path: Path) -> None:
    rt = build_runtime(_isolated_repo(tmp_path), offline=True)
    bridge = LiveVoiceBridge(rt, model="gemini-3.8-live")
    try:
        silent_mic = b"\x00" * FRAME_BYTES_20MS
        remote_voice = _make_voice_tone_pcm16(320, freq_hz=350.0, amp=3500.0)
        bridge._loopback.running = True
        bridge._loopback.push_frame_for_test(remote_voice)

        # 1. NOVA NOT speaking -> remote participant voice from PC loopback is heard and mixed cleanly
        rt.voice.gate.is_speaking = False
        rt.voice.gate.last_tts_ts = 0.0
        now_t = 100.0
        mixed, used = bridge._mix_loopback_into_mic_frame(silent_mic, now=now_t)
        assert used is True
        assert rms_int16(mixed) > 500.0

        # 2. NOVA IS speaking -> loopback is strictly suppressed & drained so NOVA never hears herself
        bridge._loopback.push_frame_for_test(remote_voice)
        rt.voice.gate.is_speaking = True
        rt.voice.gate.last_tts_ts = now_t
        suppressed, used_while_speaking = bridge._mix_loopback_into_mic_frame(silent_mic, now=now_t + 0.05)
        assert used_while_speaking is False
        assert suppressed == silent_mic
        assert bridge._loopback.pop_frame_nowait() is None
    finally:
        bridge._loopback.running = False
        bridge.stop()
        rt.shutdown()


@pytest.mark.asyncio
async def test_meet_audio_stream_uses_dedicated_gate_and_sends_trailing_silence(tmp_path: Path) -> None:
    assert "__jarvisHiddenSinks" in JARVIS_WEBRTC_BRIDGE_JS
    assert "__jarvisPeerConns" in JARVIS_WEBRTC_BRIDGE_JS
    assert "getReceivers" in JARVIS_WEBRTC_BRIDGE_JS

    rt = build_runtime(_isolated_repo(tmp_path), offline=True)
    bridge = LiveVoiceBridge(rt, model="gemini-3.8-live")
    sent_blobs: list[bytes] = []

    class _FakeSession:
        async def send_realtime_input(self, **kwargs: Any) -> None:
            blob = kwargs.get("audio")
            if blob is not None:
                sent_blobs.append(bytes(blob.data))

    try:
        bridge.running = True
        rt.meet_participant.is_active_in_call = True
        # Even if physical mic gate has is_speaking=True, dedicated _meet_gate still hears remote WebRTC voice cleanly
        rt.voice.gate.is_speaking = True
        rt.meet_participant.push_remote_pcm16k_for_test(_make_voice_tone_pcm16(320, freq_hz=320.0, amp=4500.0))

        send_lock = asyncio.Lock()
        task = asyncio.create_task(bridge._stream_meet_audio(_FakeSession(), send_lock))
        await asyncio.sleep(0.28)
        bridge.running = False
        await asyncio.wait_for(task, timeout=2.0)

        # Must have forwarded remote speech AND trailing silence frames so Gemini Live detects end-of-turn
        assert len(sent_blobs) >= 3
        assert rms_int16(sent_blobs[0]) > 500.0
        assert any(rms_int16(b) == 0.0 for b in sent_blobs[1:])
    finally:
        bridge.running = False
        bridge.stop()
        rt.shutdown()


def test_voice_call_audio_mode_api_ui_and_live_wasapi_lifecycle(tmp_path: Path) -> None:
    os.environ["QT_QPA_PLATFORM"] = "offscreen"
    from PySide6.QtWidgets import QApplication

    from jarvis.ui.desktop import JarvisMainWindow

    rt = build_runtime(_isolated_repo(tmp_path), offline=True)
    _app = QApplication.instance() or QApplication([])
    try:
        assert rt.voice.call_audio_mode == "auto"
        client = TestClient(create_api_app(rt))
        headers = {"X-Jarvis-Token": rt.api_token}

        r = client.post("/v1/voice/config", headers=headers, json={"call_audio_mode": "on"})
        assert r.status_code == 200
        assert r.json()["voice"]["call_audio_mode"] == "on"

        win = JarvisMainWindow(rt)
        try:
            assert "SIEMPRE ON" in win.btn_call_audio.text()
            win._cycle_call_audio_mode()
            assert rt.voice.call_audio_mode == "off"
            assert "OFF" in win.btn_call_audio.text()
            win._cycle_call_audio_mode()
            assert rt.voice.call_audio_mode == "auto"
            assert "AUTO" in win.btn_call_audio.text()
        finally:
            win._voice_timer.stop()
            rt.event_bus.unsubscribe(win._voice_sub_id)
            if win.indicator is not None:
                win.indicator.close()
            win.agent_cursor.close()
            win.compact_orb.close()
            win.tray.hide()

        # Verify clean native Windows WASAPI start/stop lifecycle with zero errors
        if os.name == "nt":
            cap = WindowsWasapiLoopbackCapture()
            assert cap.start() is True
            time.sleep(0.12)
            cap.stop()
            assert cap.running is False
    finally:
        rt.shutdown()
