from __future__ import annotations

import os
import re
import subprocess
import tempfile
import uuid
from pathlib import Path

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
    $lang = [Windows.Globalization.Language]::new('{safe_lang}')
    $ocr = [Windows.Media.Ocr.OcrEngine]::TryCreateFromLanguage($lang)
    if (-not $ocr) {{ $ocr = [Windows.Media.Ocr.OcrEngine]::TryCreateFromUserProfileLanguages() }}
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
