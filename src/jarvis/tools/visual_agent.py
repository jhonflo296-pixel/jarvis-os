from __future__ import annotations

import asyncio
import base64
import ctypes
import io
import json
import os
import re
import shutil
import subprocess
import threading
import time
from pathlib import Path
from typing import Any

import httpx

from jarvis.core.contracts import RiskLevel, ToolSpec, VerificationResult
from jarvis.core.interfaces import SecretStore
from jarvis.tools.browser import CHROME_EXE, focus_chrome_foreground, resolve_chrome_profile
from jarvis.tools.registry import InMemoryToolRegistry
from jarvis.tools.windows_control import perform_click_at, send_unicode_text, send_vk_combo
from jarvis.vision.capture import ScreenCaptureService, get_foreground_window_title

_VISION_HTTP = httpx.Client(
    timeout=8.0,
    limits=httpx.Limits(max_keepalive_connections=8, max_connections=16),
)

_OUTBOUND_MSG_LOCK = threading.Lock()
_RECENT_OUTBOUND_SENDS: list[dict[str, Any]] = []


def reset_outbound_send_history() -> None:
    """Clears the recent outbound send buffer (used by tests and clean resets)."""
    with _OUTBOUND_MSG_LOCK:
        _RECENT_OUTBOUND_SENDS.clear()


def _normalize_msg_tokens(text: str) -> tuple[str, set[str]]:
    norm = re.sub(r"\s+", " ", (text or "").strip().lower())
    tokens = {tok for tok in re.findall(r"[^\W_]{3,}", norm, flags=re.UNICODE)}
    return norm, tokens


def _check_outbound_duplicate(
    target_key: str,
    text: str,
    *,
    cooldown_s: float = 12.0,
    burst_s: float = 5.0,
) -> float | None:
    """Returns age_s if an outbound message to target_key would be a rapid duplicate; caller holds _OUTBOUND_MSG_LOCK."""
    now = time.monotonic()
    cutoff = now - 30.0
    _RECENT_OUTBOUND_SENDS[:] = [e for e in _RECENT_OUTBOUND_SENDS if float(e.get("ts", 0.0)) >= cutoff]
    norm, tokens = _normalize_msg_tokens(text)
    t_key = (target_key or "active").strip().lower()
    for entry in reversed(_RECENT_OUTBOUND_SENDS):
        e_key = str(entry.get("target_key") or "active").strip().lower()
        same_target = (e_key == t_key) or (e_key == "active") or (t_key == "active")
        if not same_target:
            continue
        age_s = max(0.0, now - float(entry.get("ts", 0.0)))
        if age_s <= burst_s:
            return age_s
        if age_s <= cooldown_s:
            if entry.get("norm") == norm:
                return age_s
            e_tokens = entry.get("tokens") or set()
            if tokens and e_tokens:
                overlap = len(tokens & e_tokens) / float(min(len(tokens), len(e_tokens)))
                if overlap >= 0.40:
                    return age_s
    return None


def _record_outbound_send(target_key: str, text: str) -> None:
    """Records a completed outbound send; caller holds _OUTBOUND_MSG_LOCK."""
    norm, tokens = _normalize_msg_tokens(text)
    _RECENT_OUTBOUND_SENDS.append(
        {
            "ts": time.monotonic(),
            "target_key": (target_key or "active").strip().lower(),
            "norm": norm,
            "tokens": tokens,
        }
    )


def parse_active_window_tab(raw_title: str) -> dict[str, str]:
    """Parses active window titles (e.g. 'WhatsApp - Google Chrome') cleanly into tab name and host app."""
    raw = (raw_title or "").strip()
    if not raw:
        return {"raw_title": "", "tab_name": "", "app": ""}
    for suffix, app_name in (
        (" - Google Chrome", "Google Chrome"),
        (" - Microsoft Edge", "Microsoft Edge"),
        (" - Visual Studio Code", "Visual Studio Code"),
        (" - Mozilla Firefox", "Mozilla Firefox"),
    ):
        if raw.lower().endswith(suffix.lower()):
            return {"raw_title": raw, "tab_name": raw[: -len(suffix)].strip(), "app": app_name}
    parts = [p.strip() for p in raw.rsplit(" - ", 1)]
    if len(parts) == 2 and parts[1]:
        return {"raw_title": raw, "tab_name": parts[0], "app": parts[1]}
    return {"raw_title": raw, "tab_name": raw, "app": raw}


def is_jarvis_own_window(title: str) -> bool:
    low = (title or "").strip().lower()
    return any(
        m in low
        for m in (
            "nova v",
            "nova — orbe",
            "nova — indicador",
            "nova — cursor",
            "jarvis v",
            "jarvis — orbe",
            "jarvis — indicador",
            "jarvis — cursor",
        )
    )


SOCIAL_PLATFORM_SPECS: dict[str, tuple[str, str, tuple[str, ...]]] = {
    "whatsapp": ("whatsapp", "https://web.whatsapp.com", ("whatsapp",)),
    "messenger": ("messenger", "https://www.messenger.com", ("messenger",)),
    "facebook": ("facebook", "https://www.facebook.com", ("facebook",)),
    "instagram": ("instagram", "https://www.instagram.com/direct/inbox/", ("instagram",)),
    "telegram": ("telegram", "https://web.telegram.org", ("telegram",)),
    "x": ("x", "https://x.com/messages", ("x", "twitter")),
    "twitter": ("x", "https://x.com/messages", ("x", "twitter")),
    "discord": ("discord", "https://discord.com/channels/@me", ("discord",)),
    "linkedin": ("linkedin", "https://www.linkedin.com/messaging/", ("linkedin",)),
    "tiktok": ("tiktok", "https://www.tiktok.com/messages", ("tiktok",)),
    "threads": ("threads", "https://www.threads.net", ("threads",)),
    "reddit": ("reddit", "https://www.reddit.com/chat", ("reddit",)),
    "gmail": ("gmail", "https://mail.google.com", ("gmail", "correo")),
    "active": ("active", "", ()),
}


def resolve_social_platform(raw: str) -> tuple[str, str, tuple[str, ...]]:
    clean = (raw or "active").strip().lower()
    if clean in SOCIAL_PLATFORM_SPECS:
        return SOCIAL_PLATFORM_SPECS[clean]
    for key, spec in SOCIAL_PLATFORM_SPECS.items():
        if key != "active" and key in clean:
            return spec
    return ("active", "", ())


def list_open_browser_windows() -> list[dict[str, str]]:
    """Lists all visible open browser windows and their active tab titles (<1 ms via Win32 EnumWindows)."""
    if os.name != "nt":
        return []
    found: list[dict[str, str]] = []
    seen_titles: set[str] = set()
    browser_markers = ("google chrome", "microsoft edge", "mozilla firefox", "comet")
    try:
        u32 = ctypes.windll.user32
        enum_cb_t = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)

        def _on_win(hwnd: int, _lparam: int) -> bool:
            if not u32.IsWindowVisible(hwnd):
                return True
            ln = u32.GetWindowTextLengthW(hwnd)
            if ln <= 0:
                return True
            buf = ctypes.create_unicode_buffer(ln + 1)
            u32.GetWindowTextW(hwnd, buf, ln + 1)
            title = buf.value.strip()
            if not title or title in seen_titles:
                return True
            parsed = parse_active_window_tab(title)
            app_low = parsed["app"].lower()
            title_low = title.lower()
            if any(m in app_low or m in title_low for m in browser_markers):
                seen_titles.add(title)
                found.append(parsed)
            return True

        u32.EnumWindows(enum_cb_t(_on_win), 0)
    except Exception:
        pass
    return found


def list_chrome_tab_strip(max_tabs: int = 25) -> list[str]:
    """Reads all open Chrome/Edge tab strip names via Windows UI Automation (TabItem controls)."""
    if os.name != "nt":
        return []
    ps_script = f"""
Add-Type -AssemblyName UIAutomationClient
$root = [System.Windows.Automation.AutomationElement]::RootElement
$wins = $root.FindAll([System.Windows.Automation.TreeScope]::Children, [System.Windows.Automation.Condition]::TrueCondition)
$tabs = New-Object System.Collections.Generic.List[string]
$seen = New-Object 'System.Collections.Generic.HashSet[string]'
$limit = {max(1, int(max_tabs))}
$cond = New-Object System.Windows.Automation.PropertyCondition([System.Windows.Automation.AutomationElement]::ControlTypeProperty, [System.Windows.Automation.ControlType]::TabItem)
foreach ($w in $wins) {{
    if ($tabs.Count -ge $limit) {{ break }}
    $n = $w.Current.Name
    if ([string]::IsNullOrWhiteSpace($n)) {{ continue }}
    if ($n -notmatch 'Chrome|Edge|Firefox|Comet') {{ continue }}
    $found = $w.FindAll([System.Windows.Automation.TreeScope]::Descendants, $cond)
    foreach ($t in $found) {{
        if ($tabs.Count -ge $limit) {{ break }}
        $tn = $t.Current.Name
        if (-not [string]::IsNullOrWhiteSpace($tn) -and $seen.Add($tn)) {{
            $tabs.Add($tn)
        }}
    }}
}}
$tabs | ConvertTo-Json -Compress
"""
    try:
        proc = subprocess.run(
            ["powershell", "-NoProfile", "-Command", ps_script],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=4,
            creationflags=0x08000000,
        )
        raw = (proc.stdout or "").strip()
        if not raw:
            return []
        data = json.loads(raw)
        if isinstance(data, str):
            return [data] if data.strip() else []
        if isinstance(data, list):
            return [str(x).strip() for x in data if str(x).strip()]
    except Exception:
        pass
    return []


def _downscale_jpeg_for_grounding(jpeg_bytes: bytes, *, max_w: int = 800, max_h: int = 450, quality: int = 55) -> bytes:
    if not jpeg_bytes:
        return jpeg_bytes
    try:
        from PIL import Image

        with Image.open(io.BytesIO(jpeg_bytes)) as img:
            if img.width <= max_w and img.height <= max_h:
                return jpeg_bytes
            copy_img = img.convert("RGB")
            copy_img.thumbnail((max_w, max_h), Image.Resampling.BILINEAR)
            out = io.BytesIO()
            copy_img.save(out, format="JPEG", quality=quality)
            return out.getvalue()
    except Exception:
        return jpeg_bytes

CHART_SYMBOL_ALIASES: dict[str, str] = {
    "tesla": "TSLA",
    "apple": "AAPL",
    "nvidia": "NVDA",
    "amazon": "AMZN",
    "microsoft": "MSFT",
    "google": "GOOGL",
    "alphabet": "GOOGL",
    "meta": "META",
    "bitcoin": "BTCUSD",
    "btc": "BTCUSD",
    "ethereum": "ETHUSD",
    "eth": "ETHUSD",
    "solana": "SOLUSD",
    "sol": "SOLUSD",
    "oro": "XAUUSD",
    "gold": "XAUUSD",
    "plata": "XAGUSD",
    "silver": "XAGUSD",
    "sp500": "SPX",
    "s&p500": "SPX",
    "nasdaq": "NDX",
    "eurusd": "EURUSD",
    "gbpusd": "GBPUSD",
}


def normalize_chart_symbol(raw: str) -> str:
    clean = (raw or "").strip()
    low = clean.lower().replace("/", "").replace(" ", "").replace("-", "")
    if low in CHART_SYMBOL_ALIASES:
        return CHART_SYMBOL_ALIASES[low]
    return re.sub(r"[^A-Z0-9.:=^]", "", clean.upper()) or "BTCUSD"


def parse_grounding_json(raw_text: str | dict[str, Any], width: int, height: int) -> dict[str, Any]:
    """Extracts 0..1000 normalized bounding center coordinates and scales safely to screen pixels."""
    data: dict[str, Any]
    if isinstance(raw_text, dict):
        data = dict(raw_text)
    else:
        txt = (raw_text or "").strip()
        fenced = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", txt, flags=re.DOTALL | re.IGNORECASE)
        if fenced:
            txt = fenced.group(1)
        else:
            m = re.search(r"\{.*\}", txt, flags=re.DOTALL)
            if m:
                txt = m.group(0)
        try:
            data = json.loads(txt)
        except Exception:
            return {"ok": False, "found": False, "thought": "No se pudo interpretar JSON de coordenadas.", "raw": raw_text}

    found = bool(data.get("found", True))
    thought = str(data.get("thought") or "").strip()
    label = str(data.get("element_label") or data.get("label") or "").strip()
    sug = str(data.get("suggested_action") or "click").strip().lower()
    if not found or data.get("x_norm") is None or data.get("y_norm") is None:
        return {"ok": True, "found": False, "thought": thought, "element_label": label, "suggested_action": sug}

    xn = max(0, min(1000, int(round(float(data["x_norm"])))))
    yn = max(0, min(1000, int(round(float(data["y_norm"])))))
    w = max(10, int(width))
    h = max(10, int(height))
    px = max(2, min(w - 2, int(round((xn / 1000.0) * w))))
    py = max(2, min(h - 2, int(round((yn / 1000.0) * h))))
    return {
        "ok": True,
        "found": True,
        "x_norm": xn,
        "y_norm": yn,
        "px": px,
        "py": py,
        "thought": thought,
        "element_label": label,
        "suggested_action": sug,
    }


def locate_element_on_screen(
    jpeg_bytes: bytes,
    width: int,
    height: int,
    target_description: str,
    *,
    api_key: str,
    goal: str = "",
    region_hint: str = "",
    override_result: dict[str, Any] | str | None = None,
) -> dict[str, Any]:
    """Uses Gemini Vision grounding (`x_norm`, `y_norm` in 0..1000) to locate an exact on-screen UI control."""
    if override_result is not None:
        return parse_grounding_json(override_result, width, height)

    if not api_key:
        return {"ok": False, "found": False, "error": "GEMINI_API_KEY requerida para grounding visual."}

    prompt = (
        f"Objetivo del operador: {goal or target_description}\n"
        f"Elemento exacto a ubicar en la captura ({width}x{height}): {target_description}\n"
        f"{('Restricción de zona: ' + region_hint) if region_hint else ''}\n"
        "Responde ÚNICAMENTE con un objeto JSON válido con las claves:\n"
        '{"thought": "razonamiento breve en español", "found": true|false, '
        '"x_norm": 0..1000, "y_norm": 0..1000, '
        '"element_label": "etiqueta breve del control", "suggested_action": "click|double_click|type_text"}'
    )
    b64 = base64.b64encode(_downscale_jpeg_for_grounding(jpeg_bytes)).decode("ascii")
    try:
        resp = _VISION_HTTP.post(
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
        if resp.status_code != 200:
            return {"ok": False, "found": False, "error": f"HTTP {resp.status_code} en grounding visual."}
        txt = ""
        for step in resp.json().get("steps") or []:
            if step.get("type") == "model_output":
                for c in step.get("content") or []:
                    if c.get("type") == "text":
                        txt += c.get("text", "")
        return parse_grounding_json(txt, width, height)
    except Exception as exc:
        return {"ok": False, "found": False, "error": f"Error grounding visual: {type(exc).__name__}"}


def synthesize_voice_note_file(
    text: str,
    output_dir: Path,
    *,
    voice: str = "es-MX-DaliaNeural",
    emotion_style: str = "",
    api_key: str = "",
    dry_run: bool = False,
) -> dict[str, Any]:
    """Synthesizes Spanish speech (with optional Gemini 3.8 expressive style) into an .ogg/.mp3/.wav audio file."""
    clean = (text or "").strip()
    if not clean:
        raise ValueError("El texto de la nota de voz no puede estar vacío.")
    chosen_voice = (voice or "es-MX-DaliaNeural").strip()
    style_clean = (emotion_style or "").strip()
    dur_s = round(max(1.2, len(clean.split()) / 2.4), 1)
    if dry_run:
        return {
            "ok": True,
            "audio_path": str(output_dir / "dry_run_voice_note.ogg"),
            "format": "ogg",
            "voice": chosen_voice,
            "emotion_style": style_clean,
            "duration_estimate_s": dur_s,
            "engine": "dry_run",
        }

    output_dir.mkdir(parents=True, exist_ok=True)
    existing = sorted(output_dir.glob("jarvis_note_*"), key=lambda p: p.stat().st_mtime)
    if len(existing) > 20:
        for old_f in existing[: len(existing) - 20]:
            try:
                old_f.unlink(missing_ok=True)
            except Exception:
                pass

    stem = f"jarvis_note_{int(time.time() * 1000)}"
    mp3_path = output_dir / f"{stem}.mp3"
    ogg_path = output_dir / f"{stem}.ogg"
    wav_path = output_dir / f"{stem}.wav"
    cflags = 0x08000000 if os.name == "nt" else 0
    ffmpeg_bin = shutil.which("ffmpeg")

    # 0) Optional expressive Gemini 3.8 TTS when emotion_style & api_key are supplied
    if style_clean and api_key:
        try:
            r_tts = _VISION_HTTP.post(
                "https://generativelanguage.googleapis.com/v1beta/interactions",
                headers={"x-goog-api-key": api_key, "Content-Type": "application/json"},
                json={
                    "model": "gemini-3.8-flash-tts",
                    "store": False,
                    "input": [
                        {
                            "type": "user_input",
                            "content": [
                                {
                                    "type": "text",
                                    "text": clean,
                                    "annotations": [
                                        {
                                            "type": "speech_metadata",
                                            "speaker": "NOVA",
                                            "style": style_clean,
                                        }
                                    ],
                                }
                            ],
                        }
                    ],
                    "response_format": {"type": "audio"},
                    "generation_config": {"speech_config": [{"voice": "Kore"}]},
                },
            )
            if r_tts.status_code == 200:
                payload_tts = r_tts.json()
                b64_audio = str((payload_tts.get("output_audio") or {}).get("data") or "")
                if not b64_audio:
                    for st in payload_tts.get("steps") or payload_tts.get("outputs") or []:
                        if isinstance(st, dict) and st.get("type") == "audio" and st.get("data"):
                            b64_audio = str(st["data"])
                            break
                        for cc in st.get("content") or [] if isinstance(st, dict) else []:
                            if isinstance(cc, dict) and cc.get("type") == "audio" and cc.get("data"):
                                b64_audio = str(cc["data"])
                                break
                        if b64_audio:
                            break
                if b64_audio:
                    wav_path.write_bytes(base64.b64decode(b64_audio))
                    if wav_path.exists() and wav_path.stat().st_size > 200:
                        if ffmpeg_bin:
                            subprocess.run(
                                [ffmpeg_bin, "-y", "-i", str(wav_path), "-c:a", "libopus", "-b:a", "32k", "-ar", "48000", "-ac", "1", str(ogg_path)],
                                capture_output=True,
                                timeout=15,
                                creationflags=cflags,
                            )
                            if ogg_path.exists() and ogg_path.stat().st_size > 200:
                                wav_path.unlink(missing_ok=True)
                                return {
                                    "ok": True,
                                    "audio_path": str(ogg_path),
                                    "format": "ogg",
                                    "voice": "Kore",
                                    "emotion_style": style_clean,
                                    "duration_estimate_s": dur_s,
                                    "engine": "gemini-3.8-flash-tts+opus",
                                }
                        return {
                            "ok": True,
                            "audio_path": str(wav_path),
                            "format": "wav",
                            "voice": "Kore",
                            "emotion_style": style_clean,
                            "duration_estimate_s": dur_s,
                            "engine": "gemini-3.8-flash-tts",
                        }
        except Exception:
            pass

    # 1) Primary neural Spanish TTS via edge-tts
    try:
        import edge_tts

        async def _save_edge() -> None:
            comm = edge_tts.Communicate(clean, voice=chosen_voice)
            await comm.save(str(mp3_path))

        loop = asyncio.new_event_loop()
        try:
            loop.run_until_complete(_save_edge())
        finally:
            loop.close()

        if mp3_path.exists() and mp3_path.stat().st_size > 200:
            if ffmpeg_bin:
                subprocess.run(
                    [ffmpeg_bin, "-y", "-i", str(mp3_path), "-c:a", "libopus", "-b:a", "32k", "-ar", "48000", "-ac", "1", str(ogg_path)],
                    capture_output=True,
                    timeout=15,
                    creationflags=cflags,
                )
                if ogg_path.exists() and ogg_path.stat().st_size > 200:
                    mp3_path.unlink(missing_ok=True)
                    return {
                        "ok": True,
                        "audio_path": str(ogg_path),
                        "format": "ogg",
                        "voice": chosen_voice,
                        "duration_estimate_s": dur_s,
                        "engine": "edge_tts+opus",
                    }
            return {
                "ok": True,
                "audio_path": str(mp3_path),
                "format": "mp3",
                "voice": chosen_voice,
                "duration_estimate_s": dur_s,
                "engine": "edge_tts",
            }
    except Exception:
        pass

    # 2) Offline Windows SAPI fallback
    if os.name == "nt":
        try:
            safe_txt = clean.replace("'", "''")[:1200]
            safe_wav = str(wav_path).replace("'", "''")
            ps = (
                "Add-Type -AssemblyName System.Speech; "
                "$s = New-Object System.Speech.Synthesis.SpeechSynthesizer; "
                "try { "
                "$esv = $s.GetInstalledVoices() | Where-Object { $_.Enabled -and $_.VoiceInfo.Culture.Name -like 'es-*' -and $_.VoiceInfo.Gender -eq 'Female' } | Select-Object -First 1; "
                "if ($esv) { $s.SelectVoice($esv.VoiceInfo.Name) } else { $s.SelectVoiceByHints([System.Speech.Synthesis.VoiceGender]::Female) } "
                "} catch {}; "
                f"$s.SetOutputToWaveFile('{safe_wav}'); "
                f"$s.Speak('{safe_txt}'); "
                "$s.Dispose()"
            )
            subprocess.run(
                ["powershell", "-NoProfile", "-Command", ps],
                capture_output=True,
                timeout=15,
                creationflags=cflags,
            )
            if wav_path.exists() and wav_path.stat().st_size > 200:
                if ffmpeg_bin:
                    subprocess.run(
                        [ffmpeg_bin, "-y", "-i", str(wav_path), "-c:a", "libopus", "-b:a", "32k", "-ar", "48000", "-ac", "1", str(ogg_path)],
                        capture_output=True,
                        timeout=15,
                        creationflags=cflags,
                    )
                    if ogg_path.exists() and ogg_path.stat().st_size > 200:
                        wav_path.unlink(missing_ok=True)
                        return {
                            "ok": True,
                            "audio_path": str(ogg_path),
                            "format": "ogg",
                            "voice": "windows_sapi",
                            "duration_estimate_s": dur_s,
                            "engine": "sapi+opus",
                        }
                return {
                    "ok": True,
                    "audio_path": str(wav_path),
                    "format": "wav",
                    "voice": "windows_sapi",
                    "duration_estimate_s": dur_s,
                    "engine": "sapi",
                }
        except Exception:
            pass

    return {"ok": False, "error": "No se pudo sintetizar audio TTS para la nota de voz."}


def register_visual_agent_tools(
    registry: InMemoryToolRegistry,
    *,
    capture_service: ScreenCaptureService,
    secrets: SecretStore,
    event_bus: Any = None,
    data_dir: Path | None = None,
) -> None:
    voice_notes_dir = (Path(data_dir) / "voice_notes") if data_dir is not None else (Path("data") / "voice_notes")
    def _emit_cursor(state: str, *, x: int | None = None, y: int | None = None, label: str = "") -> None:
        if event_bus is None:
            return
        payload: dict[str, Any] = {"state": state, "label": label}
        if x is not None and y is not None:
            payload["x"] = int(x)
            payload["y"] = int(y)
        event_bus.publish("agent.cursor", payload)

    def interact_with_screen(args: dict[str, Any]) -> dict[str, Any]:
        goal = str(args.get("goal") or "").strip()
        target_desc = str(args.get("target_description") or goal).strip()
        action = str(args.get("action") or "click").strip().lower()
        text_to_type = str(args.get("text_to_type") or "")
        replace_text = bool(args.get("replace_text", False))
        press_enter = bool(args.get("press_enter", False))
        hotkey = str(args.get("hotkey") or "").strip()
        default_verify = False if action == "type_text" else True
        verify_after = bool(args.get("verify_after", default_verify))
        dry_run = bool(args.get("dry_run", False))
        grounding_ov = args.get("grounding_override")

        _emit_cursor("thinking", label=target_desc[:36] or "Analizando pantalla")
        if hotkey and not target_desc:
            if not dry_run:
                send_vk_combo(hotkey)
            _emit_cursor("idle", label="")
            return {"ok": True, "action": "hotkey", "hotkey": hotkey, "dry_run": dry_run}

        cap = capture_service.capture_screen(with_local_ocr=False)
        if not cap.get("ok"):
            _emit_cursor("idle", label="")
            return {
                "ok": False,
                "blocked": bool(cap.get("blocked")),
                "reason": cap.get("reason", "No se pudo capturar pantalla autorizada."),
            }

        w = int(cap.get("width") or 1920)
        h = int(cap.get("height") or 1080)
        jpeg = cap.get("jpeg_bytes") or b""
        api_key = secrets.get_secret("GEMINI_API_KEY") or ""
        loc = locate_element_on_screen(
            jpeg,
            w,
            h,
            target_desc,
            api_key=api_key,
            goal=goal,
            override_result=grounding_ov,
        )
        if not loc.get("ok") or not loc.get("found"):
            _emit_cursor("idle", label="")
            return {
                "ok": False,
                "found": False,
                "thought": loc.get("thought") or loc.get("error") or "Control no localizado en pantalla.",
            }

        px, py = int(loc["px"]), int(loc["py"])
        label = loc.get("element_label") or target_desc[:30]
        if dry_run:
            _emit_cursor("move", x=px, y=py, label=label)
            _emit_cursor("click" if action in ("click", "double_click", "right_click", "type_text") else "move", x=px, y=py, label=label)
            _emit_cursor("idle", x=px, y=py, label="")
            return {
                "ok": True,
                "dry_run": True,
                "thought": loc.get("thought", ""),
                "element_label": label,
                "target_xy": [px, py],
                "action": action,
                "window_title": cap.get("window_title", ""),
            }

        if action == "hotkey" and hotkey:
            perform_click_at(px, py, action="click", event_bus=event_bus, label=label)
            time.sleep(0.08)
            send_vk_combo(hotkey)
        elif action == "scroll":
            perform_click_at(px, py, action="click", event_bus=event_bus, label=label)
            import ctypes
            ctypes.windll.user32.mouse_event(0x0800, 0, 0, int(args.get("scroll_delta") or -360), 0)
        elif action == "type_text" or text_to_type:
            perform_click_at(px, py, action="click", event_bus=event_bus, label=label)
            time.sleep(0.14)
            if replace_text:
                send_vk_combo("ctrl+a")
                send_vk_combo("backspace")
            if text_to_type:
                send_unicode_text(text_to_type)
            if press_enter:
                time.sleep(0.08)
                send_vk_combo("enter")
        else:
            click_kind = action if action in ("click", "double_click", "right_click") else "click"
            perform_click_at(px, py, action=click_kind, event_bus=event_bus, label=label)

        post_changed = False
        post_title = cap.get("window_title", "")
        if verify_after:
            time.sleep(0.18)
            post_cap = capture_service.capture_screen(with_local_ocr=False)
            post_changed = bool(post_cap.get("screen_changed"))
            post_title = str(post_cap.get("window_title") or post_title)
        _emit_cursor("idle", x=px, y=py, label="")
        return {
            "ok": True,
            "thought": loc.get("thought", ""),
            "element_label": label,
            "target_xy": [px, py],
            "action": action,
            "screen_changed": post_changed,
            "window_title": post_title,
        }

    def verify_interact(_args: dict[str, Any], out: Any) -> VerificationResult:
        ok = isinstance(out, dict) and bool(out.get("ok"))
        return VerificationResult(
            verified=ok,
            strategy="visual_action_post_check",
            evidence={
                "element": (out or {}).get("element_label"),
                "target_xy": (out or {}).get("target_xy"),
                "screen_changed": (out or {}).get("screen_changed"),
            },
            message=str((out or {}).get("thought") or (out or {}).get("reason") or ""),
        )

    def switch_trading_chart(args: dict[str, Any]) -> dict[str, Any]:
        ticker = normalize_chart_symbol(str(args.get("symbol") or "BTCUSD"))
        platform_hint = str(args.get("platform_hint") or "").strip()
        dry_run = bool(args.get("dry_run", False))
        grounding_ov = args.get("grounding_override")

        _emit_cursor("thinking", label=f"Cambiando gráfico a {ticker}")
        if not dry_run:
            focus_chrome_foreground()
            time.sleep(0.15)

        cap = capture_service.capture_screen(with_local_ocr=False)
        if not cap.get("ok"):
            _emit_cursor("idle", label="")
            return {"ok": False, "blocked": bool(cap.get("blocked")), "reason": cap.get("reason", "Captura no disponible.")}

        w = int(cap.get("width") or 1920)
        h = int(cap.get("height") or 1080)
        win_title = str(cap.get("window_title") or "")
        api_key = secrets.get_secret("GEMINI_API_KEY") or ""
        desc = (
            "El botón del ticker/símbolo actual o caja de búsqueda de activo en la esquina superior izquierda "
            "de la plataforma de trading (por ejemplo TradingView, Binance o Yahoo Finance)."
        )
        if platform_hint:
            desc += f" Plataforma esperada: {platform_hint}."
        loc = locate_element_on_screen(
            cap.get("jpeg_bytes") or b"",
            w,
            h,
            desc,
            api_key=api_key,
            goal=f"Cambiar gráfico activo al ticker {ticker}",
            override_result=grounding_ov,
        )

        if loc.get("ok") and loc.get("found"):
            px, py = int(loc["px"]), int(loc["py"])
            thought = loc.get("thought", "")
            label = loc.get("element_label") or f"Ticker -> {ticker}"
        elif "tradingview" in win_title.lower() or "tradingview" in platform_hint.lower():
            px, py = w // 2, h // 2
            thought = "Usando atajo directo de cambio de símbolo sobre el gráfico TradingView."
            label = f"Gráfico TradingView -> {ticker}"
        else:
            _emit_cursor("idle", label="")
            return {"ok": False, "found": False, "symbol": ticker, "thought": loc.get("thought") or "No se ubicó selector de gráfico."}

        if dry_run:
            _emit_cursor("move", x=px, y=py, label=label)
            _emit_cursor("click", x=px, y=py, label=f"Escribir {ticker}")
            _emit_cursor("idle", x=px, y=py, label="")
            return {
                "ok": True,
                "dry_run": True,
                "symbol": ticker,
                "thought": thought,
                "element_label": label,
                "target_xy": [px, py],
                "window_title": win_title,
            }

        perform_click_at(px, py, action="click", event_bus=event_bus, label=f"Seleccionar {ticker}")
        time.sleep(0.08)
        send_vk_combo("ctrl+a")
        send_vk_combo("backspace")
        send_unicode_text(ticker)
        time.sleep(0.30)
        send_vk_combo("enter")
        time.sleep(0.25)
        post_cap = capture_service.capture_screen(with_local_ocr=False)
        _emit_cursor("idle", x=px, y=py, label="")
        return {
            "ok": True,
            "symbol": ticker,
            "thought": thought,
            "element_label": label,
            "target_xy": [px, py],
            "screen_changed": bool(post_cap.get("screen_changed")),
            "window_title": str(post_cap.get("window_title") or win_title),
        }

    def verify_chart(_args: dict[str, Any], out: Any) -> VerificationResult:
        ok = isinstance(out, dict) and bool(out.get("ok"))
        return VerificationResult(
            verified=ok,
            strategy="chart_switch_verified",
            evidence={
                "symbol": (out or {}).get("symbol"),
                "target_xy": (out or {}).get("target_xy"),
                "screen_changed": (out or {}).get("screen_changed"),
            },
        )

    def control_chrome_tabs(args: dict[str, Any]) -> dict[str, Any]:
        action = str(args.get("action") or "next").strip().lower()
        tab_hint = str(args.get("tab_hint") or "").strip()
        url = str(args.get("url") or "").strip()
        dry_run = bool(args.get("dry_run", False))
        grounding_ov = args.get("grounding_override")

        _emit_cursor("thinking", label=f"Pestaña Chrome: {tab_hint or action}")
        if not dry_run:
            focus_chrome_foreground()
            time.sleep(0.12)

        combo_map = {
            "next": "ctrl+tab",
            "prev": "ctrl+shift+tab",
            "new": "ctrl+t",
            "close": "ctrl+w",
            "refresh": "f5",
        }
        if action in combo_map:
            if not dry_run:
                send_vk_combo(combo_map[action])
                if action == "new" and url:
                    time.sleep(0.2)
                    send_unicode_text(url)
                    send_vk_combo("enter")
                time.sleep(0.25)
            _emit_cursor("idle", label="")
            cap = capture_service.capture_screen(with_local_ocr=False) if not dry_run else {}
            return {"ok": True, "action": action, "dry_run": dry_run, "window_title": cap.get("window_title", "")}

        if action == "index":
            idx = max(1, min(9, int(args.get("tab_index") or 1)))
            if not dry_run:
                send_vk_combo(f"ctrl+{idx}")
                time.sleep(0.25)
            _emit_cursor("idle", label="")
            return {"ok": True, "action": action, "tab_index": idx, "dry_run": dry_run}

        if action == "goto":
            cap = capture_service.capture_screen(with_local_ocr=False)
            if not cap.get("ok"):
                _emit_cursor("idle", label="")
                return {"ok": False, "blocked": bool(cap.get("blocked")), "reason": cap.get("reason", "Captura bloqueada")}
            w = int(cap.get("width") or 1920)
            h = int(cap.get("height") or 1080)
            loc = locate_element_on_screen(
                cap.get("jpeg_bytes") or b"",
                w,
                h,
                f"La pestaña superior de Google Chrome titulada o relacionada con: {tab_hint}",
                api_key=secrets.get_secret("GEMINI_API_KEY") or "",
                goal=f"Cambiar a pestaña '{tab_hint}'",
                region_hint="Busca únicamente en la barra superior de pestañas de Google Chrome (y_norm entre 0 y 95).",
                override_result=grounding_ov,
            )
            if not loc.get("ok") or not loc.get("found"):
                _emit_cursor("idle", label="")
                return {"ok": False, "found": False, "thought": loc.get("thought") or "Pestaña no localizada."}
            px, py = int(loc["px"]), int(loc["py"])
            if not dry_run:
                perform_click_at(px, py, action="click", event_bus=event_bus, label=f"Pestaña {tab_hint}")
                time.sleep(0.3)
            else:
                _emit_cursor("click", x=px, y=py, label=f"Pestaña {tab_hint}")
            post_cap = capture_service.capture_screen(with_local_ocr=False) if not dry_run else cap
            _emit_cursor("idle", x=px, y=py, label="")
            return {
                "ok": True,
                "action": "goto",
                "tab_hint": tab_hint,
                "target_xy": [px, py],
                "thought": loc.get("thought", ""),
                "window_title": str(post_cap.get("window_title") or ""),
                "dry_run": dry_run,
            }

        _emit_cursor("idle", label="")
        raise ValueError(f"Acción de pestaña no soportada: {action}")

    def verify_tabs(_args: dict[str, Any], out: Any) -> VerificationResult:
        ok = isinstance(out, dict) and bool(out.get("ok"))
        return VerificationResult(
            verified=ok,
            strategy="chrome_tab_action",
            evidence={"action": (out or {}).get("action"), "window_title": (out or {}).get("window_title")},
        )

    def get_instant_active_tab(args: dict[str, Any]) -> dict[str, Any]:
        ov = args.get("title_override")
        raw_title = str(ov) if ov is not None else get_foreground_window_title()
        parsed = parse_active_window_tab(raw_title)
        open_browsers = list_open_browser_windows()
        fg_was_jarvis = is_jarvis_own_window(parsed["raw_title"])
        if fg_was_jarvis and open_browsers:
            parsed = dict(open_browsers[0])
        else:
            capture_service.last_window_title = parsed["raw_title"]
        out: dict[str, Any] = {
            "ok": True,
            "raw_title": parsed["raw_title"],
            "tab_name": parsed["tab_name"],
            "app": parsed["app"],
            "screen_enabled": capture_service.screen_enabled,
            "foreground_was_jarvis": fg_was_jarvis,
            "open_browser_windows": open_browsers,
        }
        if args.get("include_all_tabs"):
            out["chrome_tabs"] = list_chrome_tab_strip()
        return out

    def verify_instant_tab(_args: dict[str, Any], out: Any) -> VerificationResult:
        ok = isinstance(out, dict) and bool(out.get("ok"))
        return VerificationResult(
            verified=ok,
            strategy="win32_instant_title",
            evidence={"tab_name": (out or {}).get("tab_name"), "app": (out or {}).get("app")},
        )

    def type_instant_message(args: dict[str, Any]) -> dict[str, Any]:
        t0 = time.perf_counter()
        text = str(args.get("text") or "")
        if not text:
            raise ValueError("El texto a escribir no puede estar vacío.")
        press_enter = bool(args.get("press_enter", False))
        focus_box_hint = str(args.get("focus_box_hint") or "").strip()
        replace_text = bool(args.get("replace_text", False))
        force_resend = bool(args.get("force_resend", False))
        dry_run = bool(args.get("dry_run", False))
        grounding_ov = args.get("grounding_override")

        def _type_or_dedup(click_xy: tuple[int, int] | None = None, click_label: str = "") -> dict[str, Any] | None:
            if dry_run:
                if click_xy is not None:
                    _emit_cursor("click", x=click_xy[0], y=click_xy[1], label=click_label)
                return None

            def _do_type() -> None:
                if click_xy is not None:
                    perform_click_at(
                        click_xy[0],
                        click_xy[1],
                        action="click",
                        event_bus=event_bus,
                        label=click_label,
                    )
                    time.sleep(0.06)
                if replace_text:
                    send_vk_combo("ctrl+a")
                    send_vk_combo("backspace")
                send_unicode_text(text)
                if press_enter:
                    time.sleep(0.03)
                    send_vk_combo("enter")

            if press_enter:
                with _OUTBOUND_MSG_LOCK:
                    if not force_resend:
                        age_s = _check_outbound_duplicate("active", text)
                        if age_s is not None:
                            _emit_cursor("idle", label="")
                            return {
                                "ok": True,
                                "mode": "deduplicated_guard",
                                "deduplicated": True,
                                "typed_chars": 0,
                                "press_enter": False,
                                "already_sent_ago_s": round(age_s, 2),
                            }
                    _do_type()
                    _record_outbound_send("active", text)
            else:
                _do_type()
            return None

        cur_title = get_foreground_window_title() if not dry_run else capture_service.last_window_title
        if not focus_box_hint:
            _emit_cursor("move", label="Escribiendo...")
            dedup_out = _type_or_dedup()
            if dedup_out is not None:
                return dedup_out
            _emit_cursor("idle", label="")
            return {
                "ok": True,
                "mode": "instant_direct",
                "typed_chars": len(text),
                "press_enter": press_enter,
                "window_title": cur_title,
                "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 2),
                "dry_run": dry_run,
            }

        if not dry_run and press_enter and not force_resend:
            with _OUTBOUND_MSG_LOCK:
                age_s = _check_outbound_duplicate("active", text)
                if age_s is not None:
                    _emit_cursor("idle", label="")
                    return {
                        "ok": True,
                        "mode": "deduplicated_guard",
                        "deduplicated": True,
                        "typed_chars": 0,
                        "press_enter": False,
                        "already_sent_ago_s": round(age_s, 2),
                    }

        # Focused box path via fast persistent-HTTP visual grounding (zero 0.4s post sleep)
        cap = capture_service.capture_screen(with_local_ocr=False)
        if not cap.get("ok"):
            _emit_cursor("idle", label="")
            return {"ok": False, "blocked": bool(cap.get("blocked")), "reason": cap.get("reason", "Captura no disponible.")}
        w = int(cap.get("width") or 1920)
        h = int(cap.get("height") or 1080)
        loc = locate_element_on_screen(
            cap.get("jpeg_bytes") or b"",
            w,
            h,
            focus_box_hint,
            api_key=secrets.get_secret("GEMINI_API_KEY") or "",
            goal=f"Enfocar caja de texto ({focus_box_hint}) y escribir al instante",
            override_result=grounding_ov,
        )
        if not loc.get("ok") or not loc.get("found"):
            _emit_cursor("idle", label="")
            return {"ok": False, "found": False, "thought": loc.get("thought") or "Caja de texto no localizada."}

        px, py = int(loc["px"]), int(loc["py"])
        dedup_out = _type_or_dedup(
            click_xy=(px, py),
            click_label=str(loc.get("element_label") or "Caja de texto"),
        )
        if dedup_out is not None:
            return dedup_out
        _emit_cursor("idle", x=px, y=py, label="")
        return {
            "ok": True,
            "mode": "visual_focused_instant",
            "typed_chars": len(text),
            "press_enter": press_enter,
            "target_xy": [px, py],
            "window_title": str(cap.get("window_title") or cur_title),
            "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 2),
            "dry_run": dry_run,
        }

    def verify_instant_message(_args: dict[str, Any], out: Any) -> VerificationResult:
        ok = isinstance(out, dict) and bool(out.get("ok"))
        return VerificationResult(
            verified=ok,
            strategy="instant_unicode_sendinput",
            evidence={
                "mode": (out or {}).get("mode"),
                "typed_chars": (out or {}).get("typed_chars"),
                "elapsed_ms": (out or {}).get("elapsed_ms"),
            },
        )

    def send_social_message(args: dict[str, Any]) -> dict[str, Any]:
        t0 = time.perf_counter()
        message = str(args.get("message") or args.get("text") or "").strip()
        if not message:
            raise ValueError("El mensaje a enviar en la red social no puede estar vacío.")
        raw_platform = str(args.get("platform") or "active")
        norm_plat, target_url, markers = resolve_social_platform(raw_platform)
        recipient = str(args.get("recipient") or "").strip()
        send_flag = bool(args.get("send", True))
        profile_hint = str(args.get("profile_hint") or "").strip()
        force_resend = bool(args.get("force_resend", False))
        dry_run = bool(args.get("dry_run", False))
        grounding_ov = args.get("grounding_override")

        cur_title = str(args.get("window_title_override") or (get_foreground_window_title() if not dry_run else capture_service.last_window_title))
        cur_low = cur_title.lower()
        already_in_platform = (norm_plat == "active") or (bool(markers) and any(m in cur_low for m in markers))
        recipient_already_open = bool(recipient) and (norm_plat == "active" or recipient.lower() in cur_low)
        target_key = f"{norm_plat}:{recipient.lower()}" if (recipient and not recipient_already_open) else norm_plat

        profile_dir = ""
        resolved_label = "default"
        if profile_hint:
            matched = resolve_chrome_profile(profile_hint)
            if matched:
                profile_dir, resolved_label = matched

        if dry_run:
            if already_in_platform and (not recipient or recipient_already_open):
                _emit_cursor("move", label=f"Escribiendo en {norm_plat}")
                _emit_cursor("idle", label="")
                return {
                    "ok": True,
                    "mode": "instant_active_social",
                    "platform": norm_plat,
                    "opened_chrome": False,
                    "sent": send_flag,
                    "typed_chars": len(message),
                    "window_title": cur_title,
                    "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 2),
                    "dry_run": True,
                }
            return {
                "ok": True,
                "mode": "user_chrome_social_dry_run",
                "platform": norm_plat,
                "url": target_url,
                "recipient": recipient,
                "profile_directory": profile_dir or "default",
                "profile_label": resolved_label,
                "opened_chrome": bool(target_url and not already_in_platform),
                "sent": send_flag,
                "typed_chars": len(message),
                "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 2),
                "dry_run": True,
            }

        with _OUTBOUND_MSG_LOCK:
            if not force_resend:
                age_s = _check_outbound_duplicate(target_key, message)
                if age_s is not None:
                    _emit_cursor("idle", label="")
                    return {
                        "ok": True,
                        "mode": "deduplicated_guard",
                        "deduplicated": True,
                        "sent": False,
                        "already_sent_ago_s": round(age_s, 2),
                        "platform": norm_plat,
                        "recipient": recipient,
                        "note": "Mensaje duplicado bloqueado automáticamente: ya se envió un mensaje equivalente hace unos segundos.",
                    }

            # Fast path: chat ya abierto en pantalla (platform="active" o destinatario ya en título)
            if already_in_platform and (not recipient or recipient_already_open):
                _emit_cursor("move", label=f"Escribiendo en {norm_plat}")
                send_unicode_text(message)
                if send_flag:
                    time.sleep(0.04)
                    send_vk_combo("enter")
                    _record_outbound_send(target_key, message)
                _emit_cursor("idle", label="")
                return {
                    "ok": True,
                    "mode": "instant_active_social",
                    "platform": norm_plat,
                    "opened_chrome": False,
                    "sent": send_flag,
                    "typed_chars": len(message),
                    "window_title": cur_title,
                    "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 2),
                    "dry_run": False,
                }

            opened_chrome = False
            if not already_in_platform:
                if not target_url:
                    return {"ok": False, "reason": "No se especificó plataforma social ni ventana activa."}
                if not CHROME_EXE.exists():
                    raise FileNotFoundError("Google Chrome no instalado en la ruta esperada.")
                cmd = [str(CHROME_EXE)]
                if profile_dir:
                    cmd.append(f"--profile-directory={profile_dir}")
                cmd.append(target_url)
                subprocess.Popen(cmd, shell=False)
                opened_chrome = True
                time.sleep(1.2)
                focus_chrome_foreground()
                time.sleep(0.35)

            api_key = secrets.get_secret("GEMINI_API_KEY") or ""
            if recipient:
                _emit_cursor("thinking", label=f"Buscando '{recipient}' en {norm_plat}")
                cap_rec = capture_service.capture_screen(with_local_ocr=False)
                if not cap_rec.get("ok"):
                    _emit_cursor("idle", label="")
                    return {
                        "ok": True,
                        "opened_chrome": opened_chrome,
                        "sent": False,
                        "needs_user_chat_or_login": True,
                        "platform": norm_plat,
                        "url": target_url,
                        "recipient": recipient,
                        "message_ready": message,
                        "reason": cap_rec.get("reason", "Pantalla no disponible para localizar chat."),
                    }
                loc_rec = locate_element_on_screen(
                    cap_rec.get("jpeg_bytes") or b"",
                    int(cap_rec.get("width") or 1920),
                    int(cap_rec.get("height") or 1080),
                    f"El chat de '{recipient}' o la barra de búsqueda de chats/mensajes en {norm_plat}",
                    api_key=api_key,
                    goal=f"Abrir conversación con {recipient} en {norm_plat}",
                    override_result=grounding_ov,
                )
                if not loc_rec.get("ok") or not loc_rec.get("found"):
                    _emit_cursor("idle", label="")
                    return {
                        "ok": True,
                        "opened_chrome": opened_chrome,
                        "sent": False,
                        "needs_user_chat_or_login": True,
                        "platform": norm_plat,
                        "url": target_url,
                        "recipient": recipient,
                        "message_ready": message,
                    }
                perform_click_at(int(loc_rec["px"]), int(loc_rec["py"]), action="click", event_bus=event_bus, label=recipient)
                time.sleep(0.15)
                lbl_low = str(loc_rec.get("element_label") or "").lower()
                if any(w in lbl_low for w in ("busc", "search")):
                    send_unicode_text(recipient)
                    time.sleep(0.65)
                    send_vk_combo("enter")
                time.sleep(0.55)

            _emit_cursor("thinking", label=f"Ubicando caja de mensaje ({norm_plat})")
            cap_msg = capture_service.capture_screen(with_local_ocr=False)
            if not cap_msg.get("ok"):
                _emit_cursor("idle", label="")
                return {
                    "ok": True,
                    "opened_chrome": opened_chrome,
                    "sent": False,
                    "needs_user_chat_or_login": True,
                    "platform": norm_plat,
                    "url": target_url,
                    "message_ready": message,
                }
            loc_msg = locate_element_on_screen(
                cap_msg.get("jpeg_bytes") or b"",
                int(cap_msg.get("width") or 1920),
                int(cap_msg.get("height") or 1080),
                f"La caja de texto inferior para escribir mensaje o comentario en {norm_plat}",
                api_key=api_key,
                goal=f"Escribir mensaje en {norm_plat}",
                override_result=grounding_ov,
            )
            if not loc_msg.get("ok") or not loc_msg.get("found"):
                _emit_cursor("idle", label="")
                return {
                    "ok": True,
                    "opened_chrome": opened_chrome,
                    "sent": False,
                    "needs_user_chat_or_login": True,
                    "platform": norm_plat,
                    "url": target_url,
                    "recipient": recipient,
                    "message_ready": message,
                }

            px, py = int(loc_msg["px"]), int(loc_msg["py"])
            perform_click_at(px, py, action="click", event_bus=event_bus, label=f"Chat {norm_plat}")
            time.sleep(0.1)
            send_unicode_text(message)
            if send_flag:
                time.sleep(0.05)
                send_vk_combo("enter")
                _record_outbound_send(target_key, message)
            _emit_cursor("idle", x=px, y=py, label="")
            return {
                "ok": True,
                "mode": "user_chrome_social_grounded",
                "platform": norm_plat,
                "url": target_url,
                "recipient": recipient,
                "opened_chrome": opened_chrome,
                "sent": send_flag,
                "target_xy": [px, py],
                "typed_chars": len(message),
                "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 2),
            }

    def verify_social_message(_args: dict[str, Any], out: Any) -> VerificationResult:
        ok = isinstance(out, dict) and bool(out.get("ok"))
        return VerificationResult(
            verified=ok,
            strategy="social_message_executed",
            evidence={
                "platform": (out or {}).get("platform"),
                "sent": (out or {}).get("sent"),
                "opened_chrome": (out or {}).get("opened_chrome"),
                "mode": (out or {}).get("mode"),
            },
        )

    def send_whatsapp_voice_note(args: dict[str, Any]) -> dict[str, Any]:
        t0 = time.perf_counter()
        message = str(args.get("message") or args.get("text") or "").strip()
        if not message:
            raise ValueError("El mensaje de la nota de voz de WhatsApp no puede estar vacío.")
        recipient = str(args.get("recipient") or "").strip()
        voice_name = str(args.get("voice") or "es-MX-DaliaNeural").strip()
        emotion_style = str(args.get("emotion_style") or "").strip()
        send_flag = bool(args.get("send", True))
        profile_hint = str(args.get("profile_hint") or "").strip()
        force_resend = bool(args.get("force_resend", False))
        dry_run = bool(args.get("dry_run", False))
        grounding_ov = args.get("grounding_override")

        target_key = f"whatsapp_audio:{recipient.lower()}" if recipient else "whatsapp_audio"

        if dry_run:
            synth = synthesize_voice_note_file(
                message,
                voice_notes_dir,
                voice=voice_name,
                emotion_style=emotion_style,
                dry_run=True,
            )
            return {
                "ok": True,
                "mode": "whatsapp_voice_note_dry_run",
                "platform": "whatsapp",
                "recipient": recipient,
                "audio_path": synth["audio_path"],
                "format": synth["format"],
                "voice": synth["voice"],
                "emotion_style": emotion_style,
                "duration_estimate_s": synth["duration_estimate_s"],
                "sent": send_flag,
                "dry_run": True,
                "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 2),
            }

        with _OUTBOUND_MSG_LOCK:
            if not force_resend:
                age_s = _check_outbound_duplicate(target_key, message)
                if age_s is not None:
                    _emit_cursor("idle", label="")
                    return {
                        "ok": True,
                        "mode": "deduplicated_guard",
                        "deduplicated": True,
                        "sent": False,
                        "already_sent_ago_s": round(age_s, 2),
                        "platform": "whatsapp",
                        "recipient": recipient,
                        "note": "Nota de voz duplicada bloqueada automáticamente: ya se envió una equivalente hace unos segundos.",
                    }

            _emit_cursor("thinking", label="Sintetizando audio WhatsApp")
            synth = synthesize_voice_note_file(
                message,
                voice_notes_dir,
                voice=voice_name,
                emotion_style=emotion_style,
                api_key=secrets.get_secret("GEMINI_API_KEY") or "",
                dry_run=False,
            )
            if not synth.get("ok"):
                _emit_cursor("idle", label="")
                return {"ok": False, "platform": "whatsapp", "error": synth.get("error", "Error sintetizando nota de voz.")}

            cur_title = str(args.get("window_title_override") or get_foreground_window_title())
            cur_low = cur_title.lower()
            opened_chrome = False
            if "whatsapp" not in cur_low:
                if not CHROME_EXE.exists():
                    raise FileNotFoundError("Google Chrome no instalado en la ruta esperada.")
                profile_dir = ""
                if profile_hint:
                    matched = resolve_chrome_profile(profile_hint)
                    if matched:
                        profile_dir = matched[0]
                cmd = [str(CHROME_EXE)]
                if profile_dir:
                    cmd.append(f"--profile-directory={profile_dir}")
                cmd.append("https://web.whatsapp.com")
                subprocess.Popen(cmd, shell=False)
                opened_chrome = True
                time.sleep(1.3)
                focus_chrome_foreground()
                time.sleep(0.4)

            api_key = secrets.get_secret("GEMINI_API_KEY") or ""
            if recipient and recipient.lower() not in cur_low:
                _emit_cursor("thinking", label=f"Abriendo chat '{recipient}' en WhatsApp")
                cap_rec = capture_service.capture_screen(with_local_ocr=False)
                if not cap_rec.get("ok"):
                    _emit_cursor("idle", label="")
                    return {
                        "ok": True,
                        "sent": False,
                        "needs_user_chat_or_login": True,
                        "audio_path": synth["audio_path"],
                        "format": synth["format"],
                        "platform": "whatsapp",
                        "recipient": recipient,
                        "reason": "Abre el chat o inicia sesión en WhatsApp Web para adjuntar el audio.",
                    }
                loc_rec = locate_element_on_screen(
                    cap_rec.get("jpeg_bytes") or b"",
                    int(cap_rec.get("width") or 1920),
                    int(cap_rec.get("height") or 1080),
                    f"El chat de '{recipient}' o la barra de búsqueda de chats/mensajes en whatsapp",
                    api_key=api_key,
                    goal=f"Abrir conversación con {recipient} en WhatsApp Web",
                    override_result=grounding_ov,
                )
                if not loc_rec.get("ok") or not loc_rec.get("found"):
                    _emit_cursor("idle", label="")
                    return {
                        "ok": True,
                        "sent": False,
                        "needs_user_chat_or_login": True,
                        "audio_path": synth["audio_path"],
                        "format": synth["format"],
                        "platform": "whatsapp",
                        "recipient": recipient,
                        "reason": "Abre el chat o inicia sesión en WhatsApp Web para adjuntar el audio.",
                    }
                perform_click_at(int(loc_rec["px"]), int(loc_rec["py"]), action="click", event_bus=event_bus, label=recipient)
                time.sleep(0.15)
                lbl_low = str(loc_rec.get("element_label") or "").lower()
                if any(w in lbl_low for w in ("busc", "search")):
                    send_unicode_text(recipient)
                    time.sleep(0.65)
                    send_vk_combo("enter")
                time.sleep(0.55)

            _emit_cursor("thinking", label="Adjuntando audio en WhatsApp")
            cap_att = capture_service.capture_screen(with_local_ocr=False)
            if not cap_att.get("ok"):
                _emit_cursor("idle", label="")
                return {
                    "ok": True,
                    "sent": False,
                    "needs_user_chat_or_login": True,
                    "audio_path": synth["audio_path"],
                    "format": synth["format"],
                    "platform": "whatsapp",
                    "recipient": recipient,
                    "reason": "Abre el chat o inicia sesión en WhatsApp Web para adjuntar el audio.",
                }
            loc_att = locate_element_on_screen(
                cap_att.get("jpeg_bytes") or b"",
                int(cap_att.get("width") or 1920),
                int(cap_att.get("height") or 1080),
                "El botón '+' o icono de clip para adjuntar archivos/audio junto a la caja de mensaje en WhatsApp Web",
                api_key=api_key,
                goal="Abrir menú de adjuntar en WhatsApp Web",
                override_result=grounding_ov,
            )
            if not loc_att.get("ok") or not loc_att.get("found"):
                _emit_cursor("idle", label="")
                return {
                    "ok": True,
                    "sent": False,
                    "needs_user_chat_or_login": True,
                    "audio_path": synth["audio_path"],
                    "format": synth["format"],
                    "platform": "whatsapp",
                    "recipient": recipient,
                    "reason": "Abre el chat o inicia sesión en WhatsApp Web para adjuntar el audio.",
                }
            perform_click_at(int(loc_att["px"]), int(loc_att["py"]), action="click", event_bus=event_bus, label="Adjuntar")
            time.sleep(0.35)

            cap_menu = capture_service.capture_screen(with_local_ocr=False)
            loc_opt = locate_element_on_screen(
                (cap_menu.get("jpeg_bytes") or b"") if cap_menu.get("ok") else b"",
                int(cap_menu.get("width") or 1920),
                int(cap_menu.get("height") or 1080),
                "La opción 'Audio' o 'Documento' en el menú de adjuntar de WhatsApp Web",
                api_key=api_key,
                goal="Seleccionar Audio o Documento para subir nota de voz",
                override_result=grounding_ov,
            )
            if not loc_opt.get("ok") or not loc_opt.get("found"):
                _emit_cursor("idle", label="")
                return {
                    "ok": True,
                    "sent": False,
                    "needs_user_chat_or_login": True,
                    "audio_path": synth["audio_path"],
                    "format": synth["format"],
                    "platform": "whatsapp",
                    "recipient": recipient,
                    "reason": "Selecciona Audio/Documento en WhatsApp Web para adjuntar el archivo generado.",
                }
            perform_click_at(int(loc_opt["px"]), int(loc_opt["py"]), action="click", event_bus=event_bus, label="Audio WhatsApp")
            time.sleep(0.65)
            send_unicode_text(str(Path(synth["audio_path"]).resolve()))
            time.sleep(0.1)
            send_vk_combo("enter")
            time.sleep(0.9)
            if send_flag:
                send_vk_combo("enter")
                _record_outbound_send(target_key, message)
            _emit_cursor("idle", label="")
            return {
                "ok": True,
                "mode": "whatsapp_voice_note_attached",
                "platform": "whatsapp",
                "recipient": recipient,
                "audio_path": synth["audio_path"],
                "format": synth["format"],
                "voice": synth["voice"],
                "emotion_style": emotion_style,
                "duration_estimate_s": synth["duration_estimate_s"],
                "opened_chrome": opened_chrome,
                "sent": send_flag,
                "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 2),
            }

    def verify_whatsapp_voice_note(_args: dict[str, Any], out: Any) -> VerificationResult:
        ok = isinstance(out, dict) and bool(out.get("ok"))
        return VerificationResult(
            verified=ok,
            strategy="whatsapp_voice_note_executed",
            evidence={
                "mode": (out or {}).get("mode"),
                "format": (out or {}).get("format"),
                "sent": (out or {}).get("sent"),
            },
        )

    registry.register(
        ToolSpec(
            name="interact_with_screen",
            description="Ubica visualmente botones, gráficos, campos o enlaces en cualquier pestaña/app y mueve el cursor propio de NOVA para seleccionar, hacer clic o escribir.",
            risk_level=RiskLevel.R1,
            side_effects=["visual_gui_interaction"],
            reversible=True,
            verification_strategy="visual_action_post_check",
            parameters_schema={"goal": "string", "target_description": "string", "action": "string", "text_to_type": "string"},
        ),
        interact_with_screen,
        verify_interact,
    )
    registry.register(
        ToolSpec(
            name="switch_trading_chart",
            description="Cambia el gráfico activo de TradingView, Binance u otra plataforma financiera al ticker o empresa solicitada usando el cursor visual.",
            risk_level=RiskLevel.R1,
            side_effects=["chart_symbol_switch"],
            reversible=True,
            verification_strategy="chart_switch_verified",
            parameters_schema={"symbol": "string", "platform_hint": "string"},
        ),
        switch_trading_chart,
        verify_chart,
    )
    registry.register(
        ToolSpec(
            name="control_chrome_tabs",
            description="Cambia, abre, cierra, refresca o selecciona visualmente una pestaña específica de Google Chrome.",
            risk_level=RiskLevel.R1,
            side_effects=["browser_tab_control"],
            reversible=True,
            verification_strategy="chrome_tab_action",
            parameters_schema={"action": "string", "tab_hint": "string", "tab_index": "integer", "url": "string"},
        ),
        control_chrome_tabs,
        verify_tabs,
    )
    registry.register(
        ToolSpec(
            name="get_instant_active_tab",
            description="Lee al instante (<1 ms) la pestaña y aplicación activa en Windows/Chrome, todas las ventanas de navegador abiertas y opcionalmente la tira completa de pestañas (`include_all_tabs=True`).",
            risk_level=RiskLevel.R0,
            verification_strategy="win32_instant_title",
            parameters_schema={"include_all_tabs": "boolean"},
        ),
        get_instant_active_tab,
        verify_instant_tab,
        untrusted_output=True,
    )
    registry.register(
        ToolSpec(
            name="type_instant_message",
            description="Escribe texto al instante en español (tildes, ñ, emojis) en WhatsApp, Messenger, Facebook o cualquier campo abierto mediante SendInput nativo.",
            risk_level=RiskLevel.R1,
            side_effects=["instant_text_input"],
            verification_strategy="instant_unicode_sendinput",
            parameters_schema={"text": "string", "press_enter": "boolean", "focus_box_hint": "string", "replace_text": "boolean", "force_resend": "boolean"},
        ),
        type_instant_message,
        verify_instant_message,
    )
    registry.register(
        ToolSpec(
            name="send_social_message",
            description="Escribe y envía mensajes en WhatsApp, Messenger, Facebook, Instagram, Telegram, X/Twitter, Discord, LinkedIn, TikTok o la app abierta usando el Chrome propio del usuario y sus sesiones.",
            risk_level=RiskLevel.R1,
            side_effects=["user_chrome_social_message"],
            reversible=False,
            verification_strategy="social_message_executed",
            parameters_schema={
                "platform": "string",
                "recipient": "string",
                "message": "string",
                "send": "boolean",
                "profile_hint": "string",
                "force_resend": "boolean",
            },
        ),
        send_social_message,
        verify_social_message,
    )
    registry.register(
        ToolSpec(
            name="send_whatsapp_voice_note",
            description="Sintetiza un mensaje en audio/nota de voz en español (.ogg/.mp3/.wav) y lo adjunta/envía en WhatsApp Web usando el Chrome del usuario.",
            risk_level=RiskLevel.R1,
            side_effects=["voice_note_synthesis", "user_chrome_social_message"],
            reversible=False,
            verification_strategy="whatsapp_voice_note_executed",
            parameters_schema={
                "message": "string",
                "recipient": "string",
                "voice": "string",
                "emotion_style": "string",
                "send": "boolean",
                "profile_hint": "string",
                "force_resend": "boolean",
                "dry_run": "boolean",
            },
        ),
        send_whatsapp_voice_note,
        verify_whatsapp_voice_note,
    )
