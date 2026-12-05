# Hermes 交易链路控制台 安装脚本（新电脑）
# 用法：双击 install.cmd，或 powershell -ExecutionPolicy Bypass -File install.ps1 [-QmtDir D:\XTQMT] [-KeyFile <私钥>] [-ImportState <状态包.zip>]
param(
    [string]$QmtDir = "",
    [string]$KeyFile = "",
    [string]$AccountTail = "9072",
    [string]$InstallDir = (Join-Path $env:LOCALAPPDATA "Programs\HermesQmtBridge"),
    [string]$ImportState = "",
    [switch]$Force,
    [switch]$NoShortcut,
    [switch]$SkipCheck
)
$ErrorActionPreference = "Stop"
$pkg = Split-Path -Parent $MyInvocation.MyCommand.Path
$data = Join-Path $env:LOCALAPPDATA "HermesQmtBridge"
function Step($t) { Write-Host ""; Write-Host "== $t" -ForegroundColor Cyan }

# 0. 不允许在控制台运行时覆盖
if (Get-Process HermesQmtConsole -ErrorAction SilentlyContinue) { throw "请先在控制台点「断开」并「退出控制台」，再安装" }

Step "1/6 QMT 安装目录"
if (-not $QmtDir) {
    foreach ($c in "D:\XTQMT", "C:\XTQMT", "D:\迅投极速交易终端", "C:\迅投极速交易终端") { if (Test-Path (Join-Path $c "userdata")) { $QmtDir = $c; break } }
    $ans = Read-Host "QMT 安装目录 [$QmtDir]"
    if ($ans) { $QmtDir = $ans }
}
$logDir = Join-Path $QmtDir "userdata\log"
if (-not (Test-Path $logDir)) { Write-Warning "$logDir 尚不存在：登录 QMT 并运行一次模型后会生成" }
Write-Host "QMT 日志目录：$logDir"

Step "2/6 复制程序到 $InstallDir"
$app = Join-Path $InstallDir "app"
if (Test-Path $app) { Remove-Item -Recurse -Force $app }
New-Item -ItemType Directory -Force $InstallDir | Out-Null
Copy-Item -Recurse (Join-Path $pkg "app") $app
Copy-Item -Recurse -Force (Join-Path $pkg "qmt_models") $InstallDir
Copy-Item -Force (Join-Path $pkg "VERSION.txt") $InstallDir
$exe = Join-Path $app "HermesQmtConsole.exe"

if ($ImportState) {
    Step "导入旧电脑状态 $ImportState"
    Expand-Archive -Force $ImportState $data
}

Step "3/6 SFTP 私钥与服务器指纹"
$keyDir = Join-Path $data "hermes-auto"
New-Item -ItemType Directory -Force $keyDir | Out-Null
$keyDst = Join-Path $keyDir "sftp_ed25519"
if (-not (Test-Path $keyDst) -or $KeyFile) {
    if (-not $KeyFile) { $KeyFile = Read-Host "SFTP 私钥文件路径（旧电脑 %LOCALAPPDATA%\HermesQmtBridge\hermes-auto\sftp_ed25519）" }
    if (-not (Test-Path $KeyFile)) { throw "私钥文件不存在：$KeyFile" }
    Copy-Item -Force $KeyFile $keyDst
}
icacls $keyDst /inheritance:r /grant:r "$($env:USERNAME):(R,W)" | Out-Null
$known = Join-Path $keyDir "known_hosts"
if (-not (Test-Path $known) -or $Force) { Copy-Item -Force (Join-Path $pkg "templates\known_hosts") $known }

Step "4/6 生成配置（已存在的保留，-Force 覆盖）"
function WriteConfig($tpl, $dst) {
    if ((Test-Path $dst) -and -not $Force) { Write-Host "保留 $dst"; return }
    New-Item -ItemType Directory -Force (Split-Path $dst) | Out-Null
    $t = Get-Content -Raw -Encoding utf8 (Join-Path $pkg "templates\$tpl")
    $t = $t.Replace("{{DATA}}", ($data -replace '\\', '\\')).Replace("{{LOGDIR}}", ($logDir -replace '\\', '\\')).Replace("{{TAIL}}", $AccountTail)
    [IO.File]::WriteAllText($dst, $t, (New-Object Text.UTF8Encoding $false))
    Write-Host "写入 $dst"
}
WriteConfig "pos-sync.config.json" (Join-Path $data "pos-sync\config.json")
WriteConfig "relay.config.json" (Join-Path $data "relay\config.json")
[IO.File]::WriteAllText((Join-Path $data "relay\link_state.json"), '{"state":"STOPPED","source":"install"}', (New-Object Text.UTF8Encoding $false))

Step "5/6 桌面与开始菜单按钮"
$shell = New-Object -ComObject WScript.Shell
if (-not $NoShortcut) {
foreach ($dir in [Environment]::GetFolderPath("Desktop"), [Environment]::GetFolderPath("Programs")) {
    $lnk = $shell.CreateShortcut((Join-Path $dir "Hermes 交易链路控制台.lnk"))
    $lnk.TargetPath = $exe
    $lnk.WorkingDirectory = $app
    $lnk.IconLocation = "$exe,0"
    $lnk.Description = "Hermes 交易链路控制台：持仓同步 + 全自动交易链路"
    $lnk.Save()
}
Write-Host "已创建「Hermes 交易链路控制台」按钮"
}

Step "6/6 环境自检"
if (-not $SkipCheck) { Start-Process -Wait $exe -ArgumentList "--check" }
Write-Host ""
Write-Host "完成。下一步：QMT 模型交易中粘贴并运行 $InstallDir\qmt_models 下两个模型，然后双击桌面「Hermes 交易链路控制台」→「连接」。" -ForegroundColor Green
