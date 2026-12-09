param(
  [Parameter(Mandatory=$true)][string]$PythonExe
)
$ErrorActionPreference = 'Stop'
$source = Split-Path -Parent $MyInvocation.MyCommand.Path
$installRoot = Join-Path $env:LOCALAPPDATA 'PavelAI-Local-CI\app'
$taskName = 'PavelAI Local CI Monitor'
if (-not (Test-Path -LiteralPath $PythonExe -PathType Leaf)) { throw "Python executable not found: $PythonExe" }
if (Test-Path -LiteralPath $installRoot) { throw "Install folder already exists. Review it and remove it manually before reinstalling: $installRoot" }
New-Item -ItemType Directory -Path $installRoot -Force | Out-Null
Copy-Item -LiteralPath (Join-Path $source 'runner.py') -Destination $installRoot
Copy-Item -LiteralPath (Join-Path $source 'github_local.py') -Destination $installRoot
$action = New-ScheduledTaskAction -Execute $PythonExe -Argument "`"$(Join-Path $installRoot 'runner.py')`" monitor-once" -WorkingDirectory $installRoot
$atLogon = New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME
$repeat = New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(1) -RepetitionInterval (New-TimeSpan -Minutes 10) -RepetitionDuration (New-TimeSpan -Days 3650)
$principal = New-ScheduledTaskPrincipal -UserId "$env:USERDOMAIN\$env:USERNAME" -LogonType Interactive -RunLevel Limited
$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -ExecutionTimeLimit (New-TimeSpan -Hours 4) -MultipleInstances IgnoreNew
Register-ScheduledTask -TaskName $taskName -Action $action -Trigger @($atLogon, $repeat) -Principal $principal -Settings $settings -Description 'Read-only PavelAI repository monitor; local tests run without GitHub or production credentials.' | Out-Null
Write-Host "Installed scheduled task '$taskName' for the current user (limited rights)."
Write-Host 'Next: run python runner.py setup-token in this folder before monitoring can access private repositories.'
Write-Host "Uninstall with .\uninstall-task.ps1; app data and run history are preserved."
