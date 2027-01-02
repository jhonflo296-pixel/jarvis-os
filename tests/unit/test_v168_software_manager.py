from __future__ import annotations

import hashlib
import json
import os
import subprocess
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from jarvis.core.contracts import RiskLevel
from jarvis.security.sandbox import PathSandbox, SandboxViolation
from jarvis.tools.registry import InMemoryToolRegistry
from jarvis.tools.software_manager import register_software_manager_tools


def _make_registry(sandbox: PathSandbox | None = None) -> InMemoryToolRegistry:
    registry = InMemoryToolRegistry()
    register_software_manager_tools(registry, sandbox=sandbox)
    return registry


def test_tool_specs_and_risk_levels() -> None:
    reg = _make_registry()
    search = reg.get("search_software_package")
    verify = reg.get("verify_installer_signature")
    install = reg.get("install_software_package")

    assert search is not None
    assert search.spec.risk_level == RiskLevel.R0
    assert search.untrusted_output is True

    assert verify is not None
    assert verify.spec.risk_level == RiskLevel.R0

    assert install is not None
    assert install.spec.risk_level == RiskLevel.R2
    assert install.spec.reversible is False


def test_search_software_package_parses_english_table(monkeypatch: pytest.MonkeyPatch) -> None:
    sample_stdout = (
        "   -\r   \\\r   |\r"
        "Name                       Id                          Version    Match            Source\n"
        "-----------------------------------------------------------------------------------------\n"
        "Python 3.12                Python.Python.3.12          3.12.7     Command: python  winget\n"
        "Visual Studio Code         Microsoft.VisualStudioCode  1.95.0                      winget\n"
        "7-Zip 24.08 (x64)          7zip.7zip                   24.08      Moniker: 7zip    winget\n"
    )
    mock_run = MagicMock(
        return_value=subprocess.CompletedProcess(
            args=["winget", "search"],
            returncode=0,
            stdout=sample_stdout,
            stderr="",
        )
    )
    monkeypatch.setattr("jarvis.tools.software_manager.shutil.which", lambda name: "C:\\winget.exe")
    monkeypatch.setattr("jarvis.tools.software_manager.subprocess.run", mock_run)

    reg = _make_registry()
    tool = reg.get("search_software_package")
    assert tool is not None

    out = tool.handler({"query": "python 3.12", "limit": 5})
    assert out["ok"] is True
    assert out["status"] == "ok"
    assert out["count"] == 3
    assert out["results"][0] == {
        "name": "Python 3.12",
        "id": "Python.Python.3.12",
        "version": "3.12.7",
        "source": "winget",
    }
    assert out["results"][1] == {
        "name": "Visual Studio Code",
        "id": "Microsoft.VisualStudioCode",
        "version": "1.95.0",
        "source": "winget",
    }
    assert out["results"][2]["id"] == "7zip.7zip"

    # Verify safe subprocess invocation
    call_args, call_kwargs = mock_run.call_args
    assert isinstance(call_args[0], list)
    assert call_args[0] == ["C:\\winget.exe", "search", "--query", "python 3.12", "--count", "5"]
    assert call_kwargs["shell"] is False
    assert call_kwargs["timeout"] == 15.0

    assert tool.verifier is not None
    assert tool.verifier({"query": "python 3.12"}, out).verified is True


def test_search_software_package_parses_spanish_table_and_source_default(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sample_stdout = (
        "Nombre                     Id                          Versión    Coincidencia\n"
        "-------------------------------------------------------------------------------\n"
        "Git                        Git.Git                     2.47.0.2   Moniker: git\n"
    )
    mock_run = MagicMock(
        return_value=subprocess.CompletedProcess(
            args=["winget", "search"],
            returncode=0,
            stdout=sample_stdout,
            stderr="",
        )
    )
    monkeypatch.setattr("jarvis.tools.software_manager.shutil.which", lambda name: "winget")
    monkeypatch.setattr("jarvis.tools.software_manager.subprocess.run", mock_run)

    reg = _make_registry()
    tool = reg.get("search_software_package")
    assert tool is not None

    out = tool.handler({"query": "git", "source": "winget"})
    assert out["ok"] is True
    assert out["results"] == [
        {"name": "Git", "id": "Git.Git", "version": "2.47.0.2", "source": "winget"}
    ]
    assert "--source" in mock_run.call_args[0][0]
    assert "winget" in mock_run.call_args[0][0]


def test_search_software_package_winget_unavailable(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("jarvis.tools.software_manager.shutil.which", lambda name: None)
    reg = _make_registry()
    tool = reg.get("search_software_package")
    assert tool is not None

    out = tool.handler({"query": "git"})
    assert out["ok"] is False
    assert out["status"] == "winget_unavailable"
    assert out["results"] == []
    assert out["count"] == 0


def test_search_software_package_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("jarvis.tools.software_manager.shutil.which", lambda name: "winget")
    monkeypatch.setattr(
        "jarvis.tools.software_manager.subprocess.run",
        MagicMock(side_effect=subprocess.TimeoutExpired(cmd=["winget"], timeout=15.0, output="", stderr="")),
    )
    reg = _make_registry()
    tool = reg.get("search_software_package")
    assert tool is not None

    out = tool.handler({"query": "git"})
    assert out["ok"] is False
    assert out["status"] == "timeout"
    assert out["results"] == []


@pytest.mark.parametrize(
    "bad_query",
    [
        "",
        "   ",
        "--source evil",
        "-e",
        "git; whoami",
        "git && calc",
        "git | more",
        "git$(id)",
        "git\n--id foo",
        "a" * 101,
        123,
    ],
)
def test_search_software_package_rejects_bad_queries(bad_query: object) -> None:
    reg = _make_registry()
    tool = reg.get("search_software_package")
    assert tool is not None
    with pytest.raises(ValueError):
        tool.handler({"query": bad_query})


@pytest.mark.parametrize(
    "bad_source",
    ["custom", "http://evil.example", "winget; calc", "chocolatey", "scoop", 99],
)
def test_disallowed_source_rejected_in_search_and_install(bad_source: object) -> None:
    reg = _make_registry()
    search = reg.get("search_software_package")
    install = reg.get("install_software_package")
    assert search is not None and install is not None

    with pytest.raises(ValueError):
        search.handler({"query": "git", "source": bad_source})

    with pytest.raises(ValueError):
        install.handler({"package_id": "Git.Git", "source": bad_source})


@pytest.mark.parametrize(
    "bad_id",
    [
        "",
        "a",
        "-Git.Git",
        ".hidden.pkg",
        "Git Git",
        "Git.Git;calc",
        "Git.Git\n--override",
        "pkg/sub",
        "A" * 122,
        None,
    ],
)
def test_install_software_package_rejects_bad_id(bad_id: object) -> None:
    reg = _make_registry()
    tool = reg.get("install_software_package")
    assert tool is not None
    with pytest.raises(ValueError):
        tool.handler({"package_id": bad_id})


def test_install_software_package_defaults_to_dry_run(monkeypatch: pytest.MonkeyPatch) -> None:
    mock_run = MagicMock()
    monkeypatch.setattr("jarvis.tools.software_manager.subprocess.run", mock_run)

    reg = _make_registry()
    tool = reg.get("install_software_package")
    assert tool is not None

    out = tool.handler({"package_id": "Git.Git"})
    assert out["ok"] is True
    assert out["status"] == "dry_run"
    assert out["dry_run"] is True
    assert out["executed"] is False
    assert out["source"] == "winget"
    assert out["command"] == [
        "winget",
        "install",
        "--id",
        "Git.Git",
        "--exact",
        "--source",
        "winget",
        "--accept-package-agreements",
        "--silent",
    ]
    assert "--accept-source-agreements" not in out["command"]
    assert mock_run.called is False

    assert tool.verifier is not None
    assert tool.verifier({"package_id": "Git.Git"}, out).verified is True


def test_install_software_package_rejects_non_bool_dry_run(monkeypatch: pytest.MonkeyPatch) -> None:
    mock_run = MagicMock()
    monkeypatch.setattr("jarvis.tools.software_manager.subprocess.run", mock_run)

    reg = _make_registry()
    tool = reg.get("install_software_package")
    assert tool is not None

    with pytest.raises(ValueError):
        tool.handler({"package_id": "Git.Git", "dry_run": "false"})
    assert mock_run.called is False


def test_install_software_package_executes_when_dry_run_false(monkeypatch: pytest.MonkeyPatch) -> None:
    mock_run = MagicMock(
        return_value=subprocess.CompletedProcess(
            args=["winget", "install"],
            returncode=0,
            stdout="Successfully installed Git.Git",
            stderr="",
        )
    )
    monkeypatch.setattr("jarvis.tools.software_manager.shutil.which", lambda name: "C:\\winget.exe")
    monkeypatch.setattr("jarvis.tools.software_manager.subprocess.run", mock_run)

    reg = _make_registry()
    tool = reg.get("install_software_package")
    assert tool is not None

    out = tool.handler({"package_id": "Git.Git", "source": "msstore", "dry_run": False})
    assert out["ok"] is True
    assert out["status"] == "installed"
    assert out["executed"] is True
    assert out["dry_run"] is False
    assert out["returncode"] == 0
    assert "Successfully installed" in out["stdout_excerpt"]

    call_args, call_kwargs = mock_run.call_args
    assert call_args[0] == [
        "C:\\winget.exe",
        "install",
        "--id",
        "Git.Git",
        "--exact",
        "--source",
        "msstore",
        "--accept-package-agreements",
        "--silent",
    ]
    assert "--accept-source-agreements" not in call_args[0]
    assert call_kwargs["shell"] is False

    assert tool.verifier is not None
    assert tool.verifier({"package_id": "Git.Git", "dry_run": False}, out).verified is True


def test_install_software_package_reports_nonzero_exit(monkeypatch: pytest.MonkeyPatch) -> None:
    mock_run = MagicMock(
        return_value=subprocess.CompletedProcess(
            args=["winget", "install"],
            returncode=1603,
            stdout="",
            stderr="Installer failed with fatal error",
        )
    )
    monkeypatch.setattr("jarvis.tools.software_manager.shutil.which", lambda name: "winget")
    monkeypatch.setattr("jarvis.tools.software_manager.subprocess.run", mock_run)

    reg = _make_registry()
    tool = reg.get("install_software_package")
    assert tool is not None

    out = tool.handler({"package_id": "Vendor.App", "dry_run": False})
    assert out["ok"] is False
    assert out["status"] == "install_failed"
    assert out["returncode"] == 1603
    assert "fatal error" in out["stderr_excerpt"]

    assert tool.verifier is not None
    assert tool.verifier({"package_id": "Vendor.App", "dry_run": False}, out).verified is False


def test_install_software_package_winget_unavailable(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("jarvis.tools.software_manager.shutil.which", lambda name: None)
    reg = _make_registry()
    tool = reg.get("install_software_package")
    assert tool is not None

    out = tool.handler({"package_id": "Git.Git", "dry_run": False})
    assert out["ok"] is False
    assert out["status"] == "winget_unavailable"
    assert out["executed"] is False


def test_verify_installer_signature_valid_and_hash_match(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    installer = tmp_path / "setup.exe"
    payload = b"MZ-signed-installer-bytes"
    installer.write_bytes(payload)
    expected = hashlib.sha256(payload).hexdigest()

    ps_json = json.dumps(
        {
            "Status": "Valid",
            "StatusMessage": "Signature verified.",
            "SignerSubject": "CN=Example Corp, O=Example Corp, C=US",
            "SignerThumbprint": "AABBCCDDEEFF",
        }
    )
    mock_run = MagicMock(
        return_value=subprocess.CompletedProcess(
            args=["powershell"],
            returncode=0,
            stdout=ps_json,
            stderr="",
        )
    )
    monkeypatch.setattr(os, "name", "nt")
    monkeypatch.setattr("jarvis.tools.software_manager.subprocess.run", mock_run)

    reg = _make_registry(sandbox=PathSandbox([tmp_path]))
    tool = reg.get("verify_installer_signature")
    assert tool is not None

    out = tool.handler({"path": str(installer), "expected_sha256": f"SHA256:{expected.upper()}"})
    assert out["sha256"] == expected
    assert out["sha256_match"] is True
    assert out["signature_status"] == "Valid"
    assert out["signer_subject"] == "CN=Example Corp, O=Example Corp, C=US"
    assert out["authenticode_available"] is True
    assert out["signature_valid"] is True
    assert out["valid"] is True

    # Ensure path passed via env var, not interpolated into PowerShell script
    call_args, call_kwargs = mock_run.call_args
    assert "-NoProfile" in call_args[0]
    assert call_kwargs["shell"] is False
    assert call_kwargs["env"]["JARVIS_INSTALLER_PATH"] == str(installer.resolve())
    assert str(installer.name) not in " ".join(call_args[0])

    assert tool.verifier is not None
    assert tool.verifier({"path": str(installer)}, out).verified is True


def test_verify_installer_signature_invalid_signature(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    installer = tmp_path / "unsigned.exe"
    installer.write_bytes(b"unsigned-binary")

    ps_json = json.dumps(
        {
            "Status": "NotSigned",
            "StatusMessage": "The file is not digitally signed.",
            "SignerSubject": "",
            "SignerThumbprint": "",
        }
    )
    monkeypatch.setattr(os, "name", "nt")
    monkeypatch.setattr(
        "jarvis.tools.software_manager.subprocess.run",
        MagicMock(
            return_value=subprocess.CompletedProcess(
                args=["powershell"],
                returncode=0,
                stdout=ps_json,
                stderr="",
            )
        ),
    )

    reg = _make_registry()
    tool = reg.get("verify_installer_signature")
    assert tool is not None

    out = tool.handler({"path": str(installer)})
    assert out["signature_status"] == "NotSigned"
    assert out["signer_subject"] == ""
    assert out["signature_valid"] is False
    assert out["sha256_match"] is None
    assert out["valid"] is False


def test_verify_installer_signature_hash_mismatch_invalidates_valid_sig(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    installer = tmp_path / "tampered.exe"
    installer.write_bytes(b"actual-content")
    wrong_hash = "0" * 64

    ps_json = json.dumps(
        {
            "Status": "Valid",
            "StatusMessage": "Signature verified.",
            "SignerSubject": "CN=Example Corp",
            "SignerThumbprint": "1234",
        }
    )
    monkeypatch.setattr(os, "name", "nt")
    monkeypatch.setattr(
        "jarvis.tools.software_manager.subprocess.run",
        MagicMock(
            return_value=subprocess.CompletedProcess(
                args=["powershell"],
                returncode=0,
                stdout=ps_json,
                stderr="",
            )
        ),
    )

    reg = _make_registry()
    tool = reg.get("verify_installer_signature")
    assert tool is not None

    out = tool.handler({"path": str(installer), "expected_sha256": wrong_hash})
    assert out["signature_status"] == "Valid"
    assert out["signature_valid"] is True
    assert out["sha256_match"] is False
    assert out["valid"] is False


def test_verify_installer_signature_blocks_sandbox_escape(tmp_path: Path) -> None:
    allowed = tmp_path / "allowed"
    outside = tmp_path / "outside"
    allowed.mkdir()
    outside.mkdir()
    evil_file = outside / "evil.exe"
    evil_file.write_bytes(b"bad")

    reg = _make_registry(sandbox=PathSandbox([allowed]))
    tool = reg.get("verify_installer_signature")
    assert tool is not None

    with pytest.raises(SandboxViolation):
        tool.handler({"path": str(evil_file)})


def test_verify_installer_signature_non_windows_fallback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    installer = tmp_path / "app.exe"
    payload = b"portable-bytes"
    installer.write_bytes(payload)
    expected = hashlib.sha256(payload).hexdigest()

    monkeypatch.setattr(os, "name", "posix")
    mock_run = MagicMock()
    monkeypatch.setattr("jarvis.tools.software_manager.subprocess.run", mock_run)

    reg = _make_registry()
    tool = reg.get("verify_installer_signature")
    assert tool is not None

    out = tool.handler({"path": str(installer), "expected_sha256": expected})
    assert out["sha256"] == expected
    assert out["sha256_match"] is True
    assert out["authenticode_available"] is False
    assert out["signature_status"] == "unsupported_platform"
    assert out["valid"] is False
    assert mock_run.called is False


def test_verify_installer_signature_rejects_bad_expected_sha256(tmp_path: Path) -> None:
    installer = tmp_path / "app.exe"
    installer.write_bytes(b"data")

    reg = _make_registry()
    tool = reg.get("verify_installer_signature")
    assert tool is not None

    with pytest.raises(ValueError):
        tool.handler({"path": str(installer), "expected_sha256": "not-a-sha256"})
