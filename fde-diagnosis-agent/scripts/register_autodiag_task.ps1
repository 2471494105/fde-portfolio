# 定时自动诊断的「开关那一侧」：查 / 装 / 卸计划任务 FDE-Autodiag。
#
# 为什么要有这个脚本
#   `scripts/autodiag.py --scheduled` 自己会看开关，但**任务在不在**只有这里知道。
#   开关和任务两个状态可以互相打脸：
#     - 任务挂着、开关 off → 每次触发打一行 [skip] 就退出（不出错，但也什么都没做）
#     - 开关 on、任务没挂   → 开关写着"开"，实际没人调它
#   第二种最难发现，所以 `-Action status` 会把它报成不一致并 exit 1。
#
#   开关本身有**三层**（Machine 变量 > User 变量 > .env），见 `Get-ScheduleSwitch`。
#   只读 .env 会漏掉前两层——那正是"开关的第三侧说谎"（FMEA N-27）。
#   status 打印生效值与来源，不接受"我看到 .env 是 off 就当它是 off"。
#
# 常态是关闭：什么都不跑，就是默认状态。
#
# 用法（默认只读，不碰系统）：
#   powershell -ExecutionPolicy Bypass -File scripts\register_autodiag_task.ps1
#   powershell -ExecutionPolicy Bypass -File scripts\register_autodiag_task.ps1 -Action status
#
# 要开（先把 .env 里 FDE_AUTODIAG_SCHEDULE 改成 on，再用管理员 PowerShell）：
#   powershell -ExecutionPolicy Bypass -File scripts\register_autodiag_task.ps1 -Action enable
#
# 要关（顺序无所谓，两边都关掉才算干净）：
#   powershell -ExecutionPolicy Bypass -File scripts\register_autodiag_task.ps1 -Action disable
#   再把 .env 里改成 off（或删掉那一行 = off）
#
# 幂等：enable 重复跑只是 Register -Force；disable 对不存在的任务直接说"本来就没有"。

param(
    [ValidateSet('status', 'enable', 'disable')]
    [string]$Action = 'status'
)

$ErrorActionPreference = 'Stop'

$TaskName = 'FDE-Autodiag'
$root = Split-Path -Parent $PSScriptRoot
$py = Join-Path $root 'venv\Scripts\python.exe'
$envFile = Join-Path $root '.env'

function Get-ScheduleSwitch {
    # 返回 @{ Value; Source }：开关的**三层**里哪一层说了话，以及那个值。
    #
    # 为什么不能只读 .env（本脚本第一版就是这么写的，是错的）：
    # `scripts/autodiag.py` 的 `_load_dotenv` 是"环境优先、只补不存在的"，
    # 而计划任务启动的进程环境 = Machine 变量 + 运行账户的 User 变量。
    # 于是「.env 写 off、机器上 setx 过 on」时任务会真跑，只读 .env 的 status
    # 却报「开关与任务一致」——开关的**第三侧**能说谎。
    # 一手依据：Docker Compose 的优先级文档，「Host OS value takes precedence」。
    # https://docs.docker.com/compose/how-tos/environment-variables/envvars-precedence/
    #
    # 当前会话的进程级变量**故意不参与**判定：它只影响你手敲的命令，不会传给
    # 计划任务；混进来就会让 status 报一个、任务实际跑另一个。只在末尾提示差异。
    $key = 'FDE_AUTODIAG_SCHEDULE'
    $m = [Environment]::GetEnvironmentVariable($key, 'Machine')
    if (-not [string]::IsNullOrWhiteSpace($m)) {
        return @{ Value = $m.Trim().ToLower(); Source = 'Machine 环境变量（压过 .env）' }
    }
    $u = [Environment]::GetEnvironmentVariable($key, 'User')
    if (-not [string]::IsNullOrWhiteSpace($u)) {
        return @{ Value = $u.Trim().ToLower(); Source = 'User 环境变量（压过 .env）' }
    }
    if (-not (Test-Path -LiteralPath $envFile)) { return @{ Value = 'off'; Source = '.env 不存在（= off）' } }
    $line = Select-String -LiteralPath $envFile -Pattern '^\s*FDE_AUTODIAG_SCHEDULE\s*=' |
        Select-Object -First 1
    if (-not $line) { return @{ Value = 'off'; Source = '.env 里没这一行（= off）' } }
    $v = ($line.Line -split '=', 2)[1].Trim().Trim('"').Trim("'").ToLower()
    if ([string]::IsNullOrWhiteSpace($v)) { return @{ Value = 'off'; Source = '.env 空值（= off）' } }
    return @{ Value = $v; Source = '.env' }
}

$sw = Get-ScheduleSwitch
$swValue = $sw.Value
$task = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
$registered = $null -ne $task

function Show-State {
    Write-Host "开关 FDE_AUTODIAG_SCHEDULE = $swValue   来源：$($sw.Source)"
    $proc = $env:FDE_AUTODIAG_SCHEDULE
    if (-not [string]::IsNullOrWhiteSpace($proc) -and $proc.Trim().ToLower() -ne $swValue) {
        Write-Host "  （当前会话还有进程级值 '$proc'：只影响你在这窗口手敲的命令，不影响计划任务）"
    }
    if ($registered) {
        $i = Get-ScheduledTaskInfo -TaskName $TaskName
        Write-Host "任务 $TaskName = 已注册，State=$($task.State)，上次运行=$($i.LastRunTime) 结果=$($i.LastTaskResult)"
    } else {
        Write-Host "任务 $TaskName = 未注册"
    }
}

switch ($Action) {
    'status' {
        Show-State
        # 两种不一致都要报：hollow（开关 on 没任务）最危险，leak（任务在、开关 off）只是白跑。
        if ($swValue -eq 'on' -and -not $registered) {
            Write-Host "[X] 开关是 on，但没有计划任务：开关写着开着，实际没人调它。" -ForegroundColor Red
            exit 1
        }
        if ($swValue -eq 'off' -and $registered) {
            Write-Host "[!] 任务注册着、开关是 off：每次触发只会打一行 [skip]，不出错也不做事。" -ForegroundColor Yellow
            exit 1
        }
        if ($swValue -notin @('on', 'off')) {
            Write-Host "[X] 开关值 '$swValue' 不认识：scripts/autodiag.py 会 exit 2 拒跑（不静默当 off）。" -ForegroundColor Red
            exit 1
        }
        Write-Host "[ok] 开关与任务一致。" -ForegroundColor Green
    }

    'enable' {
        if ($swValue -ne 'on') {
            Write-Host "[X] 开关是 '$swValue'（来源：$($sw.Source)），拒绝注册任务：任务一挂上就会天天 [skip]，看着像在跑。" -ForegroundColor Red
            Write-Host "    先把 .env 里改成 FDE_AUTODIAG_SCHEDULE=on，再跑一遍本命令。" -ForegroundColor Red
            exit 3
        }
        $elev = ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole(
            [Security.Principal.WindowsBuiltInRole]::Administrator)
        if (-not $elev) {
            Write-Host "[X] 需要管理员权限（S4U 是任务引擎级属性，普通权限改不了）。" -ForegroundColor Red
            exit 3
        }
        if (-not (Test-Path -LiteralPath $py)) {
            Write-Host "[X] 找不到 venv: $py" -ForegroundColor Red
            exit 3
        }
        # 每小时一次：`patrol.take()` 的槽是 1 小时（SLOT_SECONDS=3600），
        # 每轮 3 条，23 条 ≈ 8 轮 ≈ 8 小时覆盖一遍。改频率前先看那个常量。
        $principal = New-ScheduledTaskPrincipal -UserId "$env:USERDOMAIN\$env:USERNAME" -LogonType S4U -RunLevel Highest
        $settings = New-ScheduledTaskSettingsSet -MultipleInstances IgnoreNew -ExecutionTimeLimit (New-TimeSpan -Minutes 60) -StartWhenAvailable
        $act = New-ScheduledTaskAction -Execute $py -Argument '-X utf8 scripts\autodiag.py --scheduled' -WorkingDirectory $root
        $trg = New-ScheduledTaskTrigger -Once -At (Get-Date).Date -RepetitionInterval (New-TimeSpan -Hours 1)
        Register-ScheduledTask -TaskName $TaskName -Action $act -Trigger $trg -Principal $principal -Settings $settings -Force | Out-Null
        Enable-ScheduledTask -TaskName $TaskName | Out-Null
        Write-Host "[ok] 已注册 $TaskName：每小时跑 scripts\autodiag.py --scheduled。" -ForegroundColor Green
        Write-Host "     已知缺口：coverage 里 autodiag_patrol 仍登记为「按需」，停摆不报静默——" -ForegroundColor Yellow
        Write-Host "     raise_alerts 会按开关把它临时算成 external（判静默），但 coverage 的清单本身没变。" -ForegroundColor Yellow
        Show-State
    }

    'disable' {
        if (-not $registered) {
            Write-Host "[ok] $TaskName 本来就没有，无需卸载。" -ForegroundColor Green
        } else {
            $elev = ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole(
                [Security.Principal.WindowsBuiltInRole]::Administrator)
            if (-not $elev) {
                Write-Host "[X] 需要管理员权限才能注销任务。" -ForegroundColor Red
                exit 3
            }
            Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false
            Write-Host "[ok] 已注销 $TaskName。" -ForegroundColor Green
        }
        if ($swValue -ne 'off') {
            Write-Host "[!] 开关还是 '$swValue'（来源：$($sw.Source)）：任务没了，但这一层还写着开。把它改成 off。" -ForegroundColor Yellow
        }
        Show-State
    }
}
