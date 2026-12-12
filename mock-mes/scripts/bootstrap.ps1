param([string]$Psql = "E:\POSTGRESQL\bin\psql.exe", [string]$HostAddr = "127.0.0.1", [string]$Port = "5432")

# 一条命令把三步跑完，重复跑不会报错：
#   1) 三个账号（集群级）
#   2) 建库 fde_client（不存在才建）
#   3) schema 骨架与授权
# 用法：powershell -File scripts\bootstrap.ps1
#
# 口令从哪来（2026-12-12，B-4 后续）：本文件原来直接写 `$env:PGPASSWORD = "postgres"`，
# 而那三个角色口令写在 sql/001_roles.sql 里——两者都在 public 仓的源码里。
# 现在一律从外面取：环境变量优先，其次本机私密文件 mock-mes\data\raw_secrets\dsn.json
# （已 gitignore）。取不到就直接停，**不拿默认口令顶上**：默认口令顶上去的那一刻，
# 「我配好了」和「我在用演示口令」长得一模一样。
# 依据（十二要素 III. Config）：配置与代码分离；判据是这份代码能不能随时开源。

$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent $PSScriptRoot
$sql = Join-Path $Root "sql"
$secretFile = Join-Path $Root "data\raw_secrets\dsn.json"

function Read-SecretFile {
    if (-not (Test-Path -LiteralPath $secretFile)) { return $null }
    return (Get-Content -LiteralPath $secretFile -Raw -Encoding UTF8 | ConvertFrom-Json)
}

function Get-PasswordFromDsn([string]$dsn) {
    # "postgresql://user:pw@host:port/db" → "pw"；没有口令段就返回 $null
    if (-not $dsn) { return $null }
    $at = $dsn.IndexOf('@')
    if ($at -lt 0) { return $null }
    $head = $dsn.Substring(0, $at)
    $sep = $head.IndexOf('://')
    if ($sep -lt 0) { return $null }
    $info = $head.Substring($sep + 3)
    $colon = $info.IndexOf(':')
    if ($colon -lt 0) { return $null }
    return $info.Substring($colon + 1)
}

$secret = Read-SecretFile

# 超级用户：env → 私密文件 super 键 → 停
$superPw = $env:FDE_PG_SUPER_PASSWORD
if (-not $superPw -and $secret -and ($secret.PSObject.Properties.Name -contains 'super')) {
    $superPw = [string]$secret.super
}
if (-not $superPw) {
    throw ("缺少超级用户口令。两种办法二选一：`n" +
           "  ① `$env:FDE_PG_SUPER_PASSWORD = '<口令>'`n" +
           "  ② 在 {0} 里写 `"super`": `"<口令>`"`n" -f $secretFile)
}
$env:PGPASSWORD = $superPw

# 四个角色：env → 私密文件 → 停（每个都要，缺一个就停在这一步，别让 SQL 那边猜）
# gate 是门口账号（见 sql/010_audit.sql 第 6 节），不是人，但同样要口令。
$RoleEnv = @{ qms = 'FDE_CLIENT_QMS_DSN'; ro = 'FDE_CLIENT_RO_DSN'; aud = 'FDE_CLIENT_AUD_DSN'; gate = 'FDE_CLIENT_GATE_DSN' }
$pw = @{}
foreach ($k in @('qms', 'ro', 'aud', 'gate')) {
    $dsn = [Environment]::GetEnvironmentVariable($RoleEnv[$k])
    if (-not $dsn -and $secret -and ($secret.PSObject.Properties.Name -contains $k)) {
        $dsn = [string]$secret.$k
    }
    $p = Get-PasswordFromDsn $dsn
    if (-not $p) {
        throw ("缺少角色 {0} 的口令：设 `$env:{1}，或在 {2} 里写 `"{0}`": `"postgresql://<用户>:<口令>@localhost:5432/fde_client`"" -f $k, $RoleEnv[$k], $secretFile)
    }
    $pw[$k] = $p
}

function Run-Sql {
    param(
        [Parameter(Mandatory = $true)][string]$db,
        [Parameter(Mandatory = $true)][string]$file,
        [string[]]$Vars = @()
    )
    $label = Split-Path -Leaf $file
    # 不用 `$args` 这个名字：它是 PowerShell 的自动变量，函数体内会被覆盖。
    $psqlArgs = @('-h', $HostAddr, '-p', $Port, '-U', 'postgres', '-d', $db, '-v', 'ON_ERROR_STOP=1')
    foreach ($v in $Vars) { $psqlArgs += @('-v', $v) }
    $psqlArgs += @('-f', $file)
    & $Psql @psqlArgs
    if ($LASTEXITCODE -ne 0) { throw ('{0} failed, exit={1}' -f $label, $LASTEXITCODE) }
    Write-Output ('[ok] {0} -> {1}' -f $label, $db)
}

Run-Sql "postgres" (Join-Path $sql "001_roles.sql") @(
    ('qms_pw=' + $pw['qms']),
    ('ro_pw=' + $pw['ro']),
    ('aud_pw=' + $pw['aud']),
    ('gate_pw=' + $pw['gate'])
)

$exists = & $Psql -h $HostAddr -p $Port -U postgres -d postgres -t -A -c "select 1 from pg_database where datname='fde_client'"
if ($LASTEXITCODE -ne 0) { throw 'query pg_database failed' }
# 没有这行输出时 psql 返回空，$exists 会是 $null，直接 .Trim() 会炸
$exists = ($exists | Out-String).Trim()
if ($exists -ne '1') {
    Run-Sql "postgres" (Join-Path $sql "002_database.sql")
} else {
    Write-Output '[skip] 002_database.sql: fde_client exists'
}

Run-Sql "fde_client" (Join-Path $sql "003_schema.sql")
Write-Output '[done] fde_client ready'
