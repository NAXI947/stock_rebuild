# 人工对账：在本机运行，通过 SSH 把 live_follow_rebase.py 交给执行服务器以服务账号执行。
# 默认只读；确认对账表无误后加 -Apply 重建今日开盘基准；-Apply -Force 强制恢复（账本持股不改）。
param(
    [switch]$Apply,
    [switch]$AcceptDiff,
    [switch]$Force,
    [string]$Note = "",
    [string]$Server = "root@36.134.112.19"
)
$ErrorActionPreference = "Stop"
[Console]::OutputEncoding = [Text.Encoding]::UTF8
$OutputEncoding = [Text.Encoding]::UTF8
$script = Join-Path $PSScriptRoot "live_follow_rebase.py"
$opts = @()
if ($Apply) { $opts += "--apply" }
if ($AcceptDiff) { $opts += "--accept-diff" }
if ($Force) { $opts += "--force" }
if ($Note) { $opts += "--note '" + ($Note -replace "'", "") + "'" }
$remote = "runuser -u hermes_bridge -- /opt/hermes-signal-bridge/.venv/bin/python - " + ($opts -join " ")
Get-Content -Raw -Encoding utf8 $script | ssh -o BatchMode=yes $Server $remote
exit $LASTEXITCODE
