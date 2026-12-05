import ctypes
import io
import tempfile
import threading
import time
from pathlib import Path
from typing import Dict, List, Optional

from PIL import Image

# CRITICAL: Enable Per-Monitor DPI Awareness so screen metrics & clicks match true 1920x1080 pixels!
try:
    ctypes.windll.shcore.SetProcessDpiAwareness(2)
except Exception:
    try:
        ctypes.windll.user32.SetProcessDPIAware()
    except Exception:
        pass

try:
    import mss
except ImportError:
    mss = None

try:
    from PIL import ImageGrab
except ImportError:
    ImageGrab = None

LIVE_FRAME_PATH = Path(tempfile.gettempdir()) / "jarvis_live_monitor.jpg"


def get_true_screen_size() -> tuple:
    u = ctypes.windll.user32
    return int(u.GetSystemMetrics(0)), int(u.GetSystemMetrics(1))


def get_active_window_title() -> str:
    try:
        user32 = ctypes.windll.user32
        hwnd = user32.GetForegroundWindow()
        if not hwnd:
            return "Escritorio de Windows"
        length = user32.GetWindowTextLengthW(hwnd)
        if length <= 0:
            return "Escritorio de Windows"
        buf = ctypes.create_unicode_buffer(length + 1)
        user32.GetWindowTextW(hwnd, buf, length + 1)
        title = buf.value.strip()
        return title if title else "Escritorio de Windows"
    except Exception:
        return "Escritorio de Windows"


def get_visible_windows_list(limit: int = 14) -> List[str]:
    titles: List[str] = []
    try:
        user32 = ctypes.windll.user32
        WNDENUMPROC = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)

        def enum_cb(hwnd: int, _lparam: int) -> bool:
            if user32.IsWindowVisible(hwnd):
                length = user32.GetWindowTextLengthW(hwnd)
                if length > 1:
                    buf = ctypes.create_unicode_buffer(length + 1)
                    user32.GetWindowTextW(hwnd, buf, length + 1)
                    t = buf.value.strip()
                    if t and t not in ("Program Manager", "J.A.R.V.I.S. 3D Floating Core"):
                        titles.append(t)
            return True

        user32.EnumWindows(WNDENUMPROC(enum_cb), 0)
    except Exception:
        pass
    seen: List[str] = []
    for t in titles:
        if t not in seen:
            seen.append(t)
        if len(seen) >= limit:
            break
    return seen


class ContinuousMonitorVision:
    """
    Continuously captures the user's true full-resolution 1920x1080 monitor (including Taskbar icons & avatars).
    Maintains:
    - `hi_jpeg` (full 1920x1080 sharp JPEG) for pixel-exact GUI clicking, taskbar badges & Chrome profile avatars.
    - `jpeg` (compact 1024x576 JPEG) for lightweight continuous Live WebSocket streaming.
    """

    def __init__(self) -> None:
        self.enabled: bool = True
        self.latest_jpeg: Optional[bytes] = None
        self.latest_hi_jpeg: Optional[bytes] = None
        self.latest_timestamp: float = 0.0
        self.active_window: str = "Escritorio"
        self._running: bool = False
        self._lock = threading.Lock()

    def start(self) -> None:
        if self._running:
            return
        self._running = True
        threading.Thread(target=self._capture_loop, daemon=True).start()

    def stop(self) -> None:
        self._running = False

    def grab_fresh_hd_jpeg(self) -> Optional[bytes]:
        """Captures an immediate zero-lag 1080p frame right now for fast autonomous GUI actions."""
        img = self._grab_pil_image()
        if img is None:
            with self._lock:
                return self.latest_hi_jpeg or self.latest_jpeg
        buf = io.BytesIO()
        img.save(buf, format="JPEG", quality=82)
        data = buf.getvalue()
        with self._lock:
            self.latest_hi_jpeg = data
            self.latest_timestamp = time.time()
        return data

    def get_snapshot(self) -> Dict[str, object]:
        with self._lock:
            return {
                "jpeg": self.latest_jpeg,
                "hi_jpeg": self.latest_hi_jpeg or self.latest_jpeg,
                "active_window": self.active_window,
                "visible_windows": get_visible_windows_list(12),
                "frame_path": str(LIVE_FRAME_PATH) if LIVE_FRAME_PATH.exists() else "",
                "age_sec": round(time.time() - self.latest_timestamp, 2) if self.latest_timestamp else 999,
            }

    def _grab_pil_image(self) -> Optional[Image.Image]:
        if mss is not None:
            try:
                with mss.mss() as sct:
                    mon = sct.monitors[1] if len(sct.monitors) > 1 else sct.monitors[0]
                    raw = sct.grab(mon)
                    return Image.frombytes("RGB", raw.size, raw.bgra, "raw", "BGRX")
            except Exception:
                pass
        if ImageGrab is not None:
            try:
                return ImageGrab.grab()
            except Exception:
                pass
        return None

    def _capture_loop(self) -> None:
        while self._running:
            if not self.enabled:
                time.sleep(0.5)
                continue
            try:
                win_title = get_active_window_title()
                img = self._grab_pil_image()
                if img is not None:
                    # Sharp Full-HD JPEG for precision GUI agent & taskbar/avatar recognition
                    hi_buf = io.BytesIO()
                    img.save(hi_buf, format="JPEG", quality=80)
                    hi_bytes = hi_buf.getvalue()
                    LIVE_FRAME_PATH.write_bytes(hi_bytes)

                    # Lightweight stream frame for continuous background voice-video context
                    lo = img.copy()
                    lo.thumbnail((1024, 576), Image.Resampling.BILINEAR)
                    lo_buf = io.BytesIO()
                    lo.save(lo_buf, format="JPEG", quality=72)
                    lo_bytes = lo_buf.getvalue()

                    with self._lock:
                        self.latest_hi_jpeg = hi_bytes
                        self.latest_jpeg = lo_bytes
                        self.latest_timestamp = time.time()
                        self.active_window = win_title
                else:
                    with self._lock:
                        self.active_window = win_title
            except Exception:
                pass
            time.sleep(1.0)
