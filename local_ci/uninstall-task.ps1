$ErrorActionPreference = 'Stop'
$taskName = 'PavelAI Local CI Monitor'
$task = Get-ScheduledTask -TaskName $taskName -ErrorAction SilentlyContinue
if ($task) {
  Unregister-ScheduledTask -TaskName $taskName -Confirm:$false
  Write-Host "Removed scheduled task '$taskName'."
} else {
  Write-Host "Scheduled task '$taskName' was not registered."
}
Write-Host 'Local app files, encrypted token, cache, and run history were preserved.'
