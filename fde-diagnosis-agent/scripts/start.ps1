# 一键起环境：检查依赖 → 起 mock QMS(8010) → 起 Web(8020) → 健康检查
#
# 用法：
#   powershell -ExecutionPolicy Bypass -File scripts\start.ps1
#   powershell -ExecutionPolicy Bypass -File scripts\start.ps1 -Open   # 起完自动开浏览器
#
# 说明：
#   - PostgreSQL 需已作为服务运行（本例 postgresql-x64-18），脚本只做连通性检查，不负责启动它
#   - Ollama 只在 search_manual 用到（nomic-embed-text），不在跑时给警告但不停下——
#     诊断链路本身走 DeepSeek API，不受影响

param(
    [switch]$Open,
    [int]$QmsPort = 8010,
    [int]$WebPort = 8020,
    # 进程级并发上限：一轮诊断 26–122 s，超出的请求让 uvicorn 直接回 503，
    # 不进队列、不去抢线程池那 40 个位置。本机演示 12 足够，真交付按机器核数调。
    [int]$MaxConcurrency = 12
)

$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
$py = Join-Path $root 'venv\Scripts\python.exe'

if (-not (Test-Path -LiteralPath $py)) {
    Write-Host "[X] 找不到 venv: $py" -ForegroundColor Red
    Write-Host "    先建虚拟环境并装依赖: python -m venv venv; & venv\Scripts\python.exe -m pip install -r requirements.txt"
    exit 1
}

function Test-Port([int]$port) {
    $c = Get-NetTCPConnection -LocalPort $port -State Listen -ErrorAction SilentlyContinue
    return [bool]$c
}

# 端口被占时的判断（F7/F10，2026-12-02）：
# 原来的写法是「端口在听 → [skip] 已在运行」——这一句把「跑的是旧代码」变成了静默通过。
# 现场形态：14:00 起了一个 8010，16:00 改完 mock_qms，17:00 重跑验证，start.ps1 说
# 「已在运行」，评测连的还是 14:00 那份建单逻辑，报告却写着新 code_hash。
#
# 所以占用时不再默认放行：拿它 /health 里的 stamp（进程启动时算的指纹）跟磁盘现算的
# 比，不等就报错退出。宁可挡住一次启动，也不要让一轮评测悄悄测错对象。
function Get-PortOwner([int]$port) {
    $c = Get-NetTCPConnection -LocalPort $port -State Listen -ErrorAction SilentlyContinue |
         Select-Object -First 1
    if (-not $c) { return $null }
    $p = Get-CimInstance Win32_Process -Filter "ProcessId=$($c.OwningProcess)" -ErrorAction SilentlyContinue
    $cmd = ''
    if ($p) { $cmd = $p.CommandLine }
    return [pscustomobject]@{ Id = $c.OwningProcess; Cmd = $cmd }
}

function Get-HealthStamp([int]$port) {
    try {
        $b = Invoke-RestMethod -Uri "http://127.0.0.1:$port/health" -TimeoutSec 5
    } catch { return $null }
    # 两个服务的返回体形状不同：mock QMS 包在 data 里，Web 是平铺的
    if ($b.data -and $b.data.stamp) { return $b.data.stamp }
    if ($b.stamp) { return $b.stamp }
    return $null
}

function Get-CodeHashHere {
    $h = & $py -X utf8 -c "from app.meta import code_hash; print(code_hash())" 2>$null
    if ($LASTEXITCODE -ne 0 -or -not $h) { return $null }
    return $h.Trim()
}

function Assert-PortReusable([int]$port, [string]$name) {
    # 端口空着 → 可以直接起
    if (-not (Test-Port $port)) { return $true }

    $o = Get-PortOwner $port
    Write-Host "[!] $name 端口 $port 已被 PID $($o.Id) 占用" -ForegroundColor Yellow
    if ($o.Cmd) { Write-Host "    $($o.Cmd.Trim())" }

    $here = Get-CodeHashHere
    $proc = Get-HealthStamp $port
    if (-not $here) {
        Write-Host "[X] 算不出本机当前 code_hash（venv 里的 python 调不通），无法判断占用的进程是哪一版" -ForegroundColor Red
        return $false
    }
    if (-not $proc) {
        Write-Host "[X] 该进程的 /health 报不出 stamp：跑的是旧版代码，或不是从这棵树起的。" -ForegroundColor Red
        Write-Host "    先停掉它（Stop-Process -Id $($o.Id)），再重跑本脚本。" -ForegroundColor Red
        return $false
    }
    if ($proc.code_hash -ne $here) {
        Write-Host "[X] 该进程跑的是旧代码：进程 code_hash=$($proc.code_hash)，当前磁盘 $here" -ForegroundColor Red
        Write-Host "    它会把「旧逻辑」的结果记在「新代码」名下，所以这次不放行。先停掉它再重跑。" -ForegroundColor Red
        return $false
    }
    Write-Host "[ok] $name 已在 $port 运行，且与当前代码同版（code_hash=$here）"
    return $true
}

function Test-Http([string]$url) {
    try {
        $r = Invoke-WebRequest -Uri $url -UseBasicParsing -TimeoutSec 5
        return $r.StatusCode -eq 200
    } catch {
        return $false
    }
}

Write-Host "== 环境检查 ==" -ForegroundColor Cyan

# psql 从哪找：显式变量 → PATH → 常见安装位置。
# 原来这里写死 E:\POSTGRESQL\bin\psql.exe（本机的位置），换台机器第一条检查就红，
# 而那句红是"我的环境"，会被误读成"项目坏了"。找不到就明说怎么指。
function Find-Psql {
    if ($env:FDE_PSQL -and (Test-Path -LiteralPath $env:FDE_PSQL)) { return $env:FDE_PSQL }
    $cmd = Get-Command psql -ErrorAction SilentlyContinue
    if ($cmd) { return $cmd.Source }
    $cand = @('E:\POSTGRESQL\bin\psql.exe')
    foreach ($v in 18, 17, 16, 15) {
        $cand += Join-Path $env:ProgramFiles "PostgreSQL\$v\bin\psql.exe"
    }
    foreach ($p in $cand) {
        if (Test-Path -LiteralPath $p) { return $p }
    }
    return $null
}

# 1) PostgreSQL
$psql = Find-Psql
$pgOk = $false
if (-not $psql) {
    Write-Host "[!] 找不到 psql：PATH 里没有，常见安装位置也没有。设 `$env:FDE_PSQL=<psql 路径> 后重跑" -ForegroundColor Yellow
}
# 密码：外面已经设过就不覆盖（有人用 .pgpass 或非默认库）
if (-not $env:PGPASSWORD) { $env:PGPASSWORD = 'postgres' }
if ($psql) {
    try {
        $pg = & $psql -h localhost -p 5432 -U postgres -d fde_rag -t -c "select count(*) from devices;" 2>$null
        if ($LASTEXITCODE -eq 0) {
            $pgOk = $true
            Write-Host "[ok] PostgreSQL 可达，devices 表 $($pg.Trim()) 行"
        }
    } catch { }
}
if ($psql -and -not $pgOk) {
    Write-Host "[!] PostgreSQL 连不上（fde_rag 库）。先建库并导入：" -ForegroundColor Yellow
    Write-Host "    createdb -h localhost -U postgres fde_rag"
    Write-Host "    psql -h localhost -U postgres -d fde_rag -f data\schema.sql      # 含 CREATE EXTENSION vector"
    Write-Host "    psql -h localhost -U postgres -d fde_rag -f data\seed\002_data.sql"
}

# 2) Ollama（只影响 search_manual）
if (Test-Http "http://localhost:11434/api/tags") {
    Write-Host "[ok] Ollama 可达（search_manual 可用）"
} else {
    Write-Host "[!] Ollama 未运行：search_manual 会失败，冲突检测类问题演示受限" -ForegroundColor Yellow
}

# 3) 模型 key —— key 可能来自两处，必须都认
#    项目根 .env（换 provider 后写这里，FDE_API_KEY / DEEPSEEK_API_KEY）
#    w0\.env（W0 阶段留下的 DEEPSEEK_API_KEY）
# 只查 w0\.env 会在切到中转站/本地后误报"诊断会失败"。
$rootEnv = Join-Path $root '.env'
$w0Env  = Join-Path $root 'w0\.env'

function Get-EnvVal([string]$file, [string]$name) {
    if (-not (Test-Path -LiteralPath $file)) { return $null }
    $line = Select-String -LiteralPath $file -Pattern "^$name=(.+)$" -ErrorAction SilentlyContinue
    if ($line) { return $line.Matches[0].Groups[1].Value.Trim() }
    return $null
}

$keyOk  = $false
$keySrc = ''
if ((Get-EnvVal $rootEnv 'FDE_API_KEY') -or (Get-EnvVal $rootEnv 'DEEPSEEK_API_KEY')) {
    $keyOk = $true; $keySrc = '.env'
} elseif (Get-EnvVal $w0Env 'DEEPSEEK_API_KEY') {
    $keyOk = $true; $keySrc = 'w0\.env'
}

$prov  = Get-EnvVal $rootEnv 'FDE_PROVIDER'
if (-not $prov) { $prov = 'deepseek' }
$model = Get-EnvVal $rootEnv 'FDE_MODEL'
$base  = Get-EnvVal $rootEnv 'FDE_BASE_URL'
# 不用 ?? ：PowerShell 5.1 没有空值合并运算符，写上去会直接语法报错
if (-not $model) { $model = '默认' }
if (-not $base)  { $base  = '默认' }

if ($prov -eq 'ollama') {
    Write-Host "[i] provider=ollama，本地模型不需要 key"
} elseif ($keyOk) {
    Write-Host "[ok] key 已配置（$keySrc），provider=$prov model=$model base=$base"
} else {
    Write-Host "[!] 两个 .env 里都没有 key（FDE_API_KEY / DEEPSEEK_API_KEY），诊断会失败" -ForegroundColor Yellow
}

Write-Host "`n== 启动服务 ==" -ForegroundColor Cyan

# 身份：本机演示没有客户 IdP/网关，所以显式关掉校验（代码默认是 gateway = fail-closed，
# 忘了配就是 401 而不是放行）。这一行就是「演示配置」的全部，改回 gateway 只需删掉它。
$env:FDE_AUTH = 'off'

# mock QMS
if (Test-Port $QmsPort) {
    if (-not (Assert-PortReusable $QmsPort 'mock QMS')) { exit 1 }
} else {
    $p = Start-Process -FilePath $py `
        -ArgumentList '-m', 'uvicorn', 'mock_qms.server:app', '--host', '127.0.0.1', '--port', "$QmsPort" `
        -WorkingDirectory $root -WindowStyle Hidden -PassThru
    Start-Sleep -Seconds 3
    if (Test-Http "http://127.0.0.1:$QmsPort/health") {
        $s = Get-HealthStamp $QmsPort
        Write-Host "[ok] mock QMS 已启动 (PID $($p.Id))"
        if ($s) { Write-Host "     进程指纹 code_hash=$($s.code_hash) commit=$($s.commit)：评测起跑前会再核一次" }
    } else {
        Write-Host "[X] mock QMS 启动失败" -ForegroundColor Red
    }
}

# Web
if (Test-Port $WebPort) {
    if (-not (Assert-PortReusable $WebPort 'Web')) { exit 1 }
} else {
    $p2 = Start-Process -FilePath $py `
        -ArgumentList '-m', 'uvicorn', 'app.web.server:app', '--host', '127.0.0.1', '--port', "$WebPort", `
                      '--limit-concurrency', "$MaxConcurrency", '--timeout-graceful-shutdown', '30' `
        -WorkingDirectory $root -WindowStyle Hidden -PassThru
    Start-Sleep -Seconds 4
    if (Test-Http "http://127.0.0.1:$WebPort/") {
        Write-Host "[ok] Web 已启动 (PID $($p2.Id))"
    } else {
        Write-Host "[X] Web 启动失败" -ForegroundColor Red
    }
}

$url = "http://127.0.0.1:$WebPort"
# 身份模式必须当场看得见：现场页面若报 401，就是这里的 mode 不是 off
try {
    $w = Invoke-RestMethod -Uri "$url/api/whoami" -TimeoutSec 5
    Write-Host "[ok] 鉴权模式=$($w.mode)（本机演示；生产用 gateway，缺身份头即 401）"
} catch {
    Write-Host "[X] /api/whoami 不通：可能 8020 跑的是旧代码或 gateway 模式的老进程，重启它" -ForegroundColor Red
}
# 并发闸必须当场看得见：超出的请求是 503（进程级）或 409（同一会话），不是无限等待
Write-Host "[ok] 并发闸=$MaxConcurrency 进程级（超出即 503，不排队）+ 会话级互斥（同 session_id 并发即 409）"
Write-Host "`n打开: $url" -ForegroundColor Green
Write-Host "命令行诊断: & '$py' scripts\run_case.py `"CX-101 误判率有点高，你看看怎么回事`""
Write-Host "评测:       & '$py' eval\run_eval.py"

if ($Open) { Start-Process $url }
