# Runs today's market session (python -m spyi_bot --session) and retries on temporary failures.
# Started by the "SPYI bot" scheduled task (see install_schedule.ps1); can also be run by hand.
#
# Exit codes from the bot: 0 done for today / nothing to do, 2 config or credentials error,
# 3 Trading 212 or schedule error (temporary → retry), 4 already running.

param(
    [int]$Retries = 3,
    [int]$RetryMinutes = 5
)

$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent $PSScriptRoot
$Python = Join-Path $Root ".venv\Scripts\python.exe"
$LogDir = Join-Path $Root "logs"
New-Item -ItemType Directory -Force $LogDir | Out-Null
$Transcript = Join-Path $LogDir ("session-{0:yyyy-MM-dd}.txt" -f (Get-Date))

Set-Location $Root
Start-Transcript -Path $Transcript -Append | Out-Null
try {
    for ($attempt = 1; $attempt -le ($Retries + 1); $attempt++) {
        & $Python -m spyi_bot --session
        $code = $LASTEXITCODE
        if ($code -eq 0 -or $code -eq 2 -or $code -eq 4) { break }   # done, needs the operator, or already running
        if ($attempt -le $Retries) {
            Write-Host "Bot exited with code $code; retry $attempt of $Retries in $RetryMinutes min."
            Start-Sleep -Seconds ($RetryMinutes * 60)
        }
    }
    Write-Host "run_session finished with exit code $code."
}
finally {
    Stop-Transcript | Out-Null
}
exit $code
