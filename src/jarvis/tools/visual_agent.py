from __future__ import annotations

import base64
import json
import re
import time
from typing import Any

import httpx

from jarvis.core.contracts import RiskLevel, ToolSpec, VerificationResult
from jarvis.core.interfaces import SecretStore
from jarvis.tools.browser import focus_chrome_foreground
from jarvis.tools.registry import InMemoryToolRegistry
from jarvis.tools.windows_control import perform_click_at, send_unicode_text, send_vk_combo
from jarvis.vision.capture import ScreenCaptureService

CHART_SYMBOL_ALIASES: dict[str, str] = {
    "tesla": "TSLA",
    "apple": "AAPL",
    "nvidia": "NVDA",
    "amazon": "AMZN",
    "microsoft": "MSFT",
    "google": "GOOGL",
    "alphabet": "GOOGL",
    "meta": "META",
    "bitcoin": "BTCUSD",
    "btc": "BTCUSD",
    "ethereum": "ETHUSD",
    "eth": "ETHUSD",
    "solana": "SOLUSD",
    "sol": "SOLUSD",
    "oro": "XAUUSD",
    "gold": "XAUUSD",
    "plata": "XAGUSD",
    "silver": "XAGUSD",
    "sp500": "SPX",
    "s&p500": "SPX",
    "nasdaq": "NDX",
    "eurusd": "EURUSD",
    "gbpusd": "GBPUSD",
}


def normalize_chart_symbol(raw: str) -> str:
    clean = (raw or "").strip()
    low = clean.lower().replace("/", "").replace(" ", "").replace("-", "")
    if low in CHART_SYMBOL_ALIASES:
        return CHART_SYMBOL_ALIASES[low]
    return re.sub(r"[^A-Z0-9.:=^]", "", clean.upper()) or "BTCUSD"


def parse_grounding_json(raw_text: str | dict[str, Any], width: int, height: int) -> dict[str, Any]:
    """Extracts 0..1000 normalized bounding center coordinates and scales safely to screen pixels."""
    data: dict[str, Any]
    if isinstance(raw_text, dict):
        data = dict(raw_text)
    else:
        txt = (raw_text or "").strip()
        fenced = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", txt, flags=re.DOTALL | re.IGNORECASE)
        if fenced:
            txt = fenced.group(1)
        else:
            m = re.search(r"\{.*\}", txt, flags=re.DOTALL)
            if m:
                txt = m.group(0)
        try:
            data = json.loads(txt)
        except Exception:
            return {"ok": False, "found": False, "thought": "No se pudo interpretar JSON de coordenadas.", "raw": raw_text}

    found = bool(data.get("found", True))
    thought = str(data.get("thought") or "").strip()
    label = str(data.get("element_label") or data.get("label") or "").strip()
    sug = str(data.get("suggested_action") or "click").strip().lower()
    if not found or data.get("x_norm") is None or data.get("y_norm") is None:
        return {"ok": True, "found": False, "thought": thought, "element_label": label, "suggested_action": sug}

    xn = max(0, min(1000, int(round(float(data["x_norm"])))))
    yn = max(0, min(1000, int(round(float(data["y_norm"])))))
    w = max(10, int(width))
    h = max(10, int(height))
    px = max(2, min(w - 2, int(round((xn / 1000.0) * w))))
    py = max(2, min(h - 2, int(round((yn / 1000.0) * h))))
    return {
        "ok": True,
        "found": True,
        "x_norm": xn,
        "y_norm": yn,
        "px": px,
        "py": py,
        "thought": thought,
        "element_label": label,
        "suggested_action": sug,
    }


def locate_element_on_screen(
    jpeg_bytes: bytes,
    width: int,
    height: int,
    target_description: str,
    *,
    api_key: str,
    goal: str = "",
    region_hint: str = "",
    override_result: dict[str, Any] | str | None = None,
) -> dict[str, Any]:
    """Uses Gemini Vision grounding (`x_norm`, `y_norm` in 0..1000) to locate an exact on-screen UI control."""
    if override_result is not None:
        return parse_grounding_json(override_result, width, height)

    if not api_key:
        return {"ok": False, "found": False, "error": "GEMINI_API_KEY requerida para grounding visual."}

    prompt = (
        f"Objetivo del operador: {goal or target_description}\n"
        f"Elemento exacto a ubicar en la captura ({width}x{height}): {target_description}\n"
        f"{('Restricción de zona: ' + region_hint) if region_hint else ''}\n"
        "Responde ÚNICAMENTE con un objeto JSON válido con las claves:\n"
        '{"thought": "razonamiento breve en español", "found": true|false, '
        '"x_norm": 0..1000, "y_norm": 0..1000, '
        '"element_label": "etiqueta breve del control", "suggested_action": "click|double_click|type_text"}'
    )
    b64 = base64.b64encode(jpeg_bytes).decode("ascii")
    try:
        with httpx.Client(timeout=12.0) as client:
            resp = client.post(
                "https://generativelanguage.googleapis.com/v1/interactions",
                headers={"x-goog-api-key": api_key, "Content-Type": "application/json"},
                json={
                    "model": "gemini-3.1-flash-lite",
                    "store": False,
                    "input": [
                        {
                            "type": "user_input",
                            "content": [
                                {"type": "image", "data": b64, "mime_type": "image/jpeg"},
                                {"type": "text", "text": prompt},
                            ],
                        }
                    ],
                },
            )
        if resp.status_code != 200:
            return {"ok": False, "found": False, "error": f"HTTP {resp.status_code} en grounding visual."}
        txt = ""
        for step in resp.json().get("steps") or []:
            if step.get("type") == "model_output":
                for c in step.get("content") or []:
                    if c.get("type") == "text":
                        txt += c.get("text", "")
        return parse_grounding_json(txt, width, height)
    except Exception as exc:
        return {"ok": False, "found": False, "error": f"Error grounding visual: {type(exc).__name__}"}


def register_visual_agent_tools(
    registry: InMemoryToolRegistry,
    *,
    capture_service: ScreenCaptureService,
    secrets: SecretStore,
    event_bus: Any = None,
) -> None:
    def _emit_cursor(state: str, *, x: int | None = None, y: int | None = None, label: str = "") -> None:
        if event_bus is None:
            return
        payload: dict[str, Any] = {"state": state, "label": label}
        if x is not None and y is not None:
            payload["x"] = int(x)
            payload["y"] = int(y)
        event_bus.publish("agent.cursor", payload)

    def interact_with_screen(args: dict[str, Any]) -> dict[str, Any]:
        goal = str(args.get("goal") or "").strip()
        target_desc = str(args.get("target_description") or goal).strip()
        action = str(args.get("action") or "click").strip().lower()
        text_to_type = str(args.get("text_to_type") or "")
        replace_text = bool(args.get("replace_text", False))
        press_enter = bool(args.get("press_enter", False))
        hotkey = str(args.get("hotkey") or "").strip()
        verify_after = bool(args.get("verify_after", True))
        dry_run = bool(args.get("dry_run", False))
        grounding_ov = args.get("grounding_override")

        _emit_cursor("thinking", label=target_desc[:36] or "Analizando pantalla")
        if hotkey and not target_desc:
            if not dry_run:
                send_vk_combo(hotkey)
            _emit_cursor("idle", label="")
            return {"ok": True, "action": "hotkey", "hotkey": hotkey, "dry_run": dry_run}

        cap = capture_service.capture_screen(with_local_ocr=False)
        if not cap.get("ok"):
            _emit_cursor("idle", label="")
            return {
                "ok": False,
                "blocked": bool(cap.get("blocked")),
                "reason": cap.get("reason", "No se pudo capturar pantalla autorizada."),
            }

        w = int(cap.get("width") or 1920)
        h = int(cap.get("height") or 1080)
        jpeg = cap.get("jpeg_bytes") or b""
        api_key = secrets.get_secret("GEMINI_API_KEY") or ""
        loc = locate_element_on_screen(
            jpeg,
            w,
            h,
            target_desc,
            api_key=api_key,
            goal=goal,
            override_result=grounding_ov,
        )
        if not loc.get("ok") or not loc.get("found"):
            _emit_cursor("idle", label="")
            return {
                "ok": False,
                "found": False,
                "thought": loc.get("thought") or loc.get("error") or "Control no localizado en pantalla.",
            }

        px, py = int(loc["px"]), int(loc["py"])
        label = loc.get("element_label") or target_desc[:30]
        if dry_run:
            _emit_cursor("move", x=px, y=py, label=label)
            _emit_cursor("click" if action in ("click", "double_click", "right_click", "type_text") else "move", x=px, y=py, label=label)
            _emit_cursor("idle", x=px, y=py, label="")
            return {
                "ok": True,
                "dry_run": True,
                "thought": loc.get("thought", ""),
                "element_label": label,
                "target_xy": [px, py],
                "action": action,
                "window_title": cap.get("window_title", ""),
            }

        if action == "hotkey" and hotkey:
            perform_click_at(px, py, action="click", event_bus=event_bus, label=label)
            time.sleep(0.08)
            send_vk_combo(hotkey)
        elif action == "scroll":
            perform_click_at(px, py, action="click", event_bus=event_bus, label=label)
            import ctypes
            ctypes.windll.user32.mouse_event(0x0800, 0, 0, int(args.get("scroll_delta") or -360), 0)
        elif action == "type_text" or text_to_type:
            perform_click_at(px, py, action="click", event_bus=event_bus, label=label)
            time.sleep(0.14)
            if replace_text:
                send_vk_combo("ctrl+a")
                send_vk_combo("backspace")
            if text_to_type:
                send_unicode_text(text_to_type)
            if press_enter:
                time.sleep(0.08)
                send_vk_combo("enter")
        else:
            click_kind = action if action in ("click", "double_click", "right_click") else "click"
            perform_click_at(px, py, action=click_kind, event_bus=event_bus, label=label)

        post_changed = False
        post_title = cap.get("window_title", "")
        if verify_after:
            time.sleep(0.4)
            post_cap = capture_service.capture_screen(with_local_ocr=False)
            post_changed = bool(post_cap.get("screen_changed"))
            post_title = str(post_cap.get("window_title") or post_title)
        _emit_cursor("idle", x=px, y=py, label="")
        return {
            "ok": True,
            "thought": loc.get("thought", ""),
            "element_label": label,
            "target_xy": [px, py],
            "action": action,
            "screen_changed": post_changed,
            "window_title": post_title,
        }

    def verify_interact(_args: dict[str, Any], out: Any) -> VerificationResult:
        ok = isinstance(out, dict) and bool(out.get("ok"))
        return VerificationResult(
            verified=ok,
            strategy="visual_action_post_check",
            evidence={
                "element": (out or {}).get("element_label"),
                "target_xy": (out or {}).get("target_xy"),
                "screen_changed": (out or {}).get("screen_changed"),
            },
            message=str((out or {}).get("thought") or (out or {}).get("reason") or ""),
        )

    def switch_trading_chart(args: dict[str, Any]) -> dict[str, Any]:
        ticker = normalize_chart_symbol(str(args.get("symbol") or "BTCUSD"))
        platform_hint = str(args.get("platform_hint") or "").strip()
        dry_run = bool(args.get("dry_run", False))
        grounding_ov = args.get("grounding_override")

        _emit_cursor("thinking", label=f"Cambiando gráfico a {ticker}")
        if not dry_run:
            focus_chrome_foreground()
            time.sleep(0.15)

        cap = capture_service.capture_screen(with_local_ocr=False)
        if not cap.get("ok"):
            _emit_cursor("idle", label="")
            return {"ok": False, "blocked": bool(cap.get("blocked")), "reason": cap.get("reason", "Captura no disponible.")}

        w = int(cap.get("width") or 1920)
        h = int(cap.get("height") or 1080)
        win_title = str(cap.get("window_title") or "")
        api_key = secrets.get_secret("GEMINI_API_KEY") or ""
        desc = (
            "El botón del ticker/símbolo actual o caja de búsqueda de activo en la esquina superior izquierda "
            "de la plataforma de trading (por ejemplo TradingView, Binance o Yahoo Finance)."
        )
        if platform_hint:
            desc += f" Plataforma esperada: {platform_hint}."
        loc = locate_element_on_screen(
            cap.get("jpeg_bytes") or b"",
            w,
            h,
            desc,
            api_key=api_key,
            goal=f"Cambiar gráfico activo al ticker {ticker}",
            override_result=grounding_ov,
        )

        if loc.get("ok") and loc.get("found"):
            px, py = int(loc["px"]), int(loc["py"])
            thought = loc.get("thought", "")
            label = loc.get("element_label") or f"Ticker -> {ticker}"
        elif "tradingview" in win_title.lower() or "tradingview" in platform_hint.lower():
            px, py = w // 2, h // 2
            thought = "Usando atajo directo de cambio de símbolo sobre el gráfico TradingView."
            label = f"Gráfico TradingView -> {ticker}"
        else:
            _emit_cursor("idle", label="")
            return {"ok": False, "found": False, "symbol": ticker, "thought": loc.get("thought") or "No se ubicó selector de gráfico."}

        if dry_run:
            _emit_cursor("move", x=px, y=py, label=label)
            _emit_cursor("click", x=px, y=py, label=f"Escribir {ticker}")
            _emit_cursor("idle", x=px, y=py, label="")
            return {
                "ok": True,
                "dry_run": True,
                "symbol": ticker,
                "thought": thought,
                "element_label": label,
                "target_xy": [px, py],
                "window_title": win_title,
            }

        perform_click_at(px, py, action="click", event_bus=event_bus, label=f"Seleccionar {ticker}")
        time.sleep(0.18)
        send_vk_combo("ctrl+a")
        send_vk_combo("backspace")
        send_unicode_text(ticker)
        time.sleep(0.55)
        send_vk_combo("enter")
        time.sleep(0.65)
        post_cap = capture_service.capture_screen(with_local_ocr=False)
        _emit_cursor("idle", x=px, y=py, label="")
        return {
            "ok": True,
            "symbol": ticker,
            "thought": thought,
            "element_label": label,
            "target_xy": [px, py],
            "screen_changed": bool(post_cap.get("screen_changed")),
            "window_title": str(post_cap.get("window_title") or win_title),
        }

    def verify_chart(_args: dict[str, Any], out: Any) -> VerificationResult:
        ok = isinstance(out, dict) and bool(out.get("ok"))
        return VerificationResult(
            verified=ok,
            strategy="chart_switch_verified",
            evidence={
                "symbol": (out or {}).get("symbol"),
                "target_xy": (out or {}).get("target_xy"),
                "screen_changed": (out or {}).get("screen_changed"),
            },
        )

    def control_chrome_tabs(args: dict[str, Any]) -> dict[str, Any]:
        action = str(args.get("action") or "next").strip().lower()
        tab_hint = str(args.get("tab_hint") or "").strip()
        url = str(args.get("url") or "").strip()
        dry_run = bool(args.get("dry_run", False))
        grounding_ov = args.get("grounding_override")

        _emit_cursor("thinking", label=f"Pestaña Chrome: {tab_hint or action}")
        if not dry_run:
            focus_chrome_foreground()
            time.sleep(0.12)

        combo_map = {
            "next": "ctrl+tab",
            "prev": "ctrl+shift+tab",
            "new": "ctrl+t",
            "close": "ctrl+w",
            "refresh": "f5",
        }
        if action in combo_map:
            if not dry_run:
                send_vk_combo(combo_map[action])
                if action == "new" and url:
                    time.sleep(0.2)
                    send_unicode_text(url)
                    send_vk_combo("enter")
                time.sleep(0.25)
            _emit_cursor("idle", label="")
            cap = capture_service.capture_screen(with_local_ocr=False) if not dry_run else {}
            return {"ok": True, "action": action, "dry_run": dry_run, "window_title": cap.get("window_title", "")}

        if action == "index":
            idx = max(1, min(9, int(args.get("tab_index") or 1)))
            if not dry_run:
                send_vk_combo(f"ctrl+{idx}")
                time.sleep(0.25)
            _emit_cursor("idle", label="")
            return {"ok": True, "action": action, "tab_index": idx, "dry_run": dry_run}

        if action == "goto":
            cap = capture_service.capture_screen(with_local_ocr=False)
            if not cap.get("ok"):
                _emit_cursor("idle", label="")
                return {"ok": False, "blocked": bool(cap.get("blocked")), "reason": cap.get("reason", "Captura bloqueada")}
            w = int(cap.get("width") or 1920)
            h = int(cap.get("height") or 1080)
            loc = locate_element_on_screen(
                cap.get("jpeg_bytes") or b"",
                w,
                h,
                f"La pestaña superior de Google Chrome titulada o relacionada con: {tab_hint}",
                api_key=secrets.get_secret("GEMINI_API_KEY") or "",
                goal=f"Cambiar a pestaña '{tab_hint}'",
                region_hint="Busca únicamente en la barra superior de pestañas de Google Chrome (y_norm entre 0 y 95).",
                override_result=grounding_ov,
            )
            if not loc.get("ok") or not loc.get("found"):
                _emit_cursor("idle", label="")
                return {"ok": False, "found": False, "thought": loc.get("thought") or "Pestaña no localizada."}
            px, py = int(loc["px"]), int(loc["py"])
            if not dry_run:
                perform_click_at(px, py, action="click", event_bus=event_bus, label=f"Pestaña {tab_hint}")
                time.sleep(0.3)
            else:
                _emit_cursor("click", x=px, y=py, label=f"Pestaña {tab_hint}")
            post_cap = capture_service.capture_screen(with_local_ocr=False) if not dry_run else cap
            _emit_cursor("idle", x=px, y=py, label="")
            return {
                "ok": True,
                "action": "goto",
                "tab_hint": tab_hint,
                "target_xy": [px, py],
                "thought": loc.get("thought", ""),
                "window_title": str(post_cap.get("window_title") or ""),
                "dry_run": dry_run,
            }

        _emit_cursor("idle", label="")
        raise ValueError(f"Acción de pestaña no soportada: {action}")

    def verify_tabs(_args: dict[str, Any], out: Any) -> VerificationResult:
        ok = isinstance(out, dict) and bool(out.get("ok"))
        return VerificationResult(
            verified=ok,
            strategy="chrome_tab_action",
            evidence={"action": (out or {}).get("action"), "window_title": (out or {}).get("window_title")},
        )

    registry.register(
        ToolSpec(
            name="interact_with_screen",
            description="Ubica visualmente botones, gráficos, campos o enlaces en cualquier pestaña/app y mueve el cursor propio de JARVIS para seleccionar, hacer clic o escribir.",
            risk_level=RiskLevel.R1,
            side_effects=["visual_gui_interaction"],
            reversible=True,
            verification_strategy="visual_action_post_check",
            parameters_schema={"goal": "string", "target_description": "string", "action": "string", "text_to_type": "string"},
        ),
        interact_with_screen,
        verify_interact,
    )
    registry.register(
        ToolSpec(
            name="switch_trading_chart",
            description="Cambia el gráfico activo de TradingView, Binance u otra plataforma financiera al ticker o empresa solicitada usando el cursor visual.",
            risk_level=RiskLevel.R1,
            side_effects=["chart_symbol_switch"],
            reversible=True,
            verification_strategy="chart_switch_verified",
            parameters_schema={"symbol": "string", "platform_hint": "string"},
        ),
        switch_trading_chart,
        verify_chart,
    )
    registry.register(
        ToolSpec(
            name="control_chrome_tabs",
            description="Cambia, abre, cierra, refresca o selecciona visualmente una pestaña específica de Google Chrome.",
            risk_level=RiskLevel.R1,
            side_effects=["browser_tab_control"],
            reversible=True,
            verification_strategy="chrome_tab_action",
            parameters_schema={"action": "string", "tab_hint": "string", "tab_index": "integer", "url": "string"},
        ),
        control_chrome_tabs,
        verify_tabs,
    )
