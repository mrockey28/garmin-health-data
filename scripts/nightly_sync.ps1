<#
.SYNOPSIS
    Pull recent Garmin data into SQLite and refresh the Markdown health summary.

.DESCRIPTION
    Re-extracts the last few days (inserts are idempotent, so this fills in data
    that synced late, such as last night's sleep), then writes the rollup from
    `garmin summary`. Designed to run from Windows Task Scheduler.

.PARAMETER DbPath
    Path to the SQLite database.

.PARAMETER GarminExe
    Path to the garmin CLI executable.

.PARAMETER SummaryPath
    Where to write the Markdown summary. Skipped if empty.

.PARAMETER MemoryFrontmatter
    Prefix the summary with Claude memory-file frontmatter.

.PARAMETER LookbackDays
    How many days before today to re-extract.

.PARAMETER LogPath
    Log file. Defaults to nightly_sync.log next to the database.
#>
param(
    [Parameter(Mandatory = $true)][string]$DbPath,
    [string]$GarminExe = "garmin",
    [string]$SummaryPath = "",
    [switch]$MemoryFrontmatter,
    [int]$LookbackDays = 3,
    [string]$LogPath = ""
)

$ErrorActionPreference = "Stop"
$env:PYTHONIOENCODING = "utf-8"
$env:PYTHONWARNINGS = "ignore"

$dbDir = Split-Path -Parent (Resolve-Path $DbPath)
if (-not $LogPath) { $LogPath = Join-Path $dbDir "nightly_sync.log" }

function Write-Log([string]$Message) {
    $line = "{0:yyyy-MM-dd HH:mm:ss} {1}" -f (Get-Date), $Message
    Add-Content -Path $LogPath -Value $line -Encoding utf8
}

$start = (Get-Date).AddDays(-$LookbackDays).ToString("yyyy-MM-dd")
# End date is exclusive, so tomorrow includes today.
$end = (Get-Date).AddDays(1).ToString("yyyy-MM-dd")

Push-Location $dbDir
try {
    Write-Log "Extract $start to $end (exclusive) into $DbPath."
    # Redirect through cmd so the log stays UTF-8 (PowerShell 5.1 writes UTF-16).
    cmd /c "`"$GarminExe`" extract --db-path `"$DbPath`" --start-date $start --end-date $end >> `"$LogPath`" 2>&1"
    if ($LASTEXITCODE -ne 0) { Write-Log "Extract exited with code $LASTEXITCODE." }

    if ($SummaryPath) {
        $tmp = "$SummaryPath.tmp"
        cmd /c "`"$GarminExe`" summary --db-path `"$DbPath`" --output `"$tmp`" >> `"$LogPath`" 2>&1"
        if ($LASTEXITCODE -ne 0) { throw "Summary exited with code $LASTEXITCODE." }
        $body = Get-Content -Raw -Encoding utf8 $tmp
        if ($MemoryFrontmatter) {
            $header = @"
---
name: garmin-rolling-summary
description: Auto-generated nightly Garmin rollup (30-day vs 90-day baseline, last 7 days, recent workouts). Regenerated every night; do not edit.
metadata:
  type: reference
---

"@
            $body = $header + "`n" + $body
        }
        $utf8 = New-Object System.Text.UTF8Encoding($false)
        [System.IO.File]::WriteAllText($SummaryPath, $body, $utf8)
        Remove-Item $tmp
        Write-Log "Summary written to $SummaryPath."
    }
}
catch {
    Write-Log "FAILED: $_"
    exit 1
}
finally {
    Pop-Location
}
