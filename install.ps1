#Requires -Version 5.1
<#
.SYNOPSIS
    ONX Manager — Windows Installer (Local Desktop Mode by default)
.DESCRIPTION
    Installs an isolated Python 3.12 runtime via uv, installs ONX Manager backend
    dependencies, builds the static SPA bundle with system Node/npm or an isolated
    portable Node.js 22 LTS runtime, runs Alembic migrations, creates an `onx` CLI
    shim, and installs Desktop & Start Menu shortcuts.
#>
[CmdletBinding()]
param(
    [ValidateSet('local', 'vps')]
    [string]$Mode = 'local',
    [string]$InstallDir = '',
    [ValidateRange(1024, 65535)]
    [int]$Port = 8000,
    [switch]$Yes,
    [switch]$DryRun,
    [switch]$Uninstall,
    [switch]$VerboseOutput,
    [switch]$RebuildUI,
    [switch]$InstallDocker
)

$ErrorActionPreference = 'Stop'
# Windows PowerShell 5.1 throttles every progress update on downloads/extractions,
# which can stall portable Node.js provisioning for many minutes. Disable it.
$ProgressPreference = 'SilentlyContinue'
[Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12
$PythonExactProbe = 'import sys; sys.exit(0 if sys.version_info[:2] == (3,12) else 1)'
$RepoUrl = if ($env:ONX_REPO_URL) { $env:ONX_REPO_URL } else { 'https://github.com/mohamed-hisham-swidan/onx-manager.git' }

function Write-Step([string]$Msg) {
    Write-Host "  [+] $Msg" -ForegroundColor Cyan
}

function Write-Ok([string]$Msg) {
    Write-Host "  [OK] $Msg" -ForegroundColor Green
}

function Write-WarnLine([string]$Msg) {
    Write-Host "  [!] $Msg" -ForegroundColor Yellow
}

function Get-RemoteFile([string]$Url, [string]$Dest) {
    # curl.exe is bundled with Windows 10 1803+ and is dramatically faster than
    # Invoke-WebRequest in Windows PowerShell 5.1.
    if (Get-Command curl.exe -ErrorAction SilentlyContinue) {
        & curl.exe -fsSL --retry 2 --connect-timeout 20 -o $Dest $Url
        if ($LASTEXITCODE -eq 0 -and (Test-Path $Dest) -and ((Get-Item -LiteralPath $Dest).Length -gt 0)) {
            return $true
        }
        if (Test-Path $Dest) { Remove-Item -LiteralPath $Dest -Force -ErrorAction SilentlyContinue }
    }
    try {
        [Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12
        Invoke-WebRequest -Uri $Url -OutFile $Dest -UseBasicParsing
        if ((Test-Path $Dest) -and ((Get-Item -LiteralPath $Dest).Length -gt 0)) { return $true }
    } catch {
        try {
            (New-Object System.Net.WebClient).DownloadFile($Url, $Dest)
            if ((Test-Path $Dest) -and ((Get-Item -LiteralPath $Dest).Length -gt 0)) { return $true }
        } catch {
            return $false
        }
    }
    return $false
}

function Wait-ForDockerEngine([int]$TimeoutSeconds = 45) {
    $deadline = (Get-Date).AddSeconds($TimeoutSeconds)
    while ((Get-Date) -lt $deadline) {
        & docker info *> $null
        if ($LASTEXITCODE -eq 0) { return $true }
        Start-Sleep -Seconds 3
    }
    return $false
}

function Test-DockerDesktopPrerequisites {
    $osBuild = [System.Environment]::OSVersion.Version.Build
    if ($osBuild -lt 19044) {
        Write-WarnLine "Windows build $osBuild is too old for Docker Desktop (requires Windows 10 build 19044 or newer)."
        Write-WarnLine "Update Windows, reboot, then re-run install.ps1 to finish Docker Desktop setup."
        return $false
    }

    $wslReady = $false
    if (Get-Command wsl.exe -ErrorAction SilentlyContinue) {
        & wsl.exe --status *> $null
        if ($LASTEXITCODE -eq 0) { $wslReady = $true }
    }
    if (-not $wslReady) {
        Write-WarnLine "WSL2 is not enabled on this Windows machine (required by Docker Desktop)."
        Write-WarnLine "Open PowerShell as Administrator, run: wsl --install"
        Write-WarnLine "Reboot Windows, then re-run install.ps1 to finish Docker Desktop setup."
        if ([Environment]::UserInteractive -and -not [Console]::IsInputRedirected) {
            $answer = Read-Host "Continue installing Docker Desktop anyway? [y/N]"
            if ($answer -match '^(y|yes)$') { return $true }
        }
        Write-WarnLine "Skipping Docker Desktop installation until WSL2 is enabled."
        return $false
    }

    return $true
}

function Install-DockerDesktop {
    if (-not (Test-DockerDesktopPrerequisites)) { return $false }

    $installer = Join-Path $env:TEMP 'DockerDesktopInstaller.exe'
    $code = $null
    try {
        Write-Step "Downloading Docker Desktop installer..."
        if (-not (Get-RemoteFile 'https://desktop.docker.com/win/main/amd64/Docker%20Desktop%20Installer.exe' $installer)) {
            Write-WarnLine "Failed to download the Docker Desktop installer."
            if (Get-Command winget -ErrorAction SilentlyContinue) {
                Write-Step "Retrying Docker Desktop installation via winget..."
                & winget install -e --id Docker.DockerDesktop --accept-package-agreements --accept-source-agreements
                if ($LASTEXITCODE -eq 0) {
                    Write-Ok "Docker Desktop installed."
                    Write-WarnLine "Sign out or reboot Windows (and ensure virtualization is enabled) before starting Minecraft servers."
                    return $true
                }
                Write-WarnLine "winget installation failed with exit code ${LASTEXITCODE}."
            }
            Write-WarnLine "Install Docker Desktop manually with: winget install -e --id Docker.DockerDesktop"
            return $false
        }

        Write-Step "Installing Docker Desktop (this may take several minutes)..."
        $proc = Start-Process -FilePath $installer -ArgumentList 'install','--quiet','--accept-license' -Verb RunAs -Wait -PassThru
        $code = $proc.ExitCode
    } catch {
        Write-WarnLine "Docker Desktop installer could not be launched: $($_.Exception.Message)"
        return $false
    } finally {
        if (Test-Path -LiteralPath $installer) {
            Remove-Item -LiteralPath $installer -Force -ErrorAction SilentlyContinue
        }
    }

    if ($code -eq 0 -or $code -eq 3010) {
        Write-Ok "Docker Desktop installed."
        Write-WarnLine "Sign out or reboot Windows (and ensure virtualization is enabled) before starting Minecraft servers."
        return $true
    }

    Write-WarnLine "Docker Desktop installer failed with exit code $code."
    Write-WarnLine "Enable WSL2 as Administrator with: wsl --install"
    Write-WarnLine "Reboot Windows, then re-run install.ps1, or install manually with: winget install -e --id Docker.DockerDesktop"
    return $false
}

function Ensure-RuntimeGitignored([string]$RepoRoot) {
    $gitignore = Join-Path $RepoRoot '.gitignore'
    if (-not (Test-Path $gitignore)) { return }
    $hasRuntime = Get-Content -Path $gitignore -ErrorAction SilentlyContinue |
        Where-Object { $_.Trim() -eq '.runtime/' }
    if ($hasRuntime) { return }
    Add-Content -Path $gitignore -Value "`r`n# Isolated installer runtime (portable Node.js)`r`n.runtime/" -Encoding ASCII
    Write-Step "Added .runtime/ to $gitignore"
}

function Test-NodeVersion {
    if (-not (Get-Command node -ErrorAction SilentlyContinue)) { return $false }
    $nodeVer = (& node -v) 2>$null
    if ($nodeVer -match '^v(\d+)') {
        return ([int]$Matches[1] -ge 18)
    }
    return $false
}

function Test-NodeReady {
    if (-not (Get-Command npm -ErrorAction SilentlyContinue)) { return $false }
    return (Test-NodeVersion)
}

function Get-Node22Version {
    if ($env:ONX_NODE_VERSION) { return $env:ONX_NODE_VERSION }
    try {
        $index = Invoke-RestMethod -Uri 'https://nodejs.org/dist/index.json' -UseBasicParsing -TimeoutSec 20
        $latest = $index |
            Where-Object { $_.version -match '^v22\.\d+\.\d+$' } |
            Select-Object -First 1 -ExpandProperty version
        if ($latest) { return $latest }
    } catch {
        # Offline or index unavailable: fall back to the pinned LTS release.
    }
    return 'v22.14.0'
}

function Get-NodeArch {
    $arch = $env:PROCESSOR_ARCHITECTURE
    if ($env:PROCESSOR_ARCHITEW6432) { $arch = $env:PROCESSOR_ARCHITEW6432 }
    if ($arch -eq 'ARM64') { return 'arm64' }
    return 'x64'
}

function Install-PortableNode {
    $version = Get-Node22Version
    $arch = Get-NodeArch
    $runtimeDir = Join-Path $InstallDir '.runtime'
    $nodeDir = Join-Path $runtimeDir 'node'
    $archiveName = "node-$version-win-$arch.zip"
    $archiveUrl = "https://nodejs.org/dist/$version/$archiveName"
    $shasumsUrl = "https://nodejs.org/dist/$version/SHASUMS256.txt"
    $archivePath = Join-Path $runtimeDir $archiveName
    $shasumsPath = Join-Path $runtimeDir 'SHASUMS256.txt'
    $extractDir = Join-Path $runtimeDir 'node-extract'

    New-Item -ItemType Directory -Force -Path $runtimeDir | Out-Null
    Write-Step "Downloading portable Node.js $version (win-$arch)..."
    try {
        [Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12
        if (-not (Get-RemoteFile $archiveUrl $archivePath)) {
            throw "Could not download $archiveUrl"
        }
        if (-not (Get-RemoteFile $shasumsUrl $shasumsPath)) {
            throw "Could not download $shasumsUrl"
        }
    } catch {
        Write-WarnLine "Failed to download portable Node.js: $($_.Exception.Message)"
        return $null
    }

    $expected = $null
    foreach ($line in Get-Content -Path $shasumsPath) {
        $parts = $line -split '\s+'
        if ($parts.Length -ge 2 -and $parts[1] -eq $archiveName) {
            $expected = $parts[0].Trim().ToLowerInvariant()
            break
        }
    }
    if (-not $expected) {
        Write-WarnLine "Checksum entry for $archiveName not found in SHASUMS256.txt."
        return $null
    }
    $actual = (Get-FileHash -Path $archivePath -Algorithm SHA256).Hash.ToLowerInvariant()
    if ($actual -ne $expected) {
        Write-WarnLine "SHA-256 checksum verification failed for $archiveName."
        return $null
    }
    Write-Ok "Node.js archive checksum verified"

    try {
        if (Test-Path $extractDir) { Remove-Item -Recurse -Force $extractDir }
        $extracted = $false
        try {
            Add-Type -AssemblyName System.IO.Compression.FileSystem
            [System.IO.Compression.ZipFile]::ExtractToDirectory($archivePath, $extractDir)
            $extracted = $true
        } catch {
            Write-WarnLine "Fast zip extraction failed; falling back to Expand-Archive..."
        }
        if (-not $extracted) {
            Expand-Archive -Path $archivePath -DestinationPath $extractDir -Force
        }
        if (Test-Path $nodeDir) { Remove-Item -Recurse -Force $nodeDir }
        $inner = Get-ChildItem -Path $extractDir -Directory | Select-Object -First 1
        if (-not $inner) { throw "Archive did not contain a Node.js folder." }
        Move-Item -Path $inner.FullName -Destination $nodeDir
        Remove-Item -Recurse -Force $extractDir
    } catch {
        Write-WarnLine "Failed to extract portable Node.js: $($_.Exception.Message)"
        return $null
    } finally {
        if (Test-Path $archivePath) { Remove-Item -Force $archivePath }
        if (Test-Path $shasumsPath) { Remove-Item -Force $shasumsPath }
    }

    $env:PATH = "$nodeDir;$env:PATH"
    Write-Ok "Portable Node.js 22 LTS ready at $nodeDir"
    return $nodeDir
}

function Install-PortableCloudflared {
    $binDir = Join-Path $InstallDir '.runtime\bin'
    $dest = Join-Path $binDir 'cloudflared.exe'
    if (Get-Command cloudflared -ErrorAction SilentlyContinue) {
        Write-Ok "Using system cloudflared ($((Get-Command cloudflared).Source))"
        return $true
    }
    if (Test-Path -LiteralPath $dest) {
        Write-Ok "Portable cloudflared ready at $dest"
        return $true
    }

    if ([Environment]::Is64BitOperatingSystem) {
        $asset = 'cloudflared-windows-amd64.exe'
    } else {
        $asset = 'cloudflared-windows-386.exe'
    }
    $url = "https://github.com/cloudflare/cloudflared/releases/latest/download/$asset"
    New-Item -ItemType Directory -Force -Path $binDir | Out-Null
    Write-Step "Downloading portable cloudflared ($asset)..."

    try {
        if (-not (Get-RemoteFile $url $dest)) {
            throw "Could not download $url"
        }
        if (-not (Test-Path -LiteralPath $dest) -or (Get-Item -LiteralPath $dest).Length -le 0) {
            throw "Downloaded cloudflared binary is missing or empty."
        }
        & $dest --version *> $null
        if ($LASTEXITCODE -ne 0) {
            throw "Downloaded cloudflared failed --version verification."
        }
    } catch {
        if (Test-Path -LiteralPath $dest) {
            Remove-Item -LiteralPath $dest -Force -ErrorAction SilentlyContinue
        }
        Write-WarnLine "Portable cloudflared provisioning skipped: $($_.Exception.Message)"
        Write-WarnLine "Cloudflare tunnels will require a manual cloudflared install."
        return $false
    }

    Write-Ok "Portable cloudflared ready"
    return $true
}

function Resolve-LocalRepoRoot {
    if ($PSScriptRoot) {
        $pyProj = Join-Path $PSScriptRoot 'backend\pyproject.toml'
        $fePkg = Join-Path $PSScriptRoot 'frontend\package.json'
        if ((Test-Path $pyProj) -and (Test-Path $fePkg)) {
            return $PSScriptRoot
        }
    }
    $cwd = (Get-Location).Path
    if ((Test-Path (Join-Path $cwd 'backend\pyproject.toml')) -and (Test-Path (Join-Path $cwd 'frontend\package.json'))) {
        return $cwd
    }
    return $null
}

$LocalRepo = Resolve-LocalRepoRoot
if (-not $InstallDir) {
    if ($LocalRepo) {
        $InstallDir = $LocalRepo
    } else {
        $InstallDir = Join-Path $env:LOCALAPPDATA 'onx-manager'
    }
}

$DesktopShortcut = Join-Path ([Environment]::GetFolderPath('Desktop')) 'ONX Manager.lnk'
$StartMenuShortcut = Join-Path ([Environment]::GetFolderPath('Programs')) 'ONX Manager.lnk'
$BinDir = Join-Path $InstallDir 'bin'
$OnxCmd = Join-Path $BinDir 'onx.cmd'

if ($Uninstall) {
    Write-Host ""
    Write-Host "  ONX Manager — Windows Uninstaller" -ForegroundColor White
    if ($DryRun) {
        Write-Host "  [DRY RUN] Would remove shortcuts ($DesktopShortcut, $StartMenuShortcut) and $OnxCmd"
        Write-Host "  [DRY RUN] Would preserve user data, servers, backups, and config keys."
        exit 0
    }
    foreach ($lnk in @($DesktopShortcut, $StartMenuShortcut, $OnxCmd)) {
        if (Test-Path $lnk) {
            Remove-Item -Force $lnk
            Write-Ok "Removed $lnk"
        }
    }
    Write-Ok "Uninstalled shortcuts and CLI shim. User data and config in $InstallDir were preserved."
    exit 0
}

$BindHost = if ($Mode -eq 'vps') { '0.0.0.0' } else { '127.0.0.1' }

if ($DryRun) {
    Write-Host "  [DRY RUN] ONX Manager Windows Installer Plan"
    Write-Host "    ONX_DEPLOYMENT_PROFILE=$Mode"
    Write-Host "    INSTALL_DIR=$InstallDir"
    Write-Host "    ONX_PANEL_BIND_HOST=$BindHost"
    Write-Host "    ONX_PANEL_BIND_PORT=$Port"
    Write-Host "    PYTHON_PIN=3.12 (exact via uv)"
    Write-Host "    NODE_PIN=22 LTS (portable, auto-provisioned when npm is missing)"
    Write-Host "    CLOUDFLARED=portable (auto-provisioned into .runtime\bin when missing)"
    Write-Host "    SHORTCUTS=$DesktopShortcut | $StartMenuShortcut"
    exit 0
}

Write-Host ""
Write-Host "  ONX Manager Windows Installer (v0.1.0)" -ForegroundColor White
Write-Host "  Profile: $Mode | Target: $InstallDir | Port: $Port" -ForegroundColor Gray
Write-Host ""

# 1. Ensure repository checkout exists
$BackendDir = Join-Path $InstallDir 'backend'
$FrontendDir = Join-Path $InstallDir 'frontend'
if (-not (Test-Path (Join-Path $BackendDir 'pyproject.toml'))) {
    if (-not (Get-Command git -ErrorAction SilentlyContinue)) {
        throw "git is required to clone ONX Manager into $InstallDir."
    }
    Write-Step "Cloning ONX Manager into $InstallDir..."
    & git clone --depth 1 $RepoUrl $InstallDir
    if ($LASTEXITCODE -ne 0) { throw "git clone failed." }
}

# 2. Ensure uv and Python 3.12 isolated venv
if (-not (Get-Command uv -ErrorAction SilentlyContinue)) {
    Write-Step "Installing uv package manager..."
    Invoke-RestMethod https://astral.sh/uv/install.ps1 | Invoke-Expression
    $uvLocalBin = Join-Path $env:USERPROFILE '.local\bin'
    if (Test-Path $uvLocalBin) {
        $env:Path = "$uvLocalBin;$env:Path"
    }
}

$VenvDir = Join-Path $BackendDir '.venv'
$VenvPy = Join-Path $VenvDir 'Scripts\python.exe'

if (Get-Command uv -ErrorAction SilentlyContinue) {
    Write-Step "Provisioning isolated Python 3.12 runtime via uv..."
    & uv python install 3.12
    $venvOk = $false
    if (Test-Path $VenvPy) {
        & $VenvPy -c $PythonExactProbe 2>$null
        if ($LASTEXITCODE -eq 0) { $venvOk = $true }
    }
    if (-not $venvOk) {
        Write-Step "Creating Python 3.12 virtual environment..."
        & uv venv --clear --python 3.12 $VenvDir
        if ($LASTEXITCODE -ne 0) { throw "uv venv creation failed." }
    }
    Write-Step "Installing backend Python 3.12 dependencies..."
    & uv pip install --python $VenvPy -r (Join-Path $BackendDir 'requirements.txt')
    if ($LASTEXITCODE -ne 0) { throw "uv pip install requirements failed." }
    & uv pip install --python $VenvPy --no-deps -e $BackendDir
    if ($LASTEXITCODE -ne 0) { throw "uv pip install editable package failed." }
    Write-Ok "Python 3.12 backend environment ready"
} else {
    throw "uv could not be installed automatically. Install uv from https://docs.astral.sh/uv/ or Python 3.12 and re-run install.ps1."
}

# 2b. Provision standalone cloudflared for Cloudflare tunnels (never fatal)
Write-Step "Provisioning portable cloudflared for Cloudflare tunnels..."
try {
    $null = Install-PortableCloudflared
} catch {
    Write-WarnLine "Portable cloudflared provisioning skipped: $($_.Exception.Message)"
    Write-WarnLine "Cloudflare tunnels will require a manual cloudflared install."
}

# 3. Build static frontend SPA bundle if missing (zero Node.js runtime dependency afterward)
$DistIndex = Join-Path $FrontendDir 'dist\index.html'
$BuildNeeded = $false
if (-not (Test-Path $DistIndex)) {
    $BuildNeeded = $true
} elseif ($RebuildUI) {
    if (Get-Command npm -ErrorAction SilentlyContinue) {
        $BuildNeeded = $true
    } else {
        Write-Ok "Static frontend bundle present (rebuild skipped: npm unavailable)"
    }
} else {
    Write-Ok "Static frontend bundle present"
}

if ($BuildNeeded) {
    Ensure-RuntimeGitignored $InstallDir

    if (-not (Test-NodeReady)) {
        if (Get-Command npm -ErrorAction SilentlyContinue) {
            Write-WarnLine "System Node.js is missing or older than 18; provisioning portable Node.js 22 LTS."
        } else {
            Write-Step "npm not found; provisioning portable Node.js 22 LTS..."
        }
        $null = Install-PortableNode
    } else {
        Write-Ok "Using system Node.js $(& node -v) and npm"
    }

    if (Test-NodeReady) {
        $FrontendBuilt = $false
        try {
            Write-Step "Installing frontend build dependencies (npm ci)..."
            & npm --prefix $FrontendDir ci --no-audit --no-fund
            if ($LASTEXITCODE -ne 0) {
                Write-WarnLine "npm ci failed; falling back to npm install..."
                & npm --prefix $FrontendDir install --no-audit --no-fund
                if ($LASTEXITCODE -ne 0) { throw "npm install failed." }
            }
            Write-Step "Building production frontend SPA bundle..."
            & npm --prefix $FrontendDir run build
            if ($LASTEXITCODE -ne 0) { throw "npm run build failed." }
            if (-not (Test-Path $DistIndex)) {
                throw "npm run build completed but frontend\dist\index.html was not created."
            }
            $FrontendBuilt = $true
        } catch {
            Write-WarnLine "Frontend build failed: $($_.Exception.Message)"
        }

        if ($FrontendBuilt) {
            Write-Ok "Frontend UI built"
        } else {
            Write-WarnLine "Frontend UI could not be built automatically (offline or npm failure)."
            Write-WarnLine "Install Node.js 22 LTS manually from https://nodejs.org/, then run these commands from the repo root:"
            Write-WarnLine "  npm --prefix frontend ci --no-audit --no-fund"
            Write-WarnLine "  npm --prefix frontend run build"
            Write-WarnLine "The backend will still start, but / will show build instructions instead of the app."
        }
    } else {
        Write-WarnLine "Node.js 22 LTS is not available and could not be provisioned automatically."
        Write-WarnLine "Install Node.js 22 LTS manually from https://nodejs.org/, then run these commands from the repo root:"
        Write-WarnLine "  npm --prefix frontend ci --no-audit --no-fund"
        Write-WarnLine "  npm --prefix frontend run build"
        Write-WarnLine "The backend will still start, but / will show build instructions instead of the app."
    }
}

if (-not (Test-Path $DistIndex)) {
    Write-WarnLine "Frontend UI bundle is missing: the backend will start, but / will show build instructions instead of the app."
}

# 4. Write .env and run database migrations
$ConfigDir = Join-Path $BackendDir 'config'
New-Item -ItemType Directory -Force -Path $ConfigDir | Out-Null
New-Item -ItemType Directory -Force -Path (Join-Path $BackendDir 'data\servers') | Out-Null
New-Item -ItemType Directory -Force -Path (Join-Path $BackendDir 'data\backups') | Out-Null

$EnvFile = Join-Path $InstallDir '.env'
$DistDir = Join-Path $FrontendDir 'dist'
$DbPath = (Join-Path $BackendDir 'data\onx.db') -replace '\\', '/'
$JwtPath = (Join-Path $ConfigDir 'jwt_private_key.pem') -replace '\\', '/'
$BackupKeyPath = (Join-Path $ConfigDir 'backup_encryption_key.bin') -replace '\\', '/'

if (-not (Test-Path $EnvFile)) {
    $EnvContent = @"
# Generated by ONX Manager Windows installer
ONX_DEPLOYMENT_PROFILE=$Mode
ONX_PANEL_BIND_HOST=$BindHost
ONX_PANEL_BIND_PORT=$Port
ONX_STATIC_DIR=$DistDir
ONX_DATABASE_URL=sqlite+aiosqlite:///$DbPath
ONX_JWT_PRIVATE_KEY_PATH=$JwtPath
ONX_BACKUP_ENCRYPTION_KEY_PATH=$BackupKeyPath
"@
    # Write UTF-8 without BOM so PowerShell 5.1 does not corrupt the first env line
    [System.IO.File]::WriteAllText($EnvFile, $EnvContent + "`n", [System.Text.UTF8Encoding]::new($false))
    Write-Ok "Created $EnvFile"
} else {
    Write-Ok "Preserved existing $EnvFile"
}

$DockerDesktopExe = Join-Path ${env:ProgramFiles} 'Docker\Docker\Docker Desktop.exe'
$DockerCli = Get-Command docker -ErrorAction SilentlyContinue
$DockerDesktopInstalled = Test-Path -LiteralPath $DockerDesktopExe
$DockerRunning = $false
if ($DockerCli) {
    & docker info *> $null
    if ($LASTEXITCODE -eq 0) { $DockerRunning = $true }
}

if ($DockerRunning) {
    Write-Ok "Docker engine is running"
} elseif ($DockerCli -or $DockerDesktopInstalled) {
    Write-Step "Starting Docker Desktop..."
    $desktopProcess = Get-Process -Name 'Docker Desktop' -ErrorAction SilentlyContinue
    if (-not $desktopProcess -and $DockerDesktopInstalled) {
        Start-Process -FilePath $DockerDesktopExe | Out-Null
    }
    if (Wait-ForDockerEngine -TimeoutSeconds 45) {
        Write-Ok "Docker engine is running"
    } else {
        Write-WarnLine "Docker engine did not become ready within 45 seconds."
        Write-WarnLine "Start Docker Desktop manually (and wait for it to finish booting) before creating Minecraft servers."
    }
} else {
    $InstallDockerNow = [bool]$InstallDocker
    if (-not $InstallDockerNow -and [Environment]::UserInteractive -and -not [Console]::IsInputRedirected) {
        $answer = Read-Host "Docker is required to run Minecraft servers. Install Docker Desktop now? [Y/n]"
        if ([string]::IsNullOrWhiteSpace($answer) -or $answer -match '^(y|yes)$') {
            $InstallDockerNow = $true
        }
    }

    if ($InstallDockerNow) {
        $null = Install-DockerDesktop
    } else {
        Write-WarnLine "Docker is required to run Minecraft servers, but it is not installed."
        Write-WarnLine "Install Docker Desktop manually: winget install -e --id Docker.DockerDesktop"
        Write-WarnLine "Or re-run the installer with: powershell -ExecutionPolicy Bypass -File .\install.ps1 -InstallDocker"
    }
}

Write-Step "Running Alembic database migrations..."
$AlembicExe = Join-Path $VenvDir 'Scripts\alembic.exe'
Push-Location $BackendDir
try {
    $env:ONX_DATABASE_URL = "sqlite+aiosqlite:///$DbPath"
    & $AlembicExe upgrade head
    if ($LASTEXITCODE -ne 0) { throw "alembic upgrade head failed." }
    Write-Ok "Database schema up to date"
} finally {
    Pop-Location
}

# 5. Create 'onx.cmd' CLI shim and Desktop / Start Menu shortcuts
New-Item -ItemType Directory -Force -Path $BinDir | Out-Null
@"
@echo off
setlocal
set "ONX_HOME=$InstallDir"
set "VENV_PY=%ONX_HOME%\backend\.venv\Scripts\python.exe"
set "CMD=%~1"
if "%CMD%"=="" set "CMD=open"
if /i "%CMD%"=="start" (
    "%VENV_PY%" "%ONX_HOME%\launcher.py" --backend-only --headless --profile $Mode --port $Port
) else if /i "%CMD%"=="stop" (
    "%VENV_PY%" "%ONX_HOME%\launcher.py" --stop
) else if /i "%CMD%"=="restart" (
    "%VENV_PY%" "%ONX_HOME%\launcher.py" --restart --backend-only --headless --profile $Mode --port $Port
) else if /i "%CMD%"=="status" (
    "%VENV_PY%" "%ONX_HOME%\launcher.py" --status
) else if /i "%CMD%"=="logs" (
    "%VENV_PY%" "%ONX_HOME%\launcher.py" --logs
) else if /i "%CMD%"=="open" (
    "%VENV_PY%" "%ONX_HOME%\launcher.py" open --profile $Mode --port $Port
) else (
    "%VENV_PY%" "%ONX_HOME%\launcher.py" %*
)
"@ | Set-Content -Path $OnxCmd -Encoding ASCII

$UserPath = [Environment]::GetEnvironmentVariable('Path', 'User')
if ($UserPath -notlike "*$BinDir*") {
    [Environment]::SetEnvironmentVariable('Path', "$BinDir;$UserPath", 'User')
    Write-Ok "Added $BinDir to User PATH"
}

try {
    $Shell = New-Object -ComObject WScript.Shell
    foreach ($LnkPath in @($DesktopShortcut, $StartMenuShortcut)) {
        $Shortcut = $Shell.CreateShortcut($LnkPath)
        $Shortcut.TargetPath = $VenvPy
        $Shortcut.Arguments = "`"$(Join-Path $InstallDir 'launcher.py')`" open --profile $Mode --port $Port"
        $Shortcut.WorkingDirectory = $InstallDir
        $Shortcut.WindowStyle = 7
        $Shortcut.Description = 'Launch ONX Manager'
        $Shortcut.Save()
    }
    Write-Ok "Created Desktop and Start Menu shortcuts"
} catch {
    Write-WarnLine "Could not create Windows shortcuts automatically: $_"
}

Write-Host ""
Write-Host "  ONX Manager installed successfully ($Mode mode)!" -ForegroundColor Green
Write-Host "  Open via the 'ONX Manager' Desktop/Start Menu shortcut or run: onx open" -ForegroundColor White
Write-Host "  URL: http://127.0.0.1:$Port/" -ForegroundColor Cyan
Write-Host ""
