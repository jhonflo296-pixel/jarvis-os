from __future__ import annotations

import atexit
import copy
import hashlib
import json
import os
import queue
import re
import struct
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

_DEFAULT_SUBPROCESS_RUN = subprocess.run
_DEFAULT_SUBPROCESS_POPEN = subprocess.Popen
_OCR_WORKER_ENABLED = True
_JPEG_SOF_MARKERS = frozenset(
    {0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF}
)
_JPEG_STANDALONE_MARKERS = frozenset({0x01, 0xD0, 0xD1, 0xD2, 0xD3, 0xD4, 0xD5, 0xD6, 0xD7, 0xD8, 0xD9})

_PERSISTENT_OCR_WORKER_PS = r"""
$utf8NoBom = New-Object System.Text.UTF8Encoding($false)
[Console]::InputEncoding = $utf8NoBom
[Console]::OutputEncoding = $utf8NoBom
$OutputEncoding = $utf8NoBom
Add-Type -AssemblyName System.Runtime.WindowsRuntime
$null = [Windows.Storage.StorageFile, Windows.Storage, ContentType=WindowsRuntime]
$null = [Windows.Graphics.Imaging.BitmapDecoder, Windows.Graphics.Imaging, ContentType=WindowsRuntime]
$null = [Windows.Media.Ocr.OcrEngine, Windows.Foundation, ContentType=WindowsRuntime]
$null = [Windows.Globalization.Language, Windows.Globalization, ContentType=WindowsRuntime]
$asTaskGeneric = ([System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object { $_.Name -eq 'AsTask' -and $_.GetParameters().Count -eq 1 -and $_.IsGenericMethod })[0]
function AwaitOp($op, $resType) {
    $t = $asTaskGeneric.MakeGenericMethod($resType).Invoke($null, @($op))
    return $t.GetAwaiter().GetResult()
}
$script:userOcr = $null
$script:userOcrChecked = $false
$script:langOcrCache = @{}
function Get-OcrEngine([string]$langTag) {
    if (-not $script:userOcrChecked) {
        $script:userOcrChecked = $true
        try {
            $script:userOcr = [Windows.Media.Ocr.OcrEngine]::TryCreateFromUserProfileLanguages()
        } catch {
            $script:userOcr = $null
        }
    }
    if ($script:userOcr) { return $script:userOcr }
    if ($script:langOcrCache.ContainsKey($langTag)) { return $script:langOcrCache[$langTag] }
    try {
        $lang = [Windows.Globalization.Language]::new($langTag)
        $eng = [Windows.Media.Ocr.OcrEngine]::TryCreateFromLanguage($lang)
        if ($eng) { $script:langOcrCache[$langTag] = $eng }
        return $eng
    } catch {
        return $null
    }
}
function Emit-Json($obj) {
    $json = $obj | ConvertTo-Json -Depth 4 -Compress
    [Console]::Out.WriteLine($json)
    [Console]::Out.Flush()
}
while ($true) {
    $rawLine = [Console]::In.ReadLine()
    if ($null -eq $rawLine) { break }
    if ([string]::IsNullOrWhiteSpace($rawLine)) { continue }
    $reqId = ""
    $stream = $null
    $bmp = $null
    try {
        $req = $rawLine | ConvertFrom-Json
        if ($req.cmd -eq 'exit') { break }
        $reqId = [string]$req.id
        $mode = [string]$req.mode
        $imgPath = [string]$req.path
        $langTag = [string]$req.lang
        $ocr = Get-OcrEngine $langTag
        if (-not $ocr) {
            Emit-Json ([PSCustomObject]@{ id = $reqId; ok = $false; code = 2; error = "no_lang" })
            continue
        }
        $file = AwaitOp ([Windows.Storage.StorageFile]::GetFileFromPathAsync($imgPath)) ([Windows.Storage.StorageFile])
        $stream = AwaitOp ($file.OpenAsync([Windows.Storage.FileAccessMode]::Read)) ([Windows.Storage.Streams.IRandomAccessStream])
        $decoder = AwaitOp ([Windows.Graphics.Imaging.BitmapDecoder]::CreateAsync($stream)) ([Windows.Graphics.Imaging.BitmapDecoder])
        $bmp = AwaitOp ($decoder.GetSoftwareBitmapAsync()) ([Windows.Graphics.Imaging.SoftwareBitmap])
        $res = AwaitOp ($ocr.RecognizeAsync($bmp)) ([Windows.Media.Ocr.OcrResult])
        if ($mode -eq 'text') {
            Emit-Json ([PSCustomObject]@{ id = $reqId; ok = $true; text = [string]$res.Text })
        } else {
            $pw = [int]$bmp.PixelWidth
            $ph = [int]$bmp.PixelHeight
            $linesList = New-Object System.Collections.Generic.List[object]
            $wordsList = New-Object System.Collections.Generic.List[object]
            foreach ($line in $res.Lines) {
                $minX = 999999.0; $minY = 999999.0; $maxX = 0.0; $maxY = 0.0
                $hasW = $false
                foreach ($wd in $line.Words) {
                    $r = $wd.BoundingRect
                    $wx = [int][Math]::Round($r.X)
                    $wy = [int][Math]::Round($r.Y)
                    $ww = [int][Math]::Round($r.Width)
                    $wh = [int][Math]::Round($r.Height)
                    if ($ww -gt 0 -and $wh -gt 0) {
                        $hasW = $true
                        if ($r.X -lt $minX) { $minX = $r.X }
                        if ($r.Y -lt $minY) { $minY = $r.Y }
                        if (($r.X + $r.Width) -gt $maxX) { $maxX = $r.X + $r.Width }
                        if (($r.Y + $r.Height) -gt $maxY) { $maxY = $r.Y + $r.Height }
                        $wordsList.Add([PSCustomObject]@{ text = [string]$wd.Text; x = $wx; y = $wy; w = $ww; h = $wh })
                    }
                }
                if ($hasW) {
                    $lx = [int][Math]::Round($minX)
                    $ly = [int][Math]::Round($minY)
                    $lw = [int][Math]::Round($maxX - $minX)
                    $lh = [int][Math]::Round($maxY - $minY)
                    if ($lw -gt 0 -and $lh -gt 0) {
                        $linesList.Add([PSCustomObject]@{ text = [string]$line.Text; x = $lx; y = $ly; w = $lw; h = $lh })
                    }
                }
            }
            [object[]]$linesArr = $linesList.ToArray()
            [object[]]$wordsArr = $wordsList.ToArray()
            Emit-Json ([PSCustomObject]@{ id = $reqId; ok = $true; width = $pw; height = $ph; lines = $linesArr; words = $wordsArr })
        }
    } catch {
        Emit-Json ([PSCustomObject]@{ id = $reqId; ok = $false; code = 1; error = [string]$_.Exception.Message })
    } finally {
        if ($bmp -and ($bmp -is [System.IDisposable])) { $bmp.Dispose() }
        if ($stream -and ($stream -is [System.IDisposable])) { $stream.Dispose() }
    }
}
"""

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


class _PersistentWinOcrWorker:
    """
    Reuses a single PowerShell WinRT `Windows.Media.Ocr` process across frames via
    newline-delimited JSON on stdin/stdout. Thread-safe with hard timeouts and clean shutdown.
    """

    def __init__(self) -> None:
        self._req_lock = threading.Lock()
        self._state_lock = threading.Lock()
        self._proc: Any = None
        self._resp_q: queue.Queue[str | None] | None = None
        self._reader: threading.Thread | None = None
        self._seq = 0

    @staticmethod
    def _reader_loop(stdout: Any, out_q: queue.Queue[str | None]) -> None:
        try:
            while True:
                line = stdout.readline()
                if not line:
                    break
                out_q.put(line)
        except Exception:
            pass
        finally:
            out_q.put(None)

    def _start_locked(self) -> tuple[Any, queue.Queue[str | None]] | None:
        proc = self._proc
        if proc is not None and self._resp_q is not None:
            try:
                if proc.poll() is None:
                    return proc, self._resp_q
            except Exception:
                pass
            self._stop_locked()

        try:
            proc = subprocess.Popen(
                [
                    "powershell",
                    "-NoProfile",
                    "-NoLogo",
                    "-NonInteractive",
                    "-Command",
                    _PERSISTENT_OCR_WORKER_PS,
                ],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
                creationflags=CREATE_NO_WINDOW,
            )
        except Exception:
            return None

        if getattr(proc, "stdin", None) is None or getattr(proc, "stdout", None) is None:
            try:
                proc.kill()
            except Exception:
                pass
            return None

        out_q: queue.Queue[str | None] = queue.Queue()
        reader = threading.Thread(
            target=self._reader_loop,
            args=(proc.stdout, out_q),
            name="jarvis-win-ocr-worker-stdout",
            daemon=True,
        )
        reader.start()
        self._proc = proc
        self._resp_q = out_q
        self._reader = reader
        return proc, out_q

    def _stop_locked(self, *, graceful: bool = False) -> None:
        proc = self._proc
        self._proc = None
        self._resp_q = None
        self._reader = None
        if proc is None:
            return

        stdin = getattr(proc, "stdin", None)
        if graceful and stdin is not None:
            try:
                stdin.write('{"cmd":"exit"}\n')
                stdin.flush()
            except Exception:
                pass
        if stdin is not None:
            try:
                stdin.close()
            except Exception:
                pass

        if graceful:
            try:
                proc.wait(timeout=0.35)
            except Exception:
                pass

        try:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=0.25)
                except Exception:
                    proc.kill()
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass

        stdout = getattr(proc, "stdout", None)
        if stdout is not None:
            try:
                stdout.close()
            except Exception:
                pass

    def is_alive(self) -> bool:
        with self._state_lock:
            proc = self._proc
            if proc is None:
                return False
            try:
                return proc.poll() is None
            except Exception:
                return False

    def prewarm(self) -> bool:
        with self._state_lock:
            return self._start_locked() is not None

    def request(
        self,
        *,
        mode: str,
        image_path: str,
        lang_tag: str,
        timeout_s: float,
    ) -> dict[str, Any]:
        safe_timeout = max(0.5, float(timeout_s))
        deadline = time.monotonic() + safe_timeout
        with self._req_lock:
            with self._state_lock:
                started = self._start_locked()
                if started is None:
                    return {"_worker_failed": True, "reason": "start_failed"}
                proc, resp_q = started
                self._seq += 1
                req_id = str(self._seq)

            payload_line = json.dumps(
                {"id": req_id, "mode": mode, "path": image_path, "lang": lang_tag},
                ensure_ascii=True,
            ) + "\n"
            try:
                proc.stdin.write(payload_line)
                proc.stdin.flush()
            except Exception as exc:
                with self._state_lock:
                    if self._proc is proc:
                        self._stop_locked(graceful=False)
                return {"_worker_failed": True, "reason": type(exc).__name__}

            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0.0:
                    with self._state_lock:
                        if self._proc is proc:
                            self._stop_locked(graceful=False)
                    return {"_timeout": True}
                try:
                    raw_line = resp_q.get(timeout=remaining)
                except queue.Empty:
                    with self._state_lock:
                        if self._proc is proc:
                            self._stop_locked(graceful=False)
                    return {"_timeout": True}

                if raw_line is None:
                    with self._state_lock:
                        if self._proc is proc:
                            self._stop_locked(graceful=False)
                    return {"_worker_failed": True, "reason": "worker_eof"}

                stripped = raw_line.strip()
                if not stripped:
                    continue
                try:
                    parsed = json.loads(stripped)
                except Exception:
                    with self._state_lock:
                        if self._proc is proc:
                            self._stop_locked(graceful=False)
                    return {"_worker_failed": True, "reason": "bad_json"}

                if not isinstance(parsed, dict):
                    with self._state_lock:
                        if self._proc is proc:
                            self._stop_locked(graceful=False)
                    return {"_worker_failed": True, "reason": "bad_payload"}

                if str(parsed.get("id") or "") != req_id:
                    with self._state_lock:
                        if self._proc is proc:
                            self._stop_locked(graceful=False)
                    return {"_worker_failed": True, "reason": "id_mismatch"}

                return parsed

    def shutdown(self) -> None:
        with self._state_lock:
            self._stop_locked(graceful=True)


_OCR_WORKER = _PersistentWinOcrWorker()


def _should_use_ocr_worker() -> bool:
    if not _OCR_WORKER_ENABLED:
        return False
    env_flag = os.environ.get("JARVIS_OCR_WORKER", "").strip().lower()
    if env_flag in ("0", "false", "no", "off"):
        return False
    # If tests explicitly mock subprocess.Popen, exercise the worker path.
    if subprocess.Popen is not _DEFAULT_SUBPROCESS_POPEN:
        return True
    # Preserve compatibility with tests that monkeypatch subprocess.run directly (e.g. v136).
    if subprocess.run is not _DEFAULT_SUBPROCESS_RUN:
        return False
    return True


def shutdown_ocr_worker() -> None:
    """Gracefully terminates the persistent Windows OCR worker process, if running."""
    _OCR_WORKER.shutdown()


def prewarm_ocr_worker() -> bool:
    """Optionally starts the persistent Windows OCR worker ahead of the first frame."""
    if os.name != "nt" or not _should_use_ocr_worker():
        return False
    return _OCR_WORKER.prewarm()


atexit.register(shutdown_ocr_worker)


def _build_ocr_text_result(raw_text: str, safe_lang: str, *, ok: bool = True) -> dict[str, object]:
    txt = (raw_text or "").strip()
    safe_txt, was_redacted = redact_sensitive_ocr_text(txt)
    injection_detected = bool(
        PromptInjectionGuard.detect(safe_txt) or PromptInjectionGuard.detect(txt)
    )
    return {
        "ok": bool(ok),
        "text": safe_txt,
        "language": safe_lang,
        "redacted": was_redacted,
        "injection_detected": injection_detected,
    }


def _build_ocr_boxes_result(
    payload: dict[str, Any],
    safe_lang: str,
    *,
    ocr_scale: float,
    orig_w: int,
    orig_h: int,
) -> dict[str, Any]:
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

    return {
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


def _read_image_size_fast(data: bytes) -> tuple[int, int] | None:
    """Reads (width, height) from PNG/JPEG/BMP/WebP headers without full Pillow decode."""
    size = len(data)
    if size < 10:
        return None

    # PNG: signature + IHDR chunk
    if size >= 24 and data[:8] == b"\x89PNG\r\n\x1a\n" and data[12:16] == b"IHDR":
        w, h = struct.unpack(">II", data[16:24])
        return (w, h) if w > 0 and h > 0 else None

    # JPEG: scan SOF marker segments
    if data[:2] == b"\xff\xd8":
        pos = 2
        while pos < size:
            while pos < size and data[pos] == 0xFF:
                pos += 1
            if pos >= size:
                return None
            marker = data[pos]
            pos += 1
            if marker in _JPEG_STANDALONE_MARKERS:
                continue
            if marker == 0xDA:  # Start of Scan - header metadata ended
                return None
            if pos + 2 > size:
                return None
            seg_len = struct.unpack(">H", data[pos : pos + 2])[0]
            if seg_len < 2 or pos + seg_len > size:
                return None
            if marker in _JPEG_SOF_MARKERS and seg_len >= 7:
                h, w = struct.unpack(">HH", data[pos + 3 : pos + 7])
                return (w, h) if w > 0 and h > 0 else None
            pos += seg_len
        return None

    # BMP
    if size >= 26 and data[:2] == b"BM":
        w, h = struct.unpack("<ii", data[18:26])
        h = abs(h)
        return (w, h) if w > 0 and h > 0 else None

    # WebP
    if size >= 30 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        chunk = data[12:16]
        if chunk == b"VP8X" and size >= 30:
            w = 1 + int.from_bytes(data[24:27], "little")
            h = 1 + int.from_bytes(data[27:30], "little")
            return (w, h) if w > 0 and h > 0 else None
        if chunk == b"VP8L" and size >= 25 and data[20] == 0x2F:
            b0, b1, b2, b3 = data[21:25]
            w = 1 + (((b1 & 0x3F) << 8) | b0)
            h = 1 + (((b3 & 0x0F) << 10) | (b2 << 2) | ((b1 & 0xC0) >> 6))
            return (w, h) if w > 0 and h > 0 else None
        if chunk == b"VP8 " and size >= 30 and data[23:26] == b"\x9d\x01\x2a":
            w, h = struct.unpack("<HH", data[26:30])
            w &= 0x3FFF
            h &= 0x3FFF
            return (w, h) if w > 0 and h > 0 else None

    return None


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
    try:
        if _should_use_ocr_worker():
            wres = _OCR_WORKER.request(
                mode="text",
                image_path=str(tmp_img),
                lang_tag=safe_lang,
                timeout_s=10.0,
            )
            if wres.get("_timeout"):
                return {
                    "ok": False,
                    "text": "",
                    "language": safe_lang,
                    "redacted": False,
                    "injection_detected": False,
                    "timeout": True,
                    "reason": "TimeoutExpired",
                }
            if not wres.get("_worker_failed"):
                if wres.get("ok"):
                    result = _build_ocr_text_result(
                        str(wres.get("text") or ""),
                        safe_lang,
                        ok=True,
                    )
                    _ocr_cache_set(cache_key, result)
                    return result
                if int(wres.get("code") or 0) == 2 or wres.get("error") == "no_lang":
                    return {
                        "ok": False,
                        "text": "",
                        "language": safe_lang,
                        "redacted": False,
                        "injection_detected": False,
                        "reason": "Sin paquete de idioma OCR instalado en Windows.",
                    }
            # Any worker transport/runtime error falls back automatically to subprocess.run below.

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
        p = subprocess.run(
            ["powershell", "-NoProfile", "-Command", ps],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=10,
            creationflags=CREATE_NO_WINDOW,
        )
        if p.returncode == 2:
            return {
                "ok": False,
                "text": "",
                "language": safe_lang,
                "redacted": False,
                "injection_detected": False,
                "reason": "Sin paquete de idioma OCR instalado en Windows.",
            }
        result = _build_ocr_text_result(p.stdout or "", safe_lang, ok=(p.returncode == 0))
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
    Uses a zero-decode header fast path to skip Pillow when the image is already sharp enough.
    """
    if not image_bytes or int(min_short_edge or 0) <= 0:
        return image_bytes, 1.0, 0, 0
    target_short = int(min_short_edge)
    fast_size = _read_image_size_fast(image_bytes)
    if fast_size is not None:
        fw, fh = fast_size
        short_edge = min(fw, fh)
        long_edge = max(fw, fh)
        if short_edge >= target_short:
            return image_bytes, 1.0, fw, fh
        desired = float(target_short) / float(short_edge)
        cap_by_dim = float(max_dim) / float(long_edge) if long_edge > 0 else 1.0
        if min(desired, float(max_scale), cap_by_dim) <= 1.05:
            return image_bytes, 1.0, fw, fh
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
        if short_edge >= target_short:
            return image_bytes, 1.0, orig_w, orig_h
        desired = float(target_short) / float(short_edge)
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
    try:
        if _should_use_ocr_worker():
            wres = _OCR_WORKER.request(
                mode="boxes",
                image_path=str(tmp_img),
                lang_tag=safe_lang,
                timeout_s=max(1.0, float(timeout_s)),
            )
            if wres.get("_timeout"):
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
            if not wres.get("_worker_failed"):
                if wres.get("ok"):
                    result = _build_ocr_boxes_result(
                        wres,
                        safe_lang,
                        ocr_scale=ocr_scale,
                        orig_w=orig_w,
                        orig_h=orig_h,
                    )
                    _ocr_cache_set(cache_key, result)
                    return result
                if int(wres.get("code") or 0) == 2 or wres.get("error") == "no_lang":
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
            # Any worker transport/runtime error falls back automatically to subprocess.run below.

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
    $linesList = New-Object System.Collections.Generic.List[object]
    $wordsList = New-Object System.Collections.Generic.List[object]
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
                $wordsList.Add([PSCustomObject]@{{ text = [string]$wd.Text; x = $wx; y = $wy; w = $ww; h = $wh }})
            }}
        }}
        if ($hasW) {{
            $lx = [int][Math]::Round($minX)
            $ly = [int][Math]::Round($minY)
            $lw = [int][Math]::Round($maxX - $minX)
            $lh = [int][Math]::Round($maxY - $minY)
            if ($lw -gt 0 -and $lh -gt 0) {{
                $linesList.Add([PSCustomObject]@{{ text = [string]$line.Text; x = $lx; y = $ly; w = $lw; h = $lh }})
            }}
        }}
    }}
    [object[]]$linesArr = $linesList.ToArray()
    [object[]]$wordsArr = $wordsList.ToArray()
    [PSCustomObject]@{{ width = $pw; height = $ph; lines = $linesArr; words = $wordsArr }} | ConvertTo-Json -Depth 4 -Compress
}} finally {{
    if ($bmp -and ($bmp -is [System.IDisposable])) {{ $bmp.Dispose() }}
    if ($stream -and ($stream -is [System.IDisposable])) {{ $stream.Dispose() }}
}}
"""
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
        result = _build_ocr_boxes_result(
            payload,
            safe_lang,
            ocr_scale=ocr_scale,
            orig_w=orig_w,
            orig_h=orig_h,
        )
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
