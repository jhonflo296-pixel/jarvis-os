from __future__ import annotations

import json
import socket
from pathlib import Path

import pytest

from jarvis.core.contracts import DataSensitivity
from jarvis.core.instance import (
    instance_mutex_name,
    instance_pid_path,
    resolve_api_port,
    startup_shortcut_name,
)
from jarvis.core.router import ModelRouter
from jarvis.providers.llm import OpenAICompatibleProvider


def test_checkout_scoped_instance_artifacts(tmp_path: Path) -> None:
    original, lab = tmp_path / "original", tmp_path / "lab"
    assert instance_mutex_name(original) != instance_mutex_name(lab)
    assert instance_pid_path(original) != instance_pid_path(lab)
    assert startup_shortcut_name(original) != startup_shortcut_name(lab)
    assert instance_mutex_name(lab).startswith("Local\\NOVA_")


def test_port_is_configured_and_validated(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = tmp_path / "configs"
    cfg.mkdir()
    (cfg / "defaults.json").write_text(json.dumps({"api_port": 8876}), encoding="utf-8")
    monkeypatch.delenv("JARVIS_API_PORT", raising=False)
    assert resolve_api_port(tmp_path) == 8876
    monkeypatch.setenv("JARVIS_API_PORT", "8877")
    assert resolve_api_port(tmp_path) == 8877
    monkeypatch.setenv("JARVIS_API_PORT", "70000")
    with pytest.raises(ValueError):
        resolve_api_port(tmp_path)


def test_occupied_port_refuses_start_even_with_restart(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import main

    monkeypatch.delenv("QT_QPA_PLATFORM", raising=False)
    monkeypatch.setattr(main, "REPO_ROOT", tmp_path)
    with socket.socket() as owner:
        owner.bind(("127.0.0.1", 0))
        owner.listen()
        port = owner.getsockname()[1]
        assert not main._enforce_single_gui_instance(force_restart=True, port=port)
        assert owner.getsockname()[1] == port
    assert not instance_pid_path(tmp_path).exists()


class Stub:
    def __init__(self, kind: str) -> None:
        self.kind = kind
        self.probes = 0

    def is_available(self) -> bool:
        self.probes += 1
        return True


class OverBudget:
    def is_budget_exceeded(self) -> bool:
        return True


def test_private_and_budget_block_any_nonlocal_adapter_before_probe() -> None:
    hybrid, local = Stub("hybrid"), Stub("local")
    router = ModelRouter({"hybrid": hybrid, "local": local}, priority=["hybrid", "local"], allow_cloud_for_private=False)
    assert router._eligible_candidates(DataSensitivity.PRIVATE) == ["local"]
    assert hybrid.probes == 0
    router.governor = OverBudget()
    assert router._eligible_candidates(DataSensitivity.PUBLIC) == ["local"]
    router.offline_only = True
    assert router._eligible_candidates(DataSensitivity.WORKSPACE) == ["local"]
    assert hybrid.probes == 0


class EmptySecrets:
    def get_secret(self, name: str) -> None:
        return None


def test_openai_compatible_is_local_only_for_exact_loopback() -> None:
    for base in ("http://127.0.0.1:11434/v1", "http://localhost:11434/v1", "http://[::1]:11434/v1"):
        assert OpenAICompatibleProvider(secrets=EmptySecrets(), api_base=base).kind == "local"
    for base in ("https://api.example.com/v1", "https://localhost.example.com/v1"):
        assert OpenAICompatibleProvider(secrets=EmptySecrets(), api_base=base).kind == "cloud"
