<#
.SYNOPSIS
  Copy the newest Letterboxd export ZIP to the Marquee server.

.DESCRIPTION
  Finds the newest letterboxd-*.zip (by modified time) in the source folder, copies it to
  ~/marquee/ on the server with scp -p (keeps file times, so the newest ZIP wins there too),
  then sets mode 600 on it: ZIPs copied from Windows arrive world-writable otherwise.

  The server is taken from -Target or the MARQUEE_VPS environment variable, as
  user@host or an ssh config alias. It is never stored in the repo. The user must be the
  unprivileged account that owns ~/marquee/ (see docs/vps-setup.md, section 3).

.PARAMETER Target
  user@host or ssh config alias. Defaults to $env:MARQUEE_VPS.

.PARAMETER SourceDir
  Folder to look in for the export. Defaults to the Downloads folder.

.PARAMETER DryRun
  Show which file would be sent and where, without connecting.

.EXAMPLE
  $env:MARQUEE_VPS = "marquee-vps"; .\scripts\push_zip.ps1
#>
[CmdletBinding()]
param(
    [string]$Target = $env:MARQUEE_VPS,
    [string]$SourceDir = (Join-Path $env:USERPROFILE "Downloads"),
    [switch]$DryRun
)

$ErrorActionPreference = "Stop"

# Write-Error would throw under "Stop" and lose the exit code, so report and exit directly.
function Fail([string]$Message, [int]$Code) {
    [Console]::Error.WriteLine($Message)
    exit $Code
}

if (-not $Target) {
    Fail "No server given. Set MARQUEE_VPS (user@host or an ssh alias) or pass -Target." 2
}

$zip = Get-ChildItem -Path $SourceDir -Filter "letterboxd-*.zip" -File -ErrorAction SilentlyContinue |
    Sort-Object LastWriteTime -Descending | Select-Object -First 1
if (-not $zip) {
    Fail "No letterboxd-*.zip found in $SourceDir. Export one from Letterboxd first (Settings > Import & Export)." 2
}

$ageDays = [int][math]::Floor(((Get-Date) - $zip.LastWriteTime).TotalDays)  # floor, not [int] rounding
Write-Host ("Sending {0} ({1:N0} KB, modified {2:yyyy-MM-dd}, {3} day(s) ago)" -f `
    $zip.Name, ($zip.Length / 1KB), $zip.LastWriteTime, $ageDays)

if ($DryRun) {
    Write-Host "Dry run: would copy to ~/marquee/ on the target and chmod 600. Nothing sent."
    exit 0
}

# BatchMode: fail fast with a clear error instead of hanging on a password prompt.
$sshOpts = @("-o", "BatchMode=yes", "-o", "ConnectTimeout=15")

& scp -p @sshOpts $zip.FullName "${Target}:marquee/"
if ($LASTEXITCODE -ne 0) {
    Fail "scp failed (exit $LASTEXITCODE). Check that the key is authorised for the target user, that ~/marquee/ exists, and (first run only) that the server's host key is already accepted: run 'ssh $Target' once by hand." 1
}

$remote = "~/marquee/'" + $zip.Name.Replace("'", "'\''") + "'"  # quoted for the remote shell
& ssh @sshOpts $Target "chmod 600 $remote && ls -l $remote"
if ($LASTEXITCODE -ne 0) {
    Fail "The file was copied but chmod/verify failed (exit $LASTEXITCODE)." 1
}

Write-Host "Done. The next scheduled run will pick up the newest ZIP."
