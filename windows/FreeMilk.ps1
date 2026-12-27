# FreeMilk for Windows — opens the live streamed FreeMilk desktop in its own window.
#
# FreeMilk has no Windows build yet. The real app runs on a free GitHub Actions
# macOS runner (see .github/workflows/freemilk.yml) and that workflow publishes
# its tunnel link to the rolling `live` release as url.txt. This script reads
# that link, checks the tunnel answers, and opens it as an app window with
# Edge or Chrome (falls back to the default browser).
#
# Starting a fresh session without opening the Actions page takes a GitHub
# token: set $env:FREEMILK_GH_TOKEN, or save a fine-grained PAT (Actions: write,
# Contents: read) in %APPDATA%\FreeMilk\token.txt. Without one, the script
# opens the Run-workflow page and waits for the new session to publish.

$ErrorActionPreference = 'Stop'
$Repo     = 'Coolsbiii/freemilk-windows'
$Workflow = 'freemilk.yml'
$Branch   = 'main'
$Api      = "https://api.github.com/repos/$Repo"
$Headers  = @{ 'User-Agent' = 'FreeMilk-Windows' }

function Get-Token {
  if ($env:FREEMILK_GH_TOKEN) { return $env:FREEMILK_GH_TOKEN.Trim() }
  $p = Join-Path $env:APPDATA 'FreeMilk\token.txt'
  if (Test-Path $p) { return (Get-Content -Raw $p).Trim() }
  return $null
}

# The link the workflow last published, or $null if nobody has run it yet.
function Get-Live {
  try {
    $rel = Invoke-RestMethod -UseBasicParsing -Headers $Headers -Uri "$Api/releases/tags/live"
  } catch { return $null }
  $asset = $rel.assets | Where-Object { $_.name -eq 'url.txt' } | Select-Object -First 1
  if (-not $asset) { return $null }
  $bust = [DateTimeOffset]::UtcNow.ToUnixTimeSeconds()
  $content = (Invoke-WebRequest -UseBasicParsing -Headers $Headers -Uri ($asset.browser_download_url + "?v=$bust")).Content
  $url = $content.Trim()
  if (-not $url) { return $null }
  return @{ Url = $url; UpdatedAt = [datetime]$asset.updated_at }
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
      -Uri "$Api/actions/workflows/$Workflow/dispatches" -Body $body | Out-Null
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

$live = Get-Live
if (Test-Live $live) {
  Open-Window $live.Url
  exit 0
}

Write-Host 'No live FreeMilk session right now - starting one...'
$askedAt = (Get-Date)
$token = Get-Token
if (-not (Start-Session $token)) {
  # No token: GitHub's own Run-workflow button does the dispatch.
  Start-Process "https://github.com/$Repo/actions/workflows/$Workflow"
  Write-Host 'On the page that just opened, press "Run workflow" (sign in as the repo owner if asked).'
}

# A macOS runner takes a few minutes to boot, install FreeMilk and open the tunnel.
$deadline = (Get-Date).AddMinutes(15)
while ((Get-Date) -lt $deadline) {
  Start-Sleep -Seconds 5
  $live = Get-Live
  if ($live -and $live.UpdatedAt -ge $askedAt.AddSeconds(-30) -and (Test-Live $live)) {
    Open-Window $live.Url
    exit 0
  }
}
Write-Host "FreeMilk did not come up in time. Check https://github.com/$Repo/actions"
exit 1
