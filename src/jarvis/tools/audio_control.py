from __future__ import annotations

import ctypes
import os
import time
import uuid
from contextlib import contextmanager
from typing import Any, Callable, Iterator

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
) -> dict[str, Any]:
    """Deterministically ensure media audio is audible using WASAPI peak checks (zero oscillation)."""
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

    current = before
    changed = False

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
    if focus_browser_fn is not None:
        focus_browser_fn()
        actions.append("focus_browser")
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
