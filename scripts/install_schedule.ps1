# Creates (or replaces) the Windows scheduled task "SPYI bot" for the current user.
# Run it yourself from the project root:   powershell -ExecutionPolicy Bypass -File scripts\install_schedule.ps1
#
# Triggers: weekdays at -StartTime (this PC's local time; Xetra opens 09:00 Berlin) and at logon.
# The bot itself checks the Trading 212 schedule: holidays → one Telegram line and exit;
# after the close → exits quietly. A second start while it runs is ignored.
# Runs only while you are logged on (it needs your .env and shows a console window).

param(
    [string]$StartTime = "08:50",
    [switch]$WakeToRun,        # wake the PC from sleep at StartTime (needs wake timers enabled in Power Options)
    [switch]$NoLogonTrigger
)

$ErrorActionPreference = "Stop"
$TaskName = "SPYI bot"
$Root = Split-Path -Parent $PSScriptRoot
$Runner = Join-Path $PSScriptRoot "run_session.ps1"
if (-not (Test-Path (Join-Path $Root ".venv\Scripts\python.exe"))) {
    throw "No .venv found in $Root - set up the project first."
}

$action = New-ScheduledTaskAction -Execute "powershell.exe" `
    -Argument "-NoProfile -ExecutionPolicy Bypass -File `"$Runner`"" -WorkingDirectory $Root

$triggers = @(New-ScheduledTaskTrigger -Weekly -DaysOfWeek Monday, Tuesday, Wednesday, Thursday, Friday -At $StartTime)
if (-not $NoLogonTrigger) {
    $triggers += New-ScheduledTaskTrigger -AtLogOn -User "$env:USERDOMAIN\$env:USERNAME"
}

$settingsArgs = @{
    StartWhenAvailable         = $true                       # PC was off at StartTime → start when possible
    MultipleInstances          = "IgnoreNew"
    ExecutionTimeLimit         = (New-TimeSpan -Hours 14)
    AllowStartIfOnBatteries    = $true
    DontStopIfGoingOnBatteries = $true
}
if ($WakeToRun) { $settingsArgs.WakeToRun = $true }
$settings = New-ScheduledTaskSettingsSet @settingsArgs

$principal = New-ScheduledTaskPrincipal -UserId "$env:USERDOMAIN\$env:USERNAME" -LogonType Interactive -RunLevel Limited

Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $triggers -Settings $settings `
    -Principal $principal -Description "SPYI dip-buying bot (dry-run): runs today's market session, exits after the close." `
    -Force | Out-Null

$logon = if ($NoLogonTrigger) { "" } else { " and at logon" }
$wake = if ($WakeToRun) { ", wakes the PC" } else { "" }
Write-Host "Scheduled task '$TaskName' installed: weekdays at $StartTime$logon$wake."
Write-Host "Test it now with:  Start-ScheduledTask -TaskName '$TaskName'"
Write-Host "Remove it with:    powershell -ExecutionPolicy Bypass -File scripts\uninstall_schedule.ps1"
