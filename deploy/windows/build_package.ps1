# Build the portable Windows package: HermesQmtBridge-<version>-<commit>.zip
# Usage: powershell -ExecutionPolicy Bypass -File deploy\windows\build_package.ps1 -Python <build venv python.exe>
param(
    [Parameter(Mandatory = $true)][string]$Python,
    [string]$Out = "",
    [string]$KnownHosts = (Join-Path $env:LOCALAPPDATA "HermesQmtBridge\hermes-auto\known_hosts")
)
$ErrorActionPreference = "Stop"
$here = Split-Path -Parent $MyInvocation.MyCommand.Path
$repo = (Resolve-Path (Join-Path $here "..\..")).Path
if (-not $Out) { $Out = Join-Path (Split-Path -Parent $repo) "dist" }
Push-Location $repo
try {
    $commit = (git rev-parse --short HEAD).Trim()
    $dirty = (git status --porcelain -- qmt_bridge tools deploy/windows) -ne $null
    $version = (& $Python -c "import sys; sys.path.insert(0, '.'); from qmt_bridge.version import VERSION; print(VERSION.split()[-1])").Trim()
    $name = "HermesQmtBridge-$version-$commit" + $(if ($dirty) { "-dirty" } else { "" })
    $work = Join-Path $Out "build-$commit"
    $stage = Join-Path $Out $name
    if (Test-Path $stage) { Remove-Item -Recurse -Force $stage }
    New-Item -ItemType Directory -Force $work, $stage | Out-Null

    & $Python -m PyInstaller --noconfirm --clean --windowed --name HermesQmtConsole `
        --icon "$repo\qmt_bridge\assets\hermes_console.ico" `
        --add-data "$repo\qmt_bridge\assets;qmt_bridge\assets" `
        --paths "$repo" `
        --hidden-import qmt_bridge.sync_panel --hidden-import qmt_bridge.pending_relay `
        --hidden-import qmt_bridge.self_check --hidden-import qmt_bridge.tray `
        --hidden-import tools.qmt_pos_sftp_sync --hidden-import tools.qmt_pos_log_reader `
        --hidden-import win32gui --hidden-import win32con --hidden-import win32api `
        --distpath (Join-Path $work "dist") --workpath (Join-Path $work "build") --specpath $work `
        "$repo\deploy\windows\hermes_console_entry.py"
    if ($LASTEXITCODE -ne 0) { throw "PyInstaller failed" }

    Copy-Item -Recurse (Join-Path $work "dist\HermesQmtConsole") (Join-Path $stage "app")
    New-Item -ItemType Directory -Force (Join-Path $stage "qmt_models"), (Join-Path $stage "templates") | Out-Null
    Copy-Item qmt_bridge\shm_reader_model.py (Join-Path $stage "qmt_models\SHM_READER_MODEL.py")
    Copy-Item qmt_bridge\qmt_position_readonly_model.py (Join-Path $stage "qmt_models\QMT_POSITION_READONLY_MODEL.py")
    Copy-Item deploy\windows\templates\* (Join-Path $stage "templates")
    foreach ($f in "install.ps1", "install.cmd", "uninstall.ps1", "export_state.ps1", "README-安装说明.md") {
        Copy-Item (Join-Path "deploy\windows" $f) $stage
    }
    if (Test-Path $KnownHosts) { Copy-Item $KnownHosts (Join-Path $stage "templates\known_hosts") }
    else { Write-Warning "known_hosts not found: the installer will ask for it" }
    Set-Content -Encoding ascii (Join-Path $stage "VERSION.txt") "$version $commit $(Get-Date -Format s)"

    $sums = Get-ChildItem -Recurse -File $stage | Where-Object { $_.Name -ne "SHA256SUMS" } | ForEach-Object {
        "{0}  {1}" -f (Get-FileHash -Algorithm SHA256 $_.FullName).Hash.ToLower(), $_.FullName.Substring($stage.Length + 1)
    }
    Set-Content -Encoding utf8 (Join-Path $stage "SHA256SUMS") $sums
    $zip = "$stage.zip"
    if (Test-Path $zip) { Remove-Item -Force $zip }
    Compress-Archive -Path (Join-Path $stage "*") -DestinationPath $zip
    Write-Output "package: $zip"
    Write-Output ("sha256: " + (Get-FileHash -Algorithm SHA256 $zip).Hash.ToLower())
}
finally { Pop-Location }
