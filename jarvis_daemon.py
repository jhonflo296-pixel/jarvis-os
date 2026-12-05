import ctypes
import math
import os

try:
    ctypes.windll.shcore.SetProcessDpiAwareness(2)
except Exception:
    try:
        ctypes.windll.user32.SetProcessDPIAware()
    except Exception:
        pass
import queue
import subprocess
import sys
import tempfile

# Guard stdout/stderr under windowless `pythonw.exe` so background libraries never fail on None streams
_LOG_PATH = os.path.join(tempfile.gettempdir(), "jarvis_runtime.log")
if sys.stdout is None:
    sys.stdout = open(_LOG_PATH, "a", encoding="utf-8", buffering=1)
if sys.stderr is None:
    sys.stderr = open(_LOG_PATH, "a", encoding="utf-8", buffering=1)
import threading
import time
import tkinter as tk
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from PIL import Image, ImageDraw, ImageTk

from agent_cursor import JarvisVirtualCursorOverlay
from jarvis_system_suite import get_ram_load_percent
from live_seaglass_bridge import RealtimeJarvisCore
from screen_vision import get_active_window_title

BASE_DIR = Path(__file__).parent.resolve()
PID_FILE = Path(tempfile.gettempdir()) / "jarvis_os_daemon.pid"
CREATE_NO_WINDOW = 0x08000000

# Exact Win32 color-key for 100% frameless floating 3D transparency (NO box, NO border)
CHROMA = "#010203"
CHROMA_RGB = (1, 2, 3)

GWL_EXSTYLE = -20
WS_EX_TOOLWINDOW = 0x00000080
WS_EX_NOACTIVATE = 0x08000000
HWND_BOTTOM = 1
SWP_BACKGROUND_FLAGS = 0x0001 | 0x0002 | 0x0010 | 0x0400  # NOSIZE | NOMOVE | NOACTIVATE | NOSENDCHANGING


def enforce_single_instance() -> None:
    my_pid = os.getpid()
    if PID_FILE.exists():
        try:
            old_pid = int(PID_FILE.read_text().strip())
            if old_pid != my_pid:
                subprocess.run(
                    ["taskkill", "/PID", str(old_pid), "/F", "/T"],
                    capture_output=True,
                    timeout=4,
                    creationflags=CREATE_NO_WINDOW,
                )
        except Exception:
            pass
    PID_FILE.write_text(str(my_pid))


def get_toplevel_hwnd(widget: tk.Misc) -> int:
    user32 = ctypes.windll.user32
    wid = widget.winfo_id()
    parent = user32.GetParent(wid)
    return int(parent) if parent else int(wid)


def configure_desktop_background_window(widget: tk.Misc) -> int:
    """Pins the floating 3D J.A.R.V.I.S. hologram to the Desktop layer (HWND_BOTTOM), behind all apps & folders."""
    user32 = ctypes.windll.user32
    hwnd = get_toplevel_hwnd(widget)
    try:
        ex_style = user32.GetWindowLongW(hwnd, GWL_EXSTYLE)
        user32.SetWindowLongW(hwnd, GWL_EXSTYLE, ex_style | WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE)
        user32.SetWindowPos(hwnd, HWND_BOTTOM, 0, 0, 0, 0, SWP_BACKGROUND_FLAGS)
    except Exception:
        pass
    return hwnd


def pin_hwnd_bottom(hwnd: int) -> None:
    try:
        ctypes.windll.user32.SetWindowPos(hwnd, HWND_BOTTOM, 0, 0, 0, 0, SWP_BACKGROUND_FLAGS)
    except Exception:
        pass


class HologramLauncher:
    def __init__(self) -> None:
        self.proc: Optional[subprocess.Popen] = None

    def open(self, args: Dict[str, Any]) -> None:
        self.close()
        pyw = Path(sys.executable).with_name("pythonw.exe")
        exe = str(pyw if pyw.exists() else sys.executable)
        nodes = ",".join(args.get("nodes_labels") or [])
        cmd = [
            exe,
            str(BASE_DIR / "hologram_popup.py"),
            "--preset",
            str(args.get("preset", "atom")),
            "--title",
            str(args.get("title", "PROYECCIÓN 3D")),
            "--subtitle",
            str(args.get("subtitle", "")),
            "--z",
            str(int(args.get("atomic_number") or 6)),
            "--nodes",
            nodes,
        ]
        self.proc = subprocess.Popen(cmd, cwd=str(BASE_DIR))

    def close(self) -> None:
        if self.proc and self.proc.poll() is None:
            try:
                self.proc.terminate()
            except Exception:
                pass
        self.proc = None


# Precompute 3D Fibonacci Neural Sphere vertices + nearest-neighbor 3D geodesic edges
def _build_3d_neural_sphere(n_points: int = 76) -> Tuple[List[Tuple[float, float, float]], List[Tuple[int, int]]]:
    pts: List[Tuple[float, float, float]] = []
    golden_angle = math.pi * (3.0 - math.sqrt(5.0))
    for i in range(n_points):
        y = 1.0 - (i / float(n_points - 1)) * 2.0
        radius = math.sqrt(max(0.0, 1.0 - y * y))
        theta = golden_angle * i
        x = math.cos(theta) * radius
        z = math.sin(theta) * radius
        pts.append((x, y, z))

    edges: List[Tuple[int, int]] = []
    for i in range(n_points):
        x1, y1, z1 = pts[i]
        for j in range(i + 1, n_points):
            x2, y2, z2 = pts[j]
            d2 = (x1 - x2) ** 2 + (y1 - y2) ** 2 + (z1 - z2) ** 2
            if d2 < 0.24:
                edges.append((i, j))
    return pts, edges


SPHERE_PTS, SPHERE_EDGES = _build_3d_neural_sphere(76)


def _rot_xyz(x: float, y: float, z: float, ax: float, ay: float, az: float) -> Tuple[float, float, float]:
    # Rotate around X
    cy, sy = math.cos(ax), math.sin(ax)
    y, z = y * cy - z * sy, y * sy + z * cy
    # Rotate around Y
    cx, sx = math.cos(ay), math.sin(ay)
    x, z = x * cx + z * sx, -x * sx + z * cx
    # Rotate around Z
    cz, sz = math.cos(az), math.sin(az)
    x, y = x * cz - y * sz, x * sz + y * cz
    return x, y, z


def render_floating_3d_jarvis_orb(
    width: int,
    height: int,
    cx: int,
    cy: int,
    phase: float,
    level: float,
    mode: str,
) -> Image.Image:
    """
    Renders a pure 3D perspective-projected J.A.R.V.I.S. Holographic Neural Sphere
    with ZERO rectangular box or frame — floating directly in mid-air via CHROMA_RGB.
    """
    img = Image.new("RGB", (width, height), CHROMA_RGB)
    draw = ImageDraw.Draw(img)

    # Dynamic color theme based on J.A.R.V.I.S. state
    if "SEAGLASS" in mode or "ACCIÓN" in mode:
        col_front = (192, 132, 252)   # Hyper-violet
        col_accent = (56, 189, 248)   # Electric cyan
        col_back = (42, 24, 78)
        col_core = (233, 213, 255)
    elif "HABLANDO" in mode:
        col_front = (56, 189, 248)    # Stark cyan
        col_accent = (251, 191, 36)   # Stark gold
        col_back = (10, 48, 82)
        col_core = (224, 242, 254)
    else:
        col_front = (245, 158, 11) if level > 0.08 else (56, 189, 248)
        col_accent = (251, 191, 36)   # Classic J.A.R.V.I.S. gold-orange matrix
        col_back = (12, 42, 70)
        col_core = (125, 211, 252)

    fov = 340.0
    base_r = 82.0 + level * 18.0

    # 1. Central clickable dark-energy core sphere (gives solid mouse-drag grip right inside the 3D orb, NO box!)
    core_bg_r = int(38 + level * 8)
    draw.ellipse(
        (cx - core_bg_r, cy - core_bg_r, cx + core_bg_r, cy + core_bg_r),
        fill=(4, 16, 32),
        outline=col_back,
        width=2,
    )

    # 2. Compute 3D rotated + audio-rippled neural sphere vertices
    proj_pts: List[Tuple[float, float, float]] = []
    for idx, (ux, uy, uz) in enumerate(SPHERE_PTS):
        # 3D acoustic ripple displacement across the sphere surface
        ripple = 1.0 + level * 0.24 * math.sin(phase * 5.2 + ux * 4.5 + uy * 3.8 + idx * 0.15)
        rx, ry, rz = _rot_xyz(
            ux * base_r * ripple,
            uy * base_r * ripple,
            uz * base_r * ripple,
            phase * 0.42,
            phase * 0.78,
            phase * 0.23,
        )
        scale = fov / (fov + rz)
        sx = cx + rx * scale
        sy = cy + ry * scale
        proj_pts.append((sx, sy, rz))

    # 3. Draw back-hemisphere geodesic edges first (depth-sorted 3D illusion)
    sorted_edges = sorted(
        SPHERE_EDGES,
        key=lambda e: (proj_pts[e[0]][2] + proj_pts[e[1]][2]) * 0.5,
        reverse=True,  # furthest Z (+rz) drawn first!
    )
    for i, j in sorted_edges:
        x1, y1, z1 = proj_pts[i]
        x2, y2, z2 = proj_pts[j]
        z_avg = (z1 + z2) * 0.5
        if z_avg > 15:
            c = col_back
            w = 1
        elif z_avg > -25:
            c = (
                (col_front[0] + col_back[0]) // 2,
                (col_front[1] + col_back[1]) // 2,
                (col_front[2] + col_back[2]) // 2,
            )
            w = 1
        else:
            c = col_front
            w = 2 if level > 0.12 else 1
        draw.line((x1, y1, x2, y2), fill=c, width=w)

    # 4. Draw 3D Gyroscopic Gimbal Orbital Rings (3 tilted 3D rings rotating in space)
    ring_specs = [
        (base_r * 1.24, phase * 1.15, 0.95, 0.35, col_accent, 2),
        (base_r * 1.38, -phase * 0.85, -0.65, 1.05, col_front, 2),
        (base_r * 0.66, phase * 1.65, 1.20, -0.50, col_core, 2),
    ]
    steps_ring = 56
    for rad, spin, tilt_x, tilt_y, rcol, rw in ring_specs:
        prev_pt: Optional[Tuple[float, float, float]] = None
        for k in range(steps_ring + 1):
            ang = (k / steps_ring) * math.tau + spin
            # Segmented holographic arc gaps for authentic Stark 3D look
            if (k % 14) in (12, 13):
                prev_pt = None
                continue
            lx = math.cos(ang) * rad
            ly = math.sin(ang) * rad
            lz = 0.0
            rx, ry, rz = _rot_xyz(lx, ly, lz, tilt_x, tilt_y, spin * 0.35)
            sc = fov / (fov + rz)
            px, py = cx + rx * sc, cy + ry * sc
            if prev_pt is not None:
                c_seg = rcol if rz < 12 else col_back
                w_seg = rw if rz < 0 else 1
                draw.line((prev_pt[0], prev_pt[1], px, py), fill=c_seg, width=w_seg)
            prev_pt = (px, py, rz)

    # 5. Glowing 3D Inner Reactor Nucleus + Front Vertices
    inner_r = int(13 + level * 14)
    mid_r = int(23 + level * 10)
    draw.ellipse((cx - mid_r, cy - mid_r, cx + mid_r, cy + mid_r), outline=col_accent, width=2)
    draw.ellipse((cx - inner_r, cy - inner_r, cx + inner_r, cy + inner_r), fill=col_core, outline=col_front, width=2)

    for sx, sy, rz in proj_pts:
        if rz < -18:
            nr = 2 if rz > -55 else 3
            nc = col_accent if int(sx + sy) % 3 == 0 else col_front
            draw.ellipse((sx - nr, sy - nr, sx + nr, sy + nr), fill=nc)

    return img


def run_desktop_background_jarvis() -> None:
    enforce_single_instance()
    ui_q: "queue.Queue[Dict[str, Any]]" = queue.Queue()
    holo = HologramLauncher()

    root = tk.Tk()
    root.title("J.A.R.V.I.S. 3D Floating Core")
    root.overrideredirect(True)
    root.wm_attributes("-topmost", False)
    root.wm_attributes("-transparentcolor", CHROMA)
    root.configure(bg=CHROMA)

    sw = root.winfo_screenwidth()
    sh = root.winfo_screenheight()
    W, H = 460, 350
    pos_x = (sw - W) // 2
    pos_y = (sh - H) // 2
    root.geometry(f"{W}x{H}+{pos_x}+{pos_y}")

    # Autonomous persistent J.A.R.V.I.S. virtual mouse (active & subtly visible right from startup!)
    init_cursor_pos = (sw // 2 + 150, sh // 2 + 10)
    cursor_overlay = JarvisVirtualCursorOverlay(root, init_x=init_cursor_pos[0], init_y=init_cursor_pos[1])

    state: Dict[str, Any] = {
        "status": "EN LÍNEA · ESCUCHANDO",
        "subtitle": "",
        "level": 0.0,
        "phase": 0.0,
        "watched": "Escritorio",
        "cursor_enabled": True,
    }

    def on_status(s: str) -> None:
        ui_q.put({"type": "status", "val": s})

    def on_subtitle(s: str) -> None:
        ui_q.put({"type": "subtitle", "val": s})

    def on_level(lvl: float) -> None:
        state["level"] = lvl

    def cursor_cb(cx: int, cy: int, label: str, active: bool = True) -> None:
        if state["cursor_enabled"]:
            cursor_overlay.show_at(cx, cy, label, active)

    core = RealtimeJarvisCore(
        on_status=on_status,
        on_subtitle=on_subtitle,
        on_level=on_level,
        on_open_hologram=holo.open,
        on_close_hologram=holo.close,
        cursor_overlay_cb=cursor_cb,
        cursor_init_pos=init_cursor_pos,
    )

    canvas = tk.Canvas(root, width=W, height=H, bg=CHROMA, highlightthickness=0, bd=0, cursor="fleur")
    canvas.pack(fill="both", expand=True)

    root.update_idletasks()
    bg_hwnd = configure_desktop_background_window(root)

    # Dragging the 3D sphere anywhere on the Desktop while keeping it strictly behind apps/folders
    drag_data = {"x": 0, "y": 0, "dragging": False}

    def on_drag_start(event: tk.Event) -> None:
        drag_data["x"] = event.x_root - root.winfo_x()
        drag_data["y"] = event.y_root - root.winfo_y()
        drag_data["dragging"] = True
        pin_hwnd_bottom(bg_hwnd)

    def on_drag_motion(event: tk.Event) -> None:
        if not drag_data["dragging"]:
            return
        nx = event.x_root - drag_data["x"]
        ny = event.y_root - drag_data["y"]
        nx = max(-W + 140, min(sw - 140, nx))
        ny = max(-40, min(sh - 120, ny))
        root.geometry(f"{W}x{H}+{nx}+{ny}")
        pin_hwnd_bottom(bg_hwnd)

    def on_drag_release(_event: tk.Event) -> None:
        drag_data["dragging"] = False
        pin_hwnd_bottom(bg_hwnd)

    canvas.bind("<ButtonPress-1>", on_drag_start)
    canvas.bind("<B1-Motion>", on_drag_motion)
    canvas.bind("<ButtonRelease-1>", on_drag_release)

    # Frameless circular holographic satellite nodes (NO rectangular buttons!)
    def quit_all(_e: Any = None) -> str:
        core.shutdown()
        holo.close()
        root.destroy()
        os._exit(0)
        return "break"

    def toggle_mic(_e: Any = None) -> str:
        core.mic_enabled = not core.mic_enabled
        pin_hwnd_bottom(bg_hwnd)
        return "break"

    def toggle_vision(_e: Any = None) -> str:
        core.vision.enabled = not core.vision.enabled
        pin_hwnd_bottom(bg_hwnd)
        return "break"

    def test_cursor(_e: Any = None) -> str:
        pin_hwnd_bottom(bg_hwnd)

        def _demo() -> None:
            cx, cy = sw // 2, sh // 2
            core.cursor.glide_to(min(sw - 140, cx + 180), max(120, cy - 110), "◈ CURSOR ACTIVO", duration=0.09)
            core.cursor.glide_to(cx, cy, "◈ J.A.R.V.I.S. LISTO", duration=0.09)

        threading.Thread(target=_demo, daemon=True).start()
        return "break"

    def test_holo(_e: Any = None) -> str:
        holo.open({"preset": "atom", "title": "NÚCLEO ATÓMICO STARK", "subtitle": "Proyección 3D Interactiva", "atomic_number": 26})
        pin_hwnd_bottom(bg_hwnd)
        return "break"

    photo_ref: Dict[str, Any] = {"img": None}
    last_checks = {"win_ts": 0.0, "z_ts": 0.0}
    ORB_CX, ORB_CY = W // 2, 148

    def _draw_orb_node(tag: str, x: int, y: int, symbol: str, ring_col: str, handler: Any) -> None:
        r = 13
        canvas.create_oval(x - r, y - r, x + r, y + r, fill="#041226", outline=ring_col, width=1, tags=("hud", tag))
        canvas.create_text(x, y, text=symbol, fill=ring_col, font=("Segoe UI Symbol", 9, "bold"), tags=("hud", tag))
        canvas.tag_bind(tag, "<ButtonPress-1>", handler)

    def tick() -> None:
        try:
            now = time.time()
            try:
                while True:
                    ev = ui_q.get_nowait()
                    if ev["type"] == "status":
                        state["status"] = ev["val"]
                    elif ev["type"] == "subtitle":
                        state["subtitle"] = ev["val"]
            except queue.Empty:
                pass

            if now - last_checks["z_ts"] > 0.45:
                last_checks["z_ts"] = now
                pin_hwnd_bottom(bg_hwnd)

            if now - last_checks["win_ts"] > 1.0:
                last_checks["win_ts"] = now
                wtitle = get_active_window_title()
                if len(wtitle) > 32:
                    wtitle = wtitle[:32] + "…"
                state["watched"] = wtitle if core.vision.enabled else "Pausa"

            state["phase"] += 0.045 + state["level"] * 0.14
            pil_img = render_floating_3d_jarvis_orb(W, H, ORB_CX, ORB_CY, state["phase"], state["level"], state["status"])
            tk_img = ImageTk.PhotoImage(pil_img)
            photo_ref["img"] = tk_img

            canvas.delete("hud")
            canvas.create_image(0, 0, anchor="nw", image=tk_img, tags="hud")

            # Floating frameless holographic text (shadow + bright cyan/gold glyph, ZERO background box)
            status_txt = f"◈ J.A.R.V.I.S. · {state['status']}"
            canvas.create_text(ORB_CX + 1, 279, text=status_txt, fill="#020814", font=("Consolas", 9, "bold"), tags="hud")
            canvas.create_text(
                ORB_CX,
                278,
                text=status_txt,
                fill="#fcd34d" if "HABLANDO" in state["status"] else "#38bdf8",
                font=("Consolas", 9, "bold"),
                tags="hud",
            )

            eye_txt = f"👁 {state['watched']} · SEAGLASS ALPHA"
            canvas.create_text(ORB_CX + 1, 296, text=eye_txt, fill="#020814", font=("Consolas", 8), tags="hud")
            canvas.create_text(ORB_CX, 295, text=eye_txt, fill="#7dd3fc", font=("Consolas", 8), tags="hud")

            if state["subtitle"]:
                sub = state["subtitle"]
                if len(sub) > 56:
                    sub = sub[:56] + "…"
                canvas.create_text(ORB_CX + 1, 315, text=sub, fill="#020814", font=("Segoe UI", 9, "bold"), tags="hud")
                canvas.create_text(ORB_CX, 314, text=sub, fill="#e0f2fe", font=("Segoe UI", 9, "bold"), tags="hud")

            # Floating circular micro-satellites around lower arc (click-enabled, frameless)
            y_sat = 336
            _draw_orb_node("sat_mic", ORB_CX - 68, y_sat, "🎙", "#10b981" if core.mic_enabled else "#ef4444", toggle_mic)
            _draw_orb_node("sat_vis", ORB_CX - 34, y_sat, "👁", "#38bdf8" if core.vision.enabled else "#64748b", toggle_vision)
            _draw_orb_node("sat_cur", ORB_CX, y_sat, "◈", "#f59e0b", test_cursor)
            _draw_orb_node("sat_holo", ORB_CX + 34, y_sat, "⚛", "#c084fc", test_holo)
            _draw_orb_node("sat_quit", ORB_CX + 68, y_sat, "✕", "#94a3b8", quit_all)
        except Exception:
            pass

        # Adaptive frame pacing: 33ms normal, 52ms under heavy RAM load (>88%) so foreground apps fly
        delay_ms = 52 if get_ram_load_percent() >= 88 else 33
        root.after(delay_ms, tick)

    def _boot_cursor_salute() -> None:
        time.sleep(0.35)
        core.cursor.glide_to(sw // 2 + 190, sh // 2 - 35, "◈ MOUSE PROPIO LISTO", duration=0.10)
        core.cursor.glide_to(init_cursor_pos[0], init_cursor_pos[1], "J.A.R.V.I.S.", duration=0.10)

    core.start()
    threading.Thread(target=_boot_cursor_salute, daemon=True).start()
    root.after(33, tick)
    root.mainloop()


if __name__ == "__main__":
    run_desktop_background_jarvis()
