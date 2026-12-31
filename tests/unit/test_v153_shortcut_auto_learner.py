"""Pruebas unitarias para v153: Autoaprendizaje de atajos comunes."""

from __future__ import annotations

from pathlib import Path

from jarvis.core.shortcut_learner import (
    ShortcutAutoLearner,
    normalize_app_key,
    normalize_hotkey,
    normalize_intent_key,
)
from jarvis.tools.visual_agent import build_shortcut_suggestion_hint


def test_normalizers_clean_app_intent_and_hotkey() -> None:
    assert normalize_app_key("YouTube - Google Chrome", "chrome.exe") == "youtube"
    assert normalize_app_key("Visual Studio Code", "Code.exe") == "vscode"
    assert normalize_app_key("Documento.docx - Microsoft Word") == "word"
    assert normalize_app_key("Ventana genérica") == "global"
    assert normalize_intent_key("¡Guarda este archivo por favor ahora mismo!") == "guarda este archivo"
    assert normalize_hotkey("Shift + Ctrl + P") == "ctrl+shift+p"
    assert normalize_hotkey("Alt+Delete") == "alt+del"


def test_default_common_shortcuts_by_app_and_global() -> None:
    learner = ShortcutAutoLearner()

    s_save = learner.suggest(goal="Guarda el archivo", window_title="Documento - Word")
    assert s_save is not None
    assert s_save.hotkey == "ctrl+s"
    assert s_save.source == "default"

    s_tab = learner.suggest(goal="Abre una nueva pestaña", window_title="Google Chrome")
    assert s_tab is not None
    assert s_tab.hotkey == "ctrl+t"
    assert s_tab.app_key == "chrome"

    s_yt = learner.suggest(goal="Pon pantalla completa", window_title="Concierto - YouTube - Chrome")
    assert s_yt is not None
    assert s_yt.hotkey == "f"
    assert s_yt.app_key == "youtube"

    s_vs = learner.suggest(goal="Abre la paleta de comandos", window_title="app.py - Visual Studio Code")
    assert s_vs is not None
    assert s_vs.hotkey == "ctrl+shift+p"
    assert s_vs.app_key == "vscode"


def test_persistent_auto_learning_overrides_default(tmp_path: Path) -> None:
    db_path = tmp_path / "learned_shortcuts.json"
    learner = ShortcutAutoLearner(storage_path=db_path)

    assert learner.record_outcome(app_key="capcut", intent="dividir clip", hotkey="Ctrl+B", succeeded=True) is True
    assert learner.record_outcome(app_key="capcut", intent="dividir clip", hotkey="ctrl+b", succeeded=True) is True
    assert learner.record_outcome(app_key="capcut", intent="dividir clip", hotkey="ctrl+b", succeeded=True) is True

    reloaded = ShortcutAutoLearner(storage_path=db_path)
    sugg = reloaded.suggest(goal="dividir clip", window_title="CapCut")
    assert sugg is not None
    assert sugg.hotkey == "ctrl+b"
    assert sugg.source == "learned"
    assert sugg.success_count == 3
    assert sugg.confidence >= 0.80

    top = reloaded.top_shortcuts(app_key="capcut", limit=5)
    assert len(top) == 1
    assert top[0]["hotkey"] == "ctrl+b"
    assert top[0]["success_count"] == 3


def test_repeated_failures_demote_learned_shortcut(tmp_path: Path) -> None:
    db_path = tmp_path / "learned_shortcuts.json"
    learner = ShortcutAutoLearner(storage_path=db_path)

    assert learner.record_outcome(app_key="customapp", intent="exportar pdf", hotkey="ctrl+e", succeeded=True) is True
    assert learner.record_outcome(app_key="customapp", intent="exportar pdf", hotkey="ctrl+e", succeeded=False) is True
    assert learner.record_outcome(app_key="customapp", intent="exportar pdf", hotkey="ctrl+e", succeeded=False) is True

    sugg = learner.suggest(goal="exportar pdf", target_app="customapp")
    assert sugg is None
    assert learner.top_shortcuts(app_key="customapp") == []


def test_blocked_dangerous_hotkeys_are_never_learned_or_suggested(tmp_path: Path) -> None:
    db_path = tmp_path / "learned_shortcuts.json"
    learner = ShortcutAutoLearner(storage_path=db_path)

    for combo in ("alt+f4", "Shift+Del", "win+l", "ctrl+alt+del", "CTRL+ALT+DELETE"):
        assert learner.record_outcome(app_key="chrome", intent="cerrar todo", hotkey=combo, succeeded=True) is False

    assert learner.top_shortcuts() == []
    assert not db_path.exists()


def test_build_shortcut_suggestion_hint_helper() -> None:
    learner = ShortcutAutoLearner()
    hint = build_shortcut_suggestion_hint(
        learner,
        goal="Abre una nueva pestaña por favor",
        window_title="Google Chrome",
    )
    assert "ctrl+t" in hint

    empty_hint = build_shortcut_suggestion_hint(
        learner,
        goal="Haz una voltereta imaginaria",
        window_title="Ventana desconocida",
    )
    assert empty_hint == ""
