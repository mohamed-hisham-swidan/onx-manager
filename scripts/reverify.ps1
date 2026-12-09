#Requires -Version 5.1
$ErrorActionPreference = "Stop"
python (Join-Path $PSScriptRoot "repo-checks.py") reverify
exit $LASTEXITCODE
