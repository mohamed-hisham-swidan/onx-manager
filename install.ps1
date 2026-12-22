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

function Disable-ConsoleQuickEdit {
    try {
        if (-not [Environment]::UserInteractive -or [Console]::IsInputRedirected -or $env:CI) {
            return
        }
        if (-not ('OnxInstallerConsole' -as [type])) {
            Add-Type -TypeDefinition @"
using System;
using System.Runtime.InteropServices;
public static class OnxInstallerConsole {
    [DllImport("kernel32.dll", SetLastError = true)]
    public static extern IntPtr GetStdHandle(int nStdHandle);
    [DllImport("kernel32.dll", SetLastError = true)]
    public static extern bool GetConsoleMode(IntPtr hConsoleHandle, out uint lpMode);
    [DllImport("kernel32.dll", SetLastError = true)]
    public static extern bool SetConsoleMode(IntPtr hConsoleHandle, uint dwMode);
}
"@
        }
        $handle = [OnxInstallerConsole]::GetStdHandle(-10)
        [uint32]$mode = 0
        if ([OnxInstallerConsole]::GetConsoleMode($handle, [ref]$mode)) {
            $newMode = [uint32](($mode -band (-bnot [uint32]0x0040)) -bor [uint32]0x0080)
            $null = [OnxInstallerConsole]::SetConsoleMode($handle, $newMode)
        }
    } catch {
        # Ignore in headless, CI, or redirected console environments.
    }
}
Disable-ConsoleQuickEdit

$script:IsInteractiveTty = [Environment]::UserInteractive -and -not [Console]::IsOutputRedirected -and -not $env:CI
$script:TotalSteps = 7
$script:CurrentStep = 1
$script:CurrentPct = 0

function Set-InstallStage([int]$Step, [int]$Pct) {
    $script:CurrentStep = $Step
    $script:CurrentPct = $Pct
}

function Clear-ProgressLine {
    if ($script:IsInteractiveTty) {
        $width = 96
        try {
            $w = [Console]::WindowWidth
            if ($w -gt 10) { $width = [Math]::Min($w - 1, 120) }
        } catch {
            # Ignore console width query errors
        }
        Write-Host ("`r" + (' ' * $width) + "`r") -NoNewline
    }
}

function Write-Step([string]$Msg) {
    Clear-ProgressLine
    Write-Host "  [+] $Msg" -ForegroundColor Cyan
}

function Write-Ok([string]$Msg) {
    Clear-ProgressLine
    Write-Host "  [OK] $Msg" -ForegroundColor Green
}

function Write-WarnLine([string]$Msg) {
    Clear-ProgressLine
    Write-Host "  [!] $Msg" -ForegroundColor Yellow
}

function Format-ProcessArg([string]$Arg) {
    if ($Arg -eq '') { return '""' }
    if ($Arg -notmatch '[\s"]') { return $Arg }
    return '"' + ($Arg -replace '(\\*)"', '$1$1\"' -replace '(\\+)$', '$1$1') + '"'
}

function Invoke-NativeSilent {
    param(
        [Parameter(Mandatory = $true)][string]$Command,
        [string[]]$Arguments = @()
    )
    $prevEap = $ErrorActionPreference
    $ErrorActionPreference = 'SilentlyContinue'
    try {
        $global:LASTEXITCODE = 0
        & $Command @Arguments *> $null
        if ($null -eq $global:LASTEXITCODE) { return 0 }
        return [int]$global:LASTEXITCODE
    } catch {
        return 1
    } finally {
        $ErrorActionPreference = $prevEap
    }
}

function Invoke-ExternalStep {
    param(
        [Parameter(Mandatory = $true)][string]$Label,
        [Parameter(Mandatory = $true)][string]$Command,
        [string[]]$Arguments = @(),
        [string]$WorkingDirectory = $null
    )
    $prefix = "[$($script:CurrentStep)/$($script:TotalSteps)]"
    $pct = $script:CurrentPct

    if ($VerboseOutput) {
        Write-Step "$prefix ($pct%) $Label..."
        if ($WorkingDirectory) { Push-Location $WorkingDirectory }
        try {
            & $Command @Arguments
            $rc = $LASTEXITCODE
        } finally {
            if ($WorkingDirectory) { Pop-Location }
        }
        if ($rc -eq 0) {
            Write-Ok "$prefix $Label ($pct%)"
        }
        return $rc
    }

    $resolvedCmd = $Command
    $cmdInfo = Get-Command $Command -ErrorAction SilentlyContinue
    if ($cmdInfo -and $cmdInfo.Source) {
        $resolvedCmd = $cmdInfo.Source
    }

    $exePath = $resolvedCmd
    $argString = ($Arguments | ForEach-Object { Format-ProcessArg $_ }) -join ' '
    if ($resolvedCmd -match '\.(cmd|bat)$') {
        $exePath = if ($env:ComSpec) { $env:ComSpec } else { 'cmd.exe' }
        $argString = "/d /c `"`"$resolvedCmd`" $argString`""
    }

    $tmpLog = Join-Path $env:TEMP ("onx-step-" + [Guid]::NewGuid().ToString('N') + '.log')
    $psi = New-Object System.Diagnostics.ProcessStartInfo
    $psi.FileName = $exePath
    $psi.Arguments = $argString
    $psi.UseShellExecute = $false
    $psi.CreateNoWindow = $true
    $psi.RedirectStandardOutput = $true
    $psi.RedirectStandardError = $true
    if ($WorkingDirectory) {
        $psi.WorkingDirectory = $WorkingDirectory
    }

    $proc = New-Object System.Diagnostics.Process
    $proc.StartInfo = $psi
    $logLines = New-Object System.Collections.Concurrent.ConcurrentQueue[string]
    $outHandler = [System.Diagnostics.DataReceivedEventHandler]{
        param($sender, $e)
        if ($null -ne $e.Data) { $logLines.Enqueue($e.Data) }
    }
    $proc.add_OutputDataReceived($outHandler)
    $proc.add_ErrorDataReceived($outHandler)

    if (-not $script:IsInteractiveTty) {
        Write-Host "  $prefix ($pct%) $Label..."
    }

    $started = [System.Diagnostics.Stopwatch]::StartNew()
    $null = $proc.Start()
    $proc.BeginOutputReadLine()
    $proc.BeginErrorReadLine()

    if ($script:IsInteractiveTty) {
        $frames = @('|', '/', '-', '\')
        $idx = 0
        while (-not $proc.HasExited) {
            $elapsed = [int]$started.Elapsed.TotalSeconds
            $frame = $frames[$idx % $frames.Length]
            $line = "  $frame $prefix $Label ($pct% · ${elapsed}s)"
            Clear-ProgressLine
            Write-Host $line -ForegroundColor Cyan -NoNewline
            $idx++
            Start-Sleep -Milliseconds 150
        }
    }
    $proc.WaitForExit()
    $exitCode = $proc.ExitCode
    $proc.Dispose()

    $allLines = @()
    $item = $null
    while ($logLines.TryDequeue([ref]$item)) {
        $allLines += $item
    }

    if ($exitCode -eq 0) {
        Clear-ProgressLine
        Write-Host "  [OK] $prefix $Label ($pct%)" -ForegroundColor Green
        return 0
    }

    [System.IO.File]::WriteAllLines($tmpLog, $allLines, (New-Object System.Text.UTF8Encoding($false)))
    Clear-ProgressLine
    Write-Host "  [ERR] $prefix $Label ($pct%)" -ForegroundColor Red
    $tail = if ($allLines.Count -gt 40) { $allLines[($allLines.Count - 40)..($allLines.Count - 1)] } else { $allLines }
    foreach ($ln in $tail) {
        Write-Host "    $ln" -ForegroundColor DarkGray
    }
    Write-Host "  Full step log: $tmpLog" -ForegroundColor DarkGray
    return $exitCode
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
        if ((Invoke-NativeSilent 'docker' @('info')) -eq 0) { return $true }
        Start-Sleep -Seconds 3
    }
    return $false
}

function Expand-ZipArchiveFast([string]$ArchivePath, [string]$DestinationDir) {
    if (Test-Path -LiteralPath $DestinationDir) {
        Remove-Item -LiteralPath $DestinationDir -Recurse -Force
    }
    $extracted = $false
    if (Get-Command tar.exe -ErrorAction SilentlyContinue) {
        try {
            New-Item -ItemType Directory -Force -Path $DestinationDir | Out-Null
            & tar.exe -xf $ArchivePath -C $DestinationDir
            if ($LASTEXITCODE -eq 0) {
                $extracted = $true
            } else {
                Write-WarnLine "tar.exe extraction failed (exit $LASTEXITCODE); falling back to .NET ZipFile..."
                if (Test-Path -LiteralPath $DestinationDir) {
                    Remove-Item -LiteralPath $DestinationDir -Recurse -Force -ErrorAction SilentlyContinue
                }
            }
        } catch {
            Write-WarnLine "tar.exe extraction failed; falling back to .NET ZipFile..."
            if (Test-Path -LiteralPath $DestinationDir) {
                Remove-Item -LiteralPath $DestinationDir -Recurse -Force -ErrorAction SilentlyContinue
            }
        }
    }
    if (-not $extracted) {
        try {
            Add-Type -AssemblyName System.IO.Compression.FileSystem
            [System.IO.Compression.ZipFile]::ExtractToDirectory($ArchivePath, $DestinationDir)
            $extracted = $true
        } catch {
            Write-WarnLine "Fast zip extraction failed; falling back to Expand-Archive..."
            if (Test-Path -LiteralPath $DestinationDir) {
                Remove-Item -LiteralPath $DestinationDir -Recurse -Force -ErrorAction SilentlyContinue
            }
        }
    }
    if (-not $extracted) {
        Expand-Archive -Path $ArchivePath -DestinationPath $DestinationDir -Force
    }
}

function Copy-DirectoryMerge([string]$SourceDir, [string]$DestDir) {
    New-Item -ItemType Directory -Force -Path $DestDir | Out-Null
    foreach ($item in (Get-ChildItem -LiteralPath $SourceDir -Force)) {
        $target = Join-Path $DestDir $item.Name
        if ($item.PSIsContainer) {
            Copy-DirectoryMerge $item.FullName $target
        } else {
            Copy-Item -LiteralPath $item.FullName -Destination $target -Force
        }
    }
}

function Test-DockerDesktopPrerequisites {
    $osBuild = [System.Environment]::OSVersion.Version.Build
    if ($osBuild -lt 19045) {
        Write-WarnLine "Windows build $osBuild is too old for Docker Desktop (requires Windows 10 22H2 build 19045+ or Windows 11 23H2 build 22631+)."
        Write-WarnLine "Update Windows, reboot, then re-run install.ps1 to finish Docker Desktop setup."
        return $false
    }
    if ($osBuild -ge 22000 -and $osBuild -lt 22631) {
        Write-WarnLine "Windows 11 build $osBuild is below Docker Desktop's supported minimum (requires Windows 11 23H2 build 22631+)."
        Write-WarnLine "Update Windows 11 to 23H2 or newer if Docker Desktop fails to install or start."
    }

    try {
        $osCaption = (Get-CimInstance -ClassName Win32_OperatingSystem -ErrorAction SilentlyContinue).Caption
        if ($osCaption -and ($osCaption -match 'LTSC|LTSB')) {
            Write-WarnLine "Detected '$osCaption'. Docker Desktop does not officially support Windows LTSC/LTSB editions."
            Write-WarnLine "Docker Desktop installation may fail or refuse to start on Windows LTSC/LTSB."
        }
    } catch {
        # Ignore CIM query failures in restricted environments.
    }

    $wslReady = $false
    if (Get-Command wsl.exe -ErrorAction SilentlyContinue) {
        if ((Invoke-NativeSilent 'wsl.exe' @('--status')) -eq 0) { $wslReady = $true }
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
    if ($nodeVer -match '^v(20|22)\.(\d+)\.\d+$') {
        return (($Matches[1] -eq '20' -and [int]$Matches[2] -ge 19) -or
                ($Matches[1] -eq '22' -and [int]$Matches[2] -ge 13))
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
    Write-Step "Extracting portable Node.js $version (this may take a moment)..."

    try {
        Expand-ZipArchiveFast $archivePath $extractDir
        if (Test-Path -LiteralPath $nodeDir) {
            for ($attempt = 1; $attempt -le 6; $attempt++) {
                try {
                    Remove-Item -LiteralPath $nodeDir -Recurse -Force
                    break
                } catch {
                    if ($attempt -eq 6) { throw }
                    Start-Sleep -Milliseconds 1500
                }
            }
        }
        $inner = Get-ChildItem -Path $extractDir -Directory | Select-Object -First 1
        if (-not $inner) { throw "Archive did not contain a Node.js folder." }

        # Windows Defender can briefly hold a read handle on freshly extracted node.exe;
        # retry Move-Item before falling back to Copy-Item.
        $moved = $false
        for ($attempt = 1; $attempt -le 6; $attempt++) {
            try {
                Move-Item -LiteralPath $inner.FullName -Destination $nodeDir
                $moved = $true
                break
            } catch {
                if ($attempt -lt 6) {
                    Start-Sleep -Milliseconds 1500
                }
            }
        }
        if (-not $moved) {
            Copy-Item -LiteralPath $inner.FullName -Destination $nodeDir -Recurse -Force
        }
        for ($attempt = 1; $attempt -le 6; $attempt++) {
            if (-not (Test-Path -LiteralPath $extractDir)) { break }
            try {
                Remove-Item -LiteralPath $extractDir -Recurse -Force
                break
            } catch {
                if ($attempt -lt 6) {
                    Start-Sleep -Milliseconds 1500
                }
            }
        }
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
        if ((Invoke-NativeSilent $dest @('--version')) -ne 0) {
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

$DesktopShortcut = Join-Path ([Environment]::GetFolderPath('Desktop')) 'ONX Manager (Web).lnk'
$StartMenuShortcut = Join-Path ([Environment]::GetFolderPath('Programs')) 'ONX Manager (Web).lnk'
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
if (Test-Path -LiteralPath (Join-Path $InstallDir '.onx-update\active.json')) {
    throw 'This installation is managed by onx update; do not reinstall over it.'
}

Write-Host ""
Write-Host "  ONX Manager Windows Installer (v0.1.1)" -ForegroundColor White
Write-Host "  Profile: $Mode | Target: $InstallDir | Port: $Port" -ForegroundColor Gray
Write-Host ""

# Lightweight upfront Windows/Docker Desktop preflight (non-blocking)
$preflightBuild = [System.Environment]::OSVersion.Version.Build
if ($preflightBuild -lt 19045) {
    Write-WarnLine "Preflight: Windows build $preflightBuild is below Docker Desktop's minimum (Windows 10 22H2 build 19045+ or Windows 11 23H2 build 22631+)."
} elseif ($preflightBuild -ge 22000 -and $preflightBuild -lt 22631) {
    Write-WarnLine "Preflight: Windows 11 build $preflightBuild is below Docker Desktop's supported minimum (23H2 build 22631+)."
}
try {
    $preflightCaption = (Get-CimInstance -ClassName Win32_OperatingSystem -ErrorAction SilentlyContinue).Caption
    if ($preflightCaption -and ($preflightCaption -match 'LTSC|LTSB')) {
        Write-WarnLine "Preflight: Detected '$preflightCaption'. Docker Desktop does not officially support Windows LTSC/LTSB editions."
    }
} catch {
    # Ignore CIM query failures in restricted environments.
}
$preflightWslOk = $false
if (Get-Command wsl.exe -ErrorAction SilentlyContinue) {
    if ((Invoke-NativeSilent 'wsl.exe' @('--status')) -eq 0) { $preflightWslOk = $true }
}
if (-not $preflightWslOk) {
    Write-WarnLine "Preflight: WSL 2 is not enabled yet (required by Docker Desktop). Run 'wsl --install' in an elevated PowerShell and reboot if needed."
}
$preflightDockerExe = Join-Path ${env:ProgramFiles} 'Docker\Docker\Docker Desktop.exe'
$preflightDockerCli = Get-Command docker -ErrorAction SilentlyContinue
if ($preflightDockerCli) {
    if ((Invoke-NativeSilent 'docker' @('info')) -ne 0) {
        Write-WarnLine "Preflight: Docker CLI found, but Docker Desktop engine is not running yet (will attempt start in Step 5)."
    }
} elseif (-not (Test-Path -LiteralPath $preflightDockerExe)) {
    Write-WarnLine "Preflight: Docker Desktop is not installed yet (required to run Minecraft servers; Step 5 can install it or pass -InstallDocker)."
}

# 1. Ensure repository checkout exists
Set-InstallStage 1 12
$BackendDir = Join-Path $InstallDir 'backend'
$FrontendDir = Join-Path $InstallDir 'frontend'
if (-not (Test-Path (Join-Path $BackendDir 'pyproject.toml'))) {
    if (Get-Command git -ErrorAction SilentlyContinue) {
        $cloneArgs = @('clone', '--depth', '1')
        if ($env:ONX_REPO_BRANCH) { $cloneArgs += @('--branch', $env:ONX_REPO_BRANCH) }
        $rc = Invoke-ExternalStep -Label "Cloning ONX Manager into $InstallDir" -Command 'git' -Arguments ($cloneArgs + @($RepoUrl, $InstallDir))
        if ($rc -ne 0) { throw "git clone failed." }
    } else {
        $ref = if ($env:ONX_REPO_BRANCH) { $env:ONX_REPO_BRANCH.Trim() } else { 'master' }
        $zipUrl = if ($env:ONX_REPO_ZIP_URL) {
            $env:ONX_REPO_ZIP_URL
        } elseif ($ref -match '^v') {
            "https://github.com/mohamed-hisham-swidan/onx-manager/archive/refs/tags/$ref.zip"
        } else {
            "https://github.com/mohamed-hisham-swidan/onx-manager/archive/refs/heads/$ref.zip"
        }
        $tmpRoot = Join-Path $env:TEMP ("onx-manager-download-" + [Guid]::NewGuid().ToString('N'))
        $tmpZip = Join-Path $tmpRoot 'onx-manager.zip'
        $tmpExtract = Join-Path $tmpRoot 'extract'
        New-Item -ItemType Directory -Force -Path $tmpRoot | Out-Null
        try {
            Write-Step "git not found; downloading ONX Manager archive into $InstallDir..."
            if (-not (Get-RemoteFile $zipUrl $tmpZip)) {
                throw "Failed to download ONX Manager archive from $zipUrl."
            }
            Write-Step "Extracting ONX Manager archive..."
            Expand-ZipArchiveFast $tmpZip $tmpExtract
            $inner = Get-ChildItem -LiteralPath $tmpExtract -Directory | Select-Object -First 1
            if (-not $inner) {
                throw "Downloaded ONX Manager archive did not contain a source directory."
            }
            Copy-DirectoryMerge $inner.FullName $InstallDir
            Write-Ok "Downloaded and extracted ONX Manager into $InstallDir"
        } finally {
            if (Test-Path -LiteralPath $tmpRoot) {
                Remove-Item -LiteralPath $tmpRoot -Recurse -Force -ErrorAction SilentlyContinue
            }
        }
    }
}

# 2. Ensure uv and Python 3.12 isolated venv
Set-InstallStage 2 38
foreach ($uvBin in @((Join-Path $env:USERPROFILE '.local\bin'), (Join-Path $env:USERPROFILE '.cargo\bin'))) {
    if ((Test-Path $uvBin) -and ($env:Path -notlike "*$uvBin*")) {
        $env:Path = "$uvBin;$env:Path"
    }
}
if (-not (Get-Command uv -ErrorAction SilentlyContinue)) {
    Write-Step "Installing uv package manager..."
    Invoke-RestMethod https://astral.sh/uv/install.ps1 | Invoke-Expression
    foreach ($uvBin in @((Join-Path $env:USERPROFILE '.local\bin'), (Join-Path $env:USERPROFILE '.cargo\bin'))) {
        if ((Test-Path $uvBin) -and ($env:Path -notlike "*$uvBin*")) {
            $env:Path = "$uvBin;$env:Path"
        }
    }
}

$VenvDir = Join-Path $BackendDir '.venv'
$VenvPy = Join-Path $VenvDir 'Scripts\python.exe'

if (Get-Command uv -ErrorAction SilentlyContinue) {
    $rc = Invoke-ExternalStep -Label 'Provisioning isolated Python 3.12 runtime via uv' -Command 'uv' -Arguments @('python', 'install', '3.12')
    if ($rc -ne 0) { throw "uv python install 3.12 failed." }
    $venvOk = $false
    if (Test-Path $VenvPy) {
        & $VenvPy -c $PythonExactProbe 2>$null
        if ($LASTEXITCODE -eq 0) { $venvOk = $true }
    }
    if (-not $venvOk) {
        $rc = Invoke-ExternalStep -Label 'Creating Python 3.12 virtual environment' -Command 'uv' -Arguments @('venv', '--clear', '--python', '3.12', $VenvDir)
        if ($rc -ne 0) { throw "uv venv creation failed." }
    }
    $rc = Invoke-ExternalStep -Label 'Installing backend Python 3.12 dependencies' -Command 'uv' -Arguments @('pip', 'install', '--python', $VenvPy, '-r', (Join-Path $BackendDir 'requirements.txt'))
    if ($rc -ne 0) { throw "uv pip install requirements failed." }
    $rc = Invoke-ExternalStep -Label 'Installing ONX Manager backend package' -Command 'uv' -Arguments @('pip', 'install', '--python', $VenvPy, '--no-deps', '-e', $BackendDir)
    if ($rc -ne 0) { throw "uv pip install editable package failed." }
    Write-Ok "Python 3.12 backend environment ready"
} else {
    throw "uv could not be installed automatically. Install uv from https://docs.astral.sh/uv/ or Python 3.12 and re-run install.ps1."
}

# 2b. Provision standalone cloudflared for Cloudflare tunnels (never fatal)
Set-InstallStage 3 50
Write-Step "Provisioning portable cloudflared for Cloudflare tunnels..."
try {
    $null = Install-PortableCloudflared
} catch {
    Write-WarnLine "Portable cloudflared provisioning skipped: $($_.Exception.Message)"
    Write-WarnLine "Cloudflare tunnels will require a manual cloudflared install."
}

# 3. Build static frontend SPA bundle if missing (zero Node.js runtime dependency afterward)
Set-InstallStage 4 72
$DistIndex = Join-Path $FrontendDir 'dist\index.html'
$PortableNodeDir = Join-Path $InstallDir '.runtime\node'
$PortableNpmCmd = Join-Path $PortableNodeDir 'npm.cmd'
if (-not (Get-Command npm -ErrorAction SilentlyContinue) -and (Test-Path -LiteralPath $PortableNpmCmd)) {
    $env:PATH = "$PortableNodeDir;$env:PATH"
}
$BuildNeeded = $false
if (-not (Test-Path $DistIndex)) {
    $BuildNeeded = $true
} elseif ($RebuildUI) {
    if ((Get-Command npm -ErrorAction SilentlyContinue) -or (Test-Path -LiteralPath $PortableNpmCmd)) {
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
            Write-WarnLine "System Node.js does not meet the 20.19+/22.13+ floor; provisioning portable Node.js 22 LTS."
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
            $rc = Invoke-ExternalStep -Label 'Installing frontend build dependencies (npm ci)' -Command 'npm' -Arguments @('--prefix', $FrontendDir, 'ci', '--no-audit', '--no-fund')
            if ($rc -ne 0) {
                Write-WarnLine "npm ci failed; falling back to npm install..."
                $rc = Invoke-ExternalStep -Label 'Installing frontend build dependencies (npm install)' -Command 'npm' -Arguments @('--prefix', $FrontendDir, 'install', '--no-audit', '--no-fund')
                if ($rc -ne 0) { throw "npm install failed." }
            }
            $rc = Invoke-ExternalStep -Label 'Building production frontend SPA bundle' -Command 'npm' -Arguments @('--prefix', $FrontendDir, 'run', 'build')
            if ($rc -ne 0) { throw "npm run build failed." }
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
Set-InstallStage 5 82
$ConfigDir = Join-Path $BackendDir 'config'
New-Item -ItemType Directory -Force -Path $ConfigDir | Out-Null
New-Item -ItemType Directory -Force -Path (Join-Path $BackendDir 'data\servers') | Out-Null
New-Item -ItemType Directory -Force -Path (Join-Path $BackendDir 'data\backups') | Out-Null

$EnvFile = Join-Path $InstallDir '.env'
$DistDir = Join-Path $FrontendDir 'dist'
$DbPath = (Join-Path $BackendDir 'data\onx.db') -replace '\\', '/'
$JwtPath = (Join-Path $ConfigDir 'jwt_private_key.pem') -replace '\\', '/'
$BackupKeyPath = (Join-Path $ConfigDir 'backup_encryption_key.bin') -replace '\\', '/'
$MasterKekFile = Join-Path $ConfigDir 'master_kek.key'
$MasterKekPath = $MasterKekFile -replace '\\', '/'

if (-not (Test-Path -LiteralPath $MasterKekFile)) {
    $kekBytes = New-Object byte[] 32
    $rng = [System.Security.Cryptography.RandomNumberGenerator]::Create()
    try {
        $rng.GetBytes($kekBytes)
    } finally {
        $rng.Dispose()
    }
    $kekHex = ([System.BitConverter]::ToString($kekBytes) -replace '-', '').ToLowerInvariant()
    [System.IO.File]::WriteAllText($MasterKekFile, $kekHex + "`n", [System.Text.UTF8Encoding]::new($false))
}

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
ONX_MASTER_KEK_FILE=$MasterKekPath
"@
    # Write UTF-8 without BOM so PowerShell 5.1 does not corrupt the first env line
    [System.IO.File]::WriteAllText($EnvFile, $EnvContent + "`n", [System.Text.UTF8Encoding]::new($false))
    Write-Ok "Created $EnvFile"
} else {
    $existingEnv = [System.IO.File]::ReadAllText($EnvFile, [System.Text.UTF8Encoding]::new($false))
    $appendLines = @()
    if ($existingEnv -notmatch '(?m)^ONX_DEPLOYMENT_PROFILE=') {
        $appendLines += "ONX_DEPLOYMENT_PROFILE=$Mode"
    }
    if ($existingEnv -notmatch '(?m)^ONX_STATIC_DIR=') {
        $appendLines += "ONX_STATIC_DIR=$DistDir"
    }
    if ($existingEnv -notmatch '(?m)^ONX_MASTER_KEK') {
        $appendLines += "ONX_MASTER_KEK_FILE=$MasterKekPath"
    }
    if ($appendLines.Count -gt 0) {
        $prefix = if ($existingEnv.Length -gt 0 -and -not $existingEnv.EndsWith("`n")) { "`n" } else { "" }
        $updatedEnv = $existingEnv + $prefix + ($appendLines -join "`n") + "`n"
        [System.IO.File]::WriteAllText($EnvFile, $updatedEnv, [System.Text.UTF8Encoding]::new($false))
        Write-Ok "Preserved existing $EnvFile (ensured profile, static, and KEK config)"
    } else {
        Write-Ok "Preserved existing $EnvFile"
    }
}

$DockerDesktopExe = Join-Path ${env:ProgramFiles} 'Docker\Docker\Docker Desktop.exe'
$DockerCli = Get-Command docker -ErrorAction SilentlyContinue
$DockerDesktopInstalled = Test-Path -LiteralPath $DockerDesktopExe
$DockerRunning = $false
$DockerStatus = 'missing_or_failed'
if ($DockerCli) {
    if ((Invoke-NativeSilent 'docker' @('info')) -eq 0) { $DockerRunning = $true }
}

if ($DockerRunning) {
    $DockerStatus = 'running'
    Write-Ok "Docker engine is running"
} elseif ($DockerCli -or $DockerDesktopInstalled) {
    Write-Step "Starting Docker Desktop..."
    $desktopProcess = Get-Process -Name 'Docker Desktop' -ErrorAction SilentlyContinue
    if (-not $desktopProcess -and $DockerDesktopInstalled) {
        Start-Process -FilePath $DockerDesktopExe | Out-Null
    }
    if (Wait-ForDockerEngine -TimeoutSeconds 45) {
        $DockerStatus = 'running'
        Write-Ok "Docker engine is running"
    } else {
        $DockerStatus = 'installed_needs_start'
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
        $dockerInstallOk = Install-DockerDesktop
        if ($dockerInstallOk) {
            $dockerNowRunning = $false
            if (Get-Command docker -ErrorAction SilentlyContinue) {
                if ((Invoke-NativeSilent 'docker' @('info')) -eq 0) { $dockerNowRunning = $true }
            }
            if ($dockerNowRunning) {
                $DockerStatus = 'running'
                Write-Ok "Docker engine is running"
            } else {
                $DockerStatus = 'installed_needs_start'
            }
        } else {
            $DockerStatus = 'missing_or_failed'
        }
    } else {
        $DockerStatus = 'missing_or_failed'
        Write-WarnLine "Docker is required to run Minecraft servers, but it is not installed."
        Write-WarnLine "Install Docker Desktop manually: winget install -e --id Docker.DockerDesktop"
        Write-WarnLine "Or re-run the installer with: powershell -ExecutionPolicy Bypass -File .\install.ps1 -InstallDocker"
    }
}

Set-InstallStage 6 92
$AlembicExe = Join-Path $VenvDir 'Scripts\alembic.exe'
$env:ONX_DATABASE_URL = "sqlite+aiosqlite:///$DbPath"
$rc = Invoke-ExternalStep -Label 'Running Alembic database migrations' -Command $AlembicExe -Arguments @('upgrade', 'head') -WorkingDirectory $BackendDir
if ($rc -ne 0) { throw "alembic upgrade head failed." }

# 5. Create 'onx.cmd' CLI shim and Desktop / Start Menu shortcuts
Set-InstallStage 7 100
$UpdateDir = Join-Path $InstallDir '.onx-update'
New-Item -ItemType Directory -Force -Path $UpdateDir | Out-Null
$updateInfo = Get-Item -LiteralPath $UpdateDir -Force
if ($updateInfo.Attributes -band [IO.FileAttributes]::ReparsePoint) {
    throw 'Update state must not be a reparse point.'
}
$sid = [Security.Principal.WindowsIdentity]::GetCurrent().User.Value
& icacls.exe $UpdateDir /inheritance:r /grant:r "*${sid}:(OI)(CI)F" '*S-1-5-18:(OI)(CI)F' | Out-Null
if ($LASTEXITCODE -ne 0) { throw 'Could not protect private update state.' }
New-Item -ItemType File -Force -Path (Join-Path $UpdateDir 'native-v1') | Out-Null
New-Item -ItemType Directory -Force -Path $BinDir | Out-Null
$OnxCmdContent = @"
@echo off
chcp 65001 >nul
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
) else if /i "%CMD%"=="version" (
    "%VENV_PY%" "%ONX_HOME%\launcher.py" update status
) else (
    "%VENV_PY%" "%ONX_HOME%\launcher.py" %*
)
"@
$OnxCmdContent = ($OnxCmdContent -replace "`r?`n", "`r`n") + "`r`n"
# Write UTF-8 without BOM so cmd.exe handles non-ASCII paths cleanly without BOM errors
[System.IO.File]::WriteAllText($OnxCmd, $OnxCmdContent, (New-Object System.Text.UTF8Encoding($false)))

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

# 6. Auto-link %LOCALAPPDATA%\onx-manager junction for standalone Desktop .exe discovery
if ($env:LOCALAPPDATA) {
    $StandardDir = Join-Path $env:LOCALAPPDATA 'onx-manager'
    $normInstall = [System.IO.Path]::GetFullPath($InstallDir).TrimEnd('\', '/')
    $normStandard = [System.IO.Path]::GetFullPath($StandardDir).TrimEnd('\', '/')
    if (-not $normInstall.Equals($normStandard, [System.StringComparison]::OrdinalIgnoreCase)) {
        try {
            if (Test-Path -LiteralPath $StandardDir) {
                $existingItem = Get-Item -LiteralPath $StandardDir -Force
                if ($existingItem.Attributes -band [System.IO.FileAttributes]::ReparsePoint) {
                    [System.IO.Directory]::Delete($StandardDir)
                    New-Item -ItemType Junction -Path $StandardDir -Target $InstallDir | Out-Null
                    Write-Ok "Linked Desktop Launcher path: $StandardDir -> $InstallDir"
                } else {
                    Write-WarnLine "Standard Desktop Launcher directory already exists at $StandardDir (not a junction); leaving it untouched."
                    Write-WarnLine "The standalone ONX Desktop Launcher will look in $StandardDir unless ONX_INSTALL_DIR is set."
                }
            } else {
                $standardParent = Split-Path -Parent $StandardDir
                if ($standardParent -and -not (Test-Path -LiteralPath $standardParent)) {
                    New-Item -ItemType Directory -Force -Path $standardParent | Out-Null
                }
                New-Item -ItemType Junction -Path $StandardDir -Target $InstallDir | Out-Null
                Write-Ok "Linked Desktop Launcher path: $StandardDir -> $InstallDir"
            }
        } catch {
            Write-WarnLine "Could not link Desktop Launcher path ($StandardDir -> $InstallDir): $($_.Exception.Message)"
            Write-WarnLine "Set ONX_INSTALL_DIR=$InstallDir if using the standalone ONX Desktop Launcher."
        }
    }
}

$DisplayUrl = if ($Mode -eq 'vps') { "http://<your-server-ip>:$Port/" } else { "http://127.0.0.1:$Port/" }

Write-Host ""
Write-Host "  ONX Manager installed successfully ($Mode mode)!" -ForegroundColor Green
Write-Host "  Open via the 'ONX Manager (Web)' Desktop/Start Menu shortcut or run: onx open" -ForegroundColor White
Write-Host "  URL: $DisplayUrl" -ForegroundColor Cyan
if ($DockerStatus -ne 'running') {
    Write-Host ""
    Write-WarnLine "======================================================================"
    if ($DockerStatus -eq 'installed_needs_start') {
        Write-WarnLine "ACTION REQUIRED: Docker Desktop is installed, but not running yet."
    } else {
        Write-WarnLine "ACTION REQUIRED: Docker Desktop is required to run Minecraft servers on Windows."
    }
    Write-WarnLine "The panel UI will open, but containers cannot start until Docker is running."
    Write-WarnLine "Requirements: Windows 10 22H2 (build 19045+) or Windows 11 23H2 (build 22631+); Windows LTSC/LTSB is unsupported by Docker Desktop."
    Write-WarnLine "Install tip: run 'winget install -e --id Docker.DockerDesktop' (or download from docker.com), keep default Per-user settings, click Skip on sign-in, and start Docker Desktop before launching servers."
    Write-WarnLine "======================================================================"
}
Write-Host ""
