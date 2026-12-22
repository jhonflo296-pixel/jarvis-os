from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

import jarvis.tools.browser as browser_mod
import jarvis.tools.windows_control as wctrl_mod
from jarvis.tools.registry import InMemoryToolRegistry

# ---------------------------------------------------------------------------
# 1. Official support portal discovery (curated + web fallback + junk filter)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("query", "expected_host_part"),
    [
        ("PayPal", "paypal.com"),
        ("quiero reembolso de PayPal", "paypal.com"),
        ("Amazon support refund", "amazon.com"),
        ("soporte oficial de Mercado Libre", "mercadolibre.com"),
        ("Facebook ayuda", "facebook.com"),
        ("Meta support", "facebook.com"),
        ("Instagram", "instagram.com"),
        ("Google", "support.google.com"),
        ("YouTube", "support.google.com"),
        ("Netflix reclamos", "help.netflix.com"),
        ("Spotify", "support.spotify.com"),
        ("Apple", "support.apple.com"),
        ("Microsoft", "support.microsoft.com"),
        ("OpenAI", "help.openai.com"),
        ("ChatGPT soporte", "help.openai.com"),
        ("Steam refund", "help.steampowered.com"),
        ("Uber ayuda", "help.uber.com"),
        ("Rappi reclamo", "rappi.com"),
        ("Cloudflare", "cloudflare.com"),
        ("Namecheap", "namecheap.com"),
        ("Hostinger", "hostinger.com"),
        ("Discord", "discord.com"),
        ("WhatsApp", "whatsapp.com"),
        ("X support", "help.x.com"),
        ("Twitter ayuda", "help.x.com"),
        ("Movistar reclamos", "movistar.com.pe"),
        ("Claro soporte", "claro.com.pe"),
        ("Entel ayuda", "entel.pe"),
        ("BCP reclamo", "viabcp.com"),
        ("Banco de Crédito ayuda", "viabcp.com"),
        ("BBVA", "bbva.pe"),
        ("Interbank", "interbank.pe"),
    ],
)
def test_find_official_support_url_curated_services(query: str, expected_host_part: str) -> None:
    res = browser_mod.find_official_support_url(query, allow_web_search=False)
    assert res["ok"] is True
    assert res["source"] == "curated"
    assert res["url"].startswith("https://")
    assert expected_host_part in res["url"]
    assert res["service"]


def test_find_official_support_url_web_fallback_ranks_official_and_rejects_junk(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured_queries: list[str] = []

    def fake_search(q: str, max_results: int = 6, **_kwargs: Any) -> dict[str, Any]:
        captured_queries.append(q)
        return {
            "ok": True,
            "query": q,
            "count": 6,
            "results": [
                {
                    "title": "AcmeCloud Reviews - Trustpilot",
                    "url": "https://www.trustpilot.com/review/acmecloud.com",
                    "snippet": "Customer complaints",
                    "source": "duckduckgo",
                },
                {
                    "title": "AcmeCloud - Wikipedia",
                    "url": "https://es.wikipedia.org/wiki/AcmeCloud",
                    "snippet": "Encyclopedia article",
                    "source": "wikipedia_es",
                },
                {
                    "title": "AcmeCloud Support Insecure HTTP",
                    "url": "http://support.acmecloud.com/help",
                    "snippet": "Plain HTTP should be rejected",
                    "source": "duckduckgo",
                },
                {
                    "title": "AcmeCloud Cheap Deals",
                    "url": "https://acmecloud-deals.xyz/support",
                    "snippet": "Suspicious TLD",
                    "source": "duckduckgo",
                },
                {
                    "title": "AcmeCloud Blog",
                    "url": "https://www.acmecloud.com/blog/news",
                    "snippet": "General blog",
                    "source": "duckduckgo",
                },
                {
                    "title": "AcmeCloud Centro de Ayuda Oficial",
                    "url": "https://support.acmecloud.com/ayuda/reclamos",
                    "snippet": "Soporte oficial",
                    "source": "duckduckgo",
                },
            ],
        }

    monkeypatch.setattr(browser_mod, "_web_search_fast_http", fake_search)

    res = browser_mod.find_official_support_url("AcmeCloud", allow_web_search=True)
    assert res["ok"] is True
    assert res["source"] == "web_search"
    assert res["url"] == "https://support.acmecloud.com/ayuda/reclamos"
    assert captured_queries == ["AcmeCloud soporte oficial ayuda reclamos"]


def test_find_official_support_url_rejects_all_junk_and_http_results(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fake_junk_search(q: str, max_results: int = 6, **_kwargs: Any) -> dict[str, Any]:
        return {
            "ok": True,
            "query": q,
            "count": 5,
            "results": [
                {"title": "HTTP site", "url": "http://support.obscureapp.com/help", "snippet": ""},
                {"title": "IP site", "url": "https://192.168.1.10/support", "snippet": ""},
                {"title": "Reclamos aggregator", "url": "https://tuquejasuma.com/obscureapp", "snippet": ""},
                {"title": "Shortener", "url": "https://bit.ly/obscureapp-help", "snippet": ""},
                {"title": "Unrelated phishing", "url": "https://random-other-site.com/help/obscureapp", "snippet": ""},
            ],
        }

    monkeypatch.setattr(browser_mod, "_web_search_fast_http", fake_junk_search)

    res = browser_mod.find_official_support_url("ObscureApp", allow_web_search=True)
    assert res["ok"] is False
    assert res["url"] == ""
    assert res["source"] == "web_search"

    empty_res = browser_mod.find_official_support_url("   ")
    assert empty_res["ok"] is False

    no_ws = browser_mod.find_official_support_url("ObscureApp", allow_web_search=False)
    assert no_ws["ok"] is False
    assert no_ws["source"] == "curated"


def test_register_browser_tools_exposes_support_portal_without_breaking_existing() -> None:
    reg = InMemoryToolRegistry()
    browser_mod.register_browser_tools(reg)

    for expected in (
        "get_chrome_profiles",
        "open_browser_url",
        "analyze_web_page",
        "web_search",
        "playwright_multi_step",
        "send_external_message",
        "find_official_support_portal",
    ):
        assert reg.get(expected) is not None

    tool = reg.get("find_official_support_portal")
    out = tool.handler({"service_or_topic": "soporte PayPal", "allow_web_search": False})
    assert out["ok"] is True
    assert "paypal.com" in out["url"]
    ver = tool.verifier({"service_or_topic": "soporte PayPal"}, out)
    assert ver.verified is True


# ---------------------------------------------------------------------------
# 2. Playwright rich form manipulation steps (safe mocked page object)
# ---------------------------------------------------------------------------


class _FakeLocator:
    def __init__(self, selector: str, log: list[tuple[str, Any]], *, fail_value_select: bool = False) -> None:
        self._selector = selector
        self._log = log
        self._fail_value_select = fail_value_select

    @property
    def first(self) -> _FakeLocator:
        return self

    def click(self, *, timeout: int = 5000) -> None:
        self._log.append(("click", self._selector, timeout))

    def clear(self, *, timeout: int = 5000) -> None:
        self._log.append(("clear", self._selector, timeout))

    def fill(self, value: str, *, timeout: int = 5000) -> None:
        self._log.append(("fill", self._selector, value, timeout))

    def select_option(
        self,
        *,
        value: str | None = None,
        label: str | None = None,
        index: int | None = None,
        timeout: int = 5000,
    ) -> None:
        if value is not None and self._fail_value_select:
            raise RuntimeError("No option with matching value")
        self._log.append(("select_option", self._selector, {"value": value, "label": label, "index": index}))

    def check(self, *, timeout: int = 5000) -> None:
        self._log.append(("check", self._selector))

    def uncheck(self, *, timeout: int = 5000) -> None:
        self._log.append(("uncheck", self._selector))

    def press(self, key: str, *, timeout: int = 5000) -> None:
        self._log.append(("press", self._selector, key))

    def hover(self, *, timeout: int = 5000) -> None:
        self._log.append(("hover", self._selector))

    def inner_text(self, *, timeout: int = 3000) -> str:
        return "Formulario enviado correctamente."


class _FakeKeyboard:
    def __init__(self, log: list[tuple[str, Any]]) -> None:
        self._log = log

    def press(self, key: str) -> None:
        self._log.append(("keyboard.press", key))


class _FakePage:
    def __init__(self, *, fail_value_select: bool = False) -> None:
        self.url = "https://support.example.com/claims"
        self.log: list[tuple[str, Any]] = []
        self.keyboard = _FakeKeyboard(self.log)
        self._fail_value_select = fail_value_select

    def goto(self, url: str, **_kwargs: Any) -> None:
        self.url = url
        self.log.append(("goto", url))

    def title(self) -> str:
        return "Portal de Reclamos"

    def locator(self, selector: str) -> _FakeLocator:
        return _FakeLocator(selector, self.log, fail_value_select=self._fail_value_select)

    def wait_for_selector(self, selector: str, *, state: str = "visible", timeout: int = 5000) -> None:
        self.log.append(("wait_for_selector", selector, state, timeout))

    def wait_for_timeout(self, ms: int) -> None:
        self.log.append(("wait", ms))

    def eval_on_selector_all(self, selector: str, _script: str) -> list[dict[str, Any]]:
        self.log.append(("eval_on_selector_all", selector))
        return [
            {
                "tag": "input",
                "type": "email",
                "name": "user_email",
                "id": "email",
                "label": "Correo electrónico",
                "placeholder": "tu@correo.com",
                "required": True,
                "value": "cliente@correo.com",
                "visible": True,
            },
            {
                "tag": "input",
                "type": "password",
                "name": "account_password",
                "id": "pwd",
                "label": "Contraseña",
                "value": "SUPER_SECRET_PASSWORD_123",
                "visible": True,
            },
            {
                "tag": "input",
                "type": "hidden",
                "name": "csrf_token",
                "id": "csrf",
                "label": "",
                "value": "abc",
                "visible": True,
            },
            {
                "tag": "select",
                "type": "select-one",
                "name": "reason",
                "id": "reason",
                "label": "Motivo del reclamo",
                "required": True,
                "value": "dup",
                "visible": True,
                "options": [
                    {"value": "dup", "label": "Cobro duplicado", "selected": True},
                    {"value": "ref", "label": "Reembolso", "selected": False},
                ],
            },
            {
                "tag": "textarea",
                "type": "textarea",
                "name": "description",
                "id": "desc",
                "label": "Descripción",
                "value": "",
                "visible": True,
            },
            {
                "tag": "button",
                "type": "submit",
                "name": "send",
                "id": "btn-send",
                "label": "Enviar reclamo",
                "value": "",
                "visible": True,
            },
        ]


def test_run_playwright_steps_full_form_actions_and_password_redaction() -> None:
    page = _FakePage(fail_value_select=True)
    steps = [
        {"action": "wait_for_selector", "selector": "#email", "state": "visible", "timeout_ms": 3000},
        {"action": "extract_form_fields"},
        {"action": "fill", "selector": "#email", "value": "juan.perez@correo.pe", "clear_first": True},
        {"action": "select_option", "selector": "#reason", "label": "Cobro duplicado"},
        {"action": "select_option", "selector": "#reason", "value": "Reembolso"},
        {"action": "check", "selector": "#terms"},
        {"action": "uncheck", "selector": "#newsletter"},
        {"action": "hover", "selector": "#btn-send"},
        {"action": "press", "selector": "#desc", "key": "Tab"},
        {"action": "press", "key": "Enter"},
    ]

    res = browser_mod._run_playwright_steps(
        "https://support.example.com/claims",
        steps,
        page_override=page,
    )

    assert res["ok"] is True
    assert len(res["steps_executed"]) == len(steps)
    assert ("wait_for_selector", "#email", "visible", 3000) in page.log
    assert ("clear", "#email", 5000) in page.log
    assert ("fill", "#email", "juan.perez@correo.pe", 5000) in page.log
    assert ("select_option", "#reason", {"value": None, "label": "Cobro duplicado", "index": None}) in page.log
    # Fallback from value -> label when value raises
    assert ("select_option", "#reason", {"value": None, "label": "Reembolso", "index": None}) in page.log
    assert ("check", "#terms") in page.log
    assert ("uncheck", "#newsletter") in page.log
    assert ("hover", "#btn-send") in page.log
    assert ("press", "#desc", "Tab") in page.log
    assert ("keyboard.press", "Enter") in page.log

    # Extracted fields exclude hidden inputs and NEVER leak password values
    fields = res["form_fields"]
    assert all(f["type"] != "hidden" for f in fields)
    pwd_field = next(f for f in fields if f["id"] == "pwd")
    assert pwd_field["value"] == ""
    assert pwd_field.get("sensitive") is True
    assert "SUPER_SECRET_PASSWORD_123" not in str(fields)

    select_field = next(f for f in fields if f["tag"] == "select")
    assert len(select_field["options"]) == 2


def test_run_playwright_steps_rejects_unknown_action() -> None:
    page = _FakePage()
    with pytest.raises(ValueError, match="no soportada"):
        browser_mod._run_playwright_steps(
            "https://support.example.com",
            [{"action": "delete_everything", "selector": "body"}],
            page_override=page,
        )


# ---------------------------------------------------------------------------
# 3. send_clear_and_type & select_dropdown_option (mocked Win32, zero desktop side effects)
# ---------------------------------------------------------------------------


def test_send_clear_and_type_short_unicode_clear_first_true_and_false(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    combos: list[str] = []
    typed: list[str] = []
    clip_calls: list[str] = []

    monkeypatch.setattr(wctrl_mod, "send_vk_combo", lambda c: combos.append(c) or True)
    monkeypatch.setattr(wctrl_mod, "_send_unicode_text", lambda t: typed.append(t) or len(t) * 2)
    monkeypatch.setattr(wctrl_mod, "_clipboard_read_text", lambda: clip_calls.append("read") or (True, "prev"))
    monkeypatch.setattr(wctrl_mod, "_clipboard_write_text", lambda v: clip_calls.append(f"write:{v}") or True)
    monkeypatch.setattr(wctrl_mod.time, "sleep", lambda _s: None)

    r1 = wctrl_mod.send_clear_and_type("Ñandú áéíóú", clear_first=True)
    assert r1["ok"] is True
    assert r1["cleared"] is True
    assert r1["method"] == "unicode_sendinput"
    assert combos == ["ctrl+a", "backspace"]
    assert typed == ["Ñandú áéíóú"]
    assert clip_calls == []

    combos.clear()
    typed.clear()
    r2 = wctrl_mod.send_clear_and_type("correo@ejemplo.pe", clear_first=False)
    assert r2["ok"] is True
    assert r2["cleared"] is False
    assert r2["method"] == "unicode_sendinput"
    assert combos == []
    assert typed == ["correo@ejemplo.pe"]


def test_send_clear_and_type_long_multiline_unicode_preserves_clipboard(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clipboard_state: dict[str, Any] = {"value": "CONTENIDO_PREVIO_DEL_USUARIO_Ñ_123"}
    clipboard_history: list[str | None] = []
    combos: list[str] = []
    typed: list[str] = []

    def fake_read() -> tuple[bool, str | None]:
        return True, clipboard_state["value"]

    def fake_write(val: str | None) -> bool:
        clipboard_state["value"] = val
        clipboard_history.append(val)
        return True

    monkeypatch.setattr(wctrl_mod, "_clipboard_read_text", fake_read)
    monkeypatch.setattr(wctrl_mod, "_clipboard_write_text", fake_write)
    monkeypatch.setattr(wctrl_mod, "send_vk_combo", lambda c: combos.append(c) or True)
    monkeypatch.setattr(wctrl_mod, "_send_unicode_text", lambda t: typed.append(t) or len(t) * 2)
    monkeypatch.setattr(wctrl_mod.time, "sleep", lambda _s: None)

    claim_text = (
        "Estimado soporte,\n"
        "Solicito reembolso por cobro duplicado en mi tarjeta (añadido hoy) ✅.\n"
        "Referencia: https://mi-cuenta.ejemplo.pe/reclamo?id=99"
    )
    res = wctrl_mod.send_clear_and_type(claim_text, clear_first=True)

    assert res["ok"] is True
    assert res["cleared"] is True
    assert res["method"] == "clipboard_paste"
    assert res["clipboard_restored"] is True
    assert combos == ["ctrl+a", "backspace", "ctrl+v"]
    assert clipboard_history == [claim_text, "CONTENIDO_PREVIO_DEL_USUARIO_Ñ_123"]
    assert clipboard_state["value"] == "CONTENIDO_PREVIO_DEL_USUARIO_Ñ_123"
    assert typed == []


def test_send_clear_and_type_restores_clipboard_even_when_paste_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clipboard_state: dict[str, Any] = {"value": "ORIGINAL_CLIP"}
    typed: list[str] = []

    monkeypatch.setattr(wctrl_mod, "_clipboard_read_text", lambda: (True, clipboard_state["value"]))

    def fake_write(val: str | None) -> bool:
        clipboard_state["value"] = val
        return True

    monkeypatch.setattr(wctrl_mod, "_clipboard_write_text", fake_write)
    monkeypatch.setattr(wctrl_mod, "send_vk_combo", lambda c: False if c == "ctrl+v" else True)
    monkeypatch.setattr(wctrl_mod, "_send_unicode_text", lambda t: typed.append(t) or len(t) * 2)
    monkeypatch.setattr(wctrl_mod.time, "sleep", lambda _s: None)

    long_text = "Texto largo con acentos áéíóú ñ y descripción detallada del problema."
    res = wctrl_mod.send_clear_and_type(long_text, clear_first=False)

    assert res["ok"] is True
    assert res["method"] == "unicode_sendinput"
    assert typed == [long_text]
    assert clipboard_state["value"] == "ORIGINAL_CLIP"


def test_select_dropdown_option_arrow_steps_and_text(monkeypatch: pytest.MonkeyPatch) -> None:
    combos: list[str] = []
    typed: list[str] = []

    monkeypatch.setattr(wctrl_mod, "send_vk_combo", lambda c: combos.append(c) or True)
    monkeypatch.setattr(wctrl_mod, "_send_unicode_text", lambda t: typed.append(t) or len(t) * 2)
    monkeypatch.setattr(wctrl_mod.time, "sleep", lambda _s: None)

    r_arrows = wctrl_mod.select_dropdown_option("down:3", press_enter=True, step_delay_s=0.01)
    assert r_arrows["ok"] is True
    assert r_arrows["mode"] == "arrow_steps"
    assert r_arrows["steps"] == 3
    assert r_arrows["confirmed"] is True
    assert combos == ["down", "down", "down", "enter"]

    combos.clear()
    r_text = wctrl_mod.select_dropdown_option("Cobro duplicado", press_enter=True, step_delay_s=0.01)
    assert r_text["ok"] is True
    assert r_text["mode"] == "type_select"
    assert r_text["confirmed"] is True
    assert typed == ["Cobro duplicado"]
    assert combos == ["enter"]


# ---------------------------------------------------------------------------
# 4. list_interactive_windows & focus_window_by_query (mocked Win32)
# ---------------------------------------------------------------------------


def test_list_interactive_windows_filters_overlays_and_respects_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_windows = [
        {"hwnd": 10, "title": "NOVA — Orbe", "process_name": "python.exe", "minimized": False},
        {"hwnd": 11, "title": "Program Manager", "process_name": "explorer.exe", "minimized": False},
        {"hwnd": 12, "title": "Windows Input Experience", "process_name": "TextInputHost.exe", "minimized": False},
        {"hwnd": 101, "title": "Presupuesto 2026.xlsx - Excel", "process_name": "EXCEL.EXE", "minimized": False},
        {"hwnd": 102, "title": "PayPal Centro de ayuda - Google Chrome", "process_name": "chrome.exe", "minimized": False},
        {"hwnd": 103, "title": "Carta_Reclamo.docx", "process_name": "WINWORD.EXE", "minimized": True},
    ]
    monkeypatch.setattr(wctrl_mod, "_enum_visible_windows", lambda: fake_windows)

    listed = wctrl_mod.list_interactive_windows(limit=2)
    assert len(listed) == 2
    assert [w["hwnd"] for w in listed] == [101, 102]

    all_listed = wctrl_mod.list_interactive_windows(limit=25)
    assert [w["hwnd"] for w in all_listed] == [101, 102, 103]
    assert all_listed[2]["minimized"] is True


def test_focus_window_by_query_ranks_native_process_and_restores_minimized(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_windows = [
        {"hwnd": 201, "title": "Tutorial de Excel paso a paso - Google Chrome", "process_name": "chrome.exe", "minimized": False},
        {"hwnd": 202, "title": "Presupuesto 2026 - Excel", "process_name": "EXCEL.EXE", "minimized": False},
        {"hwnd": 203, "title": "Carta_Reclamo.docx", "process_name": "WINWORD.EXE", "minimized": True},
        {"hwnd": 204, "title": "PayPal Centro de ayuda - Google Chrome", "process_name": "chrome.exe", "minimized": False},
        {"hwnd": 205, "title": "Configuración", "process_name": "SystemSettings.exe", "minimized": True},
    ]
    focused_hwnds: list[int] = []

    monkeypatch.setattr(wctrl_mod, "_enum_visible_windows", lambda: fake_windows)
    monkeypatch.setattr(wctrl_mod, "_focus_hwnd_win32", lambda h: focused_hwnds.append(int(h)) or True)

    # Prefers native Excel window over a Chrome tab mentioning Excel
    r_excel = wctrl_mod.focus_window_by_query("excel")
    assert r_excel["ok"] is True
    assert r_excel["hwnd"] == 202
    assert focused_hwnds[-1] == 202

    # Matches Word via process_name hint even when title only has filename, and tracks minimized restore
    r_word = wctrl_mod.focus_window_by_query("word")
    assert r_word["ok"] is True
    assert r_word["hwnd"] == 203
    assert r_word["was_minimized"] is True
    assert r_word["restored"] is True
    assert focused_hwnds[-1] == 203

    # Matches English "settings" against Spanish "Configuración" + SystemSettings.exe
    r_settings = wctrl_mod.focus_window_by_query("settings")
    assert r_settings["ok"] is True
    assert r_settings["hwnd"] == 205
    assert r_settings["restored"] is True

    # Matches a specific browser tab when asked by title
    r_paypal = wctrl_mod.focus_window_by_query("PayPal")
    assert r_paypal["ok"] is True
    assert r_paypal["hwnd"] == 204

    # Non-existent app returns found=False cleanly
    r_missing = wctrl_mod.focus_window_by_query("AplicacionInexistenteXYZ")
    assert r_missing["ok"] is False
    assert r_missing["found"] is False


def test_focus_window_by_query_calls_sw_restore_through_win32_on_minimized(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    show_calls: list[tuple[int, int]] = []
    fg_calls: list[int] = []

    class _FakeUser32:
        def __init__(self) -> None:
            self.fg = 0
            self.iconic = True

        def IsIconic(self, hwnd: int) -> int:
            return 1 if self.iconic else 0

        def ShowWindow(self, hwnd: int, cmd: int) -> int:
            show_calls.append((int(hwnd), int(cmd)))
            if cmd == wctrl_mod.SW_RESTORE:
                self.iconic = False
            return 1

        def SetForegroundWindow(self, hwnd: int) -> int:
            fg_calls.append(int(hwnd))
            self.fg = int(hwnd)
            return 1

        def BringWindowToTop(self, _hwnd: int) -> int:
            return 1

        def GetForegroundWindow(self) -> int:
            return self.fg

    fake_user32 = _FakeUser32()
    fake_windll = SimpleNamespace(user32=fake_user32)
    monkeypatch.setattr(wctrl_mod.ctypes, "windll", fake_windll)
    monkeypatch.setattr(
        wctrl_mod,
        "_enum_visible_windows",
        lambda: [{"hwnd": 777, "title": "Sin título: Bloc de notas", "process_name": "notepad.exe", "minimized": True}],
    )

    res = wctrl_mod.focus_window_by_query("notepad")
    assert res["ok"] is True
    assert res["hwnd"] == 777
    assert res["restored"] is True
    assert (777, wctrl_mod.SW_RESTORE) in show_calls
    assert 777 in fg_calls


def test_register_advanced_windows_tools_exposes_new_safe_actions(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reg = InMemoryToolRegistry()
    wctrl_mod.register_advanced_windows_tools(reg, workspace_root=tmp_path)

    for expected in (
        "keyboard_mouse_action",
        "manage_window",
        "list_interactive_windows",
        "focus_window_by_query",
        "open_or_focus_app",
        "run_approved_shell",
        "diagnose_system_errors",
    ):
        assert reg.get(expected) is not None

    monkeypatch.setattr(
        wctrl_mod,
        "_enum_visible_windows",
        lambda: [{"hwnd": 301, "title": "Discord - General", "process_name": "Discord.exe", "minimized": False}],
    )
    monkeypatch.setattr(wctrl_mod, "_focus_hwnd_win32", lambda _h: True)

    list_out = reg.get("list_interactive_windows").handler({"limit": 10})
    assert list_out["ok"] is True
    assert list_out["count"] == 1

    focus_out = reg.get("focus_window_by_query").handler({"query": "discord"})
    assert focus_out["ok"] is True
    assert focus_out["hwnd"] == 301
