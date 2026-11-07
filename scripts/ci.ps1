# Local CI wrapper for Windows. Usage: .\scripts\ci.ps1 [-Fix] [-NoTests] [-Cov]
[CmdletBinding()]
param([switch]$Fix, [switch]$NoTests, [switch]$Cov)
$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
$python = Join-Path $root '.venv\Scripts\python.exe'
if (-not (Test-Path $python)) { $python = 'python' }
$ciArgs = @()
if ($Fix) { $ciArgs += '--fix' }
if ($NoTests) { $ciArgs += '--no-tests' }
if ($Cov) { $ciArgs += '--cov' }
& $python (Join-Path $root 'scripts\ci.py') @ciArgs
exit $LASTEXITCODE
