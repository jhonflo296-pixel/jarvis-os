from __future__ import annotations

import contextlib
import ctypes
import ctypes.wintypes as wt
import os
import queue
import threading
from typing import Any

import numpy as np

TARGET_SAMPLE_RATE = 16000
FRAME_SAMPLES_20MS = 320  # 20 ms @ 16 kHz mono
FRAME_BYTES_20MS = FRAME_SAMPLES_20MS * 2  # 640 bytes int16

_CALL_WINDOW_PATTERNS: tuple[tuple[str, str], ...] = (
    ("meet.google.com", "Google Meet"),
    ("google meet", "Google Meet"),
    ("meet - ", "Google Meet"),
    ("zoom meeting", "Zoom"),
    ("zoom workplace", "Zoom"),
    ("reunión de zoom", "Zoom"),
    ("reunion de zoom", "Zoom"),
    ("microsoft teams", "Microsoft Teams"),
    ("discord", "Discord"),
    ("whatsapp", "WhatsApp"),
    ("webex", "Webex"),
    ("jitsi meet", "Jitsi Meet"),
    ("whereby", "Whereby"),
    ("skype", "Skype"),
    ("messenger", "Messenger"),
)

# Windows WASAPI COM constants
_COINIT_MULTITHREADED = 0x0
_CLSCTX_ALL = 23
_AUDCLNT_SHAREMODE_SHARED = 0
_AUDCLNT_STREAMFLAGS_LOOPBACK = 0x00020000
_AUDCLNT_BUFFERFLAGS_SILENT = 0x2
_AUDCLNT_E_DEVICE_INVALIDATED = -2004287484  # 0x88890004 signed 32-bit
_WAVE_FORMAT_PCM = 1
_WAVE_FORMAT_IEEE_FLOAT = 3
_WAVE_FORMAT_EXTENSIBLE = 0xFFFE
_IEEE_FLOAT_SUBFORMAT_DATA1 = 0x00000003


class _GUID(ctypes.Structure):
    _fields_ = [
        ("Data1", ctypes.c_uint32),
        ("Data2", ctypes.c_uint16),
        ("Data3", ctypes.c_uint16),
        ("Data4", ctypes.c_ubyte * 8),
    ]

    @classmethod
    def from_string(cls, text: str) -> _GUID:
        g = cls()
        ole32 = ctypes.OleDLL("ole32")
        ole32.CLSIDFromString(ctypes.c_wchar_p(text), ctypes.byref(g))
        return g


class _WAVEFORMATEX(ctypes.Structure):
    _fields_ = [
        ("wFormatTag", wt.WORD),
        ("nChannels", wt.WORD),
        ("nSamplesPerSec", wt.DWORD),
        ("nAvgBytesPerSec", wt.DWORD),
        ("nBlockAlign", wt.WORD),
        ("wBitsPerSample", wt.WORD),
        ("cbSize", wt.WORD),
    ]


class _WAVEFORMATEXTENSIBLE(ctypes.Structure):
    _fields_ = [
        ("Format", _WAVEFORMATEX),
        ("wValidBitsPerSample", wt.WORD),
        ("dwChannelMask", wt.DWORD),
        ("SubFormat", _GUID),
    ]


def _vtable_fn(obj_ptr: ctypes.c_void_p, index: int, restype: Any, *argtypes: Any) -> Any:
    if not obj_ptr or not obj_ptr.value:
        raise ValueError("Null COM interface pointer")
    vtbl = ctypes.cast(obj_ptr, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p)))[0]
    if not vtbl:
        raise ValueError("Null COM vtable pointer")
    return ctypes.WINFUNCTYPE(restype, ctypes.c_void_p, *argtypes)(vtbl[index])


def _com_release(ptr: ctypes.c_void_p) -> None:
    if ptr and ptr.value:
        with contextlib.suppress(Exception):
            _vtable_fn(ptr, 2, ctypes.c_ulong)(ptr)
        ptr.value = None


def convert_and_resample_to_pcm16_16k(
    raw_bytes: bytes,
    *,
    channels: int,
    sample_rate: int,
    bits_per_sample: int,
    is_float: bool = True,
) -> bytes:
    """
    Converts raw Windows WASAPI loopback audio (float32/int16/int32, mono/stereo/multi-ch,
    any sample rate such as 44.1 kHz or 48 kHz) into clean 16 kHz mono int16 PCM bytes.
    """
    if not raw_bytes or not channels or not sample_rate or not bits_per_sample:
        return b""
    if int(channels) <= 0 or int(sample_rate) <= 0 or int(bits_per_sample) <= 0:
        return b""

    ch = max(1, int(channels))
    sr = max(8000, int(sample_rate))
    bps = int(bits_per_sample)

    if is_float and bps == 32:
        usable_bytes = (len(raw_bytes) // 4) * 4
        if usable_bytes <= 0:
            return b""
        arr = np.frombuffer(raw_bytes[:usable_bytes], dtype=np.float32)
    elif bps == 16:
        usable_bytes = (len(raw_bytes) // 2) * 2
        if usable_bytes <= 0:
            return b""
        arr = np.frombuffer(raw_bytes[:usable_bytes], dtype=np.int16).astype(np.float32) / 32768.0
    elif bps == 32:
        usable_bytes = (len(raw_bytes) // 4) * 4
        if usable_bytes <= 0:
            return b""
        arr = np.frombuffer(raw_bytes[:usable_bytes], dtype=np.int32).astype(np.float32) / 2147483648.0
    else:
        return b""

    usable = (arr.size // ch) * ch
    if usable <= 0:
        return b""
    mono = arr[:usable].reshape(-1, ch).mean(axis=1) if ch > 1 else arr[:usable]

    if sr != TARGET_SAMPLE_RATE:
        n_in = mono.size
        n_out = max(1, int(round(n_in * TARGET_SAMPLE_RATE / float(sr))))
        if n_in == 1:
            resampled = np.repeat(mono[0], n_out)
        else:
            x_old = np.linspace(0.0, 1.0, num=n_in, endpoint=False, dtype=np.float64)
            x_new = np.linspace(0.0, 1.0, num=n_out, endpoint=False, dtype=np.float64)
            resampled = np.interp(x_new, x_old, mono)
    else:
        resampled = mono

    finite = np.nan_to_num(resampled, nan=0.0, posinf=1.0, neginf=-1.0)
    clipped = np.clip(finite * 32767.0, -32768.0, 32767.0).astype(np.int16)
    return clipped.tobytes()


def mix_pcm16_frames(frame_a: bytes, frame_b: bytes) -> bytes:
    """Saturation-safe int16 PCM mixer for combining microphone + PC call audio into one 16 kHz stream."""
    if not frame_a or len(frame_a) < 2:
        return frame_b if (frame_b and len(frame_b) >= 2) else b""
    if not frame_b or len(frame_b) < 2:
        return frame_a
    n = min(len(frame_a), len(frame_b)) // 2
    if n <= 0:
        return b""
    a = np.frombuffer(frame_a[: n * 2], dtype=np.int16).astype(np.int32)
    b = np.frombuffer(frame_b[: n * 2], dtype=np.int16).astype(np.int32)
    mixed = np.clip(a + b, -32768, 32767).astype(np.int16)
    return mixed.tobytes()


def list_visible_window_titles() -> list[str]:
    """Fast pure-ctypes Windows visible top-level window title enumerator."""
    if os.name != "nt":
        return []
    titles: list[str] = []
    try:
        user32 = ctypes.windll.user32
        enum_proc_t = ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)

        def _cb(hwnd: int, _lparam: int) -> bool:
            if not user32.IsWindowVisible(hwnd):
                return True
            length = user32.GetWindowTextLengthW(hwnd)
            if length > 0:
                buf = ctypes.create_unicode_buffer(length + 1)
                user32.GetWindowTextW(hwnd, buf, length + 1)
                txt = buf.value.strip()
                if txt:
                    titles.append(txt)
            return True

        user32.EnumWindows(enum_proc_t(_cb), 0)
    except Exception:
        return []
    return titles


def detect_active_pc_call(
    window_titles: list[str] | None = None,
    *,
    active_tab_title: str = "",
    active_tab_url: str = "",
) -> tuple[bool, str]:
    """Detects whether a PC voice/video call app or meeting tab is currently open."""
    candidates: list[str] = []
    if active_tab_url:
        candidates.append(active_tab_url)
    if active_tab_title:
        candidates.append(active_tab_title)
    if window_titles is None:
        candidates.extend(list_visible_window_titles())
    else:
        candidates.extend(window_titles)

    for raw in candidates:
        low = str(raw or "").strip().lower()
        if not low:
            continue
        for kw, label in _CALL_WINDOW_PATTERNS:
            if kw in low:
                return True, label
    return False, ""


class WindowsWasapiLoopbackCapture:
    """
    Zero-dependency Windows Core Audio (WASAPI) loopback capturer that listens to the PC's
    default playback device (speakers or headphones) and yields 20 ms 16 kHz mono PCM16 frames.
    Enables NOVA to hear remote call participants in Google Meet, Zoom, Teams, Discord, or WhatsApp PC.
    """

    def __init__(self, *, max_queue_frames: int = 45) -> None:
        self._q: queue.Queue[bytes] = queue.Queue(maxsize=max(10, int(max_queue_frames)))
        self._stop_ev = threading.Event()
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()
        self.running: bool = False
        self.last_error: str = ""
        self.captured_frames_total: int = 0
        self.device_sample_rate: int = 0
        self.device_channels: int = 0

    def start(self) -> bool:
        if os.name != "nt":
            self.last_error = "WASAPI loopback solo disponible en Windows."
            return False
        with self._lock:
            if self.running and self._thread is not None and self._thread.is_alive():
                return True
            self._stop_ev.clear()
            self.clear()
            self.running = True
            self._thread = threading.Thread(
                target=self._capture_loop,
                daemon=True,
                name="nova-wasapi-loopback",
            )
            self._thread.start()
            return True

    def stop(self) -> None:
        with self._lock:
            self.running = False
            self._stop_ev.set()
            th = self._thread
            self._thread = None
        if th is not None and th.is_alive():
            th.join(timeout=1.2)
        self.clear()

    def clear(self) -> None:
        while True:
            try:
                self._q.get_nowait()
            except queue.Empty:
                break

    def pop_frame_nowait(self) -> bytes | None:
        try:
            return self._q.get_nowait()
        except queue.Empty:
            return None

    def push_frame_for_test(self, pcm16_20ms: bytes) -> None:
        if pcm16_20ms:
            self._enqueue_frame(pcm16_20ms)

    def _enqueue_frame(self, frame: bytes) -> None:
        if self._q.full():
            with contextlib.suppress(queue.Empty):
                self._q.get_nowait()
        with contextlib.suppress(queue.Full):
            self._q.put_nowait(frame)
            self.captured_frames_total += 1

    def _capture_loop(self) -> None:
        ole32: Any = None
        com_inited = False
        try:
            ole32 = ctypes.OleDLL("ole32")
            clsid_enum = _GUID.from_string("{BCDE0395-E52F-467C-8E3D-C4579291692E}")
            iid_enum = _GUID.from_string("{A95664D2-9614-4F35-A746-DE8DB63617E6}")
            iid_audio_client = _GUID.from_string("{1CB9AD4C-DBFA-4c32-B178-C2F568A703B2}")
            iid_capture_client = _GUID.from_string("{C8ADBD64-E71E-48a0-A4DE-185C395CD317}")

            hr_init = ole32.CoInitializeEx(None, _COINIT_MULTITHREADED)
            com_inited = hr_init in (0, 1)

            while not self._stop_ev.is_set():
                enum_ptr = ctypes.c_void_p()
                dev_ptr = ctypes.c_void_p()
                client_ptr = ctypes.c_void_p()
                cap_ptr = ctypes.c_void_p()
                pwfx = ctypes.POINTER(_WAVEFORMATEX)()
                started = False
                try:
                    ole32.CoCreateInstance(
                        ctypes.byref(clsid_enum),
                        None,
                        _CLSCTX_ALL,
                        ctypes.byref(iid_enum),
                        ctypes.byref(enum_ptr),
                    )
                    if not enum_ptr.value:
                        self.last_error = "WASAPI enumerator nulo"
                        self._stop_ev.wait(0.4)
                        continue
                    # IMMDeviceEnumerator::GetDefaultAudioEndpoint (index 4): eRender=0, eConsole=0
                    get_default = _vtable_fn(
                        enum_ptr, 4, ctypes.c_long, ctypes.c_int, ctypes.c_int, ctypes.POINTER(ctypes.c_void_p)
                    )
                    if get_default(enum_ptr, 0, 0, ctypes.byref(dev_ptr)) != 0 or not dev_ptr.value:
                        self._stop_ev.wait(0.4)
                        continue

                    # IMMDevice::Activate (index 3)
                    activate = _vtable_fn(
                        dev_ptr, 3, ctypes.c_long, ctypes.POINTER(_GUID), wt.DWORD, ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)
                    )
                    if (
                        activate(dev_ptr, ctypes.byref(iid_audio_client), _CLSCTX_ALL, None, ctypes.byref(client_ptr)) != 0
                        or not client_ptr.value
                    ):
                        self._stop_ev.wait(0.4)
                        continue

                    # IAudioClient::GetMixFormat (index 8)
                    get_mix = _vtable_fn(client_ptr, 8, ctypes.c_long, ctypes.POINTER(ctypes.POINTER(_WAVEFORMATEX)))
                    if get_mix(client_ptr, ctypes.byref(pwfx)) != 0 or not pwfx:
                        self._stop_ev.wait(0.4)
                        continue

                    wfx = pwfx.contents
                    channels = int(wfx.nChannels)
                    sample_rate = int(wfx.nSamplesPerSec)
                    bits_per_sample = int(wfx.wBitsPerSample)
                    block_align = int(wfx.nBlockAlign)
                    if channels <= 0 or sample_rate <= 0 or block_align <= 0:
                        self.last_error = "Formato WASAPI inválido"
                        self._stop_ev.wait(0.4)
                        continue
                    is_float = wfx.wFormatTag == _WAVE_FORMAT_IEEE_FLOAT
                    if wfx.wFormatTag == _WAVE_FORMAT_EXTENSIBLE:
                        ext = ctypes.cast(pwfx, ctypes.POINTER(_WAVEFORMATEXTENSIBLE)).contents
                        is_float = ext.SubFormat.Data1 == _IEEE_FLOAT_SUBFORMAT_DATA1

                    self.device_channels = channels
                    self.device_sample_rate = sample_rate

                    # IAudioClient::Initialize (index 3)
                    init_fn = _vtable_fn(
                        client_ptr,
                        3,
                        ctypes.c_long,
                        ctypes.c_int,
                        wt.DWORD,
                        ctypes.c_longlong,
                        ctypes.c_longlong,
                        ctypes.POINTER(_WAVEFORMATEX),
                        ctypes.c_void_p,
                    )
                    hr = init_fn(
                        client_ptr,
                        _AUDCLNT_SHAREMODE_SHARED,
                        _AUDCLNT_STREAMFLAGS_LOOPBACK,
                        10_000_000,  # 1s buffer
                        0,
                        pwfx,
                        None,
                    )
                    if hr != 0:
                        self.last_error = f"WASAPI Initialize hr={hex(hr & 0xFFFFFFFF)}"
                        self._stop_ev.wait(0.5)
                        continue

                    # IAudioClient::GetService (index 14)
                    get_svc = _vtable_fn(
                        client_ptr, 14, ctypes.c_long, ctypes.POINTER(_GUID), ctypes.POINTER(ctypes.c_void_p)
                    )
                    if get_svc(client_ptr, ctypes.byref(iid_capture_client), ctypes.byref(cap_ptr)) != 0 or not cap_ptr.value:
                        self._stop_ev.wait(0.4)
                        continue

                    start_fn = _vtable_fn(client_ptr, 10, ctypes.c_long)
                    stop_fn = _vtable_fn(client_ptr, 11, ctypes.c_long)
                    get_next_pkt = _vtable_fn(cap_ptr, 5, ctypes.c_long, ctypes.POINTER(wt.UINT))
                    get_buf = _vtable_fn(
                        cap_ptr,
                        3,
                        ctypes.c_long,
                        ctypes.POINTER(ctypes.c_void_p),
                        ctypes.POINTER(wt.UINT),
                        ctypes.POINTER(wt.DWORD),
                        ctypes.POINTER(ctypes.c_uint64),
                        ctypes.POINTER(ctypes.c_uint64),
                    )
                    rel_buf = _vtable_fn(cap_ptr, 4, ctypes.c_long, wt.UINT)

                    if start_fn(client_ptr) != 0:
                        self._stop_ev.wait(0.4)
                        continue
                    started = True
                    self.last_error = ""
                    pcm_accum = bytearray()

                    while not self._stop_ev.is_set():
                        pkt_len = wt.UINT(0)
                        hr_pkt = get_next_pkt(cap_ptr, ctypes.byref(pkt_len))
                        if hr_pkt == _AUDCLNT_E_DEVICE_INVALIDATED or hr_pkt < 0:
                            break
                        if pkt_len.value == 0:
                            if self._stop_ev.wait(0.01):
                                break
                            continue
                        while pkt_len.value > 0 and not self._stop_ev.is_set():
                            data_ptr = ctypes.c_void_p()
                            num_frames = wt.UINT(0)
                            flags = wt.DWORD(0)
                            hr_b = get_buf(
                                cap_ptr,
                                ctypes.byref(data_ptr),
                                ctypes.byref(num_frames),
                                ctypes.byref(flags),
                                None,
                                None,
                            )
                            if hr_b != 0:
                                break
                            try:
                                n_fr = int(num_frames.value)
                                if n_fr > 0 and not (flags.value & _AUDCLNT_BUFFERFLAGS_SILENT) and data_ptr.value:
                                    n_bytes = n_fr * block_align
                                    raw = ctypes.string_at(data_ptr.value, n_bytes)
                                    pcm16 = convert_and_resample_to_pcm16_16k(
                                        raw,
                                        channels=channels,
                                        sample_rate=sample_rate,
                                        bits_per_sample=bits_per_sample,
                                        is_float=is_float,
                                    )
                                    if pcm16:
                                        pcm_accum.extend(pcm16)
                                        while len(pcm_accum) >= FRAME_BYTES_20MS:
                                            self._enqueue_frame(bytes(pcm_accum[:FRAME_BYTES_20MS]))
                                            del pcm_accum[:FRAME_BYTES_20MS]
                            finally:
                                with contextlib.suppress(Exception):
                                    rel_buf(cap_ptr, num_frames.value)
                            hr_pkt = get_next_pkt(cap_ptr, ctypes.byref(pkt_len))
                            if hr_pkt != 0:
                                break
                    if started:
                        with contextlib.suppress(Exception):
                            stop_fn(client_ptr)
                except Exception as exc:
                    self.last_error = f"{type(exc).__name__}: {str(exc)[:120]}"
                    self._stop_ev.wait(0.4)
                finally:
                    if pwfx and ole32 is not None:
                        with contextlib.suppress(Exception):
                            ole32.CoTaskMemFree(pwfx)
                    _com_release(cap_ptr)
                    _com_release(client_ptr)
                    _com_release(dev_ptr)
                    _com_release(enum_ptr)
        except Exception as exc:
            self.last_error = f"{type(exc).__name__}: {str(exc)[:120]}"
        finally:
            self.running = False
            if com_inited and ole32 is not None:
                with contextlib.suppress(Exception):
                    ole32.CoUninitialize()
