param([switch]$Compact, [switch]$Cli, [switch]$Offline)
$ErrorActionPreference = "Stop"
Set-Location (Split-Path -Parent $PSScriptRoot)
$argsList = @("main.py")
if ($Compact) { $argsList += "--compact" }
if ($Cli) { $argsList += "--cli" }
if ($Offline) { $argsList += "--offline" }
python @argsList
exit $LASTEXITCODE
