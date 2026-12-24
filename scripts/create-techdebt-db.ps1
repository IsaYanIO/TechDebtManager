# Создаёт роль и базу techdebt в локальном PostgreSQL 18.
# Запускать от администратора: на 2 секунды включает trust для localhost,
# создаёт роль и базу, затем возвращает pg_hba.conf обратно.
$ErrorActionPreference = 'Stop'

$pgData = 'C:\Program Files\PostgreSQL\18\data'
$hba = Join-Path $pgData 'pg_hba.conf'
$psql = 'C:\Program Files\PostgreSQL\18\bin\psql.exe'
$pgCtl = 'C:\Program Files\PostgreSQL\18\bin\pg_ctl.exe'
$appUser = 'techdebt'
$appDb = 'techdebt'

# Пароль берётся из переменной окружения или из .env (AUTH_DB_PASSWORD).
$appPass = $env:AUTH_DB_PASSWORD
if (-not $appPass) {
    $envFile = Join-Path $PSScriptRoot '..\.env'
    if (Test-Path -LiteralPath $envFile) {
        $line = Get-Content -LiteralPath $envFile | Where-Object { $_ -match '^AUTH_DB_PASSWORD=' } | Select-Object -First 1
        if ($line) { $appPass = $line.Substring('AUTH_DB_PASSWORD='.Length).Trim() }
    }
}
if (-not $appPass) { throw 'Задайте пароль в AUTH_DB_PASSWORD (.env или переменная окружения).' }

$backup = Join-Path $env:TEMP 'pg_hba_backup_techdebt.conf'
Copy-Item -LiteralPath $hba -Destination $backup -Force

try {
    $lines = [System.IO.File]::ReadAllLines($hba)
    $newLines = @(
        'host    all             all             127.0.0.1/32            trust',
        'host    all             all             ::1/128                 trust'
    ) + $lines
    [System.IO.File]::WriteAllText($hba, ($newLines -join "`r`n"), [System.Text.Encoding]::ASCII)
    & $pgCtl reload -D $pgData | Out-Null
    Start-Sleep -Seconds 2

    $roleSql = "DO `$`$ BEGIN IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = '$appUser') THEN CREATE ROLE $appUser LOGIN PASSWORD '$appPass'; ELSE ALTER ROLE $appUser WITH LOGIN PASSWORD '$appPass'; END IF; END `$`$;"
    & $psql -h 127.0.0.1 -U postgres -d postgres -v ON_ERROR_STOP=1 -c $roleSql
    if ($LASTEXITCODE -ne 0) { throw "Не удалось создать роль $appUser" }

    $rawExists = & $psql -h 127.0.0.1 -U postgres -d postgres -tAc "SELECT 1 FROM pg_database WHERE datname = '$appDb'"
    $dbExists = if ($null -eq $rawExists) { '' } else { ($rawExists -join '').Trim() }
    if ($dbExists -ne '1') {
        & $psql -h 127.0.0.1 -U postgres -d postgres -v ON_ERROR_STOP=1 -c "CREATE DATABASE $appDb OWNER $appUser"
        if ($LASTEXITCODE -ne 0) { throw "Не удалось создать базу $appDb" }
    }

    Write-Output "Роль $appUser и база $appDb готовы."
}
finally {
    Copy-Item -LiteralPath $backup -Destination $hba -Force
    & $pgCtl reload -D $pgData | Out-Null
    Remove-Item -LiteralPath $backup -Force -ErrorAction SilentlyContinue
}
