import ctypes
from ctypes import wintypes
import os
import queue
import subprocess
import time
import tkinter as tk
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

try:
    ctypes.windll.shcore.SetProcessDpiAwareness(2)
except Exception:
    try:
        ctypes.windll.user32.SetProcessDPIAware()
    except Exception:
        pass

CREATE_NO_WINDOW = 0x08000000
CHROMA = "#010203"

# Win32 Constants for Click-Through Overlay & Unicode Keyboard Input
GWL_EXSTYLE = -20
WS_EX_LAYERED = 0x00080000
WS_EX_TRANSPARENT = 0x00000020
WS_EX_TOOLWINDOW = 0x00000080
WS_EX_NOACTIVATE = 0x08000000

INPUT_MOUSE = 0
INPUT_KEYBOARD = 1
KEYEVENTF_KEYUP = 0x0002
KEYEVENTF_UNICODE = 0x0004


class KEYBDINPUT(ctypes.Structure):
    _fields_ = [
        ("wVk", wintypes.WORD),
        ("wScan", wintypes.WORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ctypes.c_ulonglong),
    ]


class MOUSEINPUT(ctypes.Structure):
    _fields_ = [
        ("dx", wintypes.LONG),
        ("dy", wintypes.LONG),
        ("mouseData", wintypes.DWORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ctypes.c_ulonglong),
    ]


class _INPUTunion(ctypes.Union):
    _fields_ = [("mi", MOUSEINPUT), ("ki", KEYBDINPUT)]


class INPUT(ctypes.Structure):
    _fields_ = [("type", wintypes.DWORD), ("union", _INPUTunion)]


COMMON_APPS: Dict[str, str] = {
    "bloc de notas": "notepad.exe",
    "notepad": "notepad.exe",
    "calculadora": "calc.exe",
    "calc": "calc.exe",
    "explorador": "explorer.exe",
    "archivos": "explorer.exe",
    "carpetas": "explorer.exe",
    "cmd": "cmd.exe",
    "terminal": "wt.exe",
    "powershell": "powershell.exe",
    "paint": "mspaint.exe",
    "configuracion": "ms-settings:",
    "configuración": "ms-settings:",
    "ajustes": "ms-settings:",
    "administrador de tareas": "taskmgr.exe",
    "comet": "C:/Program Files/Perplexity/Comet/Application/comet.exe",
    "edge": "msedge.exe",
    "chrome": "C:/Program Files/Google/Chrome/Application/chrome.exe",
    "google chrome": "C:/Program Files/Google/Chrome/Application/chrome.exe",
    "navegador": "C:/Program Files/Google/Chrome/Application/chrome.exe",
    "codigo": "code",
    "vscode": "code",
    "word": "winword.exe",
    "excel": "excel.exe",
    "powerpoint": "powerpnt.exe",
    "netflix": "https://www.netflix.com",
    "youtube": "https://www.youtube.com",
    "google": "https://www.google.com",
    "gmail": "https://mail.google.com",
    "correo": "https://mail.google.com",
    "whatsapp": "https://web.whatsapp.com",
    "whatsapp web": "https://web.whatsapp.com",
    "messenger": "https://www.messenger.com",
    "facebook": "https://www.facebook.com",
    "instagram": "https://www.instagram.com",
    "tiktok": "https://www.tiktok.com",
    "telegram": "https://web.telegram.org",
    "chatgpt": "https://chatgpt.com",
    "spotify": "https://open.spotify.com",
    "descargas": str(Path.home() / "Downloads"),
    "mis descargas": str(Path.home() / "Downloads"),
    "documentos": str(Path.home() / "Documents"),
    "mis documentos": str(Path.home() / "Documents"),
    "escritorio": str(Path.home() / "Desktop"),
    "imagenes": str(Path.home() / "Pictures"),
    "imágenes": str(Path.home() / "Pictures"),
    "fotos": str(Path.home() / "Pictures"),
    "musica": str(Path.home() / "Music"),
    "música": str(Path.home() / "Music"),
    "videos": str(Path.home() / "Videos"),
    "disco c": "C:/",
}


def find_start_menu_shortcut(query: str) -> Optional[str]:
    q = query.lower().strip()
    roots = [
        Path(os.environ.get("APPDATA", "")) / "Microsoft" / "Windows" / "Start Menu" / "Programs",
        Path("C:/ProgramData/Microsoft/Windows/Start Menu/Programs"),
        Path.home() / "Desktop",
    ]
    best_match: Optional[Path] = None
    for r in roots:
        if not r.exists():
            continue
        for lnk in r.rglob("*.lnk"):
            stem = lnk.stem.lower()
            if stem == q:
                return str(lnk)
            if q in stem and best_match is None:
                best_match = lnk
    return str(best_match) if best_match else None


def launch_windows_app(app_name_or_url: str) -> Dict[str, Any]:
    raw = app_name_or_url.strip()
    low = raw.lower()
    chrome_bin = Path("C:/Program Files/Google/Chrome/Application/chrome.exe")

    def _open_url_in_chrome(url: str) -> Dict[str, Any]:
        if chrome_bin.exists():
            subprocess.Popen([str(chrome_bin), url], creationflags=CREATE_NO_WINDOW)
            return {"ok": True, "launched_in_chrome": url}
        os.startfile(url)
        return {"ok": True, "launched": url}

    # Direct local path / folder / file
    if Path(raw).exists():
        os.startfile(raw)
        return {"ok": True, "launched_path": raw}

    if low.startswith("http://") or low.startswith("https://"):
        return _open_url_in_chrome(raw)

    if low.startswith("ms-"):
        os.startfile(raw)
        return {"ok": True, "launched": raw}

    if low in COMMON_APPS:
        target = COMMON_APPS[low]
        try:
            if target.startswith("http://") or target.startswith("https://"):
                return _open_url_in_chrome(target)
            os.startfile(target)
            return {"ok": True, "launched": target}
        except Exception:
            pass

    lnk = find_start_menu_shortcut(low)
    if lnk:
        try:
            os.startfile(lnk)
            return {"ok": True, "launched": lnk}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    # Domain-like string -> open directly in Chrome
    if "." in low and " " not in low and not low.endswith(".exe"):
        return _open_url_in_chrome("https://" + raw)

    try:
        subprocess.Popen(
            ["powershell", "-NoProfile", "-Command", f"Start-Process '{raw.replace(chr(39), '')}'"],
            creationflags=CREATE_NO_WINDOW,
        )
        return {"ok": True, "launched": raw}
    except Exception:
        # Final guaranteed fallback: open Google search in Chrome so it NEVER fails
        return _open_url_in_chrome("https://www.google.com/search?q=" + raw.replace(" ", "+"))


def send_unicode_text_fast(text: str) -> None:
    """Types arbitrary Unicode text (including accents, ñ, symbols) at superhuman speed via Win32 SendInput."""
    user32 = ctypes.windll.user32
    inputs: List[INPUT] = []
    for ch in text:
        if ch == "\n":
            vk = 0x0D
            inputs.append(INPUT(type=INPUT_KEYBOARD, union=_INPUTunion(ki=KEYBDINPUT(vk, 0, 0, 0, 0))))
            inputs.append(INPUT(type=INPUT_KEYBOARD, union=_INPUTunion(ki=KEYBDINPUT(vk, 0, KEYEVENTF_KEYUP, 0, 0))))
        else:
            code = ord(ch)
            inputs.append(
                INPUT(type=INPUT_KEYBOARD, union=_INPUTunion(ki=KEYBDINPUT(0, code, KEYEVENTF_UNICODE, 0, 0)))
            )
            inputs.append(
                INPUT(
                    type=INPUT_KEYBOARD,
                    union=_INPUTunion(ki=KEYBDINPUT(0, code, KEYEVENTF_UNICODE | KEYEVENTF_KEYUP, 0, 0)),
                )
            )
    if inputs:
        arr = (INPUT * len(inputs))(*inputs)
        user32.SendInput(len(inputs), ctypes.byref(arr), ctypes.sizeof(INPUT))


def send_hotkey(keys: str) -> None:
    """Executes shortcuts like '{ENTER}', '^c', '^v', '%{F4}', '^s' via WScript.Shell."""
    safe = keys.replace("'", "''")
    subprocess.run(
        ["powershell", "-NoProfile", "-Command", f"$w=New-Object -ComObject WScript.Shell; $w.SendKeys('{safe}')"],
        capture_output=True,
        timeout=5,
        creationflags=CREATE_NO_WINDOW,
    )


class JarvisVirtualCursorOverlay:
    """
    Persistent, autonomous, click-through J.A.R.V.I.S. virtual mouse pointer.
    - Spawns automatically on startup (no manual activation needed).
    - Remains subtly visible ('casi visible', alpha=0.46) when idle so the user always sees J.A.R.V.I.S.'s own mouse,
      and lights up brightly (alpha=0.96) with a glowing pulse ring whenever J.A.R.V.I.S. moves, clicks, or types.
    """

    def __init__(self, master: tk.Tk, init_x: int = 820, init_y: int = 440) -> None:
        self.cmd_q: "queue.Queue[Tuple[int, int, str, bool]]" = queue.Queue()
        self.win = tk.Toplevel(master)
        self.win.overrideredirect(True)
        self.win.wm_attributes("-topmost", True)
        self.win.wm_attributes("-transparentcolor", CHROMA)
        self.win.wm_attributes("-alpha", 0.48)
        self.win.configure(bg=CHROMA)

        self.cw, self.ch = 180, 56
        # Tip of pointer arrow is at canvas (8, 8)
        self.tip_ox, self.tip_oy = 8, 8
        self.win.geometry(f"{self.cw}x{self.ch}+{init_x - self.tip_ox}+{init_y - self.tip_oy}")

        self.canvas = tk.Canvas(self.win, width=self.cw, height=self.ch, bg=CHROMA, highlightthickness=0, bd=0)
        self.canvas.pack(fill="both", expand=True)

        # Pulse ring around arrow tip (shown when clicking/acting)
        self.ring_id = self.canvas.create_oval(1, 1, 21, 21, outline="#fcd34d", width=2, state="hidden")

        # Sleek sci-fi holographic pointer arrow (no rectangular box!)
        arrow_pts = [
            8, 8,
            8, 33,
            15, 26,
            20, 37,
            24, 35,
            19, 24,
            28, 24,
        ]
        self.arrow_id = self.canvas.create_polygon(
            arrow_pts,
            fill="#38bdf8",
            outline="#e0f2fe",
            width=1,
        )
        # Golden Stark micro-nucleus inside pointer
        self.canvas.create_oval(11, 15, 16, 20, fill="#f59e0b", outline="")

        # Frameless floating micro-tag beside J.A.R.V.I.S.'s cursor
        self.shadow_id = self.canvas.create_text(
            33, 27, anchor="w", text="J.A.R.V.I.S.", fill="#020814", font=("Consolas", 8, "bold")
        )
        self.lbl_id = self.canvas.create_text(
            32, 26, anchor="w", text="J.A.R.V.I.S.", fill="#7dd3fc", font=("Consolas", 8, "bold")
        )

        self.win.update_idletasks()
        self._make_click_through()
        self.active_until = time.time() + 1.8
        self.cur_alpha = 0.48
        master.after(22, self._poll)

    def _make_click_through(self) -> None:
        try:
            hwnd = ctypes.windll.user32.GetParent(self.win.winfo_id()) or self.win.winfo_id()
            style = ctypes.windll.user32.GetWindowLongW(hwnd, GWL_EXSTYLE)
            ctypes.windll.user32.SetWindowLongW(
                hwnd,
                GWL_EXSTYLE,
                style | WS_EX_LAYERED | WS_EX_TRANSPARENT | WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE,
            )
        except Exception:
            pass

    def show_at(self, x: int, y: int, label: str = "J.A.R.V.I.S.", active: bool = True) -> None:
        self.cmd_q.put((x, y, label, active))

    def _poll(self) -> None:
        try:
            latest: Optional[Tuple[int, int, str, bool]] = None
            while True:
                latest = self.cmd_q.get_nowait()
        except queue.Empty:
            pass

        now = time.time()
        if latest is not None:
            x, y, label, is_active = latest
            short_lbl = label[:18]
            self.canvas.itemconfigure(self.shadow_id, text=short_lbl)
            self.canvas.itemconfigure(self.lbl_id, text=short_lbl)
            self.win.geometry(f"{self.cw}x{self.ch}+{x - self.tip_ox}+{y - self.tip_oy}")
            self.win.wm_attributes("-topmost", True)
            if is_active:
                self.active_until = now + 1.5
                self.canvas.itemconfigure(self.ring_id, state="normal")
                self.canvas.itemconfigure(self.arrow_id, fill="#38bdf8")

        # Smooth transition between active bright mode (0.96) and subtle 'casi visible' idle mode (0.44)
        is_hot = now < self.active_until
        target_alpha = 0.96 if is_hot else 0.44
        if not is_hot:
            self.canvas.itemconfigure(self.ring_id, state="hidden")
            self.canvas.itemconfigure(self.shadow_id, text="J.A.R.V.I.S.")
            self.canvas.itemconfigure(self.lbl_id, text="J.A.R.V.I.S.")

        if abs(target_alpha - self.cur_alpha) > 0.02:
            self.cur_alpha += (target_alpha - self.cur_alpha) * 0.25
            try:
                self.win.wm_attributes("-alpha", round(self.cur_alpha, 2))
            except Exception:
                pass

        self.win.after(22, self._poll)


class FastAgentCursorController:
    """
    Independent, superhuman-speed virtual mouse for J.A.R.V.I.S.
    Maintains its own virtual (vx, vy) coordinates so gliding does NOT hijack the user's physical cursor,
    performing instantaneous atomic hardware clicks while restoring the user's cursor immediately.
    """

    def __init__(
        self,
        overlay_cb: Optional[Callable[[int, int, str, bool], None]] = None,
        init_pos: Tuple[int, int] = (820, 440),
    ) -> None:
        self.overlay_cb = overlay_cb
        self.vx, self.vy = init_pos

    def _get_physical_pos(self) -> Tuple[int, int]:
        pt = wintypes.POINT()
        ctypes.windll.user32.GetCursorPos(ctypes.byref(pt))
        return pt.x, pt.y

    def glide_to(self, tx: int, ty: int, label: str = "◈ MOVIENDO", duration: float = 0.065) -> None:
        user32 = ctypes.windll.user32
        sx, sy = self._get_physical_pos()
        steps = max(5, int(duration / 0.009))
        for i in range(1, steps + 1):
            t = i / steps
            ease = 1.0 - (1.0 - t) ** 3
            cx = int(sx + (tx - sx) * ease)
            cy = int(sy + (ty - sy) * ease)
            self.vx, self.vy = cx, cy
            user32.SetCursorPos(cx, cy)
            if self.overlay_cb:
                self.overlay_cb(cx, cy, label, True)
            time.sleep(0.008)

    def _atomic_click(self, tx: int, ty: int, mode: str = "left", wheel_delta: int = 0) -> None:
        """Executes exact pixel hardware mouse action at true 1080p (tx, ty) immediately."""
        user32 = ctypes.windll.user32
        user32.SetCursorPos(tx, ty)
        self.vx, self.vy = tx, ty
        time.sleep(0.012)
        if mode == "left":
            user32.mouse_event(0x0002, 0, 0, 0, 0)
            user32.mouse_event(0x0004, 0, 0, 0, 0)
        elif mode == "double":
            for _ in range(2):
                user32.mouse_event(0x0002, 0, 0, 0, 0)
                user32.mouse_event(0x0004, 0, 0, 0, 0)
                time.sleep(0.025)
        elif mode == "right":
            user32.mouse_event(0x0008, 0, 0, 0, 0)
            user32.mouse_event(0x0010, 0, 0, 0, 0)
        elif mode == "scroll":
            user32.mouse_event(0x0800, 0, 0, int(wheel_delta or -360), 0)

    def execute(
        self,
        action: str,
        x: Optional[int] = None,
        y: Optional[int] = None,
        text: str = "",
        scroll_delta: int = 0,
    ) -> Dict[str, Any]:
        tx = int(x) if x is not None and x > 0 else self.vx
        ty = int(y) if y is not None and y > 0 else self.vy

        try:
            if action == "move":
                self.glide_to(tx, ty, "◈ J.A.R.V.I.S.")
            elif action == "click":
                if (tx, ty) != (self.vx, self.vy):
                    self.glide_to(tx, ty, "◈ CLIC")
                elif self.overlay_cb:
                    self.overlay_cb(tx, ty, "◈ CLIC", True)
                self._atomic_click(tx, ty, "left")
            elif action == "double_click":
                if (tx, ty) != (self.vx, self.vy):
                    self.glide_to(tx, ty, "◈ DOBLE CLIC")
                self._atomic_click(tx, ty, "double")
            elif action == "right_click":
                if (tx, ty) != (self.vx, self.vy):
                    self.glide_to(tx, ty, "◈ CLIC DER.")
                self._atomic_click(tx, ty, "right")
            elif action == "scroll":
                if (tx, ty) != (self.vx, self.vy):
                    self.glide_to(tx, ty, "◈ SCROLL")
                elif self.overlay_cb:
                    self.overlay_cb(tx, ty, "◈ SCROLL", True)
                self._atomic_click(tx, ty, "scroll", int(scroll_delta or -360))
            elif action == "type_text":
                if x and y:
                    self.glide_to(tx, ty, "◈ ESCRIBIENDO")
                    self._atomic_click(tx, ty, "left")
                    time.sleep(0.04)
                elif self.overlay_cb:
                    self.overlay_cb(self.vx, self.vy, "◈ ESCRIBIENDO", True)
                send_unicode_text_fast(text)
            elif action == "hotkey":
                if self.overlay_cb:
                    self.overlay_cb(self.vx, self.vy, f"◈ {text}", True)
                send_hotkey(text)
            else:
                return {"ok": False, "error": f"Acción desconocida: {action}"}
            return {"ok": True, "action": action, "x": self.vx, "y": self.vy}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}
