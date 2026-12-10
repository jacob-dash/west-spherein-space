# Registers the "SphereWest" scheduled task: WestViewer (server.py) on 127.0.0.1:8870 for
# west.spherein.space, run by pythonw (no console; it logs to %LOCALAPPDATA%\WestViewer\server.log).
# Started at logon and every minute when it is not running ("IgnoreNew"), restarted a minute after a crash.
# Run again after moving Python or the project. Since 2026-12-09 west is served from the k3s cluster and this task is
# the disabled rollback copy (sphere-server\k8s\scripts\cutover-west.ps1 -Rollback turns it back on).
$ErrorActionPreference = 'Stop'
$root = Split-Path $PSScriptRoot -Parent
$data = Join-Path $env:LOCALAPPDATA 'WestViewer'
$py = Join-Path $env:LOCALAPPDATA 'Programs\Python\Python313\pythonw.exe'
if (-not (Test-Path $py)) { $py = (Get-Command pythonw.exe -ErrorAction Stop).Source }
New-Item -ItemType Directory -Force $data | Out-Null

# Stop the running copy first (the server takes its port exclusively).
if (Get-ScheduledTask -TaskName 'SphereWest' -ErrorAction SilentlyContinue) { Stop-ScheduledTask -TaskName 'SphereWest' }
Get-CimInstance Win32_Process -Filter "Name like 'python%'" | Where-Object { $_.CommandLine -like "*west-spherein-space*server.py*" } |
  ForEach-Object { Stop-Process -Id $_.ProcessId -Force }
Start-Sleep -Milliseconds 500

$action = New-ScheduledTaskAction -Execute $py -Argument "`"$(Join-Path $root 'server.py')`" --port 8870 --hostname west.spherein.space" -WorkingDirectory $root
$user = "$env:USERDOMAIN\$env:USERNAME"
$logon = New-ScheduledTaskTrigger -AtLogOn -User $user
$every = New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(1) -RepetitionInterval (New-TimeSpan -Minutes 1)
$settings = New-ScheduledTaskSettingsSet -RestartCount 999 -RestartInterval (New-TimeSpan -Minutes 1) `
  -ExecutionTimeLimit ([TimeSpan]::Zero) -MultipleInstances IgnoreNew -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable
$principal = New-ScheduledTaskPrincipal -UserId $user -LogonType Interactive -RunLevel Limited
Register-ScheduledTask -TaskName 'SphereWest' -Action $action -Trigger @($logon, $every) -Settings $settings -Principal $principal `
  -Description 'WestViewer: west.spherein.space (127.0.0.1:8870). Started at logon and every minute if it is not running.' -Force | Out-Null
Start-ScheduledTask -TaskName 'SphereWest'
Start-Sleep -Seconds 3
try { (Invoke-WebRequest -UseBasicParsing http://127.0.0.1:8870/healthz).Content } catch { Write-Warning "not answering yet: $_" }
Write-Host "SphereWest installed and started."
