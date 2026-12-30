from __future__ import annotations

import json
import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

import jarvis.tools.windows_control as wctrl_mod
from jarvis.core.state import BoundedEventBus
from jarvis.tools.registry import InMemoryToolRegistry
from jarvis.tools.windows_control import (
    _find_matching_desktop_window,
    _list_windows_start_apps,
    _resolve_installed_app_launch_target,
    clear_start_apps_cache,
    is_installed_desktop_app,
    normalize_desktop_app_query,
    register_advanced_windows_tools,
)


def _isolate_windows_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> dict[str, Path]:
    monkeypatch.setattr(wctrl_mod, "_windows_known_desktop_paths", lambda: [])
    user_dir = tmp_path / "user"
    pub_dir = tmp_path / "public"
    appdata_dir = tmp_path / "appdata"
    progdata_dir = tmp_path / "progdata"
    localapp_dir = tmp_path / "localapp"
    pf_dir = tmp_path / "pf"
    pf86_dir = tmp_path / "pf86"
    sysroot_dir = tmp_path / "windows"
    for d in (
        user_dir / "Desktop",
        pub_dir / "Desktop",
        appdata_dir / "Microsoft" / "Windows" / "Start Menu" / "Programs",
        progdata_dir / "Microsoft" / "Windows" / "Start Menu" / "Programs",
        localapp_dir / "Programs",
        pf_dir,
        pf86_dir,
        sysroot_dir / "System32",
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
    return {
        "user_desktop": user_dir / "Desktop",
        "public_desktop": pub_dir / "Desktop",
        "user_start_menu": appdata_dir / "Microsoft" / "Windows" / "Start Menu" / "Programs",
        "common_start_menu": progdata_dir / "Microsoft" / "Windows" / "Start Menu" / "Programs",
        "local_programs": localapp_dir / "Programs",
    }


def test_normalize_desktop_app_query_prefixes_suffixes_and_folders() -> None:
    cases = [
        (
            "la aplicación de escritorio de ChatGPT de manera que se ejecute como ventana independiente y no dentro del navegador Chrome.",
            "ChatGPT",
        ),
        (
            "la aplicación de escritorio de ChatGPT desde el menú de inicio de Windows, sin abrir Google Chrome.",
            "ChatGPT",
        ),
        (
            "la aplicación de escritorio de ChatGPT fijada en la barra de tareas de Windows.",
            "ChatGPT",
        ),
        ("Codex en el escritorio de Windows", "Codex"),
        ("la aplicación Codex en el escritorio de Windows.", "Codex"),
        ("la app de escritorio de OpenCode en el escritorio", "OpenCode"),
        ("el aplicativo ChatGPT", "ChatGPT"),
        ("la app TikTok LIVE Studio que aparece en el menú inicio", "TikTok LIVE Studio"),
        ("el programa VLC media player en Windows", "VLC media player"),
        ("Brave del escritorio", "Brave"),
        ("Firefox en escritorio", "Firefox"),
        ("Steam para Windows", "Steam"),
        ("ChatGPT no dentro del navegador Chrome", "ChatGPT"),
        ("ChatGPT y no Google Chrome por favor", "ChatGPT"),
        ("ChatGPT ahora mismo", "ChatGPT"),
        ("abre la app de escritorio de ChatGPT sin abrir Chrome", "ChatGPT"),
        # Folders and system panels must stay intact
        ("la carpeta Descargas", "Descargas"),
        ("el escritorio", "escritorio"),
        ("el escritorio de Windows", "escritorio"),
        ("el panel de control", "panel de control"),
        ("la barra de tareas", "barra de tareas"),
        ("   ", ""),
    ]
    for raw, expected in cases:
        assert normalize_desktop_app_query(raw) == expected, f"Failed for {raw!r}"


def test_resolve_desktop_public_desktop_start_menu_and_skip_slow_desktop_rglob(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    dirs = _isolate_windows_env(monkeypatch, tmp_path)
    monkeypatch.setenv("PATH", str(tmp_path / "empty_bin"))

    (dirs["user_desktop"] / "Firefox.exe").write_bytes(b"MZ")
    (dirs["user_desktop"] / "OpenCode.lnk").write_bytes(b"LNK")
    (dirs["public_desktop"] / "Brave.lnk").write_bytes(b"LNK")
    (dirs["public_desktop"] / "TikTok LIVE Studio.lnk").write_bytes(b"LNK")
    (dirs["public_desktop"] / "VLC media player.lnk").write_bytes(b"LNK")

    winrar_dir = dirs["user_start_menu"] / "WinRAR"
    winrar_dir.mkdir(parents=True, exist_ok=True)
    (winrar_dir / "Ayuda WinRAR.lnk").write_bytes(b"LNK")
    (winrar_dir / "Uninstall.lnk").write_bytes(b"LNK")
    (winrar_dir / "WinRAR.lnk").write_bytes(b"LNK")

    # Nested folder on Desktop must NOT be scanned (direct iterdir only)
    nested = dirs["user_desktop"] / "big_project" / "node_modules" / "pkg"
    nested.mkdir(parents=True, exist_ok=True)
    (nested / "ChatGPT.lnk").write_bytes(b"LNK")

    assert _resolve_installed_app_launch_target("Firefox") == ("exe", str(dirs["user_desktop"] / "Firefox.exe"))
    assert _resolve_installed_app_launch_target("OpenCode") == ("lnk", str(dirs["user_desktop"] / "OpenCode.lnk"))
    assert _resolve_installed_app_launch_target("Brave") == ("lnk", str(dirs["public_desktop"] / "Brave.lnk"))
    assert _resolve_installed_app_launch_target("TikTok LIVE Studio") == (
        "lnk",
        str(dirs["public_desktop"] / "TikTok LIVE Studio.lnk"),
    )
    assert _resolve_installed_app_launch_target("VLC") == (
        "lnk",
        str(dirs["public_desktop"] / "VLC media player.lnk"),
    )
    assert _resolve_installed_app_launch_target("WinRAR") == ("lnk", str(winrar_dir / "WinRAR.lnk"))
    # Short alias 'code' for VS Code must NOT falsely match 'OpenCode.lnk'
    assert _resolve_installed_app_launch_target("VS Code", start_apps_override=[]) is None
    # Nested Desktop subfolder shortcut must NOT be picked up
    assert _resolve_installed_app_launch_target("ChatGPT", start_apps_override=[]) is None


def test_resolve_and_is_installed_chatgpt_codex_appx(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _isolate_windows_env(monkeypatch, tmp_path)
    monkeypatch.setenv("PATH", str(tmp_path / "empty_bin"))
    clear_start_apps_cache()

    fake_start_apps = [
        {"Name": "Steam Support Center", "AppID": "http://support.steampowered.com/"},
        {"Name": "ChatGPT", "AppID": "OpenAI.Codex_2p2nqsd0c76g0!App"},
        {"Name": "Microsoft Store", "AppID": "Microsoft.WindowsStore_8wekyb3d8bbwe!App"},
    ]

    assert _resolve_installed_app_launch_target("ChatGPT", start_apps_override=fake_start_apps) == (
        "appx",
        "OpenAI.Codex_2p2nqsd0c76g0!App",
    )
    assert _resolve_installed_app_launch_target("Codex", start_apps_override=fake_start_apps) == (
        "appx",
        "OpenAI.Codex_2p2nqsd0c76g0!App",
    )
    assert _resolve_installed_app_launch_target(
        "Codex en el escritorio de Windows",
        start_apps_override=fake_start_apps,
    ) == ("appx", "OpenAI.Codex_2p2nqsd0c76g0!App")

    assert (
        is_installed_desktop_app(
            "la aplicación de escritorio de ChatGPT sin abrir Google Chrome",
            start_apps_override=fake_start_apps,
        )
        is True
    )
    assert is_installed_desktop_app("Codex", start_apps_override=fake_start_apps) is True
    assert is_installed_desktop_app("Steam Support Center", start_apps_override=fake_start_apps) is False
    assert is_installed_desktop_app("AplicacionInventada999", start_apps_override=fake_start_apps) is False


def test_list_windows_start_apps_cache_ttl_and_clear(monkeypatch: pytest.MonkeyPatch) -> None:
    clear_start_apps_cache()
    calls: list[tuple[list[str], dict[str, Any]]] = []
    payload = json.dumps(
        [
            {"Name": "ChatGPT", "AppID": "OpenAI.Codex_2p2nqsd0c76g0!App"},
            {"Name": "MockStoreTool", "AppID": "Contoso.MockStoreTool_abc!App"},
        ]
    )

    def _fake_run(cmd: list[str], **kwargs: Any) -> SimpleNamespace:
        calls.append((list(cmd), dict(kwargs)))
        return SimpleNamespace(returncode=0, stdout=payload, stderr="")

    monkeypatch.setattr(wctrl_mod.os, "name", "nt")
    monkeypatch.setattr(wctrl_mod.subprocess, "run", _fake_run)

    first = _list_windows_start_apps()
    second = _list_windows_start_apps()
    assert len(first) == 2 and first[0]["AppID"] == "OpenAI.Codex_2p2nqsd0c76g0!App"
    assert second == first
    assert len(calls) == 1
    assert "Get-StartApps" in " ".join(calls[0][0])
    assert calls[0][1].get("timeout") == 6
    assert calls[0][1].get("creationflags") == wctrl_mod.CREATE_NO_WINDOW

    # Cached StartApps hit serves _resolve_installed_app_launch_target without extra subprocess calls
    assert _resolve_installed_app_launch_target("MockStoreTool") == ("appx", "Contoso.MockStoreTool_abc!App")
    assert len(calls) == 1

    _list_windows_start_apps(refresh=True)
    assert len(calls) == 2

    clear_start_apps_cache()
    _list_windows_start_apps()
    assert len(calls) == 3

    clear_start_apps_cache()
    monkeypatch.setattr(
        wctrl_mod.subprocess,
        "run",
        lambda *_a, **_kw: (_ for _ in ()).throw(subprocess.TimeoutExpired(cmd="powershell", timeout=6)),
    )
    assert _list_windows_start_apps() == []
    clear_start_apps_cache()


def test_open_or_focus_app_uwp_query_folders_and_browser_exclusion(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _isolate_windows_env(monkeypatch, tmp_path)
    monkeypatch.setenv("PATH", str(tmp_path / "empty_bin"))
    reg = InMemoryToolRegistry()
    register_advanced_windows_tools(reg, workspace_root=tmp_path, event_bus=BoundedEventBus())
    tool = reg.get("open_or_focus_app")
    assert tool is not None and tool.verifier is not None

    fake_start_apps = [{"Name": "ChatGPT", "AppID": "OpenAI.Codex_2p2nqsd0c76g0!App"}]

    # 1. Chrome/Edge/Firefox/Brave tabs with "ChatGPT" must NEVER be hijacked as native ChatGPT app
    browser_tabs = [
        {"hwnd": 11, "title": "ChatGPT - Google Chrome"},
        {"hwnd": 12, "title": "ChatGPT — Microsoft Edge"},
        {"hwnd": 13, "title": "ChatGPT - Mozilla Firefox"},
        {"hwnd": 14, "title": "ChatGPT - Brave"},
    ]
    assert _find_matching_desktop_window("ChatGPT", browser_tabs) is None
    assert _find_matching_desktop_window("Brave", browser_tabs) == {"hwnd": 14, "title": "ChatGPT - Brave"}

    # 2. query fallback + start_apps_override launches UWP app in dry_run even when Chrome tab exists
    res_uwp_dry = tool.handler(
        {
            "query": "la aplicación de escritorio de ChatGPT desde el menú de inicio de Windows, sin abrir Google Chrome.",
            "dry_run": True,
            "windows_override": browser_tabs,
            "start_apps_override": fake_start_apps,
        }
    )
    assert res_uwp_dry == {
        "ok": True,
        "mode": "launched_uwp_app",
        "app": "ChatGPT",
        "target_kind": "appx",
        "app_id": "OpenAI.Codex_2p2nqsd0c76g0!App",
        "executable": "shell:AppsFolder\\OpenAI.Codex_2p2nqsd0c76g0!App",
        "dry_run": True,
    }
    assert tool.verifier({}, res_uwp_dry).verified is True

    # 3. Non-dry_run UWP launch invokes explorer.exe shell:AppsFolder\<AppID> with shell=False
    popen_calls: list[tuple[list[str], bool]] = []

    def _fake_popen(cmd: list[str], **kwargs: Any) -> SimpleNamespace:
        popen_calls.append((list(cmd), bool(kwargs.get("shell", False))))
        return SimpleNamespace(pid=9999)

    monkeypatch.setattr(wctrl_mod.os, "name", "nt")
    monkeypatch.setattr(wctrl_mod.subprocess, "Popen", _fake_popen)

    res_uwp_live = tool.handler(
        {
            "app_name": "Codex en el escritorio de Windows",
            "dry_run": False,
            "windows_override": browser_tabs,
            "start_apps_override": fake_start_apps,
        }
    )
    assert res_uwp_live["ok"] is True
    assert res_uwp_live["mode"] == "launched_uwp_app"
    assert res_uwp_live["app"] == "Codex"
    assert popen_calls == [(["explorer.exe", "shell:AppsFolder\\OpenAI.Codex_2p2nqsd0c76g0!App"], False)]

    # 4. Native desktop window takes priority over Chrome tab for Codex/ChatGPT
    res_focus = tool.handler(
        {
            "name": "Codex en el escritorio de Windows",
            "dry_run": True,
            "windows_override": [
                {"hwnd": 11, "title": "ChatGPT - Google Chrome"},
                {"hwnd": 22, "title": "ChatGPT"},
            ],
            "start_apps_override": fake_start_apps,
        }
    )
    assert res_focus["ok"] is True
    assert res_focus["mode"] == "focused_existing_window"
    assert res_focus["hwnd"] == 22

    # 5. Known user folders stay working cleanly
    res_dl = tool.handler({"app_name": "la carpeta Descargas", "dry_run": True, "windows_override": []})
    assert res_dl["ok"] is True and res_dl["mode"] == "opened_folder" and res_dl["app"] == "Descargas"

    res_desk = tool.handler({"name": "el escritorio", "dry_run": True, "windows_override": []})
    assert res_desk["ok"] is True and res_desk["mode"] == "opened_folder" and res_desk["app"] == "Escritorio"
