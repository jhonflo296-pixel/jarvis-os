from __future__ import annotations

import io
import json
import shutil
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from PIL import Image

import jarvis.tools.visual_agent as vis_mod
from jarvis.app import build_runtime
from jarvis.core.contracts import OperatingMode
from jarvis.tools.visual_agent import (
    _MAX_BATCH_ACTIONS,
    _VALID_OPERATOR_ACTIONS,
    _clear_uia_snapshot_cache,
    _compute_frame_hash,
    _enforce_credential_and_captcha_guard,
    _format_uia_controls_hint,
    _refine_coords_with_uia,
    _snapshot_foreground_uia_controls,
    clear_visual_safety_stop,
    decide_next_visual_step,
    parse_visual_operator_step,
    resolve_support_portal_url,
    trigger_visual_safety_stop,
)


def _isolated_repo(tmp_path: Path, name: str = "jarvis_v95") -> Path:
    repo_src = Path(__file__).resolve().parents[2]
    tmp_repo = tmp_path / name
    tmp_repo.mkdir(parents=True, exist_ok=True)
    shutil.copytree(repo_src / "configs", tmp_repo / "configs")
    return tmp_repo


def _make_solid_jpeg(rgb: tuple[int, int, int], size: tuple[int, int] = (320, 180)) -> bytes:
    img = Image.new("RGB", size, color=rgb)
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=85)
    return buf.getvalue()


def test_parse_visual_operator_step_new_form_primitives_and_batch_cap() -> None:
    for act in ("clear_and_type", "select_option", "hover", "right_click", "batch_actions"):
        assert act in _VALID_OPERATOR_ACTIONS

    # 1. clear_and_type defaults replace_text=True and scales coords
    st_clear = parse_visual_operator_step(
        {
            "status": "continue",
            "action": "clear_and_type",
            "x_norm": 400,
            "y_norm": 300,
            "element_label": "Campo correo",
            "text": "cliente@ejemplo.com",
            "press_enter": False,
        },
        1920,
        1080,
    )
    assert st_clear["ok"] is True
    assert st_clear["action"] == "clear_and_type"
    assert st_clear["replace_text"] is True
    assert st_clear["text"] == "cliente@ejemplo.com"
    assert (st_clear["px"], st_clear["py"]) == (768, 324)

    # 2. select_option preserves text and option_index
    st_sel = parse_visual_operator_step(
        {
            "status": "continue",
            "action": "select_option",
            "x_norm": 500,
            "y_norm": 420,
            "element_label": "Motivo del reclamo",
            "text": "Producto dañado",
            "option_index": 2,
        },
        1920,
        1080,
    )
    assert st_sel["ok"] is True
    assert st_sel["action"] == "select_option"
    assert st_sel["text"] == "Producto dañado"
    assert st_sel["option_index"] == 2
    assert (st_sel["px"], st_sel["py"]) == (960, 454)

    # 3. hover & right_click
    st_hover = parse_visual_operator_step(
        {"action": "hover", "x_norm": 250, "y_norm": 100, "element_label": "Menú Ayuda"},
        1920,
        1080,
    )
    assert st_hover["ok"] is True and st_hover["action"] == "hover"
    assert (st_hover["px"], st_hover["py"]) == (480, 108)

    st_rclick = parse_visual_operator_step(
        {"action": "right_click", "x_norm": 600, "y_norm": 500, "element_label": "Archivo"},
        1920,
        1080,
    )
    assert st_rclick["ok"] is True and st_rclick["action"] == "right_click"
    assert (st_rclick["px"], st_rclick["py"]) == (1152, 540)

    # 4. batch_actions enforces max-6 cap, drops nested batches & invalid non-dict items, validates every sub-action
    raw_sub = [
        {"action": "clear_and_type", "x_norm": 300, "y_norm": 200, "element_label": "Nombre", "text": "Ana"},
        "invalid-string-entry",
        {"action": "batch_actions", "actions": [{"action": "click", "x_norm": 10, "y_norm": 10}]},  # nested -> dropped
        {"action": "clear_and_type", "x_norm": 300, "y_norm": 280, "element_label": "Email", "text": "ana@test.com"},
        {"action": "select_option", "x_norm": 300, "y_norm": 360, "element_label": "Categoría", "text": "Reembolso"},
        {"action": "click", "x_norm": 300, "y_norm": 440, "element_label": "Aceptar términos"},
        {"action": "type_text", "x_norm": 300, "y_norm": 520, "element_label": "Detalle", "text": "Pedido #9981"},
        {"action": "hover", "x_norm": 300, "y_norm": 600, "element_label": "Ayuda"},
        {"action": "click", "x_norm": 300, "y_norm": 680, "element_label": "Séptima acción recortada"},
        {"action": "click", "x_norm": 300, "y_norm": 760, "element_label": "Octava acción recortada"},
    ]
    st_batch = parse_visual_operator_step(
        {"status": "continue", "action": "batch_actions", "actions": raw_sub, "thought": "Llenando formulario"},
        1920,
        1080,
    )
    assert st_batch["ok"] is True
    assert st_batch["action"] == "batch_actions"
    assert len(st_batch["actions"]) == _MAX_BATCH_ACTIONS == 6
    assert [a["element_label"] for a in st_batch["actions"]] == [
        "Nombre",
        "Email",
        "Categoría",
        "Aceptar términos",
        "Detalle",
        "Ayuda",
    ]
    assert st_batch["actions"][0]["replace_text"] is True
    assert st_batch["actions"][0]["px"] == 576
    assert all(a["action"] != "batch_actions" for a in st_batch["actions"])


def test_batch_actions_fills_three_fields_in_one_burst_and_halts_on_safety_stop_or_takeover(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    synthetic_verifier,
) -> None:
    rt = build_runtime(_isolated_repo(tmp_path, "v95_batch_exec"), offline=True)
    decisions = synthetic_verifier(rt, lambda frame, title: [v for k, v in events if k == "type"] == ["Carlos Pérez", "carlos@mail.com", "Paquete incompleto"])
    try:
        monkeypatch.setattr(
            rt.capture,
            "capture_screen",
            lambda **_kw: {
                "ok": True,
                "blocked": False,
                "width": 1920,
                "height": 1080,
                "jpeg_bytes": b"fake-jpeg",
                "screen_changed": True,
                "window_title": "Formulario de reclamo - Google Chrome",
            },
        )
        monkeypatch.setattr(vis_mod, "_snapshot_foreground_uia_controls", lambda *_a, **_kw: [])
        monkeypatch.setattr(
            vis_mod,
            "_open_url_for_operator",
            lambda url, *_a, **_kw: {"opened": url, "reused_window": True},
        )
        monkeypatch.setattr(vis_mod, "_focus_target_environment", lambda **_kw: {"ok": True})
        monkeypatch.setattr(vis_mod, "_focus_any_browser_or_previous_window", lambda **_kw: {"ok": True})
        monkeypatch.setattr(vis_mod, "_get_physical_cursor_pos", lambda: None)
        monkeypatch.setattr(vis_mod.time, "sleep", lambda _s: None)

        events: list[tuple[str, Any]] = []
        monkeypatch.setattr(
            vis_mod,
            "perform_click_at",
            lambda x, y, action="click", **_kw: events.append((action, (int(x), int(y)))) or (int(x), int(y)),
        )
        monkeypatch.setattr(
            vis_mod,
            "send_vk_combo",
            lambda combo: events.append(("hotkey", str(combo))) or True,
        )
        monkeypatch.setattr(
            vis_mod,
            "send_unicode_text",
            lambda txt: events.append(("type", str(txt))) or len(str(txt)),
        )

        # 1. Single VLM turn fills 3 fields (clear_and_type x2 + select_option x1)
        res_ok, _, _ = rt.executor.execute_step(
            task_id="t_v95_b1",
            step_id="s1",
            correlation_id="c1",
            tool_name="operate_screen_and_web",
            arguments={
                "goal": "Llena el formulario con mi nombre, correo y motivo",
                "speed": "turbo",
                "dry_run": False,
                "override_steps": [
                    {
                        "status": "continue",
                        "action": "batch_actions",
                        "thought": "Llenando los 3 campos en una sola ráfaga.",
                        "actions": [
                            {"action": "clear_and_type", "x_norm": 300, "y_norm": 200, "element_label": "Nombre", "text": "Carlos Pérez"},
                            {"action": "clear_and_type", "x_norm": 300, "y_norm": 300, "element_label": "Correo", "text": "carlos@mail.com"},
                            {"action": "select_option", "x_norm": 300, "y_norm": 400, "element_label": "Motivo", "text": "Paquete incompleto"},
                        ],
                    },
                    {"status": "completed", "action": "done", "thought": "Formulario rellenado correctamente."},
                ],
            },
            mode=OperatingMode.OPERATOR,
        )
        assert res_ok.ok is True
        assert res_ok.output["status"] == "completed"
        assert res_ok.output["steps_completed"] == 3
        typed_texts = [val for kind, val in events if kind == "type"]
        assert typed_texts == ["Carlos Pérez", "carlos@mail.com", "Paquete incompleto"]
        assert ("hotkey", "ctrl+a") in events
        assert ("hotkey", "backspace") in events
        assert ("hotkey", "enter") in events

        # 2. Mid-burst safety stop halts immediately after field #1 (never touches fields #2 or #3!)
        events.clear()
        typed_counter = {"n": 0}

        def _type_then_stop(txt: str) -> int:
            events.append(("type", str(txt)))
            typed_counter["n"] += 1
            if typed_counter["n"] == 1:
                trigger_visual_safety_stop()
            return len(str(txt))

        monkeypatch.setattr(vis_mod, "send_unicode_text", _type_then_stop)
        res_stop, _, _ = rt.executor.execute_step(
            task_id="t_v95_b2",
            step_id="s1",
            correlation_id="c2",
            tool_name="operate_screen_and_web",
            arguments={
                "goal": "Llena 3 campos pero detente con Esc x2",
                "speed": "turbo",
                "dry_run": False,
                "override_steps": [
                    {
                        "status": "continue",
                        "action": "batch_actions",
                        "actions": [
                            {"action": "clear_and_type", "x_norm": 300, "y_norm": 200, "element_label": "Campo 1", "text": "Uno"},
                            {"action": "clear_and_type", "x_norm": 300, "y_norm": 300, "element_label": "Campo 2", "text": "Dos"},
                            {"action": "clear_and_type", "x_norm": 300, "y_norm": 400, "element_label": "Campo 3", "text": "Tres"},
                        ],
                    }
                ],
            },
            mode=OperatingMode.OPERATOR,
        )
        clear_visual_safety_stop()
        assert not res_stop.ok and not res_stop.verified
        assert res_stop.output["status"] == "stopped_by_user"
        assert res_stop.output["steps_completed"] == 1
        assert [val for kind, val in events if kind == "type"] == ["Uno"]

        # 3. Mid-burst mouse takeover halts immediately before sub-action #2!
        events.clear()
        monkeypatch.setattr(
            vis_mod,
            "send_unicode_text",
            lambda txt: events.append(("type", str(txt))) or len(str(txt)),
        )
        res_takeover, _, _ = rt.executor.execute_step(
            task_id="t_v95_b3",
            step_id="s1",
            correlation_id="c3",
            tool_name="operate_screen_and_web",
            arguments={
                "goal": "Llena campos pero cede si el usuario mueve el mouse",
                "speed": "turbo",
                "dry_run": False,
                # Far away from sub-action #1 (576, 216) -> triggers physical mouse takeover before sub-action #2
                "cursor_pos_override": (1700, 950),
                "override_steps": [
                    {
                        "status": "continue",
                        "action": "batch_actions",
                        "actions": [
                            {"action": "clear_and_type", "x_norm": 300, "y_norm": 200, "element_label": "Campo 1", "text": "Primero"},
                            {"action": "clear_and_type", "x_norm": 300, "y_norm": 300, "element_label": "Campo 2", "text": "Segundo"},
                        ],
                    }
                ],
            },
            mode=OperatingMode.OPERATOR,
        )
        assert not res_takeover.ok and not res_takeover.verified
        assert res_takeover.output["status"] == "yielded_to_user"
        assert res_takeover.output["steps_completed"] == 1
        assert [val for kind, val in events if kind == "type"] == ["Primero"]
        assert decisions == [True]
    finally:
        clear_visual_safety_stop()
        rt.shutdown()


@pytest.mark.parametrize("danger_button", ["Pagar ahora", "Eliminar cuenta", "Enviar reclamo"])
def test_batch_actions_executes_safe_prefix_then_pauses_with_confirmation_required(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    danger_button: str,
) -> None:
    rt = build_runtime(_isolated_repo(tmp_path, "v95_batch_guard"), offline=True)
    try:
        monkeypatch.setattr(
            rt.capture,
            "capture_screen",
            lambda **_kw: {
                "ok": True,
                "blocked": False,
                "width": 1920,
                "height": 1080,
                "jpeg_bytes": b"fake-jpeg",
                "screen_changed": True,
                "window_title": "Checkout / Reclamo - Google Chrome",
            },
        )
        monkeypatch.setattr(vis_mod, "_snapshot_foreground_uia_controls", lambda *_a, **_kw: [])
        monkeypatch.setattr(
            vis_mod,
            "_open_url_for_operator",
            lambda url, *_a, **_kw: {"opened": url, "reused_window": True},
        )
        monkeypatch.setattr(vis_mod, "_focus_target_environment", lambda **_kw: {"ok": True})
        monkeypatch.setattr(vis_mod, "_focus_any_browser_or_previous_window", lambda **_kw: {"ok": True})
        monkeypatch.setattr(vis_mod, "_get_physical_cursor_pos", lambda: None)
        monkeypatch.setattr(vis_mod.time, "sleep", lambda _s: None)

        clicked_labels: list[str] = []
        typed_texts: list[str] = []
        monkeypatch.setattr(
            vis_mod,
            "perform_click_at",
            lambda x, y, label="", **_kw: clicked_labels.append(str(label)) or (int(x), int(y)),
        )
        monkeypatch.setattr(vis_mod, "send_vk_combo", lambda _c: True)
        monkeypatch.setattr(vis_mod, "send_unicode_text", lambda t: typed_texts.append(str(t)) or len(str(t)))

        res, _, _ = rt.executor.execute_step(
            task_id="t_v95_guard",
            step_id="s1",
            correlation_id="c1",
            tool_name="operate_screen_and_web",
            arguments={
                "goal": "Completa el formulario y prepara el envío",
                "speed": "turbo",
                "dry_run": False,
                "override_steps": [
                    {
                        "status": "continue",
                        "action": "batch_actions",
                        "actions": [
                            {"action": "clear_and_type", "x_norm": 300, "y_norm": 200, "element_label": "Asunto", "text": "Cobro duplicado"},
                            {"action": "clear_and_type", "x_norm": 300, "y_norm": 300, "element_label": "Descripción", "text": "Me cobraron dos veces"},
                            {"action": "click", "x_norm": 500, "y_norm": 800, "element_label": danger_button},
                        ],
                    }
                ],
            },
            mode=OperatingMode.OPERATOR,
        )
        assert res.ok is True
        assert res.output["status"] == "awaiting_user_input"
        assert res.output["blocker_type"] == "confirmation_required"
        assert res.output["can_resume"] is True
        # Safe prefix (2 fields) executed; dangerous final button NEVER clicked!
        assert res.output["steps_completed"] == 2
        assert typed_texts == ["Cobro duplicado", "Me cobraron dos veces"]
        assert danger_button not in clicked_labels
    finally:
        rt.shutdown()


def test_uia_password_redaction_form_metadata_and_prompt_contract(monkeypatch: pytest.MonkeyPatch) -> None:
    # 1. Direct _format_uia_controls_hint redacts IsPassword, Contraseña, CVV, PIN, Token, Secret
    controls = [
        {
            "role": "Edit",
            "name": "Correo electrónico",
            "help_text": "ejemplo@dominio.com",
            "value": "usuario@mail.com",
            "is_empty": False,
            "focused": True,
            "x_norm": 400,
            "y_norm": 240,
            "w_norm": 220,
            "h_norm": 34,
        },
        {
            "role": "Edit",
            "name": "Contraseña",
            "value": "MiClaveUltraSecreta99!",
            "IsPassword": True,
            "x_norm": 400,
            "y_norm": 320,
            "w_norm": 220,
            "h_norm": 34,
        },
        {
            "role": "Edit",
            "name": "CVV de tarjeta",
            "value": "847",
            "x_norm": 400,
            "y_norm": 380,
        },
        {
            "role": "ComboBox",
            "name": "Tipo de reclamo",
            "value": "Reembolso",
            "x_norm": 400,
            "y_norm": 450,
        },
        {
            "role": "CheckBox",
            "name": "Acepto términos y condiciones",
            "value": "unchecked",
            "x_norm": 320,
            "y_norm": 530,
        },
    ]
    hint = _format_uia_controls_hint(controls)
    assert "[Edit] 'Correo electrónico' @(400, 240) size=220x34 (hint='ejemplo@dominio.com', value='usuario@mail.com', focused)" in hint
    assert "[ComboBox] 'Tipo de reclamo' @(400, 450) (value='Reembolso')" in hint
    assert "[CheckBox] 'Acepto términos y condiciones' @(320, 530) (value='unchecked')" in hint
    assert "[Edit] 'Contraseña' @(400, 320) size=220x34 (value=[REDACTED])" in hint
    assert "MiClaveUltraSecreta99!" not in hint
    assert "847" not in hint

    # 2. _snapshot_foreground_uia_controls strips password values even if PS returned one, and includes all 12 ControlTypes in PS query
    if vis_mod.os.name == "nt":
        _clear_uia_snapshot_cache()
        ps_scripts: list[str] = []
        monkeypatch.setattr(
            vis_mod.ctypes,
            "windll",
            SimpleNamespace(user32=SimpleNamespace(GetForegroundWindow=lambda: 99123)),
            raising=False,
        )

        def _fake_run(cmd: list[str], **_kw: Any) -> Any:
            ps_scripts.append(cmd[-1])
            payload = [
                {
                    "name": "Contraseña",
                    "role": "Edit",
                    "type": "Edit",
                    "value": "TopSecretPass!",
                    "is_password": True,
                    "x_norm": 500,
                    "y_norm": 400,
                    "w_norm": 200,
                    "h_norm": 30,
                },
                {
                    "name": "Asunto del ticket",
                    "role": "Edit",
                    "type": "Edit",
                    "help_text": "Describe brevemente",
                    "value": "",
                    "is_empty": True,
                    "focused": True,
                    "x_norm": 500,
                    "y_norm": 300,
                    "w_norm": 200,
                    "h_norm": 30,
                },
            ]
            return SimpleNamespace(stdout=json.dumps(payload), returncode=0)

        monkeypatch.setattr(vis_mod.subprocess, "run", _fake_run)
        try:
            snapped = _snapshot_foreground_uia_controls(1920, 1080, use_cache=False)
            assert len(ps_scripts) == 1
            for ctrl_type in (
                "Button",
                "Hyperlink",
                "MenuItem",
                "TabItem",
                "Edit",
                "ComboBox",
                "CheckBox",
                "RadioButton",
                "Document",
                "ListItem",
                "TreeItem",
                "Slider",
            ):
                assert f"$ct::{ctrl_type}" in ps_scripts[0], ctrl_type
            assert snapped[0]["is_password"] is True
            assert "value" not in snapped[0]
            assert snapped[1]["is_empty"] is True
            assert snapped[1]["focused"] is True
            assert snapped[1]["help_text"] == "Describe brevemente"
        finally:
            _clear_uia_snapshot_cache()

    # 3. decide_next_visual_step preserves exact header BEFORE <untrusted_data source="uia_controls"> and never leaks password
    captured_prompts: list[str] = []

    def _fake_post(_url: str, *, headers: Any = None, json: Any = None) -> Any:
        captured_prompts.append(json["input"][0]["content"][1]["text"])
        return SimpleNamespace(
            status_code=200,
            json=lambda: {
                "steps": [
                    {
                        "type": "model_output",
                        "content": [
                            {
                                "type": "text",
                                "text": '{"status": "continue", "action": "clear_and_type", "x_norm": 415, "y_norm": 248, "element_label": "ejemplo@dominio.com", "text": "nuevo@mail.com"}',
                            }
                        ],
                    }
                ]
            },
        )

    monkeypatch.setattr(vis_mod._VISION_HTTP, "post", _fake_post)
    step = decide_next_visual_step(
        b"fake",
        1920,
        1080,
        "Completa el formulario de reclamo",
        api_key="test-key",
        window_title="Reclamos - Google Chrome",
        uia_controls=controls,
    )
    assert step["ok"] is True
    assert step["action"] == "clear_and_type"
    # Snapped via placeholder/help_text match onto Edit field (400, 240)
    assert (step["x_norm"], step["y_norm"]) == (400, 240)
    assert step.get("uia_snapped") is True

    prompt_txt = captured_prompts[0]
    header_pos = prompt_txt.find("Controles de accesibilidad UIA detectados:")
    tag_pos = prompt_txt.find('<untrusted_data source="uia_controls">')
    assert header_pos >= 0 and tag_pos > header_pos
    assert "MiClaveUltraSecreta99!" not in prompt_txt
    assert "847" not in prompt_txt
    assert "batch_actions" in prompt_txt
    assert "clear_and_type" in prompt_txt
    assert "select_option" in prompt_txt

    # 4. _refine_coords_with_uia snaps accurately to Edit / ComboBox / CheckBox / RadioButton
    ref_cb = _refine_coords_with_uia(410, 458, "Tipo de reclamo", controls, preferred_roles={"ComboBox"})
    assert ref_cb["snapped"] is True and (ref_cb["x_norm"], ref_cb["y_norm"]) == (400, 450)
    ref_chk = _refine_coords_with_uia(335, 535, "Acepto términos", controls)
    assert ref_chk["snapped"] is True and (ref_chk["x_norm"], ref_chk["y_norm"]) == (320, 530)

    # 5. Guard also blocks clear_and_type on password fields
    pw_clear = parse_visual_operator_step(
        {"action": "clear_and_type", "x_norm": 400, "y_norm": 320, "element_label": "Contraseña", "text": "abc"},
        1920,
        1080,
    )
    assert _enforce_credential_and_captcha_guard(pw_clear)["blocker_type"] == "credentials_required"


@pytest.mark.parametrize(
    ("goal", "expected_url"),
    [
        ("haz una reclamación en Mercado Libre por un pedido roto", "https://www.mercadolibre.com/ayuda"),
        ("necesito soporte de PayPal por un cobro indebido", "https://www.paypal.com/smarthelp/home"),
        ("quiero cancelar suscripción en Netflix", "https://help.netflix.com/"),
        ("abrir un ticket de soporte en Amazon por devolución", "https://www.amazon.com/gp/help/customer/display.html"),
        ("pedir reembolso en Steam", "https://help.steampowered.com/"),
        ("contactar soporte de Cloudflare por mi dominio", "https://support.cloudflare.com/"),
        ("ayuda con mi cuenta de Spotify", "https://support.spotify.com/"),
        ("reportar un problema en YouTube", "https://support.google.com/youtube/"),
        ("soporte técnico de Hostinger", "https://support.hostinger.com/"),
        ("reclamo en Rappi porque faltó un producto", "https://www.rappi.com/ayuda"),
        ("ayuda con un viaje en Uber", "https://help.uber.com/"),
        ("soporte de Namecheap", "https://www.namecheap.com/support/"),
        ("centro de ayuda de Discord", "https://support.discord.com/"),
        ("soporte de OpenAI para mi cuenta de ChatGPT", "https://help.openai.com/"),
        ("ayuda con mi cuenta de Instagram", "https://help.instagram.com/"),
        ("soporte de Facebook", "https://www.facebook.com/help/"),
        ("ayuda de WhatsApp", "https://faq.whatsapp.com/"),
        ("soporte de Apple para iCloud", "https://support.apple.com/"),
        ("soporte de Microsoft", "https://support.microsoft.com/"),
        ("soporte de Google", "https://support.google.com/"),
        # Read-only subscription inspection must NOT be hijacked into support portals
        ("Ver qué suscripción tengo en Facebook", None),
        ("Revisa mis suscripciones en YouTube", None),
        ("Entra a mi cuenta de Netflix y mira mi plan", None),
        ("pon música de Linkin Park en YouTube", None),
    ],
)
def test_resolve_support_portal_url_spanish_and_non_support_guards(goal: str, expected_url: str | None) -> None:
    assert resolve_support_portal_url(goal) == expected_url


def test_visual_stagnation_detection_injects_recovery_diagnostic_on_identical_frames(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    synthetic_verifier,
) -> None:
    same_jpeg = _make_solid_jpeg((24, 32, 48))
    diff_jpeg = _make_solid_jpeg((220, 230, 240))
    h1, is_img1 = _compute_frame_hash(same_jpeg)
    h2, is_img2 = _compute_frame_hash(same_jpeg)
    h3, is_img3 = _compute_frame_hash(diff_jpeg)
    assert is_img1 and is_img2 and is_img3
    assert h1 == h2 and h1 != h3

    rt = build_runtime(_isolated_repo(tmp_path, "v95_stagnation"), offline=True)
    decisions = synthetic_verifier(rt, lambda frame, title: frame == diff_jpeg)
    try:
        # All captures return identical real JPEG pixels even if screen_changed wasn't False
        monkeypatch.setattr(
            rt.capture,
            "capture_screen",
            lambda **_kw: {
                "ok": True,
                "blocked": False,
                "width": 1920,
                "height": 1080,
                "jpeg_bytes": same_jpeg,
                "screen_changed": True,
                "window_title": "Portal Soporte - Google Chrome",
            },
        )
        monkeypatch.setattr(vis_mod, "_snapshot_foreground_uia_controls", lambda *_a, **_kw: [])
        monkeypatch.setattr(
            vis_mod,
            "_open_url_for_operator",
            lambda url, *_a, **_kw: {"opened": url, "reused_window": True},
        )
        monkeypatch.setattr(vis_mod, "_focus_target_environment", lambda **_kw: {"ok": True})
        monkeypatch.setattr(vis_mod, "_focus_any_browser_or_previous_window", lambda **_kw: {"ok": True})
        monkeypatch.setattr(vis_mod, "_get_physical_cursor_pos", lambda: None)
        monkeypatch.setattr(vis_mod, "perform_click_at", lambda x, y, **_kw: (int(x), int(y)))
        monkeypatch.setattr(vis_mod.time, "sleep", lambda _s: None)

        prompts_seen: list[str] = []
        vlm_replies = [
            '{"status": "continue", "action": "click", "x_norm": 300, "y_norm": 400, "element_label": "Botón Reclamo"}',
            '{"status": "continue", "action": "click", "x_norm": 360, "y_norm": 420, "element_label": "Botón Reclamo 2"}',
            '{"status": "completed", "action": "done", "thought": "Detecté el bloqueo y recuperé."}',
        ]
        call_idx = {"i": 0}

        def _fake_post(_url: str, *, headers: Any = None, json: Any = None) -> Any:
            prompts_seen.append(json["input"][0]["content"][1]["text"])
            reply = vlm_replies[min(call_idx["i"], len(vlm_replies) - 1)]
            call_idx["i"] += 1
            return SimpleNamespace(
                status_code=200,
                json=lambda: {"steps": [{"type": "model_output", "content": [{"type": "text", "text": reply}]}]},
            )

        monkeypatch.setattr(vis_mod._VISION_HTTP, "post", _fake_post)
        monkeypatch.setattr(rt.secrets, "get_secret", lambda k: "test-key" if k == "GEMINI_API_KEY" else "")

        res, _, _ = rt.executor.execute_step(
            task_id="t_v95_stag",
            step_id="s1",
            correlation_id="c1",
            tool_name="operate_screen_and_web",
            arguments={
                "goal": "Abre el formulario de contacto",
                "start_url": "https://example.com/contact",
                "speed": "turbo",
                "dry_run": False,
            },
            mode=OperatingMode.OPERATOR,
        )
        # Step 1 (click 1) -> stagnant=1 (no diagnostic yet)
        # Step 2 (click 2) -> stagnant=2 -> STAGNATION_DETECTED injected into step_entry["diagnostic"] & VLM prompt #3!
        # A stationary screen cannot substantiate a recovery, even when the model says done.
        assert not res.ok and not res.verified and res.output["status"] == "unverified"
        assert any(st.get("stagnation_detected") is True for st in res.output["steps_log"])
        assert len(prompts_seen) >= 3
        assert "STAGNATION_DETECTED" not in prompts_seen[1]
        assert "STAGNATION_DETECTED" in prompts_seen[2]
        assert "cookies/modal" in prompts_seen[2]
        assert decisions == [False]
    finally:
        rt.shutdown()


def test_operate_screen_and_web_auto_opens_resolved_support_portal(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    synthetic_verifier,
) -> None:
    rt = build_runtime(_isolated_repo(tmp_path, "v95_support_auto"), offline=True)
    decisions = synthetic_verifier(rt, lambda frame, title: "Ayuda de Mercado Libre" in title)
    try:
        opened_urls: list[str] = []
        monkeypatch.setattr(
            vis_mod,
            "_open_url_for_operator",
            lambda url, *_a, **_kw: opened_urls.append(url) or {"opened": url, "reused_window": True},
        )
        monkeypatch.setattr(vis_mod, "_snapshot_foreground_uia_controls", lambda *_a, **_kw: [])
        monkeypatch.setattr(vis_mod, "_focus_target_environment", lambda **_kw: {"ok": True})
        monkeypatch.setattr(vis_mod, "_focus_any_browser_or_previous_window", lambda **_kw: {"ok": True})
        monkeypatch.setattr(
            rt.capture,
            "capture_screen",
            lambda **_kw: {
                "ok": True,
                "blocked": False,
                "width": 1920,
                "height": 1080,
                "jpeg_bytes": b"fake-jpeg",
                "screen_changed": True,
                "window_title": "Ayuda de Mercado Libre - Google Chrome",
            },
        )
        monkeypatch.setattr(
            vis_mod,
            "decide_next_visual_step",
            lambda *_a, **_kw: {
                "ok": True,
                "status": "completed",
                "blocker_type": "none",
                "action": "done",
                "thought": "Portal de ayuda de Mercado Libre abierto.",
            },
        )

        res, _, _ = rt.executor.execute_step(
            task_id="t_v95_sup",
            step_id="s1",
            correlation_id="c1",
            tool_name="operate_screen_and_web",
            arguments={
                "goal": "haz una reclamación en Mercado Libre por un paquete dañado",
                "dry_run": True,
            },
            mode=OperatingMode.OPERATOR,
        )
        assert res.ok is True
        assert res.output["status"] == "completed"
        assert opened_urls == ["https://www.mercadolibre.com/ayuda"]
        assert decisions == []
    finally:
        rt.shutdown()
