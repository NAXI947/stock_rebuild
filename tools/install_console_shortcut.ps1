# Creates the "Hermes 交易链路控制台" button (Desktop + Start menu) for the repository console.
# Usage: powershell -ExecutionPolicy Bypass -File tools\install_console_shortcut.ps1 [-Python <pythonw.exe>]
param(
    [string]$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path,
    [string]$Python = ""
)
$ErrorActionPreference = "Stop"
if (-not $Python) {
    foreach ($c in @((Join-Path $RepoRoot ".venv\Scripts\pythonw.exe"), (Join-Path $RepoRoot "..\.venv\Scripts\pythonw.exe"))) {
        if (Test-Path $c) { $Python = (Resolve-Path $c).Path; break }
    }
}
if (-not $Python -or -not (Test-Path $Python)) { throw "pythonw.exe not found; pass -Python <path>" }
$config = Join-Path $env:LOCALAPPDATA "HermesQmtBridge\pos-sync\config.json"
$icon = Join-Path $RepoRoot "qmt_bridge\assets\hermes_console.ico"
$name = "Hermes 交易链路控制台.lnk"
$targets = @(
    (Join-Path ([Environment]::GetFolderPath("Desktop")) $name),
    (Join-Path ([Environment]::GetFolderPath("Programs")) $name)
)
$shell = New-Object -ComObject WScript.Shell
foreach ($path in $targets) {
    $lnk = $shell.CreateShortcut($path)
    $lnk.TargetPath = $Python
    $lnk.Arguments = "-B -m qmt_bridge.sync_panel --config `"$config`""
    $lnk.WorkingDirectory = $RepoRoot
    if (Test-Path $icon) { $lnk.IconLocation = "$icon,0" }
    $lnk.Description = "Hermes 交易链路控制台：持仓同步 + 全自动交易链路"
    $lnk.WindowStyle = 1
    $lnk.Save()
    Write-Output "shortcut: $path"
}
Write-Output "target: $Python"
Write-Output "workdir: $RepoRoot"
