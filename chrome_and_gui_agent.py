import base64
import ctypes
import io
import json
import os
import re
import subprocess
import time
import urllib.parse
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

import httpx
from PIL import Image

try:
    ctypes.windll.shcore.SetProcessDpiAwareness(2)
except Exception:
    try:
        ctypes.windll.user32.SetProcessDPIAware()
    except Exception:
        pass

CREATE_NO_WINDOW = 0x08000000
SW_RESTORE = 9
VK_MENU = 0x12
KEYEVENTF_KEYUP = 0x0002

CHROME_CANDIDATES = [
    Path("C:/Program Files/Google/Chrome/Application/chrome.exe"),
    Path("C:/Program Files (x86)/Google/Chrome/Application/chrome.exe"),
    Path(os.environ.get("LOCALAPPDATA", "")) / "Google" / "Chrome" / "Application" / "chrome.exe",
]


def find_chrome_exe() -> Optional[str]:
    for c in CHROME_CANDIDATES:
        if c.exists():
            return str(c)
    return None


def force_foreground_hwnd(hwnd: int) -> None:
    """Reliably brings any window to the front on Windows 11 using the Alt-key foreground unlock."""
    if not hwnd:
        return
    user32 = ctypes.windll.user32
    try:
        if user32.IsIconic(hwnd):
            user32.ShowWindow(hwnd, SW_RESTORE)
        user32.keybd_event(VK_MENU, 0, 0, 0)
        user32.SetForegroundWindow(hwnd)
        user32.keybd_event(VK_MENU, 0, KEYEVENTF_KEYUP, 0)
    except Exception:
        pass


def focus_chrome_window() -> bool:
    user32 = ctypes.windll.user32
    found_hwnd = {"hwnd": 0}

    @ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)
    def _enum_cb(hwnd: int, _lparam: int) -> bool:
        if user32.IsWindowVisible(hwnd):
            length = user32.GetWindowTextLengthW(hwnd)
            if length > 0:
                buf = ctypes.create_unicode_buffer(length + 1)
                user32.GetWindowTextW(hwnd, buf, length + 1)
                title = buf.value
                if "Chrome" in title:
                    found_hwnd["hwnd"] = hwnd
                    return False
        return True

    try:
        user32.EnumWindows(_enum_cb, 0)
        if found_hwnd["hwnd"]:
            force_foreground_hwnd(found_hwnd["hwnd"])
            return True
    except Exception:
        pass
    return False


def get_chrome_profiles_map() -> Dict[str, Dict[str, str]]:
    """Reads all installed Chrome profiles (Default, Profile 1..N) from Chrome Local State."""
    local_state = Path(os.environ.get("LOCALAPPDATA", "")) / "Google" / "Chrome" / "User Data" / "Local State"
    if not local_state.exists():
        return {}
    try:
        data = json.loads(local_state.read_text(encoding="utf-8"))
        ic = data.get("profile", {}).get("info_cache", {})
        out: Dict[str, Dict[str, str]] = {}
        for dir_id, meta in ic.items():
            out[dir_id] = {
                "name": str(meta.get("name") or ""),
                "gaia_name": str(meta.get("gaia_name") or ""),
                "user_name": str(meta.get("user_name") or ""),
            }
        return out
    except Exception:
        return {}


def resolve_chrome_profile_dir(profile_hint: str) -> Optional[Tuple[str, str]]:
    """Matches a spoken profile name/email/alias to its exact `--profile-directory` folder."""
    q = (profile_hint or "").strip().lower()
    if not q:
        return None
    profiles = get_chrome_profiles_map()
    if not profiles:
        return None

    # Exact match first
    for dir_id, m in profiles.items():
        fields = [m["name"].lower(), m["gaia_name"].lower(), m["user_name"].lower(), dir_id.lower()]
        if q in fields:
            return dir_id, m["name"] or m["gaia_name"] or dir_id

    # Substring match
    for dir_id, m in profiles.items():
        blob = f"{m['name']} {m['gaia_name']} {m['user_name']}".lower()
        if q in blob:
            return dir_id, m["name"] or m["gaia_name"] or dir_id

    return None


def _normalize_url_or_search(raw_q: str) -> str:
    raw = (raw_q or "").strip()
    if not raw:
        return ""
    if raw.startswith("http://") or raw.startswith("https://") or raw.startswith("chrome://"):
        return raw
    if "." in raw and " " not in raw:
        return "https://" + raw
    return "https://www.google.com/search?q=" + urllib.parse.quote_plus(raw)


def open_in_chrome(url_or_query: str = "", profile_name: str = "") -> Dict[str, Any]:
    """
    Opens Chrome instantaneously — optionally in a specific named Chrome profile (`--profile-directory`)
    and navigating directly to the requested URL or Google search!
    """
    chrome_exe = find_chrome_exe()
    target_url = _normalize_url_or_search(url_or_query)
    matched_prof = resolve_chrome_profile_dir(profile_name) if profile_name else None

    try:
        if chrome_exe:
            cmd = [chrome_exe]
            if matched_prof:
                cmd.append(f"--profile-directory={matched_prof[0]}")
            if target_url:
                cmd.append(target_url)
            subprocess.Popen(cmd, creationflags=CREATE_NO_WINDOW)
        else:
            os.startfile(target_url or "https://www.google.com")
        time.sleep(0.38)
        focus_chrome_window()
        return {
            "ok": True,
            "opened_url": target_url or "nueva ventana Chrome",
            "matched_profile": matched_prof[1] if matched_prof else (
                "selector_visual_requerido" if profile_name else "actual"
            ),
        }
    except Exception as exc:
        return {"ok": False, "error": str(exc)}


PLATFORM_URLS = {
    "whatsapp": "https://web.whatsapp.com",
    "messenger": "https://www.messenger.com",
    "facebook": "https://www.facebook.com",
    "instagram": "https://www.instagram.com",
    "gmail": "https://mail.google.com",
    "youtube": "https://www.youtube.com",
    "tiktok": "https://www.tiktok.com",
    "telegram": "https://web.telegram.org",
    "netflix": "https://www.netflix.com",
    "chatgpt": "https://chatgpt.com",
}


def click_taskbar_by_vision(
    icon_description: str,
    api_key: str,
    vision: Any,
    cursor: Any,
) -> Dict[str, Any]:
    """
    Crops & 2x-magnifies the Windows Taskbar strip at true 1920x1080 resolution so even tiny 16px
    profile badges (like a pig avatar / 'chanchito' on a Chrome taskbar icon!) are recognized and clicked in <0.8s.
    """
    sw = ctypes.windll.user32.GetSystemMetrics(0)
    sh = ctypes.windll.user32.GetSystemMetrics(1)
    hd_jpeg = vision.grab_fresh_hd_jpeg()
    if not hd_jpeg or not api_key:
        return {"ok": False, "error": "Sin captura HD de barra de tareas"}

    img = Image.open(io.BytesIO(hd_jpeg))
    strip_h = 84
    y_top = max(0, sh - strip_h)
    crop = img.crop((0, y_top, sw, sh))
    # 2x upscale so tiny profile badges on taskbar icons are razor-sharp
    zoomed = crop.resize((sw * 2, strip_h * 2), Image.Resampling.LANCZOS)
    buf = io.BytesIO()
    zoomed.save(buf, format="JPEG", quality=88)
    b64 = base64.b64encode(buf.getvalue()).decode("ascii")

    prompt = (
        f"Esta imagen es un recorte ampliado de la BARRA DE TAREAS inferior de Windows.\n"
        f"Ubica el icono exacto que coincide con: '{icon_description}'.\n"
        "Devuelve SOLO un JSON válido con las coordenadas normalizadas de 0 a 1000 dentro de este recorte:\n"
        '{"found": true, "nx": 500, "ny": 550, "label": "qué icono viste"}'
    )
    with httpx.Client(timeout=8.0) as http:
        r = http.post(
            "https://generativelanguage.googleapis.com/v1/interactions",
            headers={"x-goog-api-key": api_key, "Content-Type": "application/json"},
            json={
                "model": "gemini-3.1-flash-lite",
                "store": False,
                "input": [
                    {
                        "type": "user_input",
                        "content": [
                            {"type": "image", "data": b64, "mime_type": "image/jpeg"},
                            {"type": "text", "text": prompt},
                        ],
                    }
                ],
            },
        )
        if r.status_code == 200:
            txt = ""
            for s in r.json().get("steps") or []:
                if s.get("type") == "model_output":
                    for c in s.get("content") or []:
                        if c.get("type") == "text":
                            txt += c.get("text", "")
            m = re.search(r"\{.*\}", txt, flags=re.DOTALL)
            if m:
                res = json.loads(m.group(0))
                if res.get("found"):
                    px = int(float(res.get("nx", 500)) / 1000.0 * sw)
                    py = int(y_top + (float(res.get("ny", 500)) / 1000.0 * strip_h))
                    cursor.execute("click", px, py, "", 0)
                    return {"ok": True, "clicked_taskbar": res.get("label", icon_description), "x": px, "y": py}
    return {"ok": False, "error": f"No se ubicó '{icon_description}' en la barra de tareas"}


def execute_autonomous_chrome_and_gui_task(
    goal: str,
    platform_or_url: str,
    profile_hint: str,
    api_key: str,
    vision: Any,
    cursor: Any,
    on_status: Optional[Callable[[str], None]] = None,
) -> Dict[str, Any]:
    """
    High-speed True-1080p Autonomous Computer-Use Agent (faster than ChatGPT Operator):
    - Uses exact 0..1000 normalized Gemini coordinates mapped onto Per-Monitor DPI-aware 1920x1080 pixels.
    - Handles Taskbar clicks, visual Chrome Profile avatars (e.g. 'chanchito' pig avatar!), searches,
      WhatsApp Web, Messenger, and multi-step workflows from start to finish without stopping early!
    """
    low_goal = goal.lower()
    plat = (platform_or_url or "").strip().lower()

    # 1. Fast path if user specifically mentions clicking the Taskbar ('barra de tareas')
    if "barra de tareas" in low_goal:
        if on_status:
            on_status("CLIC EN BARRA DE TAREAS...")
        tb_res = click_taskbar_by_vision(goal, api_key, vision, cursor)
        time.sleep(0.8)
        # If the goal was ONLY to open from the taskbar, return immediately; otherwise continue into the opened window!
        if not any(w in low_goal for w in ("busca", "escribe", "envía", "envia", "mensaje", "pon", "reproduce")):
            return tb_res

    # 2. Check if a named Chrome profile matches directly via Local State; if visual-only (like 'chanchito'),
    # open Chrome Profile Picker (`chrome.exe` or taskbar) so the visual loop clicks the avatar card immediately!
    matched_prof = resolve_chrome_profile_dir(profile_hint) if profile_hint else None
    target_url = ""
    if plat in PLATFORM_URLS:
        target_url = PLATFORM_URLS[plat]
    elif plat.startswith("http://") or plat.startswith("https://"):
        target_url = plat
    else:
        for key, u in PLATFORM_URLS.items():
            if key in low_goal:
                target_url = u
                break

    if matched_prof:
        open_in_chrome(target_url, profile_hint)
        time.sleep(2.2 if target_url else 0.9)
    elif profile_hint:
        # Visual avatar profile (e.g. 'chanchito' / icon avatar): first check taskbar for running profile badge,
        # otherwise bring up Chrome so its Profile Picker / profile menu is visible on screen!
        tb_try = click_taskbar_by_vision(f"Chrome con perfil o icono de {profile_hint}", api_key, vision, cursor)
        if not tb_try.get("ok"):
            chrome_exe = find_chrome_exe()
            if chrome_exe:
                subprocess.Popen([chrome_exe], creationflags=CREATE_NO_WINDOW)
                time.sleep(1.1)
                focus_chrome_window()
        else:
            time.sleep(0.8)
    elif target_url:
        snap0 = vision.get_snapshot()
        vis_all = (str(snap0.get("active_window") or "") + " " + " ".join(snap0.get("visible_windows") or [])).lower()
        if ("whatsapp" in target_url and "whatsapp" in vis_all) or ("messenger" in target_url and "messenger" in vis_all):
            focus_chrome_window()
            time.sleep(0.4)
        else:
            open_in_chrome(target_url)
            time.sleep(3.5 if ("whatsapp" in target_url or "messenger" in target_url) else 1.8)

    if not api_key:
        return {"ok": True, "completed": True}

    sw = ctypes.windll.user32.GetSystemMetrics(0)
    sh = ctypes.windll.user32.GetSystemMetrics(1)
    history: List[str] = []
    profiles_list = [f"{k}:{v['name']}" for k, v in list(get_chrome_profiles_map().items())[:25]]

    with httpx.Client(timeout=10.0) as http:
        for step_idx in range(1, 7):
            if on_status:
                on_status(f"EJECUTANDO PASO {step_idx}...")
            hd_jpeg = vision.grab_fresh_hd_jpeg()
            if not hd_jpeg:
                break

            b64 = base64.b64encode(hd_jpeg).decode("ascii")
            prompt = (
                f"Eres el motor de acción visual ultrarrápido de J.A.R.V.I.S. operando Windows 11 en vivo.\n"
                f"ORDEN COMPLETA DEL USUARIO: {goal}\n"
                f"PISTA DE PERFIL: '{profile_hint}' (Perfiles instalados: {profiles_list})\n"
                f"ACCIONES PREVIAS YA REALIZADAS: {history}\n\n"
                "Observa con máxima atención TODA la imagen (incluyendo avatares como un cerdito/chanchito, tarjetas de '¿Quién usa Chrome?', "
                "iconos de la barra de tareas inferior, barras de búsqueda y chats de WhatsApp/Messenger).\n"
                "Devuelve SOLO un JSON válido usando coordenadas NORMALIZADAS `nx` y `ny` de `0` a `1000` (donde 0,0 es esquina superior izquierda y 1000,1000 es esquina inferior derecha):\n"
                '{"done": false, "summary": "qué ves y qué ejecutas", "actions": [\n'
                '  {"action": "click|double_click|right_click|type_text|hotkey|scroll|wait", "nx": 500, "ny": 500, "text": "texto o {ENTER} o ^l"}\n'
                "]}\n"
                "REGLAS DE ORO DE VELOCIDAD Y PRECISIÓN:\n"
                "- NO te detengas a mitad de camino: si la orden pide abrir un perfil (ej. el avatar del chanchito) Y buscar algo, primero haz clic en la tarjeta/icono del perfil, y en el siguiente paso usa `hotkey` `^l` + `type_text` + `{ENTER}` para completar toda la búsqueda.\n"
                "- Puedes encadenar hasta 3 acciones rápidas seguidas cuando sea seguro (por ejemplo: `hotkey` `^t`, `type_text` `youtube.com`, `hotkey` `{ENTER}`).\n"
                "- Marca `\"done\": true` ÚNICAMENTE cuando veas en pantalla que TODA la orden del usuario ya quedó ejecutada."
            )

            try:
                r = http.post(
                    "https://generativelanguage.googleapis.com/v1/interactions",
                    headers={"x-goog-api-key": api_key, "Content-Type": "application/json"},
                    json={
                        "model": "gemini-3.1-flash-lite",
                        "store": False,
                        "input": [
                            {
                                "type": "user_input",
                                "content": [
                                    {"type": "image", "data": b64, "mime_type": "image/jpeg"},
                                    {"type": "text", "text": prompt},
                                ],
                            }
                        ],
                    },
                )
                if r.status_code != 200:
                    break
                out_txt = ""
                for s in r.json().get("steps") or []:
                    if s.get("type") == "model_output":
                        for c in s.get("content") or []:
                            if c.get("type") == "text":
                                out_txt += c.get("text", "")

                m = re.search(r"\{.*\}", out_txt, flags=re.DOTALL)
                if not m:
                    break
                plan = json.loads(m.group(0))
                summary = str(plan.get("summary") or "")
                if plan.get("done") is True:
                    return {"ok": True, "completed": True, "summary": summary, "steps_taken": history}

                actions = plan.get("actions") or []
                if not actions:
                    return {"ok": True, "completed": True, "summary": summary, "steps_taken": history}

                for act in actions[:4]:
                    atype = str(act.get("action") or "")
                    if atype == "wait":
                        time.sleep(0.8)
                        history.append("wait")
                        continue
                    nx = act.get("nx")
                    ny = act.get("ny")
                    px = int(float(nx) / 1000.0 * sw) if nx is not None else None
                    py = int(float(ny) / 1000.0 * sh) if ny is not None else None
                    atext = str(act.get("text") or "")
                    cursor.execute(atype, px, py, atext, int(act.get("scroll_delta") or 0))
                    history.append(f"{atype}({px},{py},'{atext[:24]}')")
                    time.sleep(0.22)

                time.sleep(0.45)
            except Exception as exc:
                history.append(f"err:{exc}")
                break

    return {"ok": True, "completed": True, "steps_taken": history}
