"""Pruebas unitarias para v152: Cableado en vivo de resiliencia visual y diálogos del SO."""

from __future__ import annotations

from jarvis.tools.visual_agent import (
    _refine_coords_with_uia,
    assess_active_system_dialog,
)


def test_refine_coords_recovers_renamed_and_moved_button_via_resilience() -> None:
    for renamed_label in ("Publicar", "Send"):
        controls = [
            {
                "name": renamed_label,
                "role": "Button",
                "x_norm": 860,
                "y_norm": 820,
                "w_norm": 90,
                "h_norm": 36,
                "enabled": True,
                "visible": True,
            },
            {
                "name": "Borrador",
                "role": "Button",
                "x_norm": 140,
                "y_norm": 160,
                "w_norm": 90,
                "h_norm": 36,
                "enabled": True,
                "visible": True,
            },
        ]
        # Far from original coordinates (120, 140) -> distance > 250
        res = _refine_coords_with_uia(
            120,
            140,
            "Enviar",
            controls,
            preferred_roles=frozenset({"Button"}),
        )
        assert res["snapped"] is True
        assert res["text_matched"] is True
        assert res["matched_name"] == renamed_label
        assert res["x_norm"] == 860
        assert res["y_norm"] == 820
        assert res["distance"] > 250.0
        assert res["resilience_strategy"] == "synonym_role"
        assert res["drift_recovered"] is True


def test_refine_coords_does_not_blind_snap_on_ambiguous_synonyms() -> None:
    controls = [
        {"name": "Send", "role": "Button", "x_norm": 700, "y_norm": 800, "w_norm": 80, "h_norm": 32},
        {"name": "Submit", "role": "Button", "x_norm": 840, "y_norm": 800, "w_norm": 80, "h_norm": 32},
    ]
    res = _refine_coords_with_uia(
        100,
        100,
        "Enviar",
        controls,
        preferred_roles=frozenset({"Button"}),
    )
    assert res["snapped"] is False
    assert res["text_matched"] is False


def test_refine_coords_ignores_disabled_control_and_picks_active_synonym() -> None:
    controls = [
        {
            "name": "Send",
            "role": "Button",
            "x_norm": 620,
            "y_norm": 780,
            "w_norm": 80,
            "h_norm": 32,
            "enabled": False,
        },
        {
            "name": "Publicar",
            "role": "Button",
            "x_norm": 800,
            "y_norm": 780,
            "w_norm": 92,
            "h_norm": 32,
            "enabled": True,
        },
    ]
    res = _refine_coords_with_uia(
        100,
        120,
        "Enviar",
        controls,
        preferred_roles=frozenset({"Button"}),
    )
    assert res["snapped"] is True
    assert res["matched_name"] == "Publicar"
    assert res["x_norm"] == 800
    assert res["drift_recovered"] is True


def test_assess_active_system_dialog_uac_must_pause() -> None:
    res = assess_active_system_dialog(
        "Control de cuentas de usuario",
        process_name="consent.exe",
        uia_controls=[{"name": "Sí", "role": "Button"}, {"name": "No", "role": "Button"}],
        screen_text="¿Deseas permitir que esta aplicación haga cambios?",
    )
    assert res["detected"] is True
    assert res["dialog_kind"] == "uac_elevation"
    assert res["must_pause"] is True
    assert res["requires_elevation"] is True
    assert "UAC" in res["hint_es"]


def test_assess_active_system_dialog_file_picker_and_destructive_alert() -> None:
    fp = assess_active_system_dialog(
        "Abrir",
        uia_controls=[{"name": "Abrir", "role": "Button"}, {"name": "Cancelar", "role": "Button"}],
    )
    assert fp["detected"] is True
    assert fp["dialog_kind"] == "file_picker"
    assert fp["must_pause"] is False
    assert "file_picker" in fp["hint_es"]

    dest = assess_active_system_dialog(
        "Confirmar eliminación",
        uia_controls=[{"name": "Eliminar", "role": "Button"}, {"name": "Cancelar", "role": "Button"}],
        screen_text="¿Eliminar permanentemente este archivo?",
    )
    assert dest["detected"] is True
    assert dest["dialog_kind"] == "system_alert"
    assert dest["destructive_pause"] is True
    assert "awaiting_user_input" in dest["hint_es"]


def test_assess_active_system_dialog_ignores_normal_browser_window() -> None:
    res = assess_active_system_dialog(
        "YouTube - Google Chrome",
        process_name="chrome.exe",
        uia_controls=[{"name": "Suscribirse", "role": "Button"}, {"name": "Cancelar", "role": "Button"}],
        screen_text="Reproduciendo música en YouTube",
    )
    assert res["detected"] is False
    assert res["must_pause"] is False
