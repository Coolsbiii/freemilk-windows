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
# Contents: read) in %APPDATA%\FreeMilk\token.txt. FreeMilk.bat -Setup saves it
# there encrypted with Windows DPAPI (current user only), checks it and prints
# whether it works. With a working token the launcher dispatches the workflow
# and waits for the link itself, no browser trip to the Actions page.

param([switch]$Setup)

$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName System.Security
$Repo       = 'Coolsbiii/freemilk-windows'
$Workflow   = 'freemilk.yml'
$Branch     = 'main'
$Api        = "https://api.github.com/repos/$Repo"
$LinkUrl    = "https://github.com/$Repo/releases/download/live/url.txt"
$DispatchUrl = "$Api/actions/workflows/$Workflow/dispatches"
$ActionsUrl = "https://github.com/$Repo/actions/workflows/$Workflow"
$PollSeconds = 6
$WaitMinutes = 20

$TokenFile  = Join-Path $env:APPDATA 'FreeMilk\token.txt'
$TokenTag   = 'dpapi:'

# The token and where it came from, or $null. A token saved by -Setup is DPAPI
# ciphertext (base64) behind the dpapi: tag; an older plain-text token.txt is
# still read. DPAPI binds the ciphertext to the Windows user account, so the
# file alone is useless on another account or machine.
function Get-Token {
  if ($env:FREEMILK_GH_TOKEN) { return @{ Value = $env:FREEMILK_GH_TOKEN.Trim(); Source = 'environment (FREEMILK_GH_TOKEN)' } }
  if (-not (Test-Path $TokenFile)) { return $null }
  $raw = (Get-Content -Raw $TokenFile).Trim()
  if (-not $raw) { return $null }
  if ($raw.StartsWith($TokenTag)) {
    try {
      $sealed = [Convert]::FromBase64String($raw.Substring($TokenTag.Length))
      $plain = [System.Security.Cryptography.ProtectedData]::Unprotect($sealed, $null, 'CurrentUser')
      return @{ Value = [System.Text.Encoding]::UTF8.GetString($plain).Trim(); Source = 'saved (DPAPI)' }
    } catch {
      Write-Host 'The saved token could not be decrypted (it was saved by another Windows user).'
      Write-Host 'Run FreeMilk.bat -Setup to save it again or delete %APPDATA%\FreeMilk\token.txt.'
      return $null
    }
  }
  return @{ Value = $raw; Source = 'saved (plain text)' }
}

function Save-Token([string]$token) {
  $dir = Split-Path -Parent $TokenFile
  New-Item -ItemType Directory -Force $dir | Out-Null
  $plain = [System.Text.Encoding]::UTF8.GetBytes($token.Trim())
  $sealed = [System.Security.Cryptography.ProtectedData]::Protect($plain, $null, 'CurrentUser')
  Set-Content -Path $TokenFile -Value ($TokenTag + [Convert]::ToBase64String($sealed)) -Encoding ASCII -NoNewline
}

# Whether GitHub accepts the token for what the launcher needs: reading the
# repo's workflow (Actions: read). Whether it can dispatch is only proven when a
# dispatch is made; a fine-grained token with Actions: read and write can do both.
function Test-Token([string]$token) {
  $hdrs = @{ 'User-Agent' = 'FreeMilk-Windows'; Authorization = "Bearer $token"; Accept = 'application/vnd.github+json' }
  try {
    Invoke-RestMethod -UseBasicParsing -TimeoutSec 10 -Headers $hdrs -Uri "$Api/actions/workflows/$Workflow" | Out-Null
    return $true
  } catch { return $false }
}

function Write-TokenStatus($token) {
  if (-not $token) {
    Write-Host 'GitHub token: none saved - FreeMilk.bat -Setup saves one (the Actions page opens instead).'
    return
  }
  if (Test-Token $token.Value) {
    Write-Host ("GitHub token: {0} - works" -f $token.Source)
  } else {
    Write-Host ("GitHub token: {0} - rejected (needs Actions: read and write + Contents: read on {1})" -f $token.Source, $Repo)
  }
}

# Asks for a token, saves it encrypted, and prints whether it works. An empty
# answer keeps whatever token is already saved; "remove" deletes the file.
function Invoke-Setup {
  Write-Host ''
  Write-Host 'FreeMilk session token setup'
  Write-Host "  Create a fine-grained token for $Repo at:"
  Write-Host '    https://github.com/settings/personal-access-tokens/new'
  Write-Host '  Repository access: only this repo. Permissions: Actions: read and write, Contents: read.'
  $entered = (Read-Host 'Paste the token and press Enter (empty keeps the saved one, "remove" deletes it)').Trim()
  if ($entered -eq 'remove') {
    Remove-Item -Force -ErrorAction SilentlyContinue $TokenFile
    Write-Host 'Saved token removed.'
    return
  }
  if ($entered) {
    Save-Token $entered
    Write-Host "Token saved to $TokenFile (DPAPI, this Windows user only)."
  }
  $saved = Get-Token
  Write-TokenStatus $saved
  return $saved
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

if ($Setup) {
  [void](Invoke-Setup)
  exit 0
}

$live = Get-Live
if (Test-Live $live) {
  Open-Window $live.Url
  exit 0
}

Write-Host 'No live FreeMilk session right now - starting one...'
$askedAt = (Get-Date)
$token = Get-Token
if (-not $token -or -not (Test-Token $token.Value)) {
  # First run (or a token GitHub no longer accepts): offer the small setup
  # prompt right here, so a saved token can dispatch with no browser trip.
  if ($token) { Write-TokenStatus $token }
  $token = Invoke-Setup
}
Write-TokenStatus $token
$started = $token -and (Start-Session $token.Value)
if (-not $started) {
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
