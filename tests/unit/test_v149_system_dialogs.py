"""Pruebas unitarias para v149: Interacción con diálogos del sistema."""

from __future__ import annotations

from jarvis.core.system_dialogs import (
    SystemDialogHandler,
    SystemDialogInfo,
    classify_system_dialog,
)


def test_classify_system_dialog_all_five_kinds() -> None:
    kind_uac, elev_uac = classify_system_dialog(
        title="Control de cuentas de usuario",
        process_name="consent.exe",
        text_body="¿Deseas permitir que esta aplicación haga cambios?",
    )
    assert kind_uac == "uac_elevation"
    assert elev_uac is True

    kind_file, elev_file = classify_system_dialog(
        title="Abrir",
        window_class="#32770",
        buttons=("Abrir", "Cancelar"),
    )
    assert kind_file == "file_picker"
    assert elev_file is False

    kind_perm, elev_perm = classify_system_dialog(
        title="Alerta de seguridad de Firewall de Windows",
        text_body="El Firewall bloqueó algunas características. Permitir acceso.",
        buttons=("Permitir acceso", "Cancelar"),
    )
    assert kind_perm == "permission_prompt"
    assert elev_perm is False

    kind_settings, elev_settings = classify_system_dialog(
        title="Configuración",
        process_name="SystemSettings.exe",
        buttons=("Aplicar", "Aceptar", "Cancelar"),
    )
    assert kind_settings == "system_settings"
    assert elev_settings is False

    kind_alert, elev_alert = classify_system_dialog(
        title="Advertencia",
        window_class="#32770",
        text_body="El archivo ya existe.",
        buttons=("Aceptar", "Cancelar"),
    )
    assert kind_alert == "system_alert"
    assert elev_alert is False


def test_file_picker_types_path_and_clicks_open() -> None:
    handler = SystemDialogHandler()
    dialog = SystemDialogInfo(
        dialog_id="dlg-file-1",
        title="Abrir",
        window_class="#32770",
        buttons=("Abrir", "Cancelar"),
    )
    plan = handler.plan_action(dialog, intent="confirm", file_path=r"C:\docs\reporte.pdf")

    assert plan.dialog_kind == "file_picker"
    assert plan.action == "fill_and_confirm"
    assert plan.target_button == "Abrir"
    assert plan.input_value == r"C:\docs\reporte.pdf"
    assert plan.keyboard_fallback == ("enter",)
    assert plan.requires_user_confirmation is False

    calls: list[tuple[str, object]] = []
    result = handler.execute_plan(
        plan,
        type_text_fn=lambda val: calls.append(("type", val)) or True,
        click_button_fn=lambda btn: calls.append(("click", btn)) or True,
        press_keys_fn=lambda keys: calls.append(("keys", keys)) or True,
    )

    assert result.handled is True
    assert result.action_taken == "typed_and_clicked"
    assert calls == [("type", r"C:\docs\reporte.pdf"), ("click", "Abrir")]


def test_file_picker_falls_back_to_enter_when_click_fails() -> None:
    handler = SystemDialogHandler()
    dialog = SystemDialogInfo(
        dialog_id="dlg-file-2",
        title="Guardar como",
        window_class="#32770",
        buttons=("Guardar", "Cancelar"),
    )
    plan = handler.plan_action(dialog, intent="confirm", file_path=r"C:\docs\salida.txt")

    keys_pressed: list[tuple[str, ...]] = []
    result = handler.execute_plan(
        plan,
        type_text_fn=lambda _val: True,
        click_button_fn=lambda _btn: False,
        press_keys_fn=lambda keys: keys_pressed.append(keys) or True,
    )

    assert result.handled is True
    assert result.action_taken == "typed_and_key_fallback"
    assert keys_pressed == [("enter",)]


def test_file_picker_pauses_when_path_is_missing() -> None:
    handler = SystemDialogHandler()
    dialog = SystemDialogInfo(
        dialog_id="dlg-file-3",
        title="Open",
        window_class="#32770",
        buttons=("Open", "Cancel"),
    )
    plan = handler.plan_action(dialog, intent="confirm", file_path="")

    assert plan.action == "pause_for_user"
    assert plan.requires_user_confirmation is True

    called = False

    def should_not_run(_arg: object) -> bool:
        nonlocal called
        called = True
        return True

    result = handler.execute_plan(
        plan,
        type_text_fn=should_not_run,
        click_button_fn=should_not_run,
        press_keys_fn=should_not_run,
    )

    assert result.handled is False
    assert result.requires_user_confirmation is True
    assert called is False


def test_uac_elevation_always_pauses_and_never_calls_executors() -> None:
    handler = SystemDialogHandler()
    dialog = SystemDialogInfo(
        dialog_id="dlg-uac-1",
        title="User Account Control",
        process_name="consent.exe",
        dialog_kind="system_alert",
        buttons=("Yes", "No"),
    )
    plan = handler.plan_action(dialog, intent="confirm", allow_destructive=True)

    assert plan.dialog_kind == "uac_elevation"
    assert plan.action == "pause_for_user"
    assert plan.requires_user_confirmation is True

    invoked = {"count": 0}

    def trap(_arg: object) -> bool:
        invoked["count"] += 1
        return True

    result = handler.execute_plan(
        plan,
        click_button_fn=trap,
        type_text_fn=trap,
        press_keys_fn=trap,
    )

    assert result.handled is False
    assert result.requires_user_confirmation is True
    assert result.action_taken == "paused_for_user"
    assert invoked["count"] == 0


def test_destructive_alert_pauses_unless_allowed() -> None:
    handler = SystemDialogHandler()
    dialog = SystemDialogInfo(
        dialog_id="dlg-del-1",
        title="Confirmar eliminación",
        window_class="#32770",
        text_body="¿Eliminar permanentemente 12 archivos?",
        buttons=("Eliminar", "Cancelar"),
    )

    blocked = handler.plan_action(dialog, intent="confirm", allow_destructive=False)
    assert blocked.action == "pause_for_user"
    assert blocked.requires_user_confirmation is True

    allowed = handler.plan_action(dialog, intent="confirm", allow_destructive=True)
    assert allowed.action == "confirm_alert"
    assert allowed.target_button == "Eliminar"
    assert allowed.requires_user_confirmation is False


def test_system_alert_intents_confirm_dismiss_retry() -> None:
    handler = SystemDialogHandler()
    dialog = SystemDialogInfo(
        dialog_id="dlg-alert-1",
        title="Error de conexión",
        window_class="#32770",
        text_body="No se pudo conectar al servidor.",
        buttons=("Reintentar", "Aceptar", "Cancelar"),
    )

    plan_confirm = handler.plan_action(dialog, intent="confirm")
    assert plan_confirm.action == "confirm_alert"
    assert plan_confirm.target_button == "Aceptar"
    assert plan_confirm.keyboard_fallback == ("enter",)

    plan_dismiss = handler.plan_action(dialog, intent="dismiss")
    assert plan_dismiss.action == "dismiss_alert"
    assert plan_dismiss.target_button == "Cancelar"
    assert plan_dismiss.keyboard_fallback == ("escape",)

    plan_retry = handler.plan_action(dialog, intent="retry")
    assert plan_retry.action == "retry_alert"
    assert plan_retry.target_button == "Reintentar"
    assert plan_retry.keyboard_fallback == ("enter",)


def test_permission_prompt_allow_and_deny() -> None:
    handler = SystemDialogHandler()
    dialog = SystemDialogInfo(
        dialog_id="dlg-perm-1",
        title="Permiso de micrófono",
        text_body="¿Permitir acceso al micrófono para esta aplicación?",
        buttons=("Permitir", "Denegar"),
    )

    allow_plan = handler.plan_action(dialog, intent="confirm")
    assert allow_plan.dialog_kind == "permission_prompt"
    assert allow_plan.action == "grant_permission"
    assert allow_plan.target_button == "Permitir"

    deny_plan = handler.plan_action(dialog, intent="dismiss")
    assert deny_plan.dialog_kind == "permission_prompt"
    assert deny_plan.action == "deny_permission"
    assert deny_plan.target_button == "Denegar"


def test_system_settings_focus_and_apply() -> None:
    handler = SystemDialogHandler()
    dialog = SystemDialogInfo(
        dialog_id="dlg-cfg-1",
        title="Configuración",
        process_name="SystemSettings.exe",
        buttons=("Aplicar", "Cancelar"),
    )

    plan = handler.plan_action(dialog, intent="confirm")
    assert plan.dialog_kind == "system_settings"
    assert plan.action == "focus_and_apply"
    assert plan.target_button == "Aplicar"

    clicked: list[str] = []
    result = handler.execute_plan(
        plan,
        click_button_fn=lambda btn: clicked.append(btn) or True,
    )
    assert result.handled is True
    assert clicked == ["Aplicar"]
