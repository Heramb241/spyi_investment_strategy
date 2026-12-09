# Removes the "SPYI bot" scheduled task. Does not stop a bot that is already running (use Ctrl+C there).
$ErrorActionPreference = "Stop"
$TaskName = "SPYI bot"
if (Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue) {
    Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false
    Write-Host "Scheduled task '$TaskName' removed."
} else {
    Write-Host "No scheduled task named '$TaskName'."
}
