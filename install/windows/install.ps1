# Chrono (formerly Talio Time Interface) - Windows installer
# Run in PowerShell "as Administrator" from the program folder:
#   powershell -ExecutionPolicy Bypass -File install\windows\install.ps1
# Installs Python packages into .venv and registers a task that starts the service
# when Windows starts (even when nobody is logged in) and restarts it if it stops.

$ErrorActionPreference = "Stop"
$App = (Resolve-Path "$PSScriptRoot\..\..").Path
Set-Location $App

if (-not (Get-Command py -ErrorAction SilentlyContinue) -and -not (Get-Command python -ErrorAction SilentlyContinue)) {
    Write-Error "Python 3.10+ is not installed. Install it from https://www.python.org/downloads/windows/ (tick 'Add to PATH') and run this again."
}
$Py = if (Get-Command py -ErrorAction SilentlyContinue) { "py -3" } else { "python" }

Write-Host "Creating virtual environment in $App\.venv ..."
Invoke-Expression "$Py -m venv .venv"
& "$App\.venv\Scripts\python.exe" -m pip install --upgrade pip | Out-Null
& "$App\.venv\Scripts\python.exe" -m pip install -r requirements.txt

if (-not (Test-Path "$App\config.yaml")) {
    Copy-Item "$App\config.example.yaml" "$App\config.yaml"
    Write-Host "Created config.yaml - open it in Notepad and fill in the Talio secret key and your scanners." -ForegroundColor Yellow
}

# Only Administrators and SYSTEM may read the config (it holds the secret key).
icacls "$App\config.yaml" /inheritance:r /grant:r "Administrators:F" "SYSTEM:F" | Out-Null

$TaskName = "Talio Time Interface"   # name kept so a re-install replaces the same task (app renamed Chrono in v1.6.0)
$Action = New-ScheduledTaskAction -Execute "$App\.venv\Scripts\python.exe" `
    -Argument "-m talio_interface -c `"$App\config.yaml`" run" -WorkingDirectory $App
$Trigger = New-ScheduledTaskTrigger -AtStartup
$Settings = New-ScheduledTaskSettingsSet -RestartCount 999 -RestartInterval (New-TimeSpan -Minutes 1) `
    -ExecutionTimeLimit ([TimeSpan]::Zero) -StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries
$Principal = New-ScheduledTaskPrincipal -UserId "SYSTEM" -LogonType ServiceAccount -RunLevel Highest
Register-ScheduledTask -TaskName $TaskName -Action $Action -Trigger $Trigger -Settings $Settings `
    -Principal $Principal -Force | Out-Null
Start-ScheduledTask -TaskName $TaskName

Write-Host ""
Write-Host "Installed. The service starts with Windows." -ForegroundColor Green
Write-Host "Console:  http://127.0.0.1:8765"
Write-Host "Check:    .venv\Scripts\python.exe -m talio_interface check"
Write-Host "Stop:     Stop-ScheduledTask -TaskName '$TaskName'"
Write-Host "Remove:   Unregister-ScheduledTask -TaskName '$TaskName'"
