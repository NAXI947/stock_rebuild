# 旧电脑导出状态（配置、本地账本、收盘快照标记），不含私钥和日志。
# 先在控制台「断开」，等在途委托为 0，再「退出控制台」，然后运行本脚本。
param([string]$Out = (Join-Path ([Environment]::GetFolderPath("Desktop")) ("HermesQmtState-" + (Get-Date -Format yyyyMMdd-HHmm) + ".zip")))
$ErrorActionPreference = "Stop"
if (Get-Process HermesQmtConsole, pythonw -ErrorAction SilentlyContinue | Where-Object { $_.MainWindowTitle -like "Hermes*" }) { throw "请先退出控制台" }
$data = Join-Path $env:LOCALAPPDATA "HermesQmtBridge"
$status = Join-Path $data "relay\status.json"
if (Test-Path $status) {
    $s = Get-Content -Raw $status | ConvertFrom-Json
    if ($s.open_orders -gt 0) { throw "仍有 $($s.open_orders) 笔在途委托，不能迁移" }
}
$tmp = Join-Path $env:TEMP ("hermes-state-" + [guid]::NewGuid())
New-Item -ItemType Directory $tmp | Out-Null
Get-ChildItem -Recurse -File $data | Where-Object {
    $_.FullName -notmatch '\\_archive\\' -and $_.Name -notmatch '(ed25519|id_rsa|\.log$|\.tmp$)'
} | ForEach-Object {
    $rel = $_.FullName.Substring($data.Length + 1)
    $dst = Join-Path $tmp $rel
    New-Item -ItemType Directory -Force (Split-Path $dst) | Out-Null
    Copy-Item $_.FullName $dst
}
Compress-Archive -Path (Join-Path $tmp "*") -DestinationPath $Out -Force
Remove-Item -Recurse -Force $tmp
Write-Output "已导出：$Out（新电脑安装时用 -ImportState 导入；私钥单独拷贝）"
