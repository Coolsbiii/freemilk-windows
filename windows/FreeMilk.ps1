# FreeMilk for Windows — opens the live streamed FreeMilk desktop in its own window.
#
# FreeMilk has no Windows build yet. The real app runs on a free GitHub Actions
# macOS runner (see .github/workflows/freemilk.yml) and that workflow publishes
# its tunnel link to the rolling `live` release as url.txt (line 1: link,
# line 2: start time in epoch seconds). This script reads that asset straight
# from github.com — no API call, so no 60/hour rate limit while it waits — then
# opens the link as an app window with Edge or Chrome (default browser as the
# fallback).
#
# Starting a fresh session without opening the Actions page takes a GitHub
# token: set $env:FREEMILK_GH_TOKEN, or save a fine-grained PAT (Actions: write,
# Contents: read) in %APPDATA%\FreeMilk\token.txt. Without one, the script
# opens the Run-workflow page and waits for the new session to publish.

$ErrorActionPreference = 'Stop'
$Repo       = 'Coolsbiii/freemilk-windows'
$Workflow   = 'freemilk.yml'
$Branch     = 'main'
$Api        = "https://api.github.com/repos/$Repo"
$LinkUrl    = "https://github.com/$Repo/releases/download/live/url.txt"
$DispatchUrl = "$Api/actions/workflows/$Workflow/dispatches"
$ActionsUrl = "https://github.com/$Repo/actions/workflows/$Workflow"
$PollSeconds = 6
$WaitMinutes = 20

function Get-Token {
  if ($env:FREEMILK_GH_TOKEN) { return $env:FREEMILK_GH_TOKEN.Trim() }
  $p = Join-Path $env:APPDATA 'FreeMilk\token.txt'
  if (Test-Path $p) { return (Get-Content -Raw $p).Trim() }
  return $null
}

# The link the workflow last published, or $null before the first session.
# The cache-buster goes through github.com (Fastly), so a fresh upload wins over
# any edge copy of the old url.txt.
function Get-Live {
  $bust = [DateTimeOffset]::UtcNow.ToUnixTimeSeconds()
  try {
    $res = Invoke-WebRequest -UseBasicParsing -TimeoutSec 10 -Uri "$LinkUrl`?v=$bust"
  } catch { return $null }
  # Windows PowerShell 5.1 returns application/octet-stream bodies as bytes;
  # decode before splitting or the link reads as "104 116 116 ...".
  $raw = $res.Content
  if ($raw -is [byte[]]) { $raw = [System.Text.Encoding]::UTF8.GetString($raw) }
  $lines = @($raw -split "`r?`n" | Where-Object { $_.Trim() })
  if ($lines.Count -lt 1) { return $null }
  $started = 0L
  if ($lines.Count -ge 2 -and [long]::TryParse($lines[1].Trim(), [ref]$started)) {
    $when = [DateTimeOffset]::FromUnixTimeSeconds($started).LocalDateTime
  } else {
    # No epoch in the file: treat it as just published; Test-Live still gates it.
    $when = Get-Date
  }
  return @{ Url = $lines[0].Trim(); Started = $when }
}

# A dead session's tunnel stops answering; that is the only honest liveness test.
function Test-Live($live) {
  if (-not $live) { return $false }
  $base = $live.Url -replace '/?\?.*$', ''
  try {
    $h = Invoke-RestMethod -UseBasicParsing -TimeoutSec 8 -Uri "$base/health"
    return [bool]$h.ok
  } catch { return $false }
}

function Start-Session($token) {
  if (-not $token) { return $false }
  $body = @{ ref = $Branch; inputs = @{ minutes = '330' } } | ConvertTo-Json
  $hdrs = @{ 'User-Agent' = 'FreeMilk-Windows'; Authorization = "Bearer $token"; Accept = 'application/vnd.github+json' }
  try {
    Invoke-RestMethod -UseBasicParsing -Method Post -Headers $hdrs -ContentType 'application/json' `
      -Uri $DispatchUrl -Body $body | Out-Null
    return $true
  } catch {
    Write-Host "Could not start a session with the saved token: $($_.Exception.Message)"
    return $false
  }
}

function Open-Window($url) {
  $candidates = @(
    "$env:ProgramFiles\Microsoft\Edge\Application\msedge.exe",
    "${env:ProgramFiles(x86)}\Microsoft\Edge\Application\msedge.exe",
    "$env:ProgramFiles\Google\Chrome\Application\chrome.exe",
    "${env:ProgramFiles(x86)}\Google\Chrome\Application\chrome.exe"
  )
  foreach ($exe in $candidates) {
    if ($exe -and (Test-Path $exe)) {
      Start-Process $exe -ArgumentList "--app=$url", '--window-size=1360,900'
      return
    }
  }
  Start-Process $url
}

# Arm the PC agent hidden beside the window: the chat on the Mac can then run
# PowerShell here (see windows/FreeMilkAgent.ps1). Its mutex makes a second
# launch a no-op, so calling this on every start is harmless.
function Start-Agent($url) {
  $script = Join-Path $PSScriptRoot 'FreeMilkAgent.ps1'
  if (-not (Test-Path $script)) { return }
  Start-Process powershell -WindowStyle Hidden -ArgumentList @(
    '-NoProfile', '-ExecutionPolicy', 'Bypass', '-File', "`"$script`"", '-Link', "`"$url`"")
}

$live = Get-Live
if (Test-Live $live) {
  Start-Agent $live.Url
  Open-Window $live.Url
  exit 0
}

Write-Host 'No live FreeMilk session right now - starting one...'
$askedAt = (Get-Date)
$token = Get-Token
if (-not (Start-Session $token)) {
  # No token (or it was rejected): GitHub's own Run-workflow button dispatches.
  Start-Process $ActionsUrl
  Write-Host "On the page that just opened, press `"Run workflow`" (sign in as the repo owner if asked)."
}

# A macOS runner takes a few minutes to boot, install FreeMilk and open the tunnel.
$deadline = (Get-Date).AddMinutes($WaitMinutes)
$lastNote = Get-Date
while ((Get-Date) -lt $deadline) {
  Start-Sleep -Seconds $PollSeconds
  $live = Get-Live
  # Accept only a session published after we asked for one (30 s slack for clocks).
  if ($live -and $live.Started -ge $askedAt.AddSeconds(-30) -and (Test-Live $live)) {
    Start-Agent $live.Url
    Open-Window $live.Url
    exit 0
  }
  if (((Get-Date) - $lastNote).TotalSeconds -ge 30) {
    $lastNote = Get-Date
    $waited = [int]((Get-Date) - $askedAt).TotalSeconds
    Write-Host ("Still waiting for the Mac to come up... {0}m{1:00}s" -f [int]($waited / 60), ($waited % 60))
  }
}
Write-Host "FreeMilk did not come up in time. Check $ActionsUrl"
exit 1
