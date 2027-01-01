"""Measure the first accepted desktop input for one live speech segment."""
import threading
import time
from contextvars import ContextVar

active_clock = ContextVar("voice_action_clock", default=None)


class ActionClock:
    def __init__(self, telemetry):
        self.telemetry = telemetry
        self.lock = threading.Lock()
        self.end = None
        self.done = False

    def finish_speech(self, timestamp):
        with self.lock:
            if self.end is None:
                self.end = timestamp

    def retire(self):
        with self.lock:
            self.done = True

    def accepted(self):
        with self.lock:
            if self.done:
                return
            self.done = True
            # A head start during speech is not a zero-latency post-speech action.
            if self.end is None:
                return
            elapsed = time.monotonic() - self.end
        if 0 <= elapsed <= 60:
            self.telemetry.record("first_action_ms", elapsed * 1000)


def mark_action():
    clock = active_clock.get()
    if clock is not None:
        try:
            clock.accepted()
        except Exception:
            # A telemetry failure must never make an accepted input look retryable.
            pass
