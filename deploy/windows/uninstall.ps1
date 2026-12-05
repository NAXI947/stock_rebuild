# 卸载程序与按钮；%LOCALAPPDATA%\HermesQmtBridge 下的配置、账本、私钥保留（如需删除请手动处理）
param([string]$InstallDir = (Join-Path $env:LOCALAPPDATA "Programs\HermesQmtBridge"))
if (Get-Process HermesQmtConsole -ErrorAction SilentlyContinue) { throw "请先断开并退出控制台" }
foreach ($dir in [Environment]::GetFolderPath("Desktop"), [Environment]::GetFolderPath("Programs")) {
    Remove-Item -Force -ErrorAction SilentlyContinue (Join-Path $dir "Hermes 交易链路控制台.lnk")
}
if (Test-Path $InstallDir) { Remove-Item -Recurse -Force $InstallDir }
Write-Output "已卸载 $InstallDir"
