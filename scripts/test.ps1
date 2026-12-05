$ErrorActionPreference = "Stop"
Set-Location (Split-Path -Parent $PSScriptRoot)
python -m ruff check src tests main.py
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
python -m pytest --cov=src/jarvis --cov-report=term-missing -v
exit $LASTEXITCODE
