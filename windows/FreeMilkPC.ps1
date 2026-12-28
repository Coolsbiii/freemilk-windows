# FreeMilk PC link — an MCP server on this Windows PC, reachable from FreeMilk.
#
# Runs a small MCP server (streamable HTTP, JSON-RPC 2.0) on 127.0.0.1 and puts
# a Cloudflare quick tunnel in front of it, so FreeMilk's Integrations tab can
# add it like any remote MCP server. The URL carries a random token in its path
# (/mcp/<token>), so only someone holding the URL can call the tools — no key
# to paste into the add-server card.
#
# Tools: run (PowerShell), read_file, write_file, list_dir, screenshot, clipboard.
# Nothing listens on a public port: the tunnel dials out, the listener stays on
# loopback. Ctrl+C stops both (listener first, then the tunnel).

param(
  [int]$Port = 0,                     # 0 = let Windows pick a free loopback port
  [int]$TunnelWaitSeconds = 40        # cloudflared usually publishes in 2-5 s
)

$ErrorActionPreference = 'Stop'
$CloudflaredUrl = 'https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-windows-amd64.exe'
$MaxBody = 4MB                      # JSON-RPC bodies only; screenshots go out, not in
$MaxOut = 60000                     # chars of stdout kept per run
$MaxErr = 20000                     # chars of stderr kept per run
$ShotMaxWidth = 1440                # screenshot scaled down to at most this wide
$ShotQuality = 72                   # JPEG quality for screenshots

# --- json -------------------------------------------------------------------
Add-Type -AssemblyName System.Web.Extensions
$script:Ser = New-Object System.Web.Script.Serialization.JavaScriptSerializer
# A 1080p JPEG screenshot is > 2 MB base64 and the default cap is 2 MB.
$script:Ser.MaxJsonLength = 64MB
$script:Token = ''
$script:Tools = @()

function New-Token {
  $b = New-Object byte[] 16
  [Security.Cryptography.RandomNumberGenerator]::Create().GetBytes($b)
  return (($b | ForEach-Object { $_.ToString('x2') }) -join '')
}

# --- tools ------------------------------------------------------------------
function Invoke-Ps([string]$cmd, [int]$timeout, [string]$cwd) {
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
  $psi.WorkingDirectory = if ($cwd -and (Test-Path -LiteralPath $cwd)) {
    (Resolve-Path -LiteralPath $cwd).Path
  } else { $env:USERPROFILE }
  $p = New-Object System.Diagnostics.Process
  $p.StartInfo = $psi
  $null = $p.Start()
  $so = $p.StandardOutput.ReadToEndAsync()
  $se = $p.StandardError.ReadToEndAsync()
  $code = 124                                   # timeout(1)'s code for "killed"
  if ($p.WaitForExit($timeout * 1000)) { $code = $p.ExitCode } else { try { $p.Kill() } catch { } }
  $out = ''; $err = ''
  if ($so.Wait(3000)) { try { $out = $so.Result } catch { } }
  if ($se.Wait(3000)) { try { $err = $se.Result } catch { } }
  if ($out.Length -gt $MaxOut) { $out = $out.Substring(0, $MaxOut) + "`n[truncated]" }
  if ($err.Length -gt $MaxErr) { $err = $err.Substring(0, $MaxErr) + "`n[truncated]" }
  return @{ Code = $code; Out = $out; Err = $err }
}

function Tool-Run($a) {
  $cmd = [string]$a['command']
  if (-not $cmd.Trim()) { throw 'command is empty' }
  $timeout = 60
  if ($a['timeout_seconds']) { $timeout = [int]$a['timeout_seconds'] }
  if ($timeout -lt 1) { $timeout = 1 } elseif ($timeout -gt 600) { $timeout = 600 }
  $r = Invoke-Ps $cmd $timeout ([string]$a['cwd'])
  $txt = "exit: $($r.Code)"
  if ($r.Out) { $txt += "`n--- stdout ---`n$($r.Out)" }
  if ($r.Err) { $txt += "`n--- stderr ---`n$($r.Err)" }
  return @{ content = @(@{ type = 'text'; text = $txt }) }
}

function Tool-ReadFile($a) {
  $p = [string]$a['path']
  if (-not $p) { throw 'path is required' }
  if (-not (Test-Path -LiteralPath $p -PathType Leaf)) { throw "no such file: $p" }
  $max = 60000
  if ($a['max_chars']) { $max = [Math]::Min(200000, [Math]::Max(100, [int]$a['max_chars'])) }
  $full = (Resolve-Path -LiteralPath $p).Path
  $fs = [IO.File]::OpenRead($full)
  try {
    $size = $fs.Length
    $buf = New-Object byte[] $max
    $n = $fs.Read($buf, 0, $max)
  } finally { $fs.Close() }
  $txt = [Text.Encoding]::UTF8.GetString($buf, 0, $n)
  if ($size -gt $n) { $txt += "`n[truncated: $n of $size bytes]" }
  return @{ content = @(@{ type = 'text'; text = $txt }) }
}

function Tool-WriteFile($a) {
  $p = [string]$a['path']
  if (-not $p) { throw 'path is required' }
  $txt = [string]$a['content']
  # Relative paths resolve against the server's working directory.
  $full = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($p)
  $dir = Split-Path -Parent $full
  if ($dir -and -not (Test-Path -LiteralPath $dir)) {
    $null = New-Item -ItemType Directory -Force -Path $dir
  }
  [IO.File]::WriteAllText($full, $txt, [Text.UTF8Encoding]::new($false))
  $len = (Get-Item -LiteralPath $full).Length
  return @{ content = @(@{ type = 'text'; text = "wrote $len bytes to $full" }) }
}

function Tool-ListDir($a) {
  $p = [string]$a['path']
  if (-not $p) { $p = $env:USERPROFILE }
  if (-not (Test-Path -LiteralPath $p)) { throw "no such path: $p" }
  $items = @(Get-ChildItem -LiteralPath $p -Force |
    Sort-Object @{ Expression = { -not $_.PSIsContainer } }, Name | Select-Object -First 500)
  $lines = foreach ($i in $items) {
    if ($i.PSIsContainer) { "dir        $($i.Name)\" }
    else { '{0,10}  {1}' -f $i.Length, $i.Name }
  }
  if ($items.Count -ge 500) { $lines += '[first 500 entries]' }
  return @{ content = @(@{ type = 'text'; text = ($lines -join "`n") }) }
}

function Tool-Screenshot($a) {
  Add-Type -AssemblyName System.Windows.Forms
  Add-Type -AssemblyName System.Drawing
  $b = [System.Windows.Forms.Screen]::PrimaryScreen.Bounds
  $maxW = $ShotMaxWidth
  if ($a['width']) { $maxW = [Math]::Min(2000, [Math]::Max(320, [int]$a['width'])) }
  $scale = [Math]::Min(1.0, $maxW / $b.Width)
  $w = [int]($b.Width * $scale); $h = [int]($b.Height * $scale)
  $bmp = New-Object System.Drawing.Bitmap $w, $h
  $g = [System.Drawing.Graphics]::FromImage($bmp)
  try {
    $g.InterpolationMode = [System.Drawing.Drawing2D.InterpolationMode]::HighQualityBicubic
    $g.CopyFromScreen($b.X, $b.Y, 0, 0, (New-Object System.Drawing.Size $w, $h))
    $ms = New-Object System.IO.MemoryStream
    $enc = [System.Drawing.Imaging.ImageCodecInfo]::GetImageEncoders() |
      Where-Object { $_.MimeType -eq 'image/jpeg' } | Select-Object -First 1
    $ep = New-Object System.Drawing.Imaging.EncoderParameters -ArgumentList @(1)
    $ep.Param[0] = New-Object System.Drawing.Imaging.EncoderParameter -ArgumentList @(
      [System.Drawing.Imaging.Encoder]::Quality, [long]$ShotQuality)
    $bmp.Save($ms, $enc, $ep)
    $b64 = [Convert]::ToBase64String($ms.ToArray())
  } finally { $g.Dispose(); $bmp.Dispose() }
  return @{ content = @(
    @{ type = 'image'; mimeType = 'image/jpeg'; data = $b64 },
    @{ type = 'text'; text = "screen $($b.Width)x$($b.Height) -> ${w}x${h} jpeg" }
  ) }
}

function Tool-Clipboard($a) {
  if ([string]$a['action'] -eq 'set') {
    Set-Clipboard -Value ([string]$a['text'])
    return @{ content = @(@{ type = 'text'; text = 'clipboard set' }) }
  }
  $t = [string](Get-Clipboard -Raw)
  return @{ content = @(@{ type = 'text'; text = $t }) }
}

$script:Tools = @(
  @{ name = 'run'
     description = 'Run a PowerShell script on the Windows PC. Returns exit code, stdout and stderr. Working directory defaults to the user profile. Output is capped; use timeout_seconds for long downloads/builds (default 60, max 600).'
     inputSchema = @{ type = 'object'; properties = @{
         command = @{ type = 'string'; description = 'PowerShell script to run' }
         timeout_seconds = @{ type = 'integer'; description = 'Kill it after this many seconds (default 60, max 600)' }
         cwd = @{ type = 'string'; description = 'Working directory (default %USERPROFILE%)' }
       }; required = @('command') } },
  @{ name = 'read_file'
     description = 'Read a text file from the PC as UTF-8. Capped at max_chars bytes.'
     inputSchema = @{ type = 'object'; properties = @{
         path = @{ type = 'string'; description = 'File path' }
         max_chars = @{ type = 'integer'; description = 'Bytes to read (default 60000, max 200000)' }
       }; required = @('path') } },
  @{ name = 'write_file'
     description = 'Write a text file on the PC as UTF-8 (no BOM), creating parent folders. Overwrites an existing file.'
     inputSchema = @{ type = 'object'; properties = @{
         path = @{ type = 'string'; description = 'File path' }
         content = @{ type = 'string'; description = 'Full file contents' }
       }; required = @('path', 'content') } },
  @{ name = 'list_dir'
     description = 'List a folder on the PC: directories first, then files with sizes. First 500 entries.'
     inputSchema = @{ type = 'object'; properties = @{
         path = @{ type = 'string'; description = 'Folder path (default %USERPROFILE%)' }
       }; required = @() } },
  @{ name = 'screenshot'
     description = 'Capture the PC primary screen as a JPEG image. Fails when the desktop is locked.'
     inputSchema = @{ type = 'object'; properties = @{
         width = @{ type = 'integer'; description = 'Max image width in pixels (default 1440, max 2000)' }
       }; required = @() } },
  @{ name = 'clipboard'
     description = 'Read or set the Windows clipboard text. action=get (default) returns it, action=set replaces it with text.'
     inputSchema = @{ type = 'object'; properties = @{
         action = @{ type = 'string'; description = 'get or set' }
         text = @{ type = 'string'; description = 'Text to put on the clipboard when action=set' }
       }; required = @() } }
)

# --- mcp (JSON-RPC 2.0 over streamable HTTP) ---------------------------------
function Tool-Result($res) {
  return @{ content = @($res.content); isError = $false }
}

function Handle-One($m) {
  if (-not ($m -is [System.Collections.IDictionary])) {
    return @{ jsonrpc = '2.0'; id = $null; error = @{ code = -32700; message = 'parse error' } }
  }
  $method = [string]$m['method']
  $id = $m['id']
  $hasId = $m.ContainsKey('id')
  $params = $m['params']
  try {
    switch ($method) {
      'initialize' {
        # Echo the client's protocol version: we only use base features.
        $pv = '2025-03-26'
        if ($params -and $params['protocolVersion']) { $pv = [string]$params['protocolVersion'] }
        return @{ jsonrpc = '2.0'; id = $id; result = @{
            protocolVersion = $pv
            capabilities = @{ tools = @{} }
            serverInfo = @{ name = 'freemilk-pc'; version = '1.0.0' }
            instructions = 'Tools on a Windows PC. run does anything files do not cover.' } }
      }
      'notifications/initialized' { return $null }
      'ping' { if ($hasId) { return @{ jsonrpc = '2.0'; id = $id; result = @{} } } return $null }
      'tools/list' { return @{ jsonrpc = '2.0'; id = $id; result = @{ tools = $script:Tools } } }
      'tools/call' {
        $name = [string]$params['name']
        $a = @{}
        if ($params -and $params['arguments']) { $a = $params['arguments'] }
        try {
          switch ($name) {
            'run'        { $res = Tool-Run $a }
            'read_file'  { $res = Tool-ReadFile $a }
            'write_file' { $res = Tool-WriteFile $a }
            'list_dir'   { $res = Tool-ListDir $a }
            'screenshot' { $res = Tool-Screenshot $a }
            'clipboard'  { $res = Tool-Clipboard $a }
            default      { throw "unknown tool: $name" }
          }
          return @{ jsonrpc = '2.0'; id = $id; result = (Tool-Result $res) }
        } catch {
          return @{ jsonrpc = '2.0'; id = $id; result = @{
              content = @(@{ type = 'text'; text = [string]$_.Exception.Message }); isError = $true } }
        }
      }
      default {
        if ($hasId) { return @{ jsonrpc = '2.0'; id = $id; error = @{ code = -32601; message = "unknown method: $method" } } }
        return $null
      }
    }
  } catch {
    if ($hasId) { return @{ jsonrpc = '2.0'; id = $id; error = @{ code = -32603; message = [string]$_.Exception.Message } } }
    return $null
  }
}

function Handle-Rpc($msg) {
  # A JSON array is a 2025-03-26 batch; notifications inside it have no id.
  if ($msg -is [System.Collections.IList] -and -not ($msg -is [System.Collections.IDictionary])) {
    $out = New-Object System.Collections.ArrayList
    foreach ($m in $msg) {
      $r = Handle-One $m
      if ($null -ne $r) { $null = $out.Add($r) }
    }
    if ($out.Count -eq 0) { return $null }
    return $out
  }
  return Handle-One $msg
}

# --- http -------------------------------------------------------------------
function Read-Request($stream) {
  $head = New-Object System.Collections.Generic.List[byte]
  $one = New-Object byte[] 1
  while ($head.Count -lt 16384) {
    $n = $stream.Read($one, 0, 1)
    if ($n -lt 1) { return $null }
    $head.Add($one[0])
    $c = $head.Count
    if ($c -ge 4 -and $head[$c - 4] -eq 13 -and $head[$c - 3] -eq 10 -and
        $head[$c - 2] -eq 13 -and $head[$c - 1] -eq 10) { break }
  }
  if ($head.Count -ge 16384) { return $null }
  $lines = [Text.Encoding]::ASCII.GetString($head.ToArray()) -split "`r`n"
  $first = $lines[0] -split ' '
  if ($first.Count -lt 2) { return $null }
  $headers = @{}
  for ($i = 1; $i -lt $lines.Count; $i++) {
    $ln = $lines[$i]
    $k = $ln.IndexOf(':')
    if ($k -gt 0) { $headers[$ln.Substring(0, $k).Trim().ToLower()] = $ln.Substring($k + 1).Trim() }
  }
  $len = 0
  if ($headers.ContainsKey('content-length')) { [void][int]::TryParse($headers['content-length'], [ref]$len) }
  if ($len -lt 0 -or $len -gt $MaxBody) { return $null }
  $body = New-Object byte[] $len
  $got = 0
  while ($got -lt $len) {
    $n = $stream.Read($body, $got, $len - $got)
    if ($n -lt 1) { return $null }
    $got += $n
  }
  return @{ Method = $first[0].ToUpper(); Path = $first[1]; Headers = $headers; Body = $body }
}

function Send-Response($stream, [int]$code, [string]$ctype, [byte[]]$body, [string]$extra = '') {
  $reasons = @{ 200 = 'OK'; 202 = 'Accepted'; 400 = 'Bad Request'; 404 = 'Not Found';
                405 = 'Method Not Allowed'; 413 = 'Payload Too Large' }
  $reason = $reasons[$code]
  if (-not $reason) { $reason = 'OK' }
  $head = "HTTP/1.1 $code $reason`r`nContent-Type: $ctype`r`nContent-Length: $($body.Length)`r`nConnection: close`r`n$extra`r`n"
  $hb = [Text.Encoding]::ASCII.GetBytes($head)
  $stream.Write($hb, 0, $hb.Length)
  if ($body.Length -gt 0) { $stream.Write($body, 0, $body.Length) }
  $stream.Flush()
}

function Handle-Client($client) {
  $client.ReceiveTimeout = 15000
  $client.SendTimeout = 15000
  $stream = $client.GetStream()
  $req = Read-Request $stream
  if (-not $req) { return }
  # The token lives in the path: a bare tunnel URL answers like any other host.
  $path = ($req.Path -replace '\?.*$', '').TrimEnd('/')
  if ($path -ne "/mcp/$($script:Token)") {
    Send-Response $stream 404 'text/plain; charset=utf-8' ([Text.Encoding]::UTF8.GetBytes('not found'))
    return
  }
  if ($req.Method -eq 'GET') {
    # No server-initiated SSE stream; the spec has clients fall back to POST.
    Send-Response $stream 405 'text/plain; charset=utf-8' ([Text.Encoding]::UTF8.GetBytes('POST json-rpc here')) "Allow: POST`r`n"
    return
  }
  if ($req.Method -ne 'POST') {
    Send-Response $stream 405 'text/plain; charset=utf-8' ([Text.Encoding]::UTF8.GetBytes('POST json-rpc here')) "Allow: POST`r`n"
    return
  }
  $reply = $null
  try {
    $text = [Text.Encoding]::UTF8.GetString($req.Body)
    if ($text.Trim()) { $reply = Handle-Rpc $script:Ser.DeserializeObject($text) }
  } catch {
    $reply = @{ jsonrpc = '2.0'; id = $null; error = @{ code = -32700; message = [string]$_.Exception.Message } }
  }
  if ($null -eq $reply) {
    Send-Response $stream 202 'text/plain; charset=utf-8' ([byte[]]@())
    return
  }
  $json = $script:Ser.Serialize($reply)
  $accept = [string]$req.Headers['accept']
  if ($accept -like '*text/event-stream*' -and $accept -notlike '*application/json*') {
    # A client that only speaks SSE gets one message event and the stream closes.
    $body = [Text.Encoding]::UTF8.GetBytes("event: message`ndata: $json`n`n")
    Send-Response $stream 200 'text/event-stream' $body "Cache-Control: no-store`r`n"
  } else {
    Send-Response $stream 200 'application/json' ([Text.Encoding]::UTF8.GetBytes($json))
  }
}

# --- main -------------------------------------------------------------------
[Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12
$script:Token = New-Token

$listener = [System.Net.Sockets.TcpListener]::new([System.Net.IPAddress]::Loopback, $Port)
$listener.Start()
$port = ([System.Net.IPEndPoint]$listener.LocalEndpoint).Port

$cfDir = Join-Path $env:LOCALAPPDATA 'FreeMilk'
$cfExe = Join-Path $cfDir 'cloudflared.exe'
if (-not (Test-Path -LiteralPath $cfExe)) {
  Write-Host 'Downloading cloudflared (once, ~35 MB)...'
  $null = New-Item -ItemType Directory -Force -Path $cfDir
  Invoke-WebRequest -UseBasicParsing -Uri $CloudflaredUrl -OutFile $cfExe
}

# Redirect to files, not pipes: cloudflared logs every request and a full pipe
# would stall it while this single thread is busy answering.
$cfLog = Join-Path $env:TEMP 'fm-pc-tunnel.log'
$cfOut = Join-Path $env:TEMP 'fm-pc-tunnel.out'
Remove-Item -LiteralPath $cfLog, $cfOut -ErrorAction SilentlyContinue
$cf = Start-Process -FilePath $cfExe -WindowStyle Hidden -PassThru `
  -ArgumentList @('tunnel', '--url', "http://127.0.0.1:$port", '--no-autoupdate') `
  -RedirectStandardError $cfLog -RedirectStandardOutput $cfOut

$url = ''
$deadline = (Get-Date).AddSeconds($TunnelWaitSeconds)
while (-not $url -and (Get-Date) -lt $deadline) {
  Start-Sleep -Milliseconds 500
  $raw = Get-Content -Raw -LiteralPath $cfLog -ErrorAction SilentlyContinue
  if ($raw) {
    $m = [regex]::Match($raw, 'https://[a-z0-9-]+\.trycloudflare\.com')
    if ($m.Success) { $url = $m.Value }
  }
}
if (-not $url) {
  if ($cf -and -not $cf.HasExited) { try { $cf.Kill() } catch { } }
  $listener.Stop()
  Write-Host 'cloudflared did not publish a URL. Last lines of its log:'
  Get-Content -LiteralPath $cfLog -ErrorAction SilentlyContinue | Select-Object -Last 20
  exit 1
}

$mcpUrl = "$url/mcp/$($script:Token)"
# Keep the URL (token and all) in a file too: close the window and it is still
# there for the next paste, since the token dies with this run.
$urlFile = Join-Path $env:LOCALAPPDATA 'FreeMilk\pc-url.txt'
try { Set-Content -LiteralPath $urlFile -Value $mcpUrl -Encoding ASCII } catch { }
Write-Host ''
Write-Host 'FreeMilk PC link is up. In FreeMilk: Integrations -> Add MCP Server..., paste:'
Write-Host "  $mcpUrl"
Write-Host "(already on the clipboard and saved in $urlFile; no API key needed)"
Write-Host 'Keep this window open. Ctrl+C stops the server and the tunnel.'
try { Set-Clipboard -Value $mcpUrl } catch { }

try {
  while ($true) {
    $client = $listener.AcceptTcpClient()
    try { Handle-Client $client } catch { } finally { $client.Close() }
  }
} finally {
  # Ordered teardown: stop accepting, then take the tunnel down with us.
  $listener.Stop()
  if ($cf -and -not $cf.HasExited) { try { $cf.Kill() } catch { } }
}
