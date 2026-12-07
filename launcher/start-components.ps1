# 启动 Agent Hub 组件（拓扑/接入源/消费者）
# 用法: powershell -ExecutionPolicy Bypass -File launcher\start-components.ps1 [-DryRun]

param([switch]$DryRun)

. (Join-Path $PSScriptRoot 'common.ps1')

$root = Get-HubRoot
$registry = Read-Registry (Join-Path $PSScriptRoot 'components.json')
$entries = Get-Entries $registry

Write-Header 'Agent Hub - 组件启动器' "项目根目录: $root"

if ($DryRun) {
    Write-Host '  [DryRun] 只打印将执行的命令，不真正启动' -ForegroundColor Yellow
    Write-Host ''
}

# 先检查运行环境
$envFile = Join-Path $root '.env'
if (-not (Test-Path -LiteralPath $envFile)) {
    Write-Host "  警告: 未找到 .env，将使用默认配置" -ForegroundColor Yellow
}
if (-not (Test-CommandExists 'python')) {
    Write-Host '  错误: PATH 中找不到 python' -ForegroundColor Red
    exit 1
}

Show-Entries $entries
$raw = Read-Host '请选择要启动的组件'
$chosen = @(Resolve-Selection -Raw $raw -Entries $entries)

if ($chosen.Count -eq 0) {
    Write-Host '  未选择任何组件，退出。' -ForegroundColor DarkGray
    exit 0
}

Write-Host ''
Write-Host ("  将启动 {0} 个组件:" -f $chosen.Count) -ForegroundColor Cyan
foreach ($c in $chosen) {
    Write-Host ("    - {0}  ({1})" -f $c.name, $c.id) -ForegroundColor White
}
Write-Host ''

$confirm = Read-Host '确认启动? (Y/n)'
if ($confirm -ne '' -and $confirm.ToLowerInvariant() -ne 'y' -and $confirm.ToLowerInvariant() -ne 'yes') {
    Write-Host '  已取消。' -ForegroundColor DarkGray
    exit 0
}

Write-Host ''
# 拓扑声明是其它组件的前置条件，若未选则先跑一次
$hasDeclare = $false
foreach ($c in $chosen) { if ($c.id -eq 'declare') { $hasDeclare = $true } }
if (-not $hasDeclare) {
    Write-Host '  先执行拓扑声明 (declare)...' -ForegroundColor DarkGray
    if (-not $DryRun) {
        Push-Location $root
        try { & python -u -m agent_hub.cli declare } finally { Pop-Location }
    }
    else {
        Write-Host '    [DryRun] python -u -m agent_hub.cli declare' -ForegroundColor DarkGray
    }
}

foreach ($c in $chosen) {
    if ($c.id -eq 'declare') { continue }
    Start-TitledWindow -Id $c.id -Title ("AgentHub - " + $c.name) -WorkingDirectory $root `
        -Command $c.command -DryRun:$DryRun
}

Write-Host ''
if ($DryRun) {
    Write-Host '  [DryRun] 完成，未实际启动任何进程。' -ForegroundColor Yellow
}
else {
    Write-Host '  已提交启动请求。各组件在独立窗口运行。' -ForegroundColor Green
}
