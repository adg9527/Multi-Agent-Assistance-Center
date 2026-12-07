# 启动 Agent 终端会话窗口 (Claude / Codex / OpenCode / Command Code ...)
# 用法: powershell -ExecutionPolicy Bypass -File launcher\start-agents.ps1 [-DryRun]

param([switch]$DryRun)

. (Join-Path $PSScriptRoot 'common.ps1')

$root = Get-HubRoot
$registry = Read-Registry (Join-Path $PSScriptRoot 'agents.json')
$entries = Get-Entries $registry

Write-Header 'Agent Hub - Agent 终端启动器' "项目根目录: $root"

Write-Host '  可用 Agent 终端:' -ForegroundColor DarkGray
Show-Entries $entries 'windowTitle' 'description'

$raw = Read-Host '请选择要打开的 Agent 终端'
$chosen = @(Resolve-Selection -Raw $raw -Entries $entries)

if ($chosen.Count -eq 0) {
    Write-Host '  未选择任何 Agent，退出。' -ForegroundColor DarkGray
    exit 0
}

# 逐个检查可执行文件是否可用
Write-Host ''
$runnable = @()
foreach ($c in $chosen) {
    $exe = $c.agent
    if (-not (Test-CommandExists $exe)) {
        Write-Host ("  跳过 {0}: PATH 中找不到 '{1}'" -f $c.windowTitle, $exe) -ForegroundColor Yellow
        continue
    }
    $runnable += $c
}

if ($runnable.Count -eq 0) {
    Write-Host '  没有可启动的 Agent (可执行文件均缺失)。' -ForegroundColor Red
    exit 1
}

Write-Host ''
Write-Host ("  将打开 {0} 个终端窗口:" -f $runnable.Count) -ForegroundColor Cyan
foreach ($c in $runnable) {
    $dir = $c.workdir
    if ($dir -eq '.') { $dir = $root } else { $dir = (Join-Path $root $dir) }
    Write-Host ("    [{0}] {1}" -f $c.tier, $c.windowTitle) -ForegroundColor White
    Write-Host ("           {0}" -f $dir) -ForegroundColor DarkGray
}
Write-Host ''

$confirm = Read-Host '确认打开? (Y/n)'
if ($confirm -ne '' -and $confirm.ToLowerInvariant() -ne 'y' -and $confirm.ToLowerInvariant() -ne 'yes') {
    Write-Host '  已取消。' -ForegroundColor DarkGray
    exit 0
}

Write-Host ''
foreach ($c in $runnable) {
    $dir = $c.workdir
    if ($dir -eq '.') { $dir = $root } else { $dir = (Join-Path $root $dir) }
    Start-TitledWindow -Id $c.id -Title $c.windowTitle -WorkingDirectory $dir `
        -Command $c.command -DryRun:$DryRun
    Start-Sleep -Milliseconds 400
}

Write-Host ''
if ($DryRun) {
    Write-Host '  [DryRun] 完成，未实际打开窗口。' -ForegroundColor Yellow
}
else {
    Write-Host '  已提交窗口启动请求。' -ForegroundColor Green
}
