# 把两个计划任务改成「不登录也跑」。**必须用管理员权限运行一次**。
#
# 为什么需要这个脚本：
#   当前的 FDE-Patrol 和 fde_diagnosis_data_health 都是 Logon Mode = Interactive only，
#   意思是「只有这个用户登录着才跑」。机器重启后没人登录，9 点的巡检不会执行，
#   而且计划任务失败不会通知任何人 —— 静默只是换了个地方继续静默。
#
# 为什么不能自动改：
#   S4U（不登录也跑）是任务引擎级属性，普通权限改不了别人的主体，schtasks 直接
#   返回 Access is denied。所以这一步只能由你在提权的 PowerShell 里跑一次。
#
# 用法（管理员 PowerShell）：
#   powershell -ExecutionPolicy Bypass -File scripts\install_tasks_admin.ps1
#
# 幂等：重复跑只会把同样的配置再写一遍（Register -Force），不会产生重复任务。

$ErrorActionPreference = 'Stop'

$elev = ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole(
    [Security.Principal.WindowsBuiltInRole]::Administrator)
if (-not $elev) {
    Write-Host "[X] 需要管理员权限：右键 PowerShell -> 以管理员身份运行，再执行本脚本。" -ForegroundColor Red
    exit 3
}

$root = Split-Path -Parent $PSScriptRoot
$py = Join-Path $root 'venv\Scripts\python.exe'
$daily = Join-Path $root 'scripts\health_daily.ps1'
if (-not (Test-Path -LiteralPath $py)) {
    Write-Host "[X] 找不到 venv: $py" -ForegroundColor Red
    exit 3
}
if (-not (Test-Path -LiteralPath $daily)) {
    Write-Host "[X] 找不到每日巡检入口: $daily" -ForegroundColor Red
    exit 3
}

# S4U：不需要保存密码，也不要求用户登录。LogonType 只有 S4U / Password / ServiceAccount 三选一：
# Password 要存凭据（客户机上等于多一份密码文件），ServiceAccount(SYSTEM) 权限过大。
$principal = New-ScheduledTaskPrincipal -UserId "$env:USERDOMAIN\$env:USERNAME" -LogonType S4U -RunLevel Highest
$settings = New-ScheduledTaskSettingsSet -MultipleInstances IgnoreNew -ExecutionTimeLimit (New-TimeSpan -Minutes 30) -StartWhenAvailable

# 1) 小时巡检：每 30 分钟跑 patrol_hourly.py（内部有文件锁，重叠会被 exit 75 挡住）
#
# 注意：这里**不写 -RepetitionDuration**。写成 [TimeSpan]::MaxValue 会被序列化成
#   P99999999DT23H59M59S，任务计划程序当场拒收（0x80041318「格式不正确或超出范围」）。
# 省略即「无限期重复」：实测导出的 XML 是
#   <Repetition><Interval>PT30M</Interval><StopAtDurationEnd>true</StopAtDurationEnd></Repetition>
# 没有 <Duration> 节点，服务端按无限期处理（此时 StopAtDurationEnd 不生效，只对有限时长有意义）。
$arg1 = '-X utf8 scripts\patrol_hourly.py'
$act1 = New-ScheduledTaskAction -Execute $py -Argument $arg1 -WorkingDirectory $root
$trig1 = New-ScheduledTaskTrigger -Once -At (Get-Date).Date -RepetitionInterval (New-TimeSpan -Minutes 30)
Register-ScheduledTask -TaskName 'FDE-Patrol' -Action $act1 -Trigger $trig1 -Principal $principal -Settings $settings -Force | Out-Null
Enable-ScheduledTask -TaskName 'FDE-Patrol' | Out-Null

# 2) 每日数据健康：09:00 跑 health_daily.ps1（它透传退出码、失败落完整输出、日志轮转）
$arg2 = '-NoProfile -ExecutionPolicy Bypass -File "' + $daily + '"'
$act2 = New-ScheduledTaskAction -Execute 'powershell.exe' -Argument $arg2 -WorkingDirectory $root
$trig2 = New-ScheduledTaskTrigger -Daily -At '09:00'
Register-ScheduledTask -TaskName 'fde_diagnosis_data_health' -Action $act2 -Trigger $trig2 -Principal $principal -Settings $settings -Force | Out-Null
Enable-ScheduledTask -TaskName 'fde_diagnosis_data_health' | Out-Null

Write-Host "[ok] 两个任务已改为 S4U + 最高权限，重启后不登录也会跑。" -ForegroundColor Green
Get-ScheduledTask -TaskName 'FDE-Patrol', 'fde_diagnosis_data_health' |
    Select-Object TaskName, State, @{ n = 'LogonType'; e = { $_.Principal.LogonType } } |
    Format-Table -AutoSize
