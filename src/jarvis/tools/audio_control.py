from __future__ import annotations

import ctypes
import json
import os
import re
import subprocess
import time
import unicodedata
import uuid
from contextlib import contextmanager
from typing import Any, Callable, Iterator, Sequence

import psutil

AUDIO_AUDIBLE_PEAK_THRESHOLD: float = 0.002
DEFAULT_MEDIA_PROCESSES: tuple[str, ...] = (
    "chrome.exe",
    "msedge.exe",
    "firefox.exe",
    "brave.exe",
    "opera.exe",
    "spotify.exe",
)

# Verified WASAPI COM CLSID / IIDs
_CLSID_MM_DEVICE_ENUMERATOR = "BCDE0395-E52F-467C-8E3D-C4579291692E"
_IID_IMM_DEVICE_ENUMERATOR = "A95664D2-9614-4F35-A746-DE8DB63617E6"
_IID_IAUDIO_ENDPOINT_VOLUME = "5CDF2C82-841E-4546-9722-0CF74078229A"
_IID_IAUDIO_METER_INFORMATION = "C02216F6-8C67-4B5B-9D00-D008E73E0064"
_IID_IAUDIO_SESSION_MANAGER2 = "77AA99A0-1BD6-484F-8BC7-2C654C9A9B6F"
_IID_IAUDIO_SESSION_CONTROL2 = "bfb7ff88-7239-4fc9-8fa2-07c950be9c6d"
_IID_ISIMPLE_AUDIO_VOLUME = "87CE5498-68D6-44E5-9215-6DA47EF883D8"

# COM constants
_CLSCTX_ALL = 0x17
_COINIT_MULTITHREADED = 0x0
_RPC_E_CHANGED_MODE = 0x80010106
_E_RENDER = 0
_E_MULTIMEDIA = 1
_SESSION_STATE_ACTIVE = 1

if os.name == "nt":
    from ctypes import wintypes

    class _GUID(ctypes.Structure):
        _fields_ = [
            ("Data1", wintypes.DWORD),
            ("Data2", wintypes.WORD),
            ("Data3", wintypes.WORD),
            ("Data4", ctypes.c_ubyte * 8),
        ]

    def _make_guid(guid_str: str) -> _GUID:
        return _GUID.from_buffer_copy(uuid.UUID(guid_str).bytes_le)

    def _get_ole32() -> Any:
        ole32 = ctypes.windll.ole32
        ole32.CoInitializeEx.argtypes = [ctypes.c_void_p, wintypes.DWORD]
        ole32.CoInitializeEx.restype = ctypes.c_long
        ole32.CoUninitialize.argtypes = []
        ole32.CoUninitialize.restype = None
        ole32.CoCreateInstance.argtypes = [
            ctypes.POINTER(_GUID),
            ctypes.c_void_p,
            wintypes.DWORD,
            ctypes.POINTER(_GUID),
            ctypes.POINTER(ctypes.c_void_p),
        ]
        ole32.CoCreateInstance.restype = ctypes.c_long
        return ole32

    def _com_method(ptr: ctypes.c_void_p, index: int, restype: Any, *argtypes: Any) -> Any:
        vtable = ctypes.cast(ptr, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
        proto = ctypes.WINFUNCTYPE(restype, ctypes.c_void_p, *argtypes)
        return proto(vtable[index])

    def _com_release(ptr: ctypes.c_void_p | None) -> None:
        if ptr is not None and ptr.value:
            release = _com_method(ptr, 2, ctypes.c_ulong)
            release(ptr)
            ptr.value = None

    def _com_query_interface(ptr: ctypes.c_void_p, iid_str: str) -> tuple[int, ctypes.c_void_p]:
        iid = _make_guid(iid_str)
        out = ctypes.c_void_p()
        qi = _com_method(
            ptr,
            0,
            ctypes.c_long,
            ctypes.POINTER(_GUID),
            ctypes.POINTER(ctypes.c_void_p),
        )
        hr = int(qi(ptr, ctypes.byref(iid), ctypes.byref(out)))
        return hr, out

    def _check_hr(hr: int, context: str) -> None:
        if hr < 0:
            raise OSError(f"{context} failed (hr=0x{hr & 0xFFFFFFFF:08x})")

    @contextmanager
    def _com_initialized() -> Iterator[None]:
        ole32 = _get_ole32()
        hr = int(ole32.CoInitializeEx(None, _COINIT_MULTITHREADED))
        should_uninit = hr in (0, 1)
        if hr < 0 and (hr & 0xFFFFFFFF) != _RPC_E_CHANGED_MODE:
            _check_hr(hr, "CoInitializeEx")
        try:
            yield
        finally:
            if should_uninit:
                ole32.CoUninitialize()

    @contextmanager
    def _default_render_device() -> Iterator[ctypes.c_void_p]:
        ole32 = _get_ole32()
        enumerator = ctypes.c_void_p()
        device = ctypes.c_void_p()
        try:
            clsid = _make_guid(_CLSID_MM_DEVICE_ENUMERATOR)
            iid_enum = _make_guid(_IID_IMM_DEVICE_ENUMERATOR)
            hr = int(
                ole32.CoCreateInstance(
                    ctypes.byref(clsid),
                    None,
                    _CLSCTX_ALL,
                    ctypes.byref(iid_enum),
                    ctypes.byref(enumerator),
                )
            )
            _check_hr(hr, "CoCreateInstance(MMDeviceEnumerator)")

            get_default_endpoint = _com_method(
                enumerator,
                4,
                ctypes.c_long,
                ctypes.c_int,
                ctypes.c_int,
                ctypes.POINTER(ctypes.c_void_p),
            )
            hr = int(get_default_endpoint(enumerator, _E_RENDER, _E_MULTIMEDIA, ctypes.byref(device)))
            _check_hr(hr, "IMMDeviceEnumerator::GetDefaultAudioEndpoint")
            yield device
        finally:
            _com_release(device)
            _com_release(enumerator)

    def _activate_interface(device: ctypes.c_void_p, iid_str: str) -> ctypes.c_void_p:
        iid = _make_guid(iid_str)
        out = ctypes.c_void_p()
        activate = _com_method(
            device,
            3,
            ctypes.c_long,
            ctypes.POINTER(_GUID),
            wintypes.DWORD,
            ctypes.c_void_p,
            ctypes.POINTER(ctypes.c_void_p),
        )
        hr = int(activate(device, ctypes.byref(iid), _CLSCTX_ALL, None, ctypes.byref(out)))
        _check_hr(hr, f"IMMDevice::Activate({iid_str})")
        return out

    def _get_session_enumerator(device: ctypes.c_void_p) -> tuple[ctypes.c_void_p, ctypes.c_void_p]:
        manager = _activate_interface(device, _IID_IAUDIO_SESSION_MANAGER2)
        session_enum = ctypes.c_void_p()
        try:
            get_enum = _com_method(
                manager,
                5,
                ctypes.c_long,
                ctypes.POINTER(ctypes.c_void_p),
            )
            hr = int(get_enum(manager, ctypes.byref(session_enum)))
            _check_hr(hr, "IAudioSessionManager2::GetSessionEnumerator")
            return manager, session_enum
        except Exception:
            _com_release(session_enum)
            _com_release(manager)
            raise

    def _resolve_process_name(pid: int, cache: dict[int, str]) -> str:
        if pid <= 0:
            return ""
        if pid not in cache:
            try:
                cache[pid] = str(psutil.Process(pid).name() or "")
            except (psutil.Error, OSError, ValueError):
                cache[pid] = ""
        return cache[pid]

    def _read_endpoint_volume(ep_vol: ctypes.c_void_p) -> tuple[int, bool]:
        scalar = ctypes.c_float(0.0)
        muted = wintypes.BOOL(False)
        get_vol = _com_method(ep_vol, 9, ctypes.c_long, ctypes.POINTER(ctypes.c_float))
        get_mute = _com_method(ep_vol, 15, ctypes.c_long, ctypes.POINTER(wintypes.BOOL))
        _check_hr(int(get_vol(ep_vol, ctypes.byref(scalar))), "IAudioEndpointVolume::GetMasterVolumeLevelScalar")
        _check_hr(int(get_mute(ep_vol, ctypes.byref(muted))), "IAudioEndpointVolume::GetMute")
        return _scalar_to_pct(scalar.value), bool(muted.value)

    def _read_meter_peak(meter: ctypes.c_void_p) -> float:
        peak = ctypes.c_float(0.0)
        get_peak = _com_method(meter, 3, ctypes.c_long, ctypes.POINTER(ctypes.c_float))
        hr = int(get_peak(meter, ctypes.byref(peak)))
        if hr < 0:
            return 0.0
        return max(0.0, float(peak.value))


def _clamp_pct(value: int | float) -> int:
    return max(0, min(100, int(round(value))))


def _scalar_to_pct(scalar: float) -> int:
    return _clamp_pct(max(0.0, min(1.0, float(scalar))) * 100.0)


def _normalize_process_names(process_names: tuple[str, ...]) -> set[str]:
    return {str(name).strip().lower() for name in process_names if str(name).strip()}


def _sample_count(sample_ms: int) -> int:
    if sample_ms <= 0:
        return 1
    if sample_ms < 40:
        return 4
    return 5


def _empty_probe_result(
    *,
    ok: bool,
    supported: bool,
    error: str = "",
) -> dict[str, Any]:
    return {
        "ok": ok,
        "supported": supported,
        "master_volume_pct": 0,
        "master_muted": False,
        "system_peak": 0.0,
        "media_sessions": [],
        "media_muted": False,
        "media_volume_pct": 100,
        "media_peak": 0.0,
        "media_audible": False,
        "error": error,
    }


def _compute_media_summary(
    *,
    master_muted: bool,
    system_peak: float,
    media_sessions: list[dict[str, Any]],
) -> tuple[bool, int, float, bool]:
    if master_muted:
        media_muted = True
    elif media_sessions:
        active_sessions = [s for s in media_sessions if int(s["state"]) == _SESSION_STATE_ACTIVE]
        media_muted = any(bool(s["muted"]) for s in active_sessions) or all(
            bool(s["muted"]) for s in media_sessions
        )
    else:
        media_muted = False

    media_volume_pct = min((int(s["volume_pct"]) for s in media_sessions), default=100)
    if media_sessions:
        media_peak = max(float(s["peak"]) for s in media_sessions)
    else:
        media_peak = float(system_peak) if system_peak > 0.0 else 0.0
    media_peak = round(media_peak, 6)
    media_audible = (not master_muted) and (media_peak > AUDIO_AUDIBLE_PEAK_THRESHOLD)
    return media_muted, media_volume_pct, media_peak, media_audible


def _probe_windows_audio_state_impl(
    targets: set[str],
    *,
    sample_ms: int,
) -> dict[str, Any]:
    ep_vol: ctypes.c_void_p | None = None
    sys_meter: ctypes.c_void_p | None = None
    session_mgr: ctypes.c_void_p | None = None
    session_enum: ctypes.c_void_p | None = None
    held_session_ptrs: list[ctypes.c_void_p] = []

    try:
        with _com_initialized(), _default_render_device() as device:
            ep_vol = _activate_interface(device, _IID_IAUDIO_ENDPOINT_VOLUME)
            sys_meter = _activate_interface(device, _IID_IAUDIO_METER_INFORMATION)
            master_volume_pct, master_muted = _read_endpoint_volume(ep_vol)

            session_handles: list[dict[str, Any]] = []
            if targets:
                session_mgr, session_enum = _get_session_enumerator(device)
                count_val = ctypes.c_int(0)
                get_count = _com_method(session_enum, 3, ctypes.c_long, ctypes.POINTER(ctypes.c_int))
                get_session = _com_method(
                    session_enum,
                    4,
                    ctypes.c_long,
                    ctypes.c_int,
                    ctypes.POINTER(ctypes.c_void_p),
                )
                _check_hr(int(get_count(session_enum, ctypes.byref(count_val))), "IAudioSessionEnumerator::GetCount")
                pid_cache: dict[int, str] = {}

                for idx in range(max(0, int(count_val.value))):
                    ctrl = ctypes.c_void_p()
                    ctrl2: ctypes.c_void_p | None = None
                    simple_vol: ctypes.c_void_p | None = None
                    sess_meter: ctypes.c_void_p | None = None
                    keep_ptrs = False
                    try:
                        if int(get_session(session_enum, idx, ctypes.byref(ctrl))) < 0 or not ctrl.value:
                            continue
                        hr2, ctrl2 = _com_query_interface(ctrl, _IID_IAUDIO_SESSION_CONTROL2)
                        if hr2 < 0 or not ctrl2.value:
                            continue

                        pid_val = wintypes.DWORD(0)
                        get_pid = _com_method(ctrl2, 14, ctypes.c_long, ctypes.POINTER(wintypes.DWORD))
                        if int(get_pid(ctrl2, ctypes.byref(pid_val))) < 0:
                            continue
                        pid = int(pid_val.value)
                        proc_name = _resolve_process_name(pid, pid_cache)
                        if not proc_name or proc_name.lower() not in targets:
                            continue

                        hr_vol, simple_vol = _com_query_interface(ctrl, _IID_ISIMPLE_AUDIO_VOLUME)
                        if hr_vol < 0 or not simple_vol.value:
                            continue

                        hr_meter, sess_meter = _com_query_interface(ctrl, _IID_IAUDIO_METER_INFORMATION)
                        if hr_meter < 0 or not sess_meter.value:
                            _com_release(sess_meter)
                            sess_meter = None

                        state_val = ctypes.c_int(0)
                        get_state = _com_method(ctrl2, 3, ctypes.c_long, ctypes.POINTER(ctypes.c_int))
                        int(get_state(ctrl2, ctypes.byref(state_val)))

                        vol_scalar = ctypes.c_float(1.0)
                        sess_muted = wintypes.BOOL(False)
                        get_s_vol = _com_method(simple_vol, 4, ctypes.c_long, ctypes.POINTER(ctypes.c_float))
                        get_s_mute = _com_method(simple_vol, 6, ctypes.c_long, ctypes.POINTER(wintypes.BOOL))
                        int(get_s_vol(simple_vol, ctypes.byref(vol_scalar)))
                        int(get_s_mute(simple_vol, ctypes.byref(sess_muted)))

                        entry = {
                            "pid": pid,
                            "process": proc_name,
                            "state": int(state_val.value),
                            "volume_pct": _scalar_to_pct(vol_scalar.value),
                            "muted": bool(sess_muted.value),
                            "peak": 0.0,
                        }
                        session_handles.append(
                            {
                                "ctrl2": ctrl2,
                                "meter": sess_meter,
                                "entry": entry,
                            }
                        )
                        held_session_ptrs.append(ctrl2)
                        held_session_ptrs.append(simple_vol)
                        if sess_meter is not None:
                            held_session_ptrs.append(sess_meter)
                        keep_ptrs = True
                    finally:
                        if not keep_ptrs:
                            _com_release(sess_meter)
                            _com_release(simple_vol)
                            _com_release(ctrl2)
                        _com_release(ctrl)

            samples = _sample_count(sample_ms)
            interval_s = (sample_ms / 1000.0) / (samples - 1) if samples > 1 else 0.0
            system_peak = 0.0
            for sample_idx in range(samples):
                if sample_idx > 0 and interval_s > 0.0:
                    time.sleep(interval_s)
                system_peak = max(system_peak, _read_meter_peak(sys_meter))
                for handle in session_handles:
                    entry = handle["entry"]
                    state_val = ctypes.c_int(entry["state"])
                    get_state = _com_method(handle["ctrl2"], 3, ctypes.c_long, ctypes.POINTER(ctypes.c_int))
                    if int(get_state(handle["ctrl2"], ctypes.byref(state_val))) >= 0:
                        st = int(state_val.value)
                        if st == _SESSION_STATE_ACTIVE or entry["state"] != _SESSION_STATE_ACTIVE:
                            entry["state"] = st
                    meter = handle["meter"]
                    if meter is not None:
                        entry["peak"] = max(float(entry["peak"]), _read_meter_peak(meter))

            media_sessions = [
                {
                    **handle["entry"],
                    "peak": round(float(handle["entry"]["peak"]), 6),
                }
                for handle in session_handles
            ]
            system_peak = round(system_peak, 6)
            media_muted, media_volume_pct, media_peak, media_audible = _compute_media_summary(
                master_muted=master_muted,
                system_peak=system_peak,
                media_sessions=media_sessions,
            )
            return {
                "ok": True,
                "supported": True,
                "master_volume_pct": master_volume_pct,
                "master_muted": master_muted,
                "system_peak": system_peak,
                "media_sessions": media_sessions,
                "media_muted": media_muted,
                "media_volume_pct": media_volume_pct,
                "media_peak": media_peak,
                "media_audible": media_audible,
                "error": "",
            }
    finally:
        for ptr in reversed(held_session_ptrs):
            _com_release(ptr)
        _com_release(session_enum)
        _com_release(session_mgr)
        _com_release(sys_meter)
        _com_release(ep_vol)


def probe_windows_audio_state(
    process_names: tuple[str, ...] = DEFAULT_MEDIA_PROCESSES,
    *,
    sample_ms: int = 180,
) -> dict[str, Any]:
    """Read Windows master and matching media session audio state via WASAPI."""
    if os.name != "nt":
        return _empty_probe_result(ok=True, supported=False)
    targets = _normalize_process_names(process_names)
    try:
        return _probe_windows_audio_state_impl(targets, sample_ms=max(0, int(sample_ms)))
    except Exception as exc:
        return _empty_probe_result(ok=False, supported=True, error=str(exc))


def set_system_audio_state(
    *,
    mute: bool | None = None,
    volume_pct: int | None = None,
    delta_pct: int | None = None,
) -> dict[str, Any]:
    """Adjust Windows master mute and/or volume percentage (clamped 0..100)."""
    if os.name != "nt":
        empty = _empty_probe_result(ok=True, supported=False)
        return {
            "ok": True,
            "master_volume_pct": 0,
            "master_muted": False,
            "before": empty,
            "after": empty,
            "error": "",
        }

    before = probe_windows_audio_state(sample_ms=0)
    if not before.get("ok"):
        return {
            "ok": False,
            "master_volume_pct": int(before.get("master_volume_pct", 0)),
            "master_muted": bool(before.get("master_muted", False)),
            "before": before,
            "after": before,
            "error": str(before.get("error", "")),
        }

    ep_vol: ctypes.c_void_p | None = None
    try:
        target_vol: int | None = None
        if volume_pct is not None:
            target_vol = _clamp_pct(volume_pct)
        elif delta_pct is not None:
            target_vol = _clamp_pct(int(before["master_volume_pct"]) + int(delta_pct))

        with _com_initialized(), _default_render_device() as device:
            ep_vol = _activate_interface(device, _IID_IAUDIO_ENDPOINT_VOLUME)
            if target_vol is not None:
                set_vol = _com_method(
                    ep_vol,
                    7,
                    ctypes.c_long,
                    ctypes.c_float,
                    ctypes.c_void_p,
                )
                _check_hr(
                    int(set_vol(ep_vol, ctypes.c_float(target_vol / 100.0), None)),
                    "IAudioEndpointVolume::SetMasterVolumeLevelScalar",
                )
            if mute is not None:
                set_mute = _com_method(
                    ep_vol,
                    14,
                    ctypes.c_long,
                    wintypes.BOOL,
                    ctypes.c_void_p,
                )
                _check_hr(
                    int(set_mute(ep_vol, wintypes.BOOL(bool(mute)), None)),
                    "IAudioEndpointVolume::SetMute",
                )
    except Exception as exc:
        return {
            "ok": False,
            "master_volume_pct": int(before.get("master_volume_pct", 0)),
            "master_muted": bool(before.get("master_muted", False)),
            "before": before,
            "after": before,
            "error": str(exc),
        }
    finally:
        _com_release(ep_vol)

    after = probe_windows_audio_state(sample_ms=0)
    return {
        "ok": bool(after.get("ok")),
        "master_volume_pct": int(after.get("master_volume_pct", 0)),
        "master_muted": bool(after.get("master_muted", False)),
        "before": before,
        "after": after,
        "error": str(after.get("error", "")),
    }


def set_app_audio_state(
    process_names: tuple[str, ...] = DEFAULT_MEDIA_PROCESSES,
    *,
    mute: bool | None = None,
    volume_pct: int | None = None,
) -> dict[str, Any]:
    """Adjust ISimpleAudioVolume mute/volume on all matching media process sessions."""
    if os.name != "nt":
        return {"ok": True, "affected": 0, "sessions": [], "error": ""}

    targets = _normalize_process_names(process_names)
    if not targets:
        return {"ok": True, "affected": 0, "sessions": [], "error": ""}

    session_mgr: ctypes.c_void_p | None = None
    session_enum: ctypes.c_void_p | None = None
    updated_sessions: list[dict[str, Any]] = []
    target_vol = _clamp_pct(volume_pct) if volume_pct is not None else None

    try:
        with _com_initialized(), _default_render_device() as device:
            session_mgr, session_enum = _get_session_enumerator(device)
            count_val = ctypes.c_int(0)
            get_count = _com_method(session_enum, 3, ctypes.c_long, ctypes.POINTER(ctypes.c_int))
            get_session = _com_method(
                session_enum,
                4,
                ctypes.c_long,
                ctypes.c_int,
                ctypes.POINTER(ctypes.c_void_p),
            )
            _check_hr(int(get_count(session_enum, ctypes.byref(count_val))), "IAudioSessionEnumerator::GetCount")
            pid_cache: dict[int, str] = {}

            for idx in range(max(0, int(count_val.value))):
                ctrl = ctypes.c_void_p()
                ctrl2: ctypes.c_void_p | None = None
                simple_vol: ctypes.c_void_p | None = None
                try:
                    if int(get_session(session_enum, idx, ctypes.byref(ctrl))) < 0 or not ctrl.value:
                        continue
                    hr2, ctrl2 = _com_query_interface(ctrl, _IID_IAUDIO_SESSION_CONTROL2)
                    if hr2 < 0 or not ctrl2.value:
                        continue

                    pid_val = wintypes.DWORD(0)
                    get_pid = _com_method(ctrl2, 14, ctypes.c_long, ctypes.POINTER(wintypes.DWORD))
                    if int(get_pid(ctrl2, ctypes.byref(pid_val))) < 0:
                        continue
                    pid = int(pid_val.value)
                    proc_name = _resolve_process_name(pid, pid_cache)
                    if not proc_name or proc_name.lower() not in targets:
                        continue

                    hr_vol, simple_vol = _com_query_interface(ctrl, _IID_ISIMPLE_AUDIO_VOLUME)
                    if hr_vol < 0 or not simple_vol.value:
                        continue

                    if target_vol is not None:
                        set_s_vol = _com_method(
                            simple_vol,
                            3,
                            ctypes.c_long,
                            ctypes.c_float,
                            ctypes.c_void_p,
                        )
                        _check_hr(
                            int(set_s_vol(simple_vol, ctypes.c_float(target_vol / 100.0), None)),
                            "ISimpleAudioVolume::SetMasterVolume",
                        )
                    if mute is not None:
                        set_s_mute = _com_method(
                            simple_vol,
                            5,
                            ctypes.c_long,
                            wintypes.BOOL,
                            ctypes.c_void_p,
                        )
                        _check_hr(
                            int(set_s_mute(simple_vol, wintypes.BOOL(bool(mute)), None)),
                            "ISimpleAudioVolume::SetMute",
                        )

                    state_val = ctypes.c_int(0)
                    vol_scalar = ctypes.c_float(1.0)
                    sess_muted = wintypes.BOOL(False)
                    get_state = _com_method(ctrl2, 3, ctypes.c_long, ctypes.POINTER(ctypes.c_int))
                    get_s_vol = _com_method(simple_vol, 4, ctypes.c_long, ctypes.POINTER(ctypes.c_float))
                    get_s_mute = _com_method(simple_vol, 6, ctypes.c_long, ctypes.POINTER(wintypes.BOOL))
                    int(get_state(ctrl2, ctypes.byref(state_val)))
                    int(get_s_vol(simple_vol, ctypes.byref(vol_scalar)))
                    int(get_s_mute(simple_vol, ctypes.byref(sess_muted)))
                    updated_sessions.append(
                        {
                            "pid": pid,
                            "process": proc_name,
                            "state": int(state_val.value),
                            "volume_pct": _scalar_to_pct(vol_scalar.value),
                            "muted": bool(sess_muted.value),
                        }
                    )
                finally:
                    _com_release(simple_vol)
                    _com_release(ctrl2)
                    _com_release(ctrl)
    except Exception as exc:
        return {
            "ok": False,
            "affected": len(updated_sessions),
            "sessions": updated_sessions,
            "error": str(exc),
        }
    finally:
        _com_release(session_enum)
        _com_release(session_mgr)

    return {
        "ok": True,
        "affected": len(updated_sessions),
        "sessions": updated_sessions,
        "error": "",
    }


_PLAY_EXCLUDE_PHRASES: tuple[str, ...] = (
    "reproducir en tv",
    "play on tv",
    "transmitir",
    "reproducir siguiente",
    "play next",
    "reproduccion automatica",
    "autoplay",
    "reproducir todo",
    "play all",
    "lista de reproduccion",
    "playlist",
    "mix",
    "cast",
    "next",
    "siguiente",
)
_YT_PLAY_LABELS = frozenset({"reproducir", "play", "volver a reproducir", "replay", "reanudar", "resume"})
_YT_PAUSE_LABELS = frozenset({"pausa", "pausar", "pause"})
_YT_UNMUTE_LABELS = frozenset(
    {"activar sonido", "activar el sonido", "quitar silencio", "unmute", "desilenciar"}
)
_YT_MUTE_LABELS = frozenset({"silenciar", "desactivar sonido", "desactivar el sonido", "mute"})
_YT_SKIP_AD_EXACT = frozenset(
    {
        "omitir",
        "omitir anuncio",
        "omitir anuncios",
        "saltar anuncio",
        "saltar anuncios",
        "skip",
        "skip ad",
        "skip ads",
    }
)
_YT_SHORTCUT_SUFFIX_RE = re.compile(r"\s*\([a-z0-9]{1,3}\)\s*$")
_PCT_NUMBER_RE = re.compile(r"(\d+(?:[.,]\d+)?)")


def _norm_ui_label(text: str) -> str:
    if not text:
        return ""
    decomposed = unicodedata.normalize("NFKD", str(text))
    stripped = "".join(ch for ch in decomposed if not unicodedata.combining(ch))
    return re.sub(r"\s+", " ", stripped.lower()).strip()


def _strip_shortcut_suffix(norm_label: str) -> str:
    return _YT_SHORTCUT_SUFFIX_RE.sub("", norm_label).strip()


def _parse_volume_slider_pct(ctrl: dict[str, Any]) -> int | None:
    raw = ctrl.get("range_value")
    if raw is None or raw == "":
        raw = ctrl.get("value")
    if raw is None or raw == "":
        m = _PCT_NUMBER_RE.search(str(ctrl.get("name") or ctrl.get("label") or ""))
        if not m:
            return None
        raw = m.group(1)
    if isinstance(raw, (int, float)):
        val = float(raw)
        if 0.0 < val <= 1.0 and str(ctrl.get("max_value") or "") in ("", "1", "1.0"):
            # Only scale 0..1 when explicitly a unit range
            if ctrl.get("max_value") in (1, 1.0, "1", "1.0"):
                val *= 100.0
        return _clamp_pct(val)
    text = str(raw).strip().replace(",", ".")
    m = _PCT_NUMBER_RE.search(text)
    if not m:
        return None
    val = float(m.group(1))
    if "%" not in text and ctrl.get("max_value") in (1, 1.0, "1", "1.0") and 0.0 <= val <= 1.0:
        val *= 100.0
    return _clamp_pct(val)


def _select_preferred_control(candidates: list[dict[str, Any]]) -> dict[str, Any] | None:
    if not candidates:
        return None
    visible = [c for c in candidates if not bool(c.get("offscreen", False))]
    pool = visible if visible else candidates

    def _area(c: dict[str, Any]) -> float:
        w = float(c.get("width") or c.get("w") or 0.0)
        h = float(c.get("height") or c.get("h") or 0.0)
        return w * h

    return max(pool, key=_area)


def parse_youtube_player_uia_controls(controls: Sequence[dict[str, Any]]) -> dict[str, Any]:
    """Deterministically infer YouTube player paused/muted/volume/skip-ad state from UIA controls."""
    play_matches: list[dict[str, Any]] = []
    pause_matches: list[dict[str, Any]] = []
    unmute_matches: list[dict[str, Any]] = []
    mute_matches: list[dict[str, Any]] = []
    skip_matches: list[dict[str, Any]] = []
    volume_pct: int | None = None

    for raw in controls or ():
        if not isinstance(raw, dict):
            continue
        raw_name = str(raw.get("name") or raw.get("label") or "").strip()
        if not raw_name:
            continue
        ctrl_type = _norm_ui_label(str(raw.get("control_type") or raw.get("role") or ""))
        norm_full = _norm_ui_label(raw_name)
        base = _strip_shortcut_suffix(norm_full)
        is_slider = "slider" in ctrl_type
        is_button = ("button" in ctrl_type) or (not ctrl_type)

        if is_slider and ("volumen" in norm_full or "volume" in norm_full):
            parsed_vol = _parse_volume_slider_pct(raw)
            if parsed_vol is not None:
                if volume_pct is None or not bool(raw.get("offscreen", False)):
                    volume_pct = parsed_vol
            continue

        if not is_button:
            continue

        excluded_for_play = any(phrase in base for phrase in _PLAY_EXCLUDE_PHRASES)
        if not excluded_for_play:
            if base in _YT_PLAY_LABELS:
                play_matches.append(raw)
            elif base in _YT_PAUSE_LABELS:
                pause_matches.append(raw)

        if base in _YT_UNMUTE_LABELS:
            unmute_matches.append(raw)
        elif base in _YT_MUTE_LABELS:
            mute_matches.append(raw)

        if not bool(raw.get("offscreen", False)) and (
            base in _YT_SKIP_AD_EXACT
            or base.startswith("omitir ")
            or base.startswith("saltar anuncio")
            or base.startswith("skip ad")
        ):
            skip_matches.append(raw)

    paused: bool | None = None
    play_ctrl: dict[str, Any] | None = None
    vis_play = [c for c in play_matches if not bool(c.get("offscreen", False))]
    vis_pause = [c for c in pause_matches if not bool(c.get("offscreen", False))]
    if vis_play and not vis_pause:
        paused = True
        play_ctrl = _select_preferred_control(vis_play)
    elif vis_pause and not vis_play:
        paused = False
    elif play_matches and not pause_matches:
        paused = True
        play_ctrl = _select_preferred_control(play_matches)
    elif pause_matches and not play_matches:
        paused = False

    muted: bool | None = None
    unmute_ctrl: dict[str, Any] | None = None
    vis_unmute = [c for c in unmute_matches if not bool(c.get("offscreen", False))]
    vis_mute = [c for c in mute_matches if not bool(c.get("offscreen", False))]
    if vis_unmute and not vis_mute:
        muted = True
        unmute_ctrl = _select_preferred_control(vis_unmute)
    elif vis_mute and not vis_unmute:
        muted = False
    elif unmute_matches and not mute_matches:
        muted = True
        unmute_ctrl = _select_preferred_control(unmute_matches)
    elif mute_matches and not unmute_matches:
        muted = False

    skip_ctrl = _select_preferred_control(skip_matches)
    detected = (paused is not None) or (muted is not None) or (volume_pct is not None) or (skip_ctrl is not None)
    return {
        "detected": detected,
        "paused": paused,
        "muted": muted,
        "volume_pct": volume_pct,
        "play_control": play_ctrl,
        "unmute_control": unmute_ctrl,
        "skip_ad_control": skip_ctrl,
    }


def _empty_player_state() -> dict[str, Any]:
    return {
        "detected": False,
        "paused": None,
        "muted": None,
        "volume_pct": None,
        "play_control": None,
        "unmute_control": None,
        "skip_ad_control": None,
    }


def _run_ps_uia(script: str, *, env_extra: dict[str, str], timeout_s: float) -> str:
    env = os.environ.copy()
    env.update(env_extra)
    flags = int(getattr(subprocess, "CREATE_NO_WINDOW", 0))
    proc = subprocess.run(
        ["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=max(0.5, float(timeout_s)),
        env=env,
        creationflags=flags,
        check=False,
    )
    if proc.returncode != 0:
        return ""
    return (proc.stdout or "").strip()


def probe_youtube_player_uia_state(
    window_title_hint: str = "YouTube",
    *,
    timeout_s: float = 1.8,
) -> dict[str, Any]:
    """Read YouTube player state (paused/muted/volume/skip_ad) via bounded UIA query."""
    if os.name != "nt":
        return _empty_player_state()
    ps_script = r"""
$ErrorActionPreference = 'SilentlyContinue'
Add-Type -AssemblyName UIAutomationClient
Add-Type -AssemblyName UIAutomationTypes
$hint = [string]$env:NOVA_UIA_HINT
$root = [System.Windows.Automation.AutomationElement]::RootElement
$wins = $root.FindAll([System.Windows.Automation.TreeScope]::Children, [System.Windows.Automation.Condition]::TrueCondition)
$target = $null
foreach ($w in $wins) {
    $wn = [string]$w.Current.Name
    if ([string]::IsNullOrWhiteSpace($wn)) { continue }
    if ($wn -match '(?i)(chrome|edge|firefox|brave|opera)' -and ($hint -eq '' -or $wn.ToLower().Contains($hint.ToLower()))) {
        $target = $w
        break
    }
}
if ($null -eq $target) { '[]'; exit 0 }
$ct = [System.Windows.Automation.ControlType]
$cond = New-Object System.Windows.Automation.OrCondition(
    (New-Object System.Windows.Automation.PropertyCondition([System.Windows.Automation.AutomationElement]::ControlTypeProperty, $ct::Button)),
    (New-Object System.Windows.Automation.PropertyCondition([System.Windows.Automation.AutomationElement]::ControlTypeProperty, $ct::Slider))
)
$els = $target.FindAll([System.Windows.Automation.TreeScope]::Descendants, $cond)
$re = '(?i)(reproducir|pausa|pausar|play|pause|silenciar|activar(\s+el)?\s+sonido|quitar\s+silencio|desactivar(\s+el)?\s+sonido|mute|unmute|volumen|volume|omitir|saltar\s+anuncio|skip)'
$valPat = [System.Windows.Automation.ValuePattern]::Pattern
$rngPat = [System.Windows.Automation.RangeValuePattern]::Pattern
$out = New-Object System.Collections.Generic.List[object]
foreach ($e in $els) {
    $cur = $e.Current
    $en = [string]$cur.Name
    if ([string]::IsNullOrWhiteSpace($en) -or ($en -notmatch $re)) { continue }
    $r = $cur.BoundingRectangle
    $w = if ([double]::IsInfinity($r.Width) -or [double]::IsNaN($r.Width)) { 0 } else { [int]$r.Width }
    $h = if ([double]::IsInfinity($r.Height) -or [double]::IsNaN($r.Height)) { 0 } else { [int]$r.Height }
    $val = ''
    $rval = $null
    $rmax = $null
    $vp = $null
    if ($e.TryGetCurrentPattern($valPat, [ref]$vp) -and $null -ne $vp) { $val = [string]$vp.Current.Value }
    $rp = $null
    if ($e.TryGetCurrentPattern($rngPat, [ref]$rp) -and $null -ne $rp) {
        $rval = [double]$rp.Current.Value
        $rmax = [double]$rp.Current.Maximum
    }
    $out.Add([pscustomobject]@{
        name = $en
        control_type = ($cur.ControlType.ProgrammaticName -replace '^ControlType\.', '')
        offscreen = [bool]$cur.IsOffscreen
        width = $w
        height = $h
        value = $val
        range_value = $rval
        max_value = $rmax
    })
}
if ($out.Count -eq 0) { '[]' } else { $out | ConvertTo-Json -Compress -Depth 3 }
"""
    try:
        raw = _run_ps_uia(
            ps_script,
            env_extra={"NOVA_UIA_HINT": str(window_title_hint or "YouTube")},
            timeout_s=timeout_s,
        )
        if not raw:
            return _empty_player_state()
        parsed = json.loads(raw)
        if isinstance(parsed, dict):
            parsed = [parsed]
        if not isinstance(parsed, list):
            return _empty_player_state()
        return parse_youtube_player_uia_controls(parsed)
    except Exception:
        return _empty_player_state()


def invoke_youtube_player_uia_action(
    action: str,
    window_title_hint: str = "YouTube",
    *,
    timeout_s: float = 1.8,
) -> bool:
    """Invoke a safe, state-checked YouTube player action via UIA (never toggles blindly)."""
    if os.name != "nt":
        return False
    clean_action = str(action or "").strip().lower()
    if clean_action not in ("unmute", "play", "skip_ad", "raise_volume"):
        return False
    ps_script = r"""
$ErrorActionPreference = 'SilentlyContinue'
Add-Type -AssemblyName UIAutomationClient
Add-Type -AssemblyName UIAutomationTypes
$hint = [string]$env:NOVA_UIA_HINT
$act = [string]$env:NOVA_UIA_ACTION
$root = [System.Windows.Automation.AutomationElement]::RootElement
$wins = $root.FindAll([System.Windows.Automation.TreeScope]::Children, [System.Windows.Automation.Condition]::TrueCondition)
$target = $null
foreach ($w in $wins) {
    $wn = [string]$w.Current.Name
    if ([string]::IsNullOrWhiteSpace($wn)) { continue }
    if ($wn -match '(?i)(chrome|edge|firefox|brave|opera)' -and ($hint -eq '' -or $wn.ToLower().Contains($hint.ToLower()))) {
        $target = $w
        break
    }
}
if ($null -eq $target) { 'false'; exit 0 }
$ct = [System.Windows.Automation.ControlType]
$invPat = [System.Windows.Automation.InvokePattern]::Pattern
$rngPat = [System.Windows.Automation.RangeValuePattern]::Pattern
if ($act -eq 'raise_volume') {
    $cond = New-Object System.Windows.Automation.PropertyCondition([System.Windows.Automation.AutomationElement]::ControlTypeProperty, $ct::Slider)
    $els = $target.FindAll([System.Windows.Automation.TreeScope]::Descendants, $cond)
    foreach ($e in $els) {
        $n = [string]$e.Current.Name
        if ($n -notmatch '(?i)(volumen|volume)') { continue }
        $rp = $null
        if ($e.TryGetCurrentPattern($rngPat, [ref]$rp) -and $null -ne $rp -and -not $rp.Current.IsReadOnly) {
            $maxV = [double]$rp.Current.Maximum
            $minV = [double]$rp.Current.Minimum
            if ($maxV -gt $minV) {
                $dest = $minV + 0.8 * ($maxV - $minV)
                if ([double]$rp.Current.Value -lt $dest) {
                    $rp.SetValue($dest)
                    'true'; exit 0
                }
            }
        }
    }
    'false'; exit 0
}
$cond = New-Object System.Windows.Automation.PropertyCondition([System.Windows.Automation.AutomationElement]::ControlTypeProperty, $ct::Button)
$els = $target.FindAll([System.Windows.Automation.TreeScope]::Descendants, $cond)
$matchRe = switch ($act) {
    'unmute' { '(?i)^(activar(\s+el)?\s+sonido|quitar\s+silencio|unmute|desilenciar)(\s*\([a-z0-9]{1,3}\))?$' }
    'play' { '(?i)^(reproducir|play|volver\s+a\s+reproducir|replay|reanudar|resume)(\s*\([a-z0-9]{1,3}\))?$' }
    'skip_ad' { '(?i)^(omitir(\s+anuncios?)?|saltar\s+anuncios?|skip(\s+ads?)?)(\s*\([a-z0-9]{1,3}\))?$' }
    default { '' }
}
if ($matchRe -eq '') { 'false'; exit 0 }
$best = $null
$bestVis = $false
foreach ($e in $els) {
    $cur = $e.Current
    $n = ([string]$cur.Name).Trim()
    if ([string]::IsNullOrWhiteSpace($n) -or ($n -notmatch $matchRe)) { continue }
    $isVis = -not [bool]$cur.IsOffscreen
    if ($act -eq 'skip_ad' -and -not $isVis) { continue }
    if ($null -eq $best -or ($isVis -and -not $bestVis)) {
        $best = $e
        $bestVis = $isVis
        if ($isVis) { break }
    }
}
if ($null -eq $best) { 'false'; exit 0 }
$ip = $null
if ($best.TryGetCurrentPattern($invPat, [ref]$ip) -and $null -ne $ip) {
    $ip.Invoke()
    'true'; exit 0
}
'false'
"""
    try:
        raw = _run_ps_uia(
            ps_script,
            env_extra={
                "NOVA_UIA_HINT": str(window_title_hint or "YouTube"),
                "NOVA_UIA_ACTION": clean_action,
            },
            timeout_s=timeout_s,
        )
        return raw.strip().lower().endswith("true")
    except Exception:
        return False


def _safe_probe_player(
    probe_player_state_fn: Callable[[], dict[str, Any] | None],
) -> dict[str, Any]:
    try:
        res = probe_player_state_fn()
    except Exception:
        return _empty_player_state()
    if not isinstance(res, dict):
        return _empty_player_state()
    out = _empty_player_state()
    out.update(res)
    out["detected"] = bool(res.get("detected"))
    return out


def _safe_invoke_player(
    invoke_player_action_fn: Callable[[str], bool] | None,
    action: str,
) -> bool:
    if invoke_player_action_fn is None:
        return False
    try:
        return bool(invoke_player_action_fn(action))
    except Exception:
        return False


def ensure_media_audible(
    *,
    process_names: tuple[str, ...] = DEFAULT_MEDIA_PROCESSES,
    focus_browser_fn: Callable[[], Any] | None = None,
    send_hotkey_fn: Callable[[str], Any] | None = None,
    min_master_pct: int = 35,
    min_app_pct: int = 85,
    sample_ms: int = 240,
    step_wait_s: float = 0.45,
    dry_run: bool = False,
    initial_wait_s: float = 0.0,
    probe_player_state_fn: Callable[[], dict[str, Any] | None] | None = None,
    invoke_player_action_fn: Callable[[str], bool] | None = None,
    restore_on_failure: bool = False,
) -> dict[str, Any]:
    """Deterministically ensure media audio is audible using WASAPI peak checks and optional UIA state."""
    actions: list[str] = []
    before = probe_windows_audio_state(process_names, sample_ms=sample_ms)
    if not before.get("ok"):
        return {
            "ok": False,
            "audible": False,
            "changed": False,
            "actions": actions,
            "before": before,
            "after": before,
            "summary_es": f"No pude verificar el audio de Windows: {before.get('error', '')}".strip(),
        }
    if not before.get("supported", True):
        return {
            "ok": True,
            "audible": False,
            "changed": False,
            "actions": actions,
            "before": before,
            "after": before,
            "summary_es": "Control de audio WASAPI no disponible en este sistema operativo.",
        }
    if before.get("media_audible"):
        return {
            "ok": True,
            "audible": True,
            "changed": False,
            "actions": [],
            "before": before,
            "after": before,
            "summary_es": (
                f"El audio ya está sonando (volumen maestro {before['master_volume_pct']}%, "
                f"pico {float(before['media_peak']):.4f})."
            ),
        }

    if dry_run:
        return {
            "ok": True,
            "audible": False,
            "changed": False,
            "actions": [],
            "before": before,
            "after": before,
            "summary_es": (
                f"Modo simulación sin cambios: no se detecta audio "
                f"(volumen maestro {before['master_volume_pct']}%, silenciado={before['master_muted']}, "
                f"pico {float(before['media_peak']):.4f})."
            ),
        }

    def _wait_for_audible(max_wait_s: float) -> dict[str, Any]:
        if max_wait_s <= 0.0 or step_wait_s <= 0.0:
            return probe_windows_audio_state(process_names, sample_ms=sample_ms)
        deadline = time.monotonic() + float(max_wait_s)
        latest = current
        while True:
            remaining = deadline - time.monotonic()
            if remaining > 0.0:
                time.sleep(min(0.30, remaining))
            latest = probe_windows_audio_state(process_names, sample_ms=sample_ms)
            if latest.get("media_audible") or time.monotonic() >= deadline:
                return latest

    current = before
    changed = False
    focused_once = False

    def _ensure_focus() -> None:
        nonlocal focused_once
        if not focused_once and focus_browser_fn is not None:
            focus_browser_fn()
            actions.append("focus_browser")
            focused_once = True

    # Step 0b: fix OS master mute/low volume and matching app session mute/low volume
    need_master_unmute = bool(before.get("master_muted"))
    target_master_pct = _clamp_pct(min_master_pct) if int(before.get("master_volume_pct", 0)) < 10 else None
    if need_master_unmute or target_master_pct is not None:
        sys_res = set_system_audio_state(
            mute=False if need_master_unmute else None,
            volume_pct=target_master_pct,
        )
        if sys_res.get("ok"):
            changed = True
            if need_master_unmute:
                actions.append("unmute_master")
            if target_master_pct is not None:
                actions.append(f"set_master_volume:{target_master_pct}")

    sessions = before.get("media_sessions") or []
    need_app_unmute = any(bool(s.get("muted")) for s in sessions)
    target_app_pct = _clamp_pct(min_app_pct) if any(int(s.get("volume_pct", 100)) < 15 for s in sessions) else None
    if need_app_unmute or target_app_pct is not None:
        app_res = set_app_audio_state(
            process_names,
            mute=False if need_app_unmute else None,
            volume_pct=target_app_pct,
        )
        if app_res.get("ok") and int(app_res.get("affected", 0)) > 0:
            changed = True
            if need_app_unmute:
                actions.append("unmute_app_session")
            if target_app_pct is not None:
                actions.append(f"set_app_volume:{target_app_pct}")

    if changed:
        if step_wait_s > 0.0:
            time.sleep(min(step_wait_s, 0.25))
        current = probe_windows_audio_state(process_names, sample_ms=sample_ms)
        if current.get("media_audible"):
            return {
                "ok": True,
                "audible": True,
                "changed": True,
                "actions": actions,
                "before": before,
                "after": current,
                "summary_es": (
                    f"Audio restaurado a nivel de sistema/sesión (volumen maestro {current['master_volume_pct']}%, "
                    f"pico {float(current['media_peak']):.4f})."
                ),
            }

    remaining_initial = max(0.0, float(initial_wait_s))

    # Step 1 (UIA-guided): read real YouTube player state so we NEVER toggle 'm'/'k' blindly
    uia_state = _empty_player_state()
    if probe_player_state_fn is not None:
        uia_state = _safe_probe_player(probe_player_state_fn)
        if not uia_state.get("detected") and remaining_initial > 0.0:
            if step_wait_s > 0.0:
                pause_s = min(0.35, remaining_initial)
                time.sleep(pause_s)
                remaining_initial = max(0.0, remaining_initial - pause_s)
            current = probe_windows_audio_state(process_names, sample_ms=sample_ms)
            if current.get("media_audible"):
                return {
                    "ok": True,
                    "audible": True,
                    "changed": changed,
                    "actions": actions,
                    "before": before,
                    "after": current,
                    "summary_es": (
                        f"El audio empezó a sonar tras esperar al reproductor "
                        f"(volumen maestro {current['master_volume_pct']}%, pico {float(current['media_peak']):.4f})."
                    ),
                }
            uia_state = _safe_probe_player(probe_player_state_fn)

        if uia_state.get("detected"):
            acted_mute = False
            acted_play = False
            acted_vol = False
            acted_hotkey_m = False
            acted_hotkey_k = False

            if uia_state.get("skip_ad_control") and _safe_invoke_player(invoke_player_action_fn, "skip_ad"):
                actions.append("uia:skip_ad")
                changed = True

            if uia_state.get("muted") is True:
                if _safe_invoke_player(invoke_player_action_fn, "unmute"):
                    actions.append("uia:unmute")
                    changed = True
                    acted_mute = True
                elif send_hotkey_fn is not None:
                    _ensure_focus()
                    send_hotkey_fn("m")
                    actions.append("hotkey:m")
                    changed = True
                    acted_mute = True
                    acted_hotkey_m = True

            if uia_state.get("paused") is True:
                if _safe_invoke_player(invoke_player_action_fn, "play"):
                    actions.append("uia:play")
                    changed = True
                    acted_play = True
                elif send_hotkey_fn is not None:
                    _ensure_focus()
                    send_hotkey_fn("k")
                    actions.append("hotkey:k")
                    changed = True
                    acted_play = True
                    acted_hotkey_k = True

            vol_pct = uia_state.get("volume_pct")
            if vol_pct is not None and int(vol_pct) < 15:
                if _safe_invoke_player(invoke_player_action_fn, "raise_volume"):
                    actions.append("uia:raise_volume")
                    changed = True
                    acted_vol = True
                elif send_hotkey_fn is not None:
                    _ensure_focus()
                    for _ in range(6):
                        send_hotkey_fn("up")
                    actions.append("hotkey:up:x6")
                    changed = True
                    acted_vol = True

            if acted_mute or acted_play or acted_vol:
                wait_budget = max(step_wait_s, min(remaining_initial, 1.5))
            else:
                wait_budget = remaining_initial
            current = _wait_for_audible(wait_budget)
            if current.get("media_audible"):
                return {
                    "ok": True,
                    "audible": True,
                    "changed": changed,
                    "actions": actions,
                    "before": before,
                    "after": current,
                    "summary_es": (
                        f"Audio verificado y sonando (volumen maestro {current['master_volume_pct']}%, "
                        f"pico {float(current['media_peak']):.4f})."
                    ),
                }

            # Re-verify UIA state once before deciding any hotkey fallback
            uia_state2 = _safe_probe_player(probe_player_state_fn)
            retry_sent = False
            if send_hotkey_fn is not None:
                if uia_state2.get("muted") is True and not acted_hotkey_m and (acted_mute or uia_state.get("muted") is None):
                    _ensure_focus()
                    send_hotkey_fn("m")
                    actions.append("hotkey:m")
                    changed = True
                    acted_hotkey_m = True
                    retry_sent = True
                if uia_state2.get("paused") is True and not acted_hotkey_k and (acted_play or uia_state.get("paused") is None):
                    _ensure_focus()
                    send_hotkey_fn("k")
                    actions.append("hotkey:k")
                    changed = True
                    acted_hotkey_k = True
                    retry_sent = True
            if retry_sent:
                current = _wait_for_audible(step_wait_s)
                if current.get("media_audible"):
                    return {
                        "ok": True,
                        "audible": True,
                        "changed": changed,
                        "actions": actions,
                        "before": before,
                        "after": current,
                        "summary_es": (
                            f"Audio restaurado tras confirmar estado del reproductor "
                            f"(volumen maestro {current['master_volume_pct']}%, pico {float(current['media_peak']):.4f})."
                        ),
                    }

            known_paused = (
                uia_state2.get("paused")
                if uia_state2.get("detected") and uia_state2.get("paused") is not None
                else uia_state.get("paused")
            )
            known_muted = (
                uia_state2.get("muted")
                if uia_state2.get("detected") and uia_state2.get("muted") is not None
                else uia_state.get("muted")
            )

            # Strict invariant: never send blind 'm'/'k' when UIA confirmed playing/unmuted
            if (known_paused is False and known_muted is False) or (
                known_paused is not None and known_muted is not None
            ):
                return {
                    "ok": True,
                    "audible": False,
                    "changed": changed,
                    "actions": actions,
                    "before": before,
                    "after": current,
                    "summary_es": (
                        f"El reproductor está activo y sin silencio confirmado, pero aún no detecto audio "
                        f"(volumen maestro {current['master_volume_pct']}%, silenciado={current['master_muted']}, "
                        f"pico {float(current['media_peak']):.4f})."
                    ),
                }

            # Partial UIA state: only touch the unknown side once, never the confirmed side
            if send_hotkey_fn is not None:
                if known_muted is False and known_paused is None:
                    _ensure_focus()
                    send_hotkey_fn("k")
                    actions.append("hotkey:k")
                    changed = True
                    current = _wait_for_audible(step_wait_s)
                    if current.get("media_audible"):
                        return {
                            "ok": True,
                            "audible": True,
                            "changed": changed,
                            "actions": actions,
                            "before": before,
                            "after": current,
                            "summary_es": (
                                f"Audio restaurado tras reanudar la reproducción "
                                f"(volumen maestro {current['master_volume_pct']}%, pico {float(current['media_peak']):.4f})."
                            ),
                        }
                    if restore_on_failure:
                        send_hotkey_fn("k")
                        actions.append("hotkey:k:restore")
                elif known_paused is False and known_muted is None:
                    _ensure_focus()
                    send_hotkey_fn("m")
                    actions.append("hotkey:m")
                    changed = True
                    current = _wait_for_audible(step_wait_s)
                    if current.get("media_audible"):
                        return {
                            "ok": True,
                            "audible": True,
                            "changed": changed,
                            "actions": actions,
                            "before": before,
                            "after": current,
                            "summary_es": (
                                f"Audio activado tras quitar silencio del reproductor "
                                f"(volumen maestro {current['master_volume_pct']}%, pico {float(current['media_peak']):.4f})."
                            ),
                        }
                    if restore_on_failure:
                        send_hotkey_fn("m")
                        actions.append("hotkey:m:restore")

            return {
                "ok": True,
                "audible": False,
                "changed": changed,
                "actions": actions,
                "before": before,
                "after": current,
                "summary_es": (
                    f"No se detectó audio real tras verificar el reproductor "
                    f"(volumen maestro {current['master_volume_pct']}%, silenciado={current['master_muted']}, "
                    f"pico {float(current['media_peak']):.4f})."
                ),
            }

    # No UIA player state available: wait for buffering BEFORE any blind hotkeys
    if remaining_initial > 0.0:
        current = _wait_for_audible(remaining_initial)
        if current.get("media_audible"):
            return {
                "ok": True,
                "audible": True,
                "changed": changed,
                "actions": actions,
                "before": before,
                "after": current,
                "summary_es": (
                    f"El audio empezó a sonar tras esperar al buffering "
                    f"(volumen maestro {current['master_volume_pct']}%, pico {float(current['media_peak']):.4f})."
                ),
            }

    if send_hotkey_fn is None:
        return {
            "ok": True,
            "audible": bool(current.get("media_audible")),
            "changed": changed,
            "actions": actions,
            "before": before,
            "after": current,
            "summary_es": (
                f"No se detectó audio real (volumen maestro {current['master_volume_pct']}%, "
                f"silenciado={current['master_muted']}, pico {float(current['media_peak']):.4f})."
            ),
        }

    # Step 1: focus browser and toggle player mute ('m')
    _ensure_focus()
    send_hotkey_fn("m")
    actions.append("hotkey:m")
    changed = True
    if step_wait_s > 0.0:
        time.sleep(step_wait_s)
    current = probe_windows_audio_state(process_names, sample_ms=sample_ms)
    if current.get("media_audible"):
        return {
            "ok": True,
            "audible": True,
            "changed": changed,
            "actions": actions,
            "before": before,
            "after": current,
            "summary_es": (
                f"Audio activado tras quitar silencio del reproductor "
                f"(volumen maestro {current['master_volume_pct']}%, pico {float(current['media_peak']):.4f})."
            ),
        }

    # Step 2: play/pause ('k') in case video was paused
    send_hotkey_fn("k")
    actions.append("hotkey:k")
    if step_wait_s > 0.0:
        time.sleep(step_wait_s)
    current = probe_windows_audio_state(process_names, sample_ms=sample_ms)
    if current.get("media_audible"):
        return {
            "ok": True,
            "audible": True,
            "changed": changed,
            "actions": actions,
            "before": before,
            "after": current,
            "summary_es": (
                f"Audio restaurado tras reanudar la reproducción "
                f"(volumen maestro {current['master_volume_pct']}%, pico {float(current['media_peak']):.4f})."
            ),
        }

    # Step 3: toggle 'm' again in case Step 1 muted a paused video
    send_hotkey_fn("m")
    actions.append("hotkey:m")
    if step_wait_s > 0.0:
        time.sleep(step_wait_s)
    current = probe_windows_audio_state(process_names, sample_ms=sample_ms)
    if current.get("media_audible"):
        return {
            "ok": True,
            "audible": True,
            "changed": changed,
            "actions": actions,
            "before": before,
            "after": current,
            "summary_es": (
                f"Audio restaurado tras reanudar y quitar silencio del reproductor "
                f"(volumen maestro {current['master_volume_pct']}%, pico {float(current['media_peak']):.4f})."
            ),
        }

    # Step 4: send 'up' x6 in case YouTube internal volume was at 0%
    for _ in range(6):
        send_hotkey_fn("up")
    actions.append("hotkey:up:x6")
    if step_wait_s > 0.0:
        time.sleep(step_wait_s)
    current = probe_windows_audio_state(process_names, sample_ms=sample_ms)
    if current.get("media_audible"):
        return {
            "ok": True,
            "audible": True,
            "changed": changed,
            "actions": actions,
            "before": before,
            "after": current,
            "summary_es": (
                f"Audio restaurado tras subir el volumen del reproductor "
                f"(volumen maestro {current['master_volume_pct']}%, pico {float(current['media_peak']):.4f})."
            ),
        }

    # Undo the odd 'k' toggle so a buffering/silent video is not left paused
    if restore_on_failure:
        send_hotkey_fn("k")
        actions.append("hotkey:k:restore")

    return {
        "ok": True,
        "audible": False,
        "changed": changed,
        "actions": actions,
        "before": before,
        "after": current,
        "summary_es": (
            f"No se detectó audio real tras intentar activar/reanudar "
            f"(volumen maestro {current['master_volume_pct']}%, silenciado={current['master_muted']}, "
            f"pico {float(current['media_peak']):.4f})."
        ),
    }


def mute_media_deterministically(
    *,
    process_names: tuple[str, ...] = DEFAULT_MEDIA_PROCESSES,
    focus_browser_fn: Callable[[], Any] | None = None,
    send_hotkey_fn: Callable[[str], Any] | None = None,
    mute_app_session: bool = True,
    sample_ms: int = 220,
    step_wait_s: float = 0.40,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Deterministically mute active media without oscillation (app session first, else single 'm')."""
    actions: list[str] = []
    before = probe_windows_audio_state(process_names, sample_ms=sample_ms)
    if not before.get("ok"):
        return {
            "ok": False,
            "audible": False,
            "muted": False,
            "changed": False,
            "actions": actions,
            "before": before,
            "after": before,
            "summary_es": f"No pude verificar el audio de Windows: {before.get('error', '')}".strip(),
        }
    if not before.get("supported", True):
        return {
            "ok": True,
            "audible": False,
            "muted": False,
            "changed": False,
            "actions": actions,
            "before": before,
            "after": before,
            "summary_es": "Control de audio WASAPI no disponible en este sistema operativo.",
        }
    if not before.get("media_audible"):
        return {
            "ok": True,
            "audible": False,
            "muted": True,
            "changed": False,
            "actions": [],
            "before": before,
            "after": before,
            "summary_es": (
                f"El audio ya estaba silenciado o sin reproducción activa "
                f"(volumen maestro {before['master_volume_pct']}%, pico {float(before['media_peak']):.4f})."
            ),
        }

    if dry_run:
        return {
            "ok": True,
            "audible": True,
            "muted": False,
            "changed": False,
            "actions": [],
            "before": before,
            "after": before,
            "summary_es": (
                f"Modo simulación sin cambios: hay audio activo "
                f"(volumen maestro {before['master_volume_pct']}%, pico {float(before['media_peak']):.4f})."
            ),
        }

    after = before
    changed = False

    if mute_app_session and (before.get("media_sessions") or []):
        app_res = set_app_audio_state(process_names, mute=True)
        if app_res.get("ok") and int(app_res.get("affected", 0)) > 0:
            changed = True
            actions.append(f"mute_app_sessions:{app_res['affected']}")
            if step_wait_s > 0.0:
                time.sleep(min(step_wait_s, 0.25))
            after = probe_windows_audio_state(process_names, sample_ms=sample_ms)
            if not after.get("media_audible"):
                return {
                    "ok": True,
                    "audible": False,
                    "muted": True,
                    "changed": True,
                    "actions": actions,
                    "before": before,
                    "after": after,
                    "summary_es": (
                        f"Audio silenciado en la sesión del navegador/reproductor "
                        f"({app_res['affected']} sesión/es, pico {float(after['media_peak']):.4f})."
                    ),
                }

    if send_hotkey_fn is not None:
        if focus_browser_fn is not None:
            focus_browser_fn()
            actions.append("focus_browser")
        send_hotkey_fn("m")
        actions.append("hotkey:m")
        changed = True
        if step_wait_s > 0.0:
            time.sleep(step_wait_s)
        after = probe_windows_audio_state(process_names, sample_ms=sample_ms)

    audible = bool(after.get("media_audible"))
    muted = not audible
    if muted:
        summary_es = (
            f"Audio silenciado correctamente (volumen maestro {after['master_volume_pct']}%, "
            f"pico {float(after['media_peak']):.4f})."
        )
    else:
        summary_es = (
            f"Intenté silenciar, pero aún se detecta audio saliendo "
            f"(volumen maestro {after['master_volume_pct']}%, pico {float(after['media_peak']):.4f})."
        )
    return {
        "ok": True,
        "audible": audible,
        "muted": muted,
        "changed": changed,
        "actions": actions,
        "before": before,
        "after": after,
        "summary_es": summary_es,
    }


def register_audio_control_tools(registry: Any) -> None:
    """Register lightweight CoreAudio/WASAPI volume & Win32 media transport tools."""
    from jarvis.core.contracts import RiskLevel, ToolSpec, VerificationResult

    def get_audio_state(args: dict[str, Any]) -> dict[str, Any]:
        try:
            sample_ms = max(0, min(500, int(args.get("sample_ms") or 0)))
        except (TypeError, ValueError):
            sample_ms = 0
        return probe_windows_audio_state(sample_ms=sample_ms)

    def verify_get_audio_state(_args: dict[str, Any], out: Any) -> VerificationResult:
        ok = isinstance(out, dict) and bool(out.get("ok"))
        return VerificationResult(
            verified=ok,
            strategy="wasapi_read",
            evidence={
                "supported": (out or {}).get("supported"),
                "master_volume_pct": (out or {}).get("master_volume_pct"),
                "master_muted": (out or {}).get("master_muted"),
            },
            message="" if ok else str((out or {}).get("error") or "No se pudo leer el audio."),
        )

    def set_master_volume(args: dict[str, Any]) -> dict[str, Any]:
        raw_vol = args.get("volume_pct")
        raw_delta = args.get("delta_pct")
        raw_mute = args.get("mute")
        if raw_vol is None and raw_delta is None and raw_mute is None:
            return {
                "ok": False,
                "error": "Debes indicar al menos uno de: volume_pct, delta_pct o mute.",
            }
        try:
            vol_pct = int(raw_vol) if raw_vol is not None else None
            delta_pct = int(raw_delta) if raw_delta is not None else None
        except (TypeError, ValueError):
            return {"ok": False, "error": "volume_pct y delta_pct deben ser enteros."}
        mute = bool(raw_mute) if raw_mute is not None else None
        return set_system_audio_state(mute=mute, volume_pct=vol_pct, delta_pct=delta_pct)

    def verify_set_master_volume(_args: dict[str, Any], out: Any) -> VerificationResult:
        ok = isinstance(out, dict) and bool(out.get("ok"))
        return VerificationResult(
            verified=ok,
            strategy="wasapi_volume_readback",
            evidence={
                "master_volume_pct": (out or {}).get("master_volume_pct"),
                "master_muted": (out or {}).get("master_muted"),
            },
            message="" if ok else str((out or {}).get("error") or "No se pudo ajustar el volumen."),
        )

    def media_transport_control(args: dict[str, Any]) -> dict[str, Any]:
        action = str(args.get("action") or "play_pause").strip().lower()
        dry_run = bool(args.get("dry_run", False))
        raw_steps = args.get("steps")
        steps: int | None = None
        if raw_steps is not None:
            try:
                steps = int(raw_steps)
            except (TypeError, ValueError):
                return {"ok": False, "verified": False, "error": "steps debe ser un entero."}
        if os.name != "nt" and not dry_run:
            return {
                "ok": True,
                "supported": False,
                "verified": False,
                "action": action,
                "dry_run": False,
                "summary_es": "Control de teclas multimedia no disponible en este sistema operativo.",
            }
        from jarvis.tools.windows_control import send_media_key

        return send_media_key(action, dry_run=dry_run, steps=steps)

    def verify_media_transport(_args: dict[str, Any], out: Any) -> VerificationResult:
        ok = isinstance(out, dict) and bool(out.get("ok")) and (
            bool(out.get("verified")) or out.get("supported") is False
        )
        return VerificationResult(
            verified=ok,
            strategy="win32_media_key",
            evidence={
                "action": (out or {}).get("action"),
                "supported": (out or {}).get("supported", True),
                "dry_run": (out or {}).get("dry_run", False),
            },
            message="" if ok else str((out or {}).get("error") or (out or {}).get("summary_es") or "Acción multimedia fallida."),
        )

    registry.register(
        ToolSpec(
            name="get_audio_state",
            description="Consulta el volumen maestro, estado de silencio y sesiones de audio activas mediante WASAPI.",
            risk_level=RiskLevel.R0,
            verification_strategy="wasapi_read",
            parameters_schema={"sample_ms": "integer"},
        ),
        get_audio_state,
        verify_get_audio_state,
    )
    registry.register(
        ToolSpec(
            name="set_master_volume",
            description="Ajusta el volumen maestro del sistema (0-100 o delta relativo) y/o silencio (mute) usando CoreAudio/WASAPI.",
            risk_level=RiskLevel.R1,
            side_effects=["system_audio"],
            reversible=True,
            verification_strategy="wasapi_volume_readback",
            parameters_schema={"volume_pct": "integer", "delta_pct": "integer", "mute": "boolean"},
        ),
        set_master_volume,
        verify_set_master_volume,
    )
    registry.register(
        ToolSpec(
            name="media_transport_control",
            description="Controla la reproducción multimedia global (play_pause, play, pause, stop, next, prev, volume_up, volume_down, mute) mediante teclas Win32.",
            risk_level=RiskLevel.R1,
            side_effects=["media_key"],
            reversible=True,
            verification_strategy="win32_media_key",
            parameters_schema={"action": "string", "steps": "integer", "dry_run": "boolean"},
        ),
        media_transport_control,
        verify_media_transport,
    )
