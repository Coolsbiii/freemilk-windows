# FreeMilk for Windows

The genuine FreeMilk app, running in its own window on your Windows PC.

FreeMilk has no Windows build yet. The app ships as an arm64 macOS 26 binary, and
its backend refuses anything that is not the app itself (Apple DeviceCheck gate),
so a hand-written Windows client cannot sign in. This repo does the honest thing
instead: a free GitHub Actions Apple-silicon runner runs the **real FreeMilk app**,
streams its screen to your browser, and sends your mouse, wheel and keyboard back
to it. On Windows that shows up as a plain app window, signed in to your own
account, with your own daily allowance.

## Use it

1. Download three files from this repo into the same folder on your PC:
   [windows/FreeMilk.bat](windows/FreeMilk.bat), [windows/FreeMilk.ps1](windows/FreeMilk.ps1)
   and [windows/FreeMilkAgent.ps1](windows/FreeMilkAgent.ps1)
   (open the file, use *Download raw file*).
2. Double-click `FreeMilk.bat`.
3. Sign in to FreeMilk inside the window (Google, your own account).

The launcher reads the link the running session published, checks the tunnel
answers, and opens it in an Edge/Chrome app window (no tabs, no address bar).
Windows 10/11 already has Edge, and `FreeMilk.bat` runs the bundled PowerShell
with `-ExecutionPolicy Bypass`, so nothing needs installing.

If the session that is live is not the one you want, or none is up, the launcher
opens the Actions page — press **Run workflow** and it connects when the new
session publishes (about 6–8 minutes to boot the Mac, install the app and open
the tunnel; give it up to 20). It polls the published link directly on github.com,
never the API, so it can wait as long as it needs.

## Sessions

- The workflow is scheduled every 6 hours and each session stays alive 5½ hours,
  so one is almost always up: double-click the bat and you are in.
- A manual **Run workflow** replaces the live session at once; the scheduled run
  waits in line and takes over when the current session ends, so it never cuts
  someone off mid-build.
- If the macOS runner pool is full a run can fail without ever starting a step;
  `.github/workflows/retry.yml` re-dispatches until a Mac lands.
- Ending a session early: cancel the run in the **Actions** tab.
- GitHub disables a schedule after 60 days with no pushes to the repo; any push
  turns it back on.
- Sessions are ephemeral. Sign in each new session, and keep your work in
  GitHub or FreeMilk Drive — the Mac is wiped when its run ends.

## Chat working on your PC

The chat on the Mac can run PowerShell on your PC — install mods, fetch files,
read a folder, whatever the ticket needs.

`FreeMilk.bat` starts `windows/FreeMilkAgent.ps1` hidden next to the window. The
PC is behind NAT, so the agent dials out through the same tunnel: it long-polls
`/win/poll`, runs each job with `powershell.exe` in your user profile (exit code,
stdout and stderr capped, 60 s by default, 10 min max) and posts the result to
`/win/result`. Commands come from `/win/exec`:

```
https://<tunnel>/win/exec?t=<token>&cmd=<url-encoded PowerShell>&timeout=<seconds>
```

The bar in the window shows `PC <name>` in green while the agent is connected.
When a session is replaced and the tunnel changes, the agent re-reads the `live`
release and follows the new link on its own. Stop it from Task Manager
(`powershell.exe` running `FreeMilkAgent.ps1`); running `FreeMilk.bat` again
while it is up is a no-op (named mutex). Its log is `%TEMP%\FreeMilk-agent.log`.

## Giving FreeMilk an MCP link to your PC (second way)

The PC can also host its own MCP server and let FreeMilk's Integrations tab
reach it — no bridge, no browser, works with FreeMilk on the iPhone/iPad or in
the streamed window:

1. Download `windows/FreeMilkPC.bat` and `windows/FreeMilkPC.ps1` into one folder.
2. Double-click `FreeMilkPC.bat`. The first run downloads `cloudflared.exe`
   (~35 MB) into `%LOCALAPPDATA%\FreeMilk\`; every run after is instant.
3. It prints a URL like `https://xxxx.trycloudflare.com/mcp/<token>`, copies it
   to the clipboard, and saves it to `%LOCALAPPDATA%\FreeMilk\pc-url.txt`.
4. In FreeMilk: **Integrations → Add MCP Server…**, paste the URL, leave the API
   key empty, Connect.

Tools: `run` (PowerShell, 60 s default / 10 min max), `read_file`, `write_file`,
`list_dir`, `screenshot` (primary screen as JPEG), `clipboard` (get/set).
The listener binds 127.0.0.1 only and cloudflared dials out, so there is no
inbound port and no firewall prompt. The token in the path is random per run;
a new run means a new URL to paste. Ctrl+C stops both. Logs:
`%TEMP%\fm-pc-tunnel.log`.

## Paste and drop

- **Ctrl+V** in the streamed window reads the text on the Windows clipboard, puts it on the
  Mac's clipboard through the bridge and sends Cmd+V to whatever has focus in FreeMilk —
  copying on the PC and pasting into the Mac app works like a local app.
- **Drag files or folders** from Explorer onto the streamed window: they upload over the
  bridge (`/drop`, 100 MB per file) into `~/Downloads` on the Mac, numbered like Finder when
  a name is taken, and a toast shows the Mac path. Folders keep their shape.

## Starting a session from the launcher (optional)

To have `FreeMilk.bat` press Run workflow for you, give it a GitHub token:
create a fine-grained PAT at <https://github.com/settings/personal-access-tokens/new>
with **Actions: read and write** and **Contents: read** on this repo, and save it
as `%APPDATA%\FreeMilk\token.txt` (or in `FREEMILK_GH_TOKEN`). The launcher then
dispatches the workflow and waits for the link itself.

## How it works

| Path | What it is |
| --- | --- |
| `.github/workflows/freemilk.yml` | Boots `macos-26`, installs FreeMilk, launches it, starts the bridge, opens a Cloudflare tunnel, publishes the link to the `live` release |
| `bridge/server.py` | Streams the Mac screen as MJPEG at 20 fps (ScreenCaptureKit helper first, ffmpeg fallback) and forwards input to CoreGraphics through one persistent `fminput serve` helper |
| `bridge/winchan.py` | Job queue between the chat and the Windows PC agent (`/win/exec`, `/win/poll`, `/win/result`) |
| `bridge/ui.html` | The browser desktop: input over a WebSocket (`/ws`), clipboard paste (Ctrl+V or the Paste button), file drop, letterbox-aware pointer mapping, key batching, fullscreen |
| `bridge/input.swift` | CoreGraphics injector: pid-targeted keys, AX verification, clipboard paste |
| `bridge/capture.swift` | ScreenCaptureKit capture helper: writes JPEG frames to stdout, fresher than ffmpeg's avfoundation screen input |
| `bridge/grant_tcc.sh` | Grants Accessibility + Screen Recording (runners boot with SIP off) |
| `bridge/keyboard_selftest.sh` | Proves which typing path works on that runner |
| `windows/FreeMilk.bat`, `windows/FreeMilk.ps1` | The Windows launcher |
| `windows/FreeMilkAgent.ps1` | The PC agent: polls the bridge and runs PowerShell jobs on this PC |
| `windows/FreeMilkPC.bat`, `windows/FreeMilkPC.ps1` | Second way: a local MCP server on the PC behind a quick tunnel, added in Integrations |

The live link lives in the `live` release as `url.txt`; its `updated_at` is when
the session started.

## Limits

- One Mac at a time, ~5½ hours per session, wiped when the run ends.
- Screen stream is ~20 fps while the screen changes (ScreenCaptureKit; the ffmpeg fallback gives ~15) over the tunnel — fine for building, not a game stream. Ctrl+V in the window pastes your Windows clipboard into the focused Mac field.
- GitHub Actions is built for CI; using a runner as a desktop is outside their
  acceptable-use policy. Fine for a session, not as a daily driver. For daily
  use, rent an Apple-silicon Mac (Scaleway ~€0.10/h, MacStadium, MacinCloud) and
  connect with a VNC client — same app, no policy question.
- Your own FreeMilk account, allowance and limits apply inside the app; this repo
  adds none and bypasses nothing.

## Credits and legal

Bridge and runner recipe adapted from [Zul-Qarnain/freemilk-mac](https://github.com/Zul-Qarnain/freemilk-mac) (public).
FreeMilk is made by Milq. This repo is unofficial and not affiliated with them.
MIT licensed — see [LICENSE](LICENSE).
