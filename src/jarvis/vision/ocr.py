from __future__ import annotations

import os
import subprocess
import tempfile
import uuid
from pathlib import Path

CREATE_NO_WINDOW = 0x08000000


def recognize_text_windows_ocr(image_bytes: bytes, lang_tag: str = "es-MX") -> dict[str, object]:
    """
    Runs local Windows 11 `Windows.Media.Ocr` offline over PNG/JPEG bytes.
    Returns explicit `{ok, text, language}` without fabricating results if unavailable.
    """
    if os.name != "nt" or not image_bytes:
        return {"ok": False, "text": "", "reason": "OCR local solo disponible en Windows con imagen válida."}

    tmp_img = Path(tempfile.gettempdir()) / f"jarvis_ocr_{uuid.uuid4().hex[:8]}.jpg"
    tmp_img.write_bytes(image_bytes)
    safe_path = str(tmp_img).replace("'", "''")
    ps = f"""
Add-Type -AssemblyName System.Runtime.WindowsRuntime
$null = [Windows.Storage.StorageFile, Windows.Storage, ContentType=WindowsRuntime]
$null = [Windows.Graphics.Imaging.BitmapDecoder, Windows.Graphics.Imaging, ContentType=WindowsRuntime]
$null = [Windows.Media.Ocr.OcrEngine, Windows.Foundation, ContentType=WindowsRuntime]
$asTaskGeneric = ([System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object {{ $_.Name -eq 'AsTask' -and $_.GetParameters().Count -eq 1 -and $_.IsGenericMethod }})[0]
function AwaitOp($op, $resType) {{
    $t = $asTaskGeneric.MakeGenericMethod($resType).Invoke($null, @($op))
    return $t.GetAwaiter().GetResult()
}}
$file = AwaitOp ([Windows.Storage.StorageFile]::GetFileFromPathAsync('{safe_path}')) ([Windows.Storage.StorageFile])
$stream = AwaitOp ($file.OpenAsync([Windows.Storage.FileAccessMode]::Read)) ([Windows.Storage.Streams.IRandomAccessStream])
$decoder = AwaitOp ([Windows.Graphics.Imaging.BitmapDecoder]::CreateAsync($stream)) ([Windows.Graphics.Imaging.BitmapDecoder])
$bmp = AwaitOp ($decoder.GetSoftwareBitmapAsync()) ([Windows.Graphics.Imaging.SoftwareBitmap])
$lang = [Windows.Globalization.Language]::new('{lang_tag}')
$ocr = [Windows.Media.Ocr.OcrEngine]::TryCreateFromLanguage($lang)
if (-not $ocr) {{ $ocr = [Windows.Media.Ocr.OcrEngine]::TryCreateFromUserProfileLanguages() }}
$res = AwaitOp ($ocr.RecognizeAsync($bmp)) ([Windows.Media.Ocr.OcrResult])
Write-Output $res.Text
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
        return {"ok": p.returncode == 0, "text": txt, "language": lang_tag}
    except Exception as exc:
        return {"ok": False, "text": "", "reason": type(exc).__name__}
    finally:
        try:
            tmp_img.unlink()
        except Exception:
            pass
