#Requires -Version 5.1
# Windows counterpart to scripts/reverify: six repository checks, backend pytest,
# and frontend typecheck, lint, test, and build. Stop at the first failing step.

$ErrorActionPreference = "Stop"
$repoRoot = Split-Path -Parent $PSScriptRoot

function Step($name, $scriptBlock) {
    Write-Host "==> $name" -ForegroundColor Cyan
    & $scriptBlock
    if ($LASTEXITCODE -ne 0) {
        Write-Host "FAILED: $name" -ForegroundColor Red
        exit $LASTEXITCODE
    }
}

Set-Location (Join-Path $repoRoot "backend")

Step "check-version-propagation" { python ../scripts/check-version-propagation }
Step "check-db-revision"         { python ../scripts/check-db-revision }
Step "check-ruff-baseline"       { python ../scripts/check-ruff-baseline }
Step "check-route-contract"      { python ../scripts/check-route-contract }

Set-Location $repoRoot
Step "check-ps1-bom" { python scripts/check-ps1-bom }
Step "check-stray-db" { python scripts/check-stray-db }

Set-Location (Join-Path $repoRoot "backend")
Step "backend pytest (full suite)" { python -m pytest }

Set-Location (Join-Path $repoRoot "frontend")
Step "frontend typecheck" { npm run typecheck }
Step "frontend lint"      { npm run lint }
Step "frontend test"      { npm run test }
Step "frontend build"     { npm run build }

Set-Location $repoRoot
Write-Host "All checks passed." -ForegroundColor Green
