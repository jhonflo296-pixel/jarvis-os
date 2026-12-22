from __future__ import annotations

import json
import os
import re
import subprocess
import tempfile
import uuid
from pathlib import Path
from typing import Any

CREATE_NO_WINDOW = 0x08000000
_LANG_TAG_RE = re.compile(r"^[a-zA-Z]{2,3}(?:-[a-zA-Z0-9]{2,8})*$")


def _sanitize_lang_tag(lang_tag: str) -> str:
    clean = (lang_tag or "").strip()
    return clean if _LANG_TAG_RE.fullmatch(clean) else "es-MX"


def recognize_text_windows_ocr(image_bytes: bytes, lang_tag: str = "es-MX") -> dict[str, object]:
    """
    Runs local Windows 11 `Windows.Media.Ocr` offline over PNG/JPEG bytes.
    Returns explicit `{ok, text, language}` without fabricating results if unavailable.
    """
    if os.name != "nt" or not image_bytes:
        return {"ok": False, "text": "", "reason": "OCR local solo disponible en Windows con imagen válida."}

    safe_lang = _sanitize_lang_tag(lang_tag)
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
            return {"ok": False, "text": "", "language": safe_lang, "reason": "Sin paquete de idioma OCR instalado en Windows."}
        return {"ok": p.returncode == 0, "text": txt, "language": safe_lang}
    except subprocess.TimeoutExpired:
        return {"ok": False, "text": "", "language": safe_lang, "timeout": True, "reason": "TimeoutExpired"}
    except Exception as exc:
        return {"ok": False, "text": "", "language": safe_lang, "reason": type(exc).__name__}
    finally:
        try:
            tmp_img.unlink(missing_ok=True)
        except Exception:
            pass


def recognize_ocr_boxes_windows(
    image_bytes: bytes,
    lang_tag: str = "es-MX",
    *,
    timeout_s: float = 3.5,
) -> dict[str, Any]:
    """
    Runs local Windows 11 `Windows.Media.Ocr` offline and returns exact physical pixel
    bounding boxes (`lines` and `words`) plus normalized `0..1000` coordinates.
    """
    if os.name != "nt" or not image_bytes:
        return {"ok": False, "width": 0, "height": 0, "lines": [], "words": [], "reason": "OCR local no disponible."}

    safe_lang = _sanitize_lang_tag(lang_tag)
    tmp_img = Path(tempfile.gettempdir()) / f"jarvis_ocr_box_{uuid.uuid4().hex[:8]}.jpg"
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
            return {"ok": False, "width": 0, "height": 0, "lines": [], "words": [], "reason": "Sin idioma OCR."}
        raw = (p.stdout or "").strip()
        if p.returncode != 0 or not raw:
            return {"ok": False, "width": 0, "height": 0, "lines": [], "words": [], "reason": "OCR vacío."}
        payload = json.loads(raw)
        img_w = max(1, int(payload.get("width") or 1))
        img_h = max(1, int(payload.get("height") or 1))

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
                x = max(0, int(it.get("x") or 0))
                y = max(0, int(it.get("y") or 0))
                w = max(1, int(it.get("w") or 1))
                h = max(1, int(it.get("h") or 1))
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

        return {
            "ok": True,
            "width": img_w,
            "height": img_h,
            "language": safe_lang,
            "lines": _norm_items(payload.get("lines")),
            "words": _norm_items(payload.get("words")),
        }
    except subprocess.TimeoutExpired:
        return {"ok": False, "width": 0, "height": 0, "lines": [], "words": [], "timeout": True, "reason": "TimeoutExpired"}
    except Exception as exc:
        return {"ok": False, "width": 0, "height": 0, "lines": [], "words": [], "reason": type(exc).__name__}
    finally:
        try:
            tmp_img.unlink(missing_ok=True)
        except Exception:
            pass
