# 第②层扫描：这些环境变量"应该没有"，先把它证成"确实没有"
#
# 用法：powershell -ExecutionPolicy Bypass -File deploy\check_env.ps1
# 判据：全部 not set / 空 才算过；任何一项非空就红——它意味着这台机器在悄悄出网
#
# 为什么单独有这一步：pip 装进来的遥测包（langsmith / posthog / otel）
# 不读项目配置、只读环境变量，出网失败也只打一行 warning。
# 「离线能跑」如果不先扫这一层，断网测试就是自证清白。

$ErrorActionPreference = 'Continue'
$bad = 0

$names = @(
    'LANGCHAIN_TRACING_V2', 'LANGCHAIN_ENDPOINT', 'LANGCHAIN_API_KEY', 'LANGCHAIN_PROJECT',
    'ANONYMIZED_TELEMETRY', 'POSTHOG_API_KEY', 'POSTHOG_HOST',
    'OTEL_EXPORTER_OTLP_ENDPOINT', 'OTEL_EXPORTER_OTLP_HEADERS', 'OTEL_SDK_DISABLED',
    'HTTP_PROXY', 'HTTPS_PROXY', 'ALL_PROXY', 'NO_PROXY',
    'DEEPSEEK_API_KEY', 'OPENAI_API_KEY', 'FDE_API_KEY'
)

Write-Host "== 进程环境变量 ==" -ForegroundColor Cyan
foreach ($n in $names) {
    $v = [Environment]::GetEnvironmentVariable($n, 'Process')
    if ([string]::IsNullOrWhiteSpace($v)) {
        Write-Host ("  [ok]   {0}  not set" -f $n)
    } else {
        $shown = if ($n -match 'KEY|SECRET|TOKEN') { '<set, hidden>' } else { $v }
        Write-Host ("  [RED]  {0}  = {1}" -f $n, $shown) -ForegroundColor Red
        $bad++
    }
}

Write-Host "`n== 用户级（会影响新开进程）==" -ForegroundColor Cyan
foreach ($n in $names) {
    $v = [Environment]::GetEnvironmentVariable($n, 'User')
    if (-not [string]::IsNullOrWhiteSpace($v)) {
        Write-Host ("  [RED]  {0} 在用户级已设置" -f $n) -ForegroundColor Red
        $bad++
    }
}

$root = Split-Path -Parent $PSScriptRoot
$envFile = Join-Path $root '.env'
Write-Host "`n== .env 里是否夹带遥测/代理 ==" -ForegroundColor Cyan
if (Test-Path -LiteralPath $envFile) {
    $hits = Select-String -LiteralPath $envFile -Pattern '^\s*(LANGCHAIN_|ANONYMIZED_|POSTHOG_|OTEL_|HTTP_PROXY|HTTPS_PROXY|ALL_PROXY)' -ErrorAction SilentlyContinue
    if ($hits) {
        foreach ($h in $hits) { Write-Host ("  [RED]  .env 第 {0} 行：{1}" -f $h.LineNumber, ($h.Line -split '=')[0]) -ForegroundColor Red; $bad++ }
    } else {
        Write-Host "  [ok]   .env 无遥测/代理键"
    }
} else {
    Write-Host "  [!]    没有 .env（还没配置过）" -ForegroundColor Yellow
}

Write-Host ""
if ($bad -eq 0) {
    Write-Host "[ALL PASS] 第②层干净：没有进程/用户级遥测与代理变量" -ForegroundColor Green
    exit 0
} else {
    Write-Host "[FAIL] $bad 处需要处理。清单上非空的那几项，就是断网测试的假阳性来源" -ForegroundColor Red
    exit 1
}
