# FreeMilk PC agent — lets the chat on the Mac run PowerShell on this PC.
#
# The PC is behind NAT, so it dials out: it long-polls the bridge (/win/poll)
# for a job, runs it here with powershell.exe and posts the result back
# (/win/result). FreeMilk.ps1 starts this hidden next to the stream window, so
# double-clicking FreeMilk.bat arms it. The link and token come from the same
# `live` release the launcher reads; when a new session replaces the tunnel the
# agent notices, re-reads url.txt and follows it.
#
# One agent per desktop: it holds a named mutex, so a second copy exits at once.
# Stop it from Task Manager (powershell.exe running FreeMilkAgent.ps1).

param(
  [string]$Link = '',
  [string]$Log = (Join-Path $env:TEMP 'FreeMilk-agent.log')
)

$ErrorActionPreference = 'Stop'
$Repo      = 'Coolsbiii/freemilk-windows'
$LiveUrl   = "https://github.com/$Repo/releases/download/live/url.txt"
$MaxOutput = 60000    # chars kept per stream; the bridge caps at 64000
$LoopSleep = 1        # pause after a failed poll
$ReReadAt  = 3        # failed polls in a row before looking for a new session
$PostTries = 3        # attempts to post one result before giving up on it

function Write-Log([string]$msg) {
  try {
    Add-Content -Path $Log -Value ('{0:yyyy-MM-dd HH:mm:ss} {1}' -f (Get-Date), $msg) -Encoding UTF8
  } catch { }
}

# Same asset the Windows launcher polls: line 1 is the link (with its token).
# The cache-buster goes through github.com so a fresh upload beats any edge copy.
function Get-LiveLink {
  $bust = [DateTimeOffset]::UtcNow.ToUnixTimeSeconds()
  try {
    $res = Invoke-WebRequest -UseBasicParsing -TimeoutSec 10 -Uri "$LiveUrl`?v=$bust"
  } catch { return '' }
  $lines = @($res.Content -split "`r?`n" | Where-Object { $_.Trim() })
  if ($lines.Count -lt 1) { return '' }
  return $lines[0].Trim()
}

function Split-Link([string]$u) {
  $base = ($u -replace '/?\?.*$', '').TrimEnd('/')
  $token = ''
  $m = [regex]::Match($u, '[?&]t=([^&]+)')
  if ($m.Success) { $token = [uri]::UnescapeDataString($m.Groups[1].Value) }
  return @{ Base = $base; Token = $token }
}

# Run one job as a child powershell. -EncodedCommand sidesteps every quoting
# rule, and the child's exit code plus both streams come back as the result.
function Invoke-Job($job) {
  $cmd = [string]$job.cmd
  $timeout = 60
  if ($job.timeout) { $timeout = [int]$job.timeout }
  if ($timeout -lt 1) { $timeout = 1 }
  if ($timeout -gt 900) { $timeout = 900 }

  $script = "[Console]::OutputEncoding=[Text.Encoding]::UTF8`n" + $cmd
  $enc = [Convert]::ToBase64String([Text.Encoding]::Unicode.GetBytes($script))
  $psi = New-Object System.Diagnostics.ProcessStartInfo
  $psi.FileName = 'powershell.exe'
  $psi.Arguments = "-NoProfile -NonInteractive -ExecutionPolicy Bypass -EncodedCommand $enc"
  $psi.UseShellExecute = $false
  $psi.CreateNoWindow = $true
  $psi.RedirectStandardOutput = $true
  $psi.RedirectStandardError = $true
  $psi.StandardOutputEncoding = [Text.Encoding]::UTF8
  $psi.StandardErrorEncoding = [Text.Encoding]::UTF8
  $psi.WorkingDirectory = $env:USERPROFILE

  $p = New-Object System.Diagnostics.Process
  $p.StartInfo = $psi
  $null = $p.Start()
  $so = $p.StandardOutput.ReadToEndAsync()
  $se = $p.StandardError.ReadToEndAsync()
  if ($p.WaitForExit($timeout * 1000)) {
    $code = $p.ExitCode
  } else {
    # Timed out: kill the tree, and call it 124 like timeout(1) does.
    try { $p.Kill() } catch { }
    $code = 124
  }
  $out = ''; $err = ''
  if ($so.Wait(3000)) { try { $out = $so.Result } catch { } }
  if ($se.Wait(3000)) { try { $err = $se.Result } catch { } }
  if ($out.Length -gt $MaxOutput) { $out = $out.Substring(0, $MaxOutput) + "`n[truncated]" }
  if ($err.Length -gt $MaxOutput) { $err = $err.Substring(0, $MaxOutput) + "`n[truncated]" }
  return @{ id = [string]$job.id; code = $code; out = $out; err = $err }
}

function Send-Result($link, $res) {
  $bytes = [Text.Encoding]::UTF8.GetBytes(($res | ConvertTo-Json -Depth 4 -Compress))
  for ($i = 1; $i -le $PostTries; $i++) {
    try {
      Invoke-RestMethod -UseBasicParsing -Method Post -TimeoutSec 30 `
        -Uri "$($link.Base)/win/result?t=$($link.Token)" `
        -ContentType 'application/json; charset=utf-8' -Body $bytes | Out-Null
      return $true
    } catch {
      Write-Log "result post failed ($i/$PostTries): $($_.Exception.Message)"
      Start-Sleep -Seconds 2
    }
  }
  return $false
}

# One agent per desktop.
$mutex = New-Object System.Threading.Mutex($false, 'Local\FreeMilkAgent')
if (-not $mutex.WaitOne(0)) { Write-Log 'another agent is already running'; exit 0 }

$current = $Link
if (-not $current) { $current = Get-LiveLink }
if (-not $current) { Write-Log 'no live link in the release yet'; exit 1 }
$link = Split-Link $current
$hostName = [uri]::EscapeDataString($env:COMPUTERNAME)
$fails = 0
Write-Log "agent up: $($link.Base) host=$env:COMPUTERNAME"

while ($true) {
  try {
    $job = Invoke-RestMethod -UseBasicParsing -TimeoutSec 35 `
      -Uri "$($link.Base)/win/poll?t=$($link.Token)&h=$hostName"
    $fails = 0
  } catch {
    $fails++
    Write-Log "poll failed ($fails): $($_.Exception.Message)"
    if ($fails -ge $ReReadAt) {
      # A new session means a new tunnel: follow url.txt to it.
      $fresh = Get-LiveLink
      if ($fresh -and $fresh -ne $current) {
        $current = $fresh
        $link = Split-Link $fresh
        Write-Log "new link: $($link.Base)"
      }
      $fails = 0
    }
    Start-Sleep -Seconds $LoopSleep
    continue
  }
  if (-not $job -or -not $job.id) { continue }
  $cmd = [string]$job.cmd
  Write-Log ("job {0}: {1}" -f $job.id, $cmd.Substring(0, [Math]::Min(120, $cmd.Length)))
  try {
    $res = Invoke-Job $job
  } catch {
    $res = @{ id = [string]$job.id; code = -1; out = ''; err = "agent: $($_.Exception.Message)" }
  }
  $null = Send-Result $link $res
}
