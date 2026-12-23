<#
.SYNOPSIS
  Компьютер с AI у клиента: ставит всё нужное и включает распознавание вместе с Windows. Права администратора не нужны.
.EXAMPLE
  powershell -ExecutionPolicy Bypass -File scripts\setup_worker.ps1
  powershell -ExecutionPolicy Bypass -File scripts\setup_worker.ps1 -Uninstall
#>
param([switch]$Uninstall)
$ErrorActionPreference = "Stop"
$Root = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$Task = "CameraAttendance AI Worker"
Set-Location $Root

if ($Uninstall) {
    if (Get-ScheduledTask -TaskName $Task -ErrorAction SilentlyContinue) {
        Stop-ScheduledTask -TaskName $Task -ErrorAction SilentlyContinue
        Unregister-ScheduledTask -TaskName $Task -Confirm:$false
    }
    Write-Host "Автозапуск выключен."
    return
}

function Invoke-Step([string]$Text, [scriptblock]$Command) {
    Write-Host ""
    Write-Host $Text -ForegroundColor Cyan
    & $Command
    if ($LASTEXITCODE -ne 0) { throw "Не получилось: $Text Проверьте интернет и запустите ещё раз." }
}

# --- ключ кабинета
$Data = Join-Path $Root "data"
New-Item -ItemType Directory -Force -Path (Join-Path $Data "logs") | Out-Null
$near = Get-ChildItem -Path $Root -Filter "cameras-school-*.json" | Sort-Object LastWriteTime -Descending | Select-Object -First 1
if ($near) { Move-Item -Path $near.FullName -Destination (Join-Path $Data "cameras-school.json") -Force }
$config = Get-ChildItem -Path $Data -Filter "cameras-school*.json" | Sort-Object LastWriteTime -Descending | Select-Object -First 1
if (-not $config) { throw "Нет ключа. Скачайте его в кабинете: Настройка - Компьютер с AI - Скачать ключ. Положите файл в папку $Root" }

# --- Python и библиотеки
$venv = Join-Path $Root ".venv\Scripts\python.exe"
if (-not (Test-Path $venv)) {
    $launcher = Get-Command py -ErrorAction SilentlyContinue
    if ($launcher) { Invoke-Step "1/3. Готовим Python..." { & $launcher.Source -3 -m venv .venv } }
    elseif (Get-Command python -ErrorAction SilentlyContinue) { Invoke-Step "1/3. Готовим Python..." { & python -m venv .venv } }
    else { throw "Не найден Python. Поставьте его с python.org и запустите установку ещё раз." }
}
Invoke-Step "2/3. Ставим библиотеки, это несколько минут..." { & $venv -m pip install --disable-pip-version-check -q -r requirements-ai.txt }
Invoke-Step "3/3. Скачиваем модели распознавания..." { & $venv face_worker.py --download-models }

# --- автозапуск: при входе в Windows и каждые 5 минут, если программа не работает
$log = Join-Path $Data "logs\worker.log"
$run = "--headless cmd.exe /c cd /d `"$Root`" && `"$venv`" face_worker.py --config `"$($config.FullName)`" >> `"$log`" 2>&1"
$user = "$env:USERDOMAIN\$env:USERNAME"
$action = New-ScheduledTaskAction -Execute (Join-Path $env:SystemRoot "System32\conhost.exe") -Argument $run -WorkingDirectory $Root
$triggers = @((New-ScheduledTaskTrigger -AtLogOn -User $user), (New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(1) -RepetitionInterval (New-TimeSpan -Minutes 5)))
$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable `
    -RestartCount 999 -RestartInterval (New-TimeSpan -Minutes 1) -ExecutionTimeLimit ([TimeSpan]::Zero) -MultipleInstances IgnoreNew
$principal = New-ScheduledTaskPrincipal -UserId $user -LogonType Interactive -RunLevel Limited
Register-ScheduledTask -TaskName $Task -Action $action -Trigger $triggers -Settings $settings -Principal $principal -Force | Out-Null
Start-ScheduledTask -TaskName $Task

Write-Host ""
Write-Host "Готово. Через минуту в кабинете появится: Компьютер с AI на связи." -ForegroundColor Green
Write-Host "Не выключайте компьютер в рабочее время. Если что-то не так, смотрите файл $log"
