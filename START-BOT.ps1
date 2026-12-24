$ErrorActionPreference = 'Stop'
Set-Location $PSScriptRoot
if (!(Test-Path '.env')) { throw 'Сначала создай и заполни .env рядом с START-LOCAL.ps1' }
$Python = Join-Path $PSScriptRoot '.venv\Scripts\python.exe'
$NeedVenv = !(Test-Path $Python)
if (!$NeedVenv) {
    & $Python -c "import struct; assert struct.calcsize('P')*8 == 64"
    if ($LASTEXITCODE -ne 0) { Remove-Item '.venv' -Recurse -Force; $NeedVenv = $true }
}
if ($NeedVenv) {
    py -3.12-64 -m venv .venv
    if ($LASTEXITCODE -ne 0) { throw 'Нужен 64-битный Python 3.12. Установи Python x64 и повтори запуск.' }
    $Python = Join-Path $PSScriptRoot '.venv\Scripts\python.exe'
}
& $Python -m pip install -r bot\requirements.txt
if ($LASTEXITCODE -ne 0) { throw 'Не удалось установить зависимости Telegram-бота.' }
Get-Content -LiteralPath '.env' | ForEach-Object {
    $line = $_.Trim()
    if (!$line -or $line.StartsWith('#')) { return }
    $separator = $line.IndexOf('=')
    if ($separator -lt 1) { return }
    $key = $line.Substring(0, $separator).Trim()
    $value = $line.Substring($separator + 1).Trim()
    if (($value.StartsWith('"') -and $value.EndsWith('"')) -or
        ($value.StartsWith("'") -and $value.EndsWith("'"))) {
        $value = $value.Substring(1, $value.Length - 2)
    }
    [Environment]::SetEnvironmentVariable($key, $value, 'Process')
}
if (!$env:BOT_TOKEN -or $env:BOT_TOKEN -match 'REPLACE_WITH_REAL_TOKEN') { throw 'Заполни BOT_TOKEN в .env.' }
if (!$env:ADMIN_IDS -or $env:ADMIN_IDS -notmatch '^\s*\d+(\s*,\s*\d+)*\s*$') { throw 'Укажи числовые Telegram ID в ADMIN_IDS.' }
if (!(Test-Path $env:DB_PATH)) { throw "DB_PATH не найден: $env:DB_PATH" }
& $Python deploy\preflight.py --db $env:DB_PATH
if ($LASTEXITCODE -ne 0) {
    Write-Host 'Схема БД требует миграции. Создаю резервную копию и применяю аддитивные изменения...' -ForegroundColor Yellow
    & $Python deploy\migrate_database.py --db $env:DB_PATH
    if ($LASTEXITCODE -ne 0) { throw 'Миграция БД не прошла. Бот не запущен; проверь backup и вывод ошибки.' }
}
& $Python deploy\preflight.py --db $env:DB_PATH
if ($LASTEXITCODE -ne 0) { throw 'Preflight БД не прошёл после миграции. Бот не запущен.' }
Write-Host 'ВНИМАНИЕ: сначала останови старый экземпляр бота, иначе TelegramConflictError.' -ForegroundColor Yellow
& $Python bot\botTTT_ux_update.py
