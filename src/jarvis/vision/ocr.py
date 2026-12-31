from __future__ import annotations

import copy
import hashlib
import json
import os
import re
import subprocess
import tempfile
import threading
import time
import uuid
from collections import OrderedDict
from pathlib import Path
from typing import Any

from jarvis.security.sandbox import PromptInjectionGuard

CREATE_NO_WINDOW = 0x08000000
_OCR_BOX_CACHE_TTL_S = 6.0
_OCR_BOX_CACHE_MAX = 16
_OCR_CACHE_LOCK = threading.Lock()
_OCR_CACHE: OrderedDict[tuple[str, str, int, str], tuple[float, dict[str, Any]]] = OrderedDict()
_OCR_CACHE_STATS: dict[str, int] = {"hits": 0, "misses": 0}
_LANG_TAG_RE = re.compile(r"^[a-zA-Z]{2,3}(?:-[a-zA-Z0-9]{2,8})*$")

_BEARER_TOKEN_RE = re.compile(r"\b(Bearer\s+)[A-Za-z0-9._\-~+/=]{8,}", re.IGNORECASE)
_API_TOKEN_RE = re.compile(
    r"\b(?:AIza[0-9A-Za-z_\-]{20,}|sk-(?:proj-|ant-|live-|test-)?[A-Za-z0-9_\-]{16,}|(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}|xox[baprs]-[A-Za-z0-9\-]{10,}|AKIA[0-9A-Z]{16})\b"
)
_EXPLICIT_SECRET_KV_RE = re.compile(
    r"\b((?:password|passwd|pwd|contrase(?:ñ|n)a|clave(?:\s+de\s+acceso)?|api[_\-\s]?key|access[_\-\s]?token|auth[_\-\s]?token|secret[_\-\s]?key)\s*[:=]\s*)([^\s,;]{3,})",
    re.IGNORECASE,
)
_CVV_RE = re.compile(
    r"\b((?:cvv2?|cvc2?|cid|c(?:ó|o)digo\s+de\s+seguridad)\s*[:=#-]?\s*)(\d{3,4})\b",
    re.IGNORECASE,
)
_OTP_AFTER_KW_RE = re.compile(
    r"\b((?:otp|2fa|mfa|totp|c(?:ó|o)digo(?:\s+de\s+(?:verificaci(?:ó|o)n|seguridad|acceso|autenticaci(?:ó|o)n))?|verification\s+code|security\s+code|auth(?:entication)?\s+code|one[- ]time\s+(?:code|passcode|password)|passcode)(?:\s+(?:es|is|de|para|code|c(?:ó|o)digo))?\s*[:=#-]?\s*)(\d{3}[\s-]?\d{3}|\d{6})\b",
    re.IGNORECASE,
)
_OTP_BEFORE_KW_RE = re.compile(
    r"\b(\d{6})(\s+(?:es\s+tu\s+c(?:ó|o)digo|is\s+your\s+(?:otp|2fa|verification|security|one[- ]time)|\(?(?:otp|2fa|mfa)\)?))",
    re.IGNORECASE,
)
_CARD_NUMBER_RE = re.compile(
    r"(?<![A-Za-z0-9_.$-])(?:\d{4}[ -]\d{4}[ -]\d{4}[ -]\d{1,4}(?:[ -]\d{1,3})?|\d{4}[ -]\d{6}[ -]\d{5}|\d{13,19})(?![A-Za-z0-9_.])"
)


def redact_sensitive_ocr_text(text: str) -> tuple[str, bool]:
    """
    Redacts payment card numbers (13-19 digits), CVV/CVC values, 6-digit OTP/2FA codes near auth
    keywords, Bearer/API tokens, and explicit password/contraseña values to `[REDACTED]` while
    leaving ordinary UI labels, headings, and prices untouched.
    """
    raw = "" if text is None else str(text)
    if not raw:
        return "", False

    out = raw
    redacted = False

    def _sub_card(match: re.Match[str]) -> str:
        nonlocal redacted
        cand = match.group(0)
        digits = sum(ch.isdigit() for ch in cand)
        if 13 <= digits <= 19:
            redacted = True
            return "[REDACTED]"
        return cand

    for pat, repl in (
        (_BEARER_TOKEN_RE, r"\1[REDACTED]"),
        (_API_TOKEN_RE, "[REDACTED]"),
        (_EXPLICIT_SECRET_KV_RE, r"\1[REDACTED]"),
        (_CVV_RE, r"\1[REDACTED]"),
        (_OTP_AFTER_KW_RE, r"\1[REDACTED]"),
        (_OTP_BEFORE_KW_RE, r"[REDACTED]\2"),
    ):
        updated, count = pat.subn(repl, out)
        if count > 0:
            out = updated
            redacted = True

    out = _CARD_NUMBER_RE.sub(_sub_card, out)
    return out, redacted


def _sanitize_lang_tag(lang_tag: str) -> str:
    clean = (lang_tag or "").strip()
    return clean if _LANG_TAG_RE.fullmatch(clean) else "es-MX"


def _clone_ocr_result(payload: dict[str, Any]) -> dict[str, Any]:
    """Returns an isolated copy of an OCR result dict so callers cannot mutate the cache."""
    cloned: dict[str, Any] = {}
    for key, val in payload.items():
        if isinstance(val, (str, int, float, bool)) or val is None:
            cloned[key] = val
        elif isinstance(val, list) and all(
            isinstance(item, dict)
            and all(isinstance(v, (str, int, float, bool)) or v is None for v in item.values())
            for item in val
        ):
            cloned[key] = [dict(item) for item in val]
        else:
            cloned[key] = copy.deepcopy(val)
    return cloned


def _ocr_cache_key(
    image_bytes: bytes,
    safe_lang: str,
    upscale_min_short_edge: int,
    *,
    kind: str,
) -> tuple[str, str, int, str]:
    digest = hashlib.blake2b(image_bytes, digest_size=16).hexdigest()
    return (digest, safe_lang, max(0, int(upscale_min_short_edge or 0)), kind)


def _prune_expired_locked(now: float) -> None:
    ttl_s = float(_OCR_BOX_CACHE_TTL_S)
    expired = [k for k, (ts, _val) in _OCR_CACHE.items() if (now - ts) >= ttl_s or (now - ts) < 0.0]
    for k in expired:
        del _OCR_CACHE[k]


def _ocr_cache_get(key: tuple[str, str, int, str]) -> dict[str, Any] | None:
    with _OCR_CACHE_LOCK:
        now = time.monotonic()
        entry = _OCR_CACHE.get(key)
        if entry is None:
            _OCR_CACHE_STATS["misses"] += 1
            return None
        stored_ts, payload = entry
        age = now - stored_ts
        if age >= float(_OCR_BOX_CACHE_TTL_S) or age < 0.0:
            del _OCR_CACHE[key]
            _OCR_CACHE_STATS["misses"] += 1
            return None
        _OCR_CACHE.move_to_end(key)
        _OCR_CACHE_STATS["hits"] += 1
        return _clone_ocr_result(payload)


def _ocr_cache_set(key: tuple[str, str, int, str], payload: dict[str, Any]) -> None:
    if not payload.get("ok"):
        return
    cloned = _clone_ocr_result(payload)
    with _OCR_CACHE_LOCK:
        max_entries = int(_OCR_BOX_CACHE_MAX)
        if max_entries <= 0:
            _OCR_CACHE.clear()
            return
        now = time.monotonic()
        _prune_expired_locked(now)
        if key in _OCR_CACHE:
            _OCR_CACHE.move_to_end(key)
        _OCR_CACHE[key] = (now, cloned)
        while len(_OCR_CACHE) > max_entries:
            _OCR_CACHE.popitem(last=False)


def clear_ocr_cache() -> None:
    """Clears the in-memory OCR LRU+TTL cache and resets hit/miss counters."""
    with _OCR_CACHE_LOCK:
        _OCR_CACHE.clear()
        _OCR_CACHE_STATS["hits"] = 0
        _OCR_CACHE_STATS["misses"] = 0


def ocr_cache_stats() -> dict[str, int]:
    """Returns current OCR cache counters: hits, misses, and live entries."""
    with _OCR_CACHE_LOCK:
        _prune_expired_locked(time.monotonic())
        return {
            "hits": int(_OCR_CACHE_STATS["hits"]),
            "misses": int(_OCR_CACHE_STATS["misses"]),
            "entries": len(_OCR_CACHE),
        }


def recognize_text_windows_ocr(image_bytes: bytes, lang_tag: str = "es-MX") -> dict[str, object]:
    """
    Runs local Windows 11 `Windows.Media.Ocr` offline over PNG/JPEG bytes.
    Returns explicit `{ok, text, language}` without fabricating results if unavailable.
    """
    if os.name != "nt" or not image_bytes:
        return {
            "ok": False,
            "text": "",
            "redacted": False,
            "injection_detected": False,
            "reason": "OCR local solo disponible en Windows con imagen válida.",
        }

    safe_lang = _sanitize_lang_tag(lang_tag)
    cache_key = _ocr_cache_key(image_bytes, safe_lang, 0, kind="text")
    cached = _ocr_cache_get(cache_key)
    if cached is not None:
        return cached
    tmp_img = Path(tempfile.gettempdir()) / f"jarvis_ocr_{uuid.uuid4().hex[:8]}.jpg"
    tmp_img.write_bytes(image_bytes)
    safe_path = str(tmp_img).replace("'", "''")
    ps = f"""
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
Add-Type -AssemblyName System.Runtime.WindowsRuntime
$null = [Windows.Storage.StorageFile, Windows.Storage, ContentType=WindowsRuntime]
$null = [Windows.Graphics.Imaging.BitmapDecoder, Windows.Graphics.Imaging, ContentType=WindowsRuntime]
$null = [Windows.Media.Ocr.OcrEngine, Windows.Foundation, ContentType=WindowsRuntime]
$asTaskGeneric = ([System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object {{ $_.Name -eq 'AsTask' -and $_.GetParameters().Count -eq 1 -and $_.IsGenericMethod }})[0]
function AwaitOp($op, $resType) {{
    $t = $asTaskGeneric.MakeGenericMethod($resType).Invoke($null, @($op))
    return $t.GetAwaiter().GetResult()
}}
$stream = $null
$bmp = $null
try {{
    $file = AwaitOp ([Windows.Storage.StorageFile]::GetFileFromPathAsync('{safe_path}')) ([Windows.Storage.StorageFile])
    $stream = AwaitOp ($file.OpenAsync([Windows.Storage.FileAccessMode]::Read)) ([Windows.Storage.Streams.IRandomAccessStream])
    $decoder = AwaitOp ([Windows.Graphics.Imaging.BitmapDecoder]::CreateAsync($stream)) ([Windows.Graphics.Imaging.BitmapDecoder])
    $bmp = AwaitOp ($decoder.GetSoftwareBitmapAsync()) ([Windows.Graphics.Imaging.SoftwareBitmap])
    $null = [Windows.Globalization.Language, Windows.Globalization, ContentType=WindowsRuntime]
    $ocr = [Windows.Media.Ocr.OcrEngine]::TryCreateFromUserProfileLanguages()
    if (-not $ocr) {{
        $lang = [Windows.Globalization.Language]::new('{safe_lang}')
        $ocr = [Windows.Media.Ocr.OcrEngine]::TryCreateFromLanguage($lang)
    }}
    if (-not $ocr) {{ exit 2 }}
    $res = AwaitOp ($ocr.RecognizeAsync($bmp)) ([Windows.Media.Ocr.OcrResult])
    Write-Output $res.Text
}} finally {{
    if ($bmp -and ($bmp -is [System.IDisposable])) {{ $bmp.Dispose() }}
    if ($stream -and ($stream -is [System.IDisposable])) {{ $stream.Dispose() }}
}}
"""
    try:
        p = subprocess.run(
            ["powershell", "-NoProfile", "-Command", ps],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=10,
            creationflags=CREATE_NO_WINDOW,
        )
        txt = (p.stdout or "").strip()
        if p.returncode == 2:
            return {
                "ok": False,
                "text": "",
                "language": safe_lang,
                "redacted": False,
                "injection_detected": False,
                "reason": "Sin paquete de idioma OCR instalado en Windows.",
            }
        safe_txt, was_redacted = redact_sensitive_ocr_text(txt)
        injection_detected = bool(
            PromptInjectionGuard.detect(safe_txt) or PromptInjectionGuard.detect(txt)
        )
        result: dict[str, object] = {
            "ok": p.returncode == 0,
            "text": safe_txt,
            "language": safe_lang,
            "redacted": was_redacted,
            "injection_detected": injection_detected,
        }
        if result["ok"]:
            _ocr_cache_set(cache_key, result)
        return result
    except subprocess.TimeoutExpired:
        return {
            "ok": False,
            "text": "",
            "language": safe_lang,
            "redacted": False,
            "injection_detected": False,
            "timeout": True,
            "reason": "TimeoutExpired",
        }
    except Exception as exc:
        return {
            "ok": False,
            "text": "",
            "language": safe_lang,
            "redacted": False,
            "injection_detected": False,
            "reason": type(exc).__name__,
        }
    finally:
        try:
            tmp_img.unlink(missing_ok=True)
        except Exception:
            pass


def upscale_image_for_ocr(
    image_bytes: bytes,
    *,
    min_short_edge: int = 1080,
    max_scale: float = 2.0,
    max_dim: int = 3840,
) -> tuple[bytes, float, int, int]:
    """
    Upscales low-resolution screenshots with LANCZOS + lossless PNG before OCR so tiny,
    closely packed UI text stays crisp. Returns ``(bytes_out, scale_factor, orig_w, orig_h)``.
    If already sharp enough or Pillow is unavailable, returns original bytes with scale ``1.0``.
    """
    if not image_bytes or int(min_short_edge or 0) <= 0:
        return image_bytes, 1.0, 0, 0
    try:
        import io

        from PIL import Image, ImageFilter

        with Image.open(io.BytesIO(image_bytes)) as src:
            img = src.convert("RGB")
        orig_w, orig_h = img.size
        if orig_w <= 0 or orig_h <= 0:
            return image_bytes, 1.0, 0, 0
        short_edge = min(orig_w, orig_h)
        long_edge = max(orig_w, orig_h)
        if short_edge >= int(min_short_edge):
            return image_bytes, 1.0, orig_w, orig_h
        desired = float(min_short_edge) / float(short_edge)
        cap_by_dim = float(max_dim) / float(long_edge) if long_edge > 0 else 1.0
        scale = min(desired, float(max_scale), cap_by_dim)
        if scale <= 1.05:
            return image_bytes, 1.0, orig_w, orig_h
        new_w = max(1, int(round(orig_w * scale)))
        new_h = max(1, int(round(orig_h * scale)))
        up = img.resize((new_w, new_h), Image.Resampling.LANCZOS)
        # Subtle unsharp mask sharpens glyph strokes without inventing ringing halos.
        up = up.filter(ImageFilter.UnsharpMask(radius=0.8, percent=70, threshold=3))
        out = io.BytesIO()
        up.save(out, format="PNG")
        return out.getvalue(), float(new_w) / float(orig_w), orig_w, orig_h
    except Exception:
        return image_bytes, 1.0, 0, 0


def recognize_ocr_boxes_windows(
    image_bytes: bytes,
    lang_tag: str = "es-MX",
    *,
    timeout_s: float = 3.5,
    upscale_min_short_edge: int = 0,
) -> dict[str, Any]:
    """
    Runs local Windows 11 `Windows.Media.Ocr` offline and returns exact physical pixel
    bounding boxes (`lines` and `words`) plus normalized `0..1000` coordinates.
    When ``upscale_min_short_edge > 0``, low-res frames are upscaled with LANCZOS before OCR
    and returned coordinates are scaled accurately back to the original image dimensions.
    """
    if os.name != "nt" or not image_bytes:
        return {
            "ok": False,
            "width": 0,
            "height": 0,
            "lines": [],
            "words": [],
            "redacted": False,
            "injection_detected": False,
            "reason": "OCR local no disponible.",
        }

    safe_lang = _sanitize_lang_tag(lang_tag)
    upscale_key = max(0, int(upscale_min_short_edge or 0))
    cache_key = _ocr_cache_key(image_bytes, safe_lang, upscale_key, kind="boxes")
    cached = _ocr_cache_get(cache_key)
    if cached is not None:
        return cached

    ocr_bytes, ocr_scale, orig_w, orig_h = upscale_image_for_ocr(
        image_bytes,
        min_short_edge=upscale_key,
    )
    img_ext = ".png" if ocr_scale > 1.0 else ".jpg"
    tmp_img = Path(tempfile.gettempdir()) / f"jarvis_ocr_box_{uuid.uuid4().hex[:8]}{img_ext}"
    tmp_img.write_bytes(ocr_bytes)
    safe_path = str(tmp_img).replace("'", "''")
    ps = f"""
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
Add-Type -AssemblyName System.Runtime.WindowsRuntime
$null = [Windows.Storage.StorageFile, Windows.Storage, ContentType=WindowsRuntime]
$null = [Windows.Graphics.Imaging.BitmapDecoder, Windows.Graphics.Imaging, ContentType=WindowsRuntime]
$null = [Windows.Media.Ocr.OcrEngine, Windows.Foundation, ContentType=WindowsRuntime]
$asTaskGeneric = ([System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object {{ $_.Name -eq 'AsTask' -and $_.GetParameters().Count -eq 1 -and $_.IsGenericMethod }})[0]
function AwaitOp($op, $resType) {{
    $t = $asTaskGeneric.MakeGenericMethod($resType).Invoke($null, @($op))
    return $t.GetAwaiter().GetResult()
}}
$stream = $null
$bmp = $null
try {{
    $file = AwaitOp ([Windows.Storage.StorageFile]::GetFileFromPathAsync('{safe_path}')) ([Windows.Storage.StorageFile])
    $stream = AwaitOp ($file.OpenAsync([Windows.Storage.FileAccessMode]::Read)) ([Windows.Storage.Streams.IRandomAccessStream])
    $decoder = AwaitOp ([Windows.Graphics.Imaging.BitmapDecoder]::CreateAsync($stream)) ([Windows.Graphics.Imaging.BitmapDecoder])
    $bmp = AwaitOp ($decoder.GetSoftwareBitmapAsync()) ([Windows.Graphics.Imaging.SoftwareBitmap])
    $pw = [int]$bmp.PixelWidth
    $ph = [int]$bmp.PixelHeight
    $null = [Windows.Globalization.Language, Windows.Globalization, ContentType=WindowsRuntime]
    $ocr = [Windows.Media.Ocr.OcrEngine]::TryCreateFromUserProfileLanguages()
    if (-not $ocr) {{
        $lang = [Windows.Globalization.Language]::new('{safe_lang}')
        $ocr = [Windows.Media.Ocr.OcrEngine]::TryCreateFromLanguage($lang)
    }}
    if (-not $ocr) {{ exit 2 }}
    $res = AwaitOp ($ocr.RecognizeAsync($bmp)) ([Windows.Media.Ocr.OcrResult])
    $linesOut = @()
    $wordsOut = @()
    foreach ($line in $res.Lines) {{
        $minX = 999999.0; $minY = 999999.0; $maxX = 0.0; $maxY = 0.0
        $hasW = $false
        foreach ($wd in $line.Words) {{
            $r = $wd.BoundingRect
            $wx = [int][Math]::Round($r.X)
            $wy = [int][Math]::Round($r.Y)
            $ww = [int][Math]::Round($r.Width)
            $wh = [int][Math]::Round($r.Height)
            if ($ww -gt 0 -and $wh -gt 0) {{
                $hasW = $true
                if ($r.X -lt $minX) {{ $minX = $r.X }}
                if ($r.Y -lt $minY) {{ $minY = $r.Y }}
                if (($r.X + $r.Width) -gt $maxX) {{ $maxX = $r.X + $r.Width }}
                if (($r.Y + $r.Height) -gt $maxY) {{ $maxY = $r.Y + $r.Height }}
                $wordsOut += [PSCustomObject]@{{ text = [string]$wd.Text; x = $wx; y = $wy; w = $ww; h = $wh }}
            }}
        }}
        if ($hasW) {{
            $lx = [int][Math]::Round($minX)
            $ly = [int][Math]::Round($minY)
            $lw = [int][Math]::Round($maxX - $minX)
            $lh = [int][Math]::Round($maxY - $minY)
            if ($lw -gt 0 -and $lh -gt 0) {{
                $linesOut += [PSCustomObject]@{{ text = [string]$line.Text; x = $lx; y = $ly; w = $lw; h = $lh }}
            }}
        }}
    }}
    [PSCustomObject]@{{ width = $pw; height = $ph; lines = $linesOut; words = $wordsOut }} | ConvertTo-Json -Depth 4 -Compress
}} finally {{
    if ($bmp -and ($bmp -is [System.IDisposable])) {{ $bmp.Dispose() }}
    if ($stream -and ($stream -is [System.IDisposable])) {{ $stream.Dispose() }}
}}
"""
    try:
        p = subprocess.run(
            ["powershell", "-NoProfile", "-Command", ps],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=max(1.0, float(timeout_s)),
            creationflags=CREATE_NO_WINDOW,
        )
        if p.returncode == 2:
            return {
                "ok": False,
                "width": 0,
                "height": 0,
                "lines": [],
                "words": [],
                "redacted": False,
                "injection_detected": False,
                "reason": "Sin idioma OCR.",
            }
        raw = (p.stdout or "").strip()
        if p.returncode != 0 or not raw:
            return {
                "ok": False,
                "width": 0,
                "height": 0,
                "lines": [],
                "words": [],
                "redacted": False,
                "injection_detected": False,
                "reason": "OCR vacío.",
            }
        payload = json.loads(raw)
        raw_img_w = max(1, int(payload.get("width") or 1))
        raw_img_h = max(1, int(payload.get("height") or 1))
        inv_scale = (1.0 / ocr_scale) if ocr_scale > 1.0 else 1.0
        img_w = orig_w if (ocr_scale > 1.0 and orig_w > 0) else max(1, int(round(raw_img_w * inv_scale)))
        img_h = orig_h if (ocr_scale > 1.0 and orig_h > 0) else max(1, int(round(raw_img_h * inv_scale)))

        def _norm_items(raw_list: Any) -> list[dict[str, Any]]:
            if isinstance(raw_list, dict):
                raw_list = [raw_list]
            if not isinstance(raw_list, list):
                return []
            out: list[dict[str, Any]] = []
            for it in raw_list:
                if not isinstance(it, dict):
                    continue
                txt = str(it.get("text") or "").strip()
                if not txt:
                    continue
                x = max(0, int(round(float(it.get("x") or 0) * inv_scale)))
                y = max(0, int(round(float(it.get("y") or 0) * inv_scale)))
                w = max(1, int(round(float(it.get("w") or 1) * inv_scale)))
                h = max(1, int(round(float(it.get("h") or 1) * inv_scale)))
                cx = x + w * 0.5
                cy = y + h * 0.5
                out.append(
                    {
                        "text": txt,
                        "x": x,
                        "y": y,
                        "w": w,
                        "h": h,
                        "cx": int(round(cx)),
                        "cy": int(round(cy)),
                        "x_norm": max(0, min(1000, int(round((cx / img_w) * 1000.0)))),
                        "y_norm": max(0, min(1000, int(round((cy / img_h) * 1000.0)))),
                        "w_norm": max(1, min(1000, int(round((w / img_w) * 1000.0)))),
                        "h_norm": max(1, min(1000, int(round((h / img_h) * 1000.0)))),
                    }
                )
            return out

        lines = _norm_items(payload.get("lines"))
        words = _norm_items(payload.get("words"))
        any_redacted = False
        raw_texts_for_guard: list[str] = []

        redacted_line_boxes: list[tuple[int, int, int, int, str]] = []
        for ln in lines:
            orig_txt = str(ln.get("text") or "")
            raw_texts_for_guard.append(orig_txt)
            safe_txt, was_redacted = redact_sensitive_ocr_text(orig_txt)
            if was_redacted:
                ln["text"] = safe_txt
                any_redacted = True
                lx, ly = int(ln["x"]), int(ln["y"])
                redacted_line_boxes.append((lx, ly, lx + int(ln["w"]), ly + int(ln["h"]), safe_txt))

        for wd in words:
            orig_w = str(wd.get("text") or "")
            raw_texts_for_guard.append(orig_w)
            safe_w, was_redacted = redact_sensitive_ocr_text(orig_w)
            if was_redacted:
                wd["text"] = safe_w
                any_redacted = True
                continue
            wcx, wcy = int(wd["cx"]), int(wd["cy"])
            for lx0, ly0, lx1, ly1, safe_line in redacted_line_boxes:
                if lx0 <= wcx <= lx1 and ly0 <= wcy <= ly1 and orig_w not in safe_line:
                    wd["text"] = "[REDACTED]"
                    any_redacted = True
                    break

        combined_guard_text = "\n".join(raw_texts_for_guard)
        injection_detected = bool(PromptInjectionGuard.detect(combined_guard_text))

        result: dict[str, Any] = {
            "ok": True,
            "width": img_w,
            "height": img_h,
            "ocr_scale": round(ocr_scale, 3),
            "language": safe_lang,
            "lines": lines,
            "words": words,
            "redacted": any_redacted,
            "injection_detected": injection_detected,
        }
        _ocr_cache_set(cache_key, result)
        return result
    except subprocess.TimeoutExpired:
        return {
            "ok": False,
            "width": 0,
            "height": 0,
            "lines": [],
            "words": [],
            "redacted": False,
            "injection_detected": False,
            "timeout": True,
            "reason": "TimeoutExpired",
        }
    except Exception as exc:
        return {
            "ok": False,
            "width": 0,
            "height": 0,
            "lines": [],
            "words": [],
            "redacted": False,
            "injection_detected": False,
            "reason": type(exc).__name__,
        }
    finally:
        try:
            tmp_img.unlink(missing_ok=True)
        except Exception:
            pass
