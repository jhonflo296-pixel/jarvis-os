from types import SimpleNamespace

import pytest

from jarvis.app import JarvisRuntime
from jarvis.core.screen_consent import ScreenShareConsent
from jarvis.providers.llm import _extract_clean_desktop_app_name
from jarvis.tools import windows_control as w
from jarvis.tools.registry import InMemoryToolRegistry


@pytest.mark.parametrize(("spoken", "app"), [
    ("Abre OpenCode que tengo en mi escritorio", "OpenCode"),
    ("Abre el acceso directo de Blender que tengo en mi escritorio", "Blender"),
    ("Abre la aplicación de mi escritorio llamada Excel", "Excel"),
    ("Antigravity en mi escritorio", "Antigravity"),
    ("Excel.lnk", "Excel"),
    ("Abre MuMuPlayer en mi escritorio", "MuMuPlayer"),
])
def test_shortcut_intent(spoken, app):
    assert _extract_clean_desktop_app_name(spoken) == app
    assert w.normalize_desktop_app_query(spoken) == app


def test_redirected_desktop_launch_keeps_shortcut(tmp_path, monkeypatch):
    actual = tmp_path / "OneDrive" / "Escritorio"
    actual.mkdir(parents=True)
    link = actual / "Editor Verde.lnk"
    link.write_bytes(b"synthetic")
    fallback = tmp_path / "fallback" / "Desktop"
    fallback.mkdir(parents=True)
    (fallback / "Editor Verde.exe").write_bytes(b"MZ")
    monkeypatch.setattr(w, "_windows_known_desktop_paths", lambda: [actual, actual])
    monkeypatch.setenv("USERPROFILE", str(fallback.parent))
    monkeypatch.setenv("PUBLIC", str(tmp_path / "inexistent"))
    assert w._desktop_search_paths() == [actual, fallback]
    assert w._resolve_installed_app_launch_target("Editor Verde", start_apps_override=[]) == ("lnk", str(link))
    registry = InMemoryToolRegistry()
    w.register_advanced_windows_tools(registry, workspace_root=tmp_path)
    tool = registry.get("open_or_focus_app")
    launched = []
    monkeypatch.setattr(w.os, "startfile", lambda path: launched.append(path), raising=False)
    result = tool.handler({"app_name": "Abre el acceso directo de Editor Verde que tengo en mi escritorio",
                           "windows_override": [], "start_apps_override": []})
    assert result["ok"] and result["target_kind"] == "lnk"
    assert launched == [str(link)]


@pytest.mark.parametrize("block", ["no_optin", "offline", "offscreen", "capture", "resource", "paused", "budget", "router"])
def test_startup_screen_fail_closed(block, monkeypatch):
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen" if block == "offscreen" else "windows")
    rt = fake_runtime(block)
    assert not JarvisRuntime.activate_screen_sharing_on_startup(rt)
    assert not rt.screen_consent.is_active()


def fake_runtime(block=None):
    return SimpleNamespace(
        _startup_screen_permission_applied=False,
        config=SimpleNamespace(screen_share_on_startup=block != "no_optin", offline_only=block == "offline"),
        capture=SimpleNamespace(screen_enabled=block != "capture"),
        persistent_permissions=SimpleNamespace(is_resource_enabled=lambda _: block != "resource"),
        perception=SimpleNamespace(context_store=SimpleNamespace(paused=block == "paused")),
        governor=SimpleNamespace(is_budget_exceeded=lambda: block == "budget"),
        router=SimpleNamespace(screen_cloud_allowed=lambda: block != "router"),
        screen_consent=ScreenShareConsent(),
    )


def test_startup_optin_applies_once_and_stop_cannot_be_undone(monkeypatch):
    monkeypatch.setenv("QT_QPA_PLATFORM", "windows")
    rt = fake_runtime()
    assert JarvisRuntime.activate_screen_sharing_on_startup(rt)
    generation = rt.screen_consent.snapshot()
    assert generation is not None
    rt.screen_consent.revoke()
    assert not JarvisRuntime.activate_screen_sharing_on_startup(rt)
    assert not rt.screen_consent.is_active(generation)
