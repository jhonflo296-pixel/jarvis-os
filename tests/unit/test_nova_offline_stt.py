from __future__ import annotations

import json
import queue
import threading

from jarvis.voice.audio import FasterWhisperRecognizer


def test_invalid_audio_never_starts_worker(monkeypatch):
    stt = FasterWhisperRecognizer()
    monkeypatch.setattr(stt, "is_available", lambda: True)
    def forbidden():
        raise AssertionError("invalid audio reached worker")
    monkeypatch.setattr(stt, "_start_locked", forbidden)
    for audio, rate, lang in ((b"", 16000, "es"), (b"1", 16000, "es"),
                               (b"12", 0, "es"), (b"12", "bad", "es"),
                               (b"12", 16000, "xx"), (bytes(16000*2*61), 16000, "es")):
        assert stt.transcribe_pcm16(audio, rate, lang) == ""


def test_worker_protocol_rejects_mismatched_response(monkeypatch):
    stt = FasterWhisperRecognizer()
    monkeypatch.setattr(stt, "is_available", lambda: True)
    closed = threading.Event()
    requests = []
    class Pipe:
        def write(self, data):
            req = json.loads(data)
            requests.append(req)
            stt._messages.put({"id": req["id"] + 1, "text": "wrong request"})
        def flush(self):
            pass
    class Proc:
        stdin = Pipe()
    stt._proc = Proc()
    monkeypatch.setattr(stt, "_start_locked", lambda: True)
    def close():
        stt._proc = None
        closed.set()
    monkeypatch.setattr(stt, "_close_locked", close)
    assert stt.transcribe_pcm16(b"12", 16000, "es") == ""
    assert closed.is_set() and len(requests) == 1
    assert requests[0] == {"id": 1, "pcm": "MTI=", "sample_rate": 16000, "language": "es"}


def test_pipe_stall_returns_empty_without_second_dispatch(monkeypatch):
    stt = FasterWhisperRecognizer()
    monkeypatch.setattr(stt, "is_available", lambda: True)
    started = threading.Event()
    release = threading.Event()
    finished = threading.Event()
    closed = []
    class Pipe:
        def write(self, data):
            started.set()
            assert release.wait(timeout=2)
        def flush(self):
            finished.set()
    class Proc:
        stdin = Pipe()
    class TimeoutQueue:
        def get(self, timeout):
            assert started.wait(timeout=1)
            assert 12 <= timeout <= 45
            raise queue.Empty
    stt._proc = Proc()
    stt._messages = TimeoutQueue()
    monkeypatch.setattr(stt, "_start_locked", lambda: True)
    def close():
        stt._proc = None
        release.set()
        closed.append(True)
    monkeypatch.setattr(stt, "_close_locked", close)
    assert stt.transcribe_pcm16(b"12", 16000, "es") == ""
    assert finished.wait(timeout=1)
    assert closed == [True]
