from __future__ import annotations

import os
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from jarvis.core.state import BoundedEventBus
from jarvis.tools import windows_control as w
from jarvis.tools.registry import InMemoryToolRegistry


def _isolate_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> dict[str, Path]:
    """Fully isolates Windows environment variables and known-folder hooks inside tmp_path."""
    w.clear_start_apps_cache()
    monkeypatch.setattr(w, "_windows_shgetfolderpath", lambda _csidl: None)
    for var in ("OneDrive", "OneDriveCommercial", "OneDriveConsumer"):
        monkeypatch.delenv(var, raising=False)

    user_dir = tmp_path / "user"
    pub_dir = tmp_path / "public"
    appdata_dir = tmp_path / "appdata"
    progdata_dir = tmp_path / "progdata"
    localapp_dir = tmp_path / "localapp"
    pf_dir = tmp_path / "pf"
    pf86_dir = tmp_path / "pf86"
    sysroot_dir = tmp_path / "windows"

    dirs = {
        "user": user_dir,
        "user_desktop": user_dir / "Desktop",
        "public_desktop": pub_dir / "Desktop",
        "user_start_menu": appdata_dir / "Microsoft" / "Windows" / "Start Menu" / "Programs",
        "common_start_menu": progdata_dir / "Microsoft" / "Windows" / "Start Menu" / "Programs",
        "local_programs": localapp_dir / "Programs",
        "system32": sysroot_dir / "System32",
    }
    for d in (
        dirs["user_desktop"],
        dirs["public_desktop"],
        dirs["user_start_menu"],
        dirs["common_start_menu"],
        dirs["local_programs"],
        pf_dir,
        pf86_dir,
        dirs["system32"],
    ):
        d.mkdir(parents=True, exist_ok=True)

    monkeypatch.setenv("USERPROFILE", str(user_dir))
    monkeypatch.setenv("PUBLIC", str(pub_dir))
    monkeypatch.setenv("APPDATA", str(appdata_dir))
    monkeypatch.setenv("PROGRAMDATA", str(progdata_dir))
    monkeypatch.setenv("LOCALAPPDATA", str(localapp_dir))
    monkeypatch.setenv("PROGRAMFILES", str(pf_dir))
    monkeypatch.setenv("PROGRAMFILES(X86)", str(pf86_dir))
    monkeypatch.setenv("SYSTEMROOT", str(sysroot_dir))
    monkeypatch.setenv("PATH", str(tmp_path / "empty_bin"))
    return dirs


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("Abre Bloc de notas, sin escribir ni guardar nada", "Bloc de notas"),
        ("Abre Bloc de notas, no escribas ningún archivo", "Bloc de notas"),
        ("Abre Bloc de notas sin escribir ni guardar nada", "Bloc de notas"),
        ("Abre Bloc de notas y no escribas nada por favor", "Bloc de notas"),
        ("Abre Calculadora, sin tocar nada", "Calculadora"),
        ("Abre Notepad, without typing anything", "Notepad"),
        ("Abre Notepad, don't save anything", "Notepad"),
        ("Notepad++", "Notepad++"),
        ("Notion", "Notion"),
    ],
)
def test_normalize_desktop_app_query_negated_tails(raw: str, expected: str) -> None:
    assert w.normalize_desktop_app_query(raw) == expected


def test_onedrive_desktop_discovery_priority_dedupe_and_lnk_preservation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    dirs = _isolate_env(monkeypatch, tmp_path)

    known_od_es = tmp_path / "KnownOneDrive" / "Escritorio"
    env_od_en = tmp_path / "EnvOneDrive" / "Desktop"
    env_od_comm = tmp_path / "CommercialOneDrive" / "Escritorio"
    env_od_cons = tmp_path / "ConsumerOneDrive" / "Desktop"
    profile_od_es = dirs["user"] / "OneDrive" / "Escritorio"
    for d in (known_od_es, env_od_en, env_od_comm, env_od_cons, profile_od_es):
        d.mkdir(parents=True, exist_ok=True)

    # Known folder CSIDL_DESKTOPDIRECTORY points to known_od_es, CSIDL_COMMON_DESKTOPDIRECTORY duplicates public_desktop
    def _fake_shget(csidl: int) -> Path | None:
        if csidl == 0x10:
            return known_od_es
        if csidl == 0x19:
            return dirs["public_desktop"]
        return None

    monkeypatch.setattr(w, "_windows_shgetfolderpath", _fake_shget)
    # OneDrive points to EnvOneDrive (has Desktop); OneDriveCommercial also has duplicate known_od_es path via normcase
    monkeypatch.setenv("OneDrive", str(env_od_en.parent))
    monkeypatch.setenv("OneDriveCommercial", str(env_od_comm.parent))
    monkeypatch.setenv("OneDriveConsumer", str(env_od_cons.parent))

    paths = w._desktop_search_paths()
    assert paths == [
        known_od_es,
        dirs["public_desktop"],
        env_od_en,
        env_od_comm,
        env_od_cons,
        profile_od_es,
        dirs["user_desktop"],
    ]

    # Duplicate path (same dir via OneDriveCommercial == known_od_es) must be deduplicated cleanly
    monkeypatch.setenv("OneDriveCommercial", str(known_od_es.parent))
    paths_deduped = w._desktop_search_paths()
    assert paths_deduped.count(known_od_es) == 1
    assert paths_deduped[0] == known_od_es

    # Shortcut in OneDrive Escritorio wins over fallback USERPROFILE\Desktop .exe and preserves .lnk
    od_lnk = env_od_en / "Proyecto Solar.lnk"
    od_lnk.write_bytes(b"LNK-ONEDRIVE")
    (dirs["user_desktop"] / "Proyecto Solar.exe").write_bytes(b"MZ")
    assert w._resolve_installed_app_launch_target("Proyecto Solar", start_apps_override=[]) == (
        "lnk",
        str(od_lnk),
    )

    # Higher-priority known_od_es .lnk wins over lower-priority env_od_en .lnk
    known_lnk = known_od_es / "Proyecto Solar.lnk"
    known_lnk.write_bytes(b"LNK-KNOWN")
    assert w._resolve_installed_app_launch_target("Proyecto Solar", start_apps_override=[]) == (
        "lnk",
        str(known_lnk),
    )

    # End-to-end open_or_focus_app launches the OneDrive .lnk via os.startfile (mocked)
    reg = InMemoryToolRegistry()
    w.register_advanced_windows_tools(reg, workspace_root=tmp_path, event_bus=BoundedEventBus())
    tool = reg.get("open_or_focus_app")
    assert tool is not None
    started: list[str] = []
    monkeypatch.setattr(w.os, "name", "nt")
    monkeypatch.setattr(w.os, "startfile", lambda p: started.append(p), raising=False)

    res = tool.handler(
        {
            "app_name": "Abre Proyecto Solar en mi escritorio, sin modificar nada",
            "windows_override": [],
            "start_apps_override": [],
        }
    )
    assert res["ok"] is True
    assert res["target_kind"] == "lnk"
    assert res["executable"] == str(known_lnk)
    assert started == [str(known_lnk)]


def test_open_or_focus_app_notepad_calc_and_negated_tail(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    dirs = _isolate_env(monkeypatch, tmp_path)
    notepad_exe = dirs["system32"] / "notepad.exe"
    calc_exe = dirs["system32"] / "calc.exe"
    notepad_exe.write_bytes(b"MZ")
    calc_exe.write_bytes(b"MZ")

    reg = InMemoryToolRegistry()
    w.register_advanced_windows_tools(reg, workspace_root=tmp_path, event_bus=BoundedEventBus())
    tool = reg.get("open_or_focus_app")
    assert tool is not None

    launched: list[list[str]] = []
    monkeypatch.setattr(w.os, "name", "nt")
    monkeypatch.setattr(
        w.subprocess,
        "Popen",
        lambda cmd, **_kw: (launched.append(list(cmd)), SimpleNamespace(pid=4242))[1],
    )

    res_np = tool.handler(
        {
            "app_name": "Abre Bloc de notas, sin escribir ni guardar nada",
            "windows_override": [],
            "start_apps_override": [],
        }
    )
    assert res_np["ok"] is True
    assert res_np["app"] == "Bloc de notas"
    assert res_np["target_kind"] == "exe"
    assert res_np["executable"] == str(notepad_exe)

    res_calc = tool.handler(
        {
            "app_name": "Abre Calculadora, no escribas ningún archivo",
            "windows_override": [],
            "start_apps_override": [],
        }
    )
    assert res_calc["ok"] is True
    assert res_calc["app"] == "Calculadora"
    assert res_calc["target_kind"] == "exe"
    assert res_calc["executable"] == str(calc_exe)
    assert launched == [[str(notepad_exe)], [str(calc_exe)]]


def test_known_folder_resolution_honors_onedrive_redirected_paths(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _isolate_env(monkeypatch, tmp_path)
    od_root = tmp_path / "MyOneDrive"
    od_desk = od_root / "Escritorio"
    od_docs = od_root / "Documentos"
    od_pics = od_root / "Imágenes"
    for d in (od_desk, od_docs, od_pics):
        d.mkdir(parents=True, exist_ok=True)

    # 1) Authoritative SHGetFolderPathW redirection (CSIDL_DESKTOPDIRECTORY=0x10, CSIDL_PERSONAL=0x05)
    def _fake_shget(csidl: int) -> Path | None:
        return {0x10: od_desk, 0x05: od_docs, 0x27: od_pics}.get(csidl)

    monkeypatch.setattr(w, "_windows_shgetfolderpath", _fake_shget)
    res_desk = w._open_or_focus_known_folder("escritorio", [], dry_run=True, has_override=True)
    res_docs = w._open_or_focus_known_folder("documentos", [], dry_run=True, has_override=True)
    res_pics = w._open_or_focus_known_folder("imagenes", [], dry_run=True, has_override=True)

    assert res_desk is not None and res_desk["folder_path"] == str(od_desk)
    assert res_docs is not None and res_docs["folder_path"] == str(od_docs)
    assert res_pics is not None and res_pics["folder_path"] == str(od_pics)

    # 2) OneDrive env-var fallback when SHGetFolderPathW returns None
    monkeypatch.setattr(w, "_windows_shgetfolderpath", lambda _csidl: None)
    monkeypatch.setenv("OneDrive", str(od_root))
    res_desk_env = w._open_or_focus_known_folder("desktop", [], dry_run=True, has_override=True)
    res_docs_env = w._open_or_focus_known_folder("documents", [], dry_run=True, has_override=True)

    assert res_desk_env is not None and res_desk_env["folder_path"] == str(od_desk)
    assert res_docs_env is not None and res_docs_env["folder_path"] == str(od_docs)


def test_mtime_validated_shortcut_cache_invalidation_and_speedup(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    dirs = _isolate_env(monkeypatch, tmp_path)
    desk = dirs["user_desktop"]
    sm_sub = dirs["user_start_menu"] / "SuiteTools"
    sm_sub.mkdir(parents=True, exist_ok=True)

    # Populate many synthetic shortcuts so cold scan vs cached hit has a clear measurable gap
    for i in range(180):
        (desk / f"SyntheticApp{i:03d}.lnk").write_bytes(b"LNK")
    for i in range(80):
        (sm_sub / f"MenuApp{i:03d}.lnk").write_bytes(b"LNK")

    # Age directory mtimes beyond the 35ms NTFS racy-clean guard so clean caching engages
    past_ns = time.time_ns() - 2_000_000_000
    os.utime(desk, ns=(past_ns, past_ns))
    os.utime(dirs["public_desktop"], ns=(past_ns, past_ns))
    os.utime(dirs["user_start_menu"], ns=(past_ns, past_ns))
    os.utime(dirs["common_start_menu"], ns=(past_ns, past_ns))
    os.utime(sm_sub, ns=(past_ns, past_ns))

    scandir_calls = 0
    real_scandir = os.scandir

    def _counting_scandir(path: Any = ".") -> Any:
        nonlocal scandir_calls
        scandir_calls += 1
        return real_scandir(path)

    monkeypatch.setattr(w.os, "scandir", _counting_scandir)

    # Cold Desktop lookup populates cache
    t0 = time.perf_counter()
    hit1 = w._resolve_installed_app_launch_target("SyntheticApp120", start_apps_override=[])
    cold_desk_ms = (time.perf_counter() - t0) * 1000.0
    assert hit1 == ("lnk", str(desk / "SyntheticApp120.lnk"))
    assert scandir_calls >= 1

    # Warm Desktop lookups hit mtime-validated cache with ZERO os.scandir calls
    scandir_before_warm = scandir_calls
    t1 = time.perf_counter()
    for _ in range(10):
        hit2 = w._resolve_installed_app_launch_target("SyntheticApp120", start_apps_override=[])
        assert hit2 == ("lnk", str(desk / "SyntheticApp120.lnk"))
    warm_desk_ms = ((time.perf_counter() - t1) * 1000.0) / 10.0
    assert scandir_calls == scandir_before_warm
    assert warm_desk_ms < cold_desk_ms

    # Creating a new .lnk in Desktop changes st_mtime_ns -> immediate invalidation & discovery!
    brand_new = desk / "FreshRocketApp.lnk"
    brand_new.write_bytes(b"LNK-NEW")
    assert w._resolve_installed_app_launch_target("FreshRocketApp", start_apps_override=[]) == (
        "lnk",
        str(brand_new),
    )
    assert scandir_calls > scandir_before_warm

    # Immediate second shortcut created within same timer tick is STILL discovered (racy-clean guard)
    instant_second = desk / "InstantSecondApp.lnk"
    instant_second.write_bytes(b"LNK-NEW-2")
    assert w._resolve_installed_app_launch_target("InstantSecondApp", start_apps_override=[]) == (
        "lnk",
        str(instant_second),
    )

    # Start Menu cache hit + invalidation when a new .lnk is added inside a subdirectory
    assert w._resolve_installed_app_launch_target("MenuApp055", start_apps_override=[]) == (
        "lnk",
        str(sm_sub / "MenuApp055.lnk"),
    )
    scandir_before_sm_warm = scandir_calls
    assert w._resolve_installed_app_launch_target("MenuApp055", start_apps_override=[]) == (
        "lnk",
        str(sm_sub / "MenuApp055.lnk"),
    )
    # Only the recently modified Desktop dir rescans; Start Menu subdirs remain cached
    new_sm_lnk = sm_sub / "BrandNewMenuTool.lnk"
    new_sm_lnk.write_bytes(b"LNK-SM")
    assert w._resolve_installed_app_launch_target("BrandNewMenuTool", start_apps_override=[]) == (
        "lnk",
        str(new_sm_lnk),
    )
    assert scandir_calls > scandir_before_sm_warm

    # clear_start_apps_cache() clears Desktop & Start Menu caches too
    w.clear_start_apps_cache()
    assert not w._DESKTOP_DIR_CACHE
    assert not w._START_MENU_DIR_CACHE


def test_winreg_checked_before_spawning_powershell_get_startapps(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _isolate_env(monkeypatch, tmp_path)
    monkeypatch.setattr(w.os, "name", "nt")
    monkeypatch.setattr(
        w,
        "_discover_uwp_apps_from_winreg",
        lambda: [{"Name": "FastWinRegApp", "AppID": "Contoso.FastWinRegApp_123!App"}],
    )

    ps_called = False

    def _forbid_ps(*_args: Any, **_kwargs: Any) -> Any:
        nonlocal ps_called
        ps_called = True
        raise AssertionError("PowerShell Get-StartApps should NOT be spawned when WinReg has a high-confidence match")

    monkeypatch.setattr(w.subprocess, "run", _forbid_ps)

    assert w._resolve_installed_app_launch_target("FastWinRegApp") == (
        "appx",
        "Contoso.FastWinRegApp_123!App",
    )
    assert ps_called is False
