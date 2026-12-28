#!/usr/bin/env python3
"""FreeMilk web desktop.

Runs on the Mac: streams the screen as MJPEG and forwards mouse/keyboard to
CoreGraphics through the compiled `fminput` helper. Lets a Windows browser
drive the genuine FreeMilk app with no VNC/ARD authentication involved.
"""
import json
import os
import re
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

import winchan

HERE = os.path.dirname(os.path.abspath(__file__))
PORT = int(os.environ.get("FM_PORT", "8080"))
TOKEN = os.environ.get("FM_TOKEN", "")
HELPER = os.environ.get("FM_INPUT", "/tmp/fminput")
# auto: ffmpeg when it works, screencapture otherwise. screencapture: always the
# WindowServer path (slower, but avfoundation can miss GPU-composited layers).
CAPTURE_MODE = os.environ.get("FM_CAPTURE", "auto")

# screencapture itself takes ~0.15 s per shot, so this pause sets the fallback
# rate (~3 fps). The ffmpeg path is preferred when it has screen permission.
FALLBACK_FRAME_INTERVAL = 0.12

# Where a file dragged from Windows lands on the Mac, and the caps these paths share:
# Cloudflare takes a 100 MB request body, and a paste travels as one JSON string.
DOWNLOADS = os.environ.get("FM_DOWNLOADS", os.path.expanduser("~/Downloads"))
DROP_CAP = 100 * 1024 * 1024
CLIP_CAP = 1024 * 1024
CLIP_BODY_CAP = 8 * 1024 * 1024
NAME_PARTS = 16  # a dragged tree's path is cut to this many parts, never unbounded

FRAME = None
FRAME_LOCK = threading.Lock()
FRAME_SEQ = 0
SCREEN = [1440, 900]
CAPTURE = ["starting"]


def log(*a):
    print(*a, file=sys.stderr, flush=True)


def run(cmd, timeout=20):
    return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)


def jpeg_size(data, limit=65536):
    """Width and height from a JPEG's SOF marker; None when it cannot be read."""
    v = data[:limit]
    i, n = 2, len(v) - 9
    while i < n:
        if v[i] != 0xFF:
            i += 1
            continue
        m = v[i + 1]
        if m in (0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF):
            h = (v[i + 5] << 8) + v[i + 6]
            w = (v[i + 7] << 8) + v[i + 8]
            return (w, h) if w and h else None
        if m == 0xD8 or m == 0xD9 or 0xD0 <= m <= 0xD7:
            i += 2
            continue
        seg = (v[i + 2] << 8) + v[i + 3]
        if seg < 2:
            return None
        i += 2 + seg
    return None


def detect_screen():
    # Ground truth is a real screencapture: it comes out in display pixels and
    # needs no Automation permission. The ffmpeg stream may be scaled down, so
    # pointer mapping must use this size, never the frame's.
    try:
        tmp = "/tmp/fm_probe.jpg"
        run(["screencapture", "-x", "-t", "jpg", tmp], timeout=20)
        with open(tmp, "rb") as f:
            size = jpeg_size(f.read())
        if size:
            SCREEN[0], SCREEN[1] = size
            log("screen (screencapture):", SCREEN)
            return
    except Exception as e:
        log("screencapture probe failed:", e)
    try:
        out = run(["osascript", "-e",
                   'tell application "Finder" to get bounds of window of desktop']).stdout.strip()
        parts = [int(float(p)) for p in out.split(",")]
        if len(parts) == 4 and parts[2] > 0:
            SCREEN[0], SCREEN[1] = parts[2] - parts[0], parts[3] - parts[1]
    except Exception as e:
        log("screen detect failed:", e)
    log("screen:", SCREEN)


def ffmpeg_screen_index():
    try:
        p = run(["ffmpeg", "-hide_banner", "-f", "avfoundation",
                 "-list_devices", "true", "-i", ""], timeout=25)
        m = re.search(r"\[(\d+)\]\s+Capture screen 0", p.stderr)
        if m:
            return m.group(1)
    except Exception as e:
        log("avfoundation list failed:", e)
    return None


def store(frame):
    global FRAME, FRAME_SEQ
    with FRAME_LOCK:
        FRAME = frame
        FRAME_SEQ += 1


def capture_ffmpeg(index):
    cmd = [
        "ffmpeg", "-hide_banner", "-loglevel", "error",
        "-f", "avfoundation", "-capture_cursor", "1", "-framerate", "15",
        "-i", f"{index}:none",
        "-vf", "fps=8,scale='min(1800,iw)':-2",
        "-q:v", "6", "-f", "mjpeg", "-",
    ]
    log("capture via:", " ".join(cmd))
    p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    buf = b""
    try:
        while True:
            chunk = p.stdout.read(65536)
            if not chunk:
                break
            buf += chunk
            while True:
                s = buf.find(b"\xff\xd8")
                if s < 0:
                    buf = buf[-2:]
                    break
                e = buf.find(b"\xff\xd9", s + 2)
                if e < 0:
                    buf = buf[s:]
                    break
                store(buf[s:e + 2])
                buf = buf[e + 2:]
            # A runaway buffer means no JPEG end marker was found; drop the junk.
            if len(buf) > 4_000_000:
                buf = buf[-1_000_000:]
    finally:
        try:
            p.kill()
        except Exception:
            pass
        err = p.stderr.read(400).decode("utf-8", "replace")
        if err:
            log("ffmpeg stderr:", err)


def capture_screencapture():
    log("capture via: screencapture loop")
    CAPTURE[0] = "screencapture"
    tmp = "/tmp/fm_frame.jpg"
    while True:
        try:
            run(["screencapture", "-x", "-t", "jpg", tmp], timeout=15)
            with open(tmp, "rb") as f:
                data = f.read()
            if data.startswith(b"\xff\xd8"):
                store(data)
        except Exception as e:
            log("screencapture failed:", e)
        time.sleep(FALLBACK_FRAME_INTERVAL)


def start_capture():
    if CAPTURE_MODE != "screencapture":
        idx = ffmpeg_screen_index()
        if idx is not None:
            CAPTURE[0] = "ffmpeg"
            t = threading.Thread(target=capture_ffmpeg, args=(idx,), daemon=True)
            t.start()
            deadline = time.time() + 12
            while time.time() < deadline:
                with FRAME_LOCK:
                    if FRAME:
                        log("ffmpeg capture OK")
                        return
                time.sleep(0.5)
            log("ffmpeg produced no frames, falling back")
    threading.Thread(target=capture_screencapture, daemon=True).start()


def inject(args):
    try:
        subprocess.Popen([HELPER] + [str(x) for x in args],
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except Exception as e:
        log("inject failed:", e)


def inject_wait(args, timeout=8, text=None):
    try:
        p = subprocess.run([HELPER] + [str(x) for x in args], input=text,
                           capture_output=True, text=True, timeout=timeout)
        return (p.stdout or "").strip(), (p.stderr or "").strip()
    except Exception as e:
        log("inject_wait failed:", e)
        return "", str(e)


def osa_keystroke(s):
    """Fallback typing through System Events, which has its own TCC identity."""
    script = 'tell application "System Events" to keystroke "%s"' % s.replace("\\", "\\\\").replace('"', '\\"')
    try:
        subprocess.run(["osascript", "-e", script], capture_output=True, timeout=20)
    except Exception as e:
        log("osascript keystroke failed:", e)


def type_text(s):
    # Clipboard + Cmd+V: Chromium's renderer ignores posted unicode key events,
    # so a paste is the one path that lands in web fields (sign-in pages) as
    # well as native ones.
    out, _ = inject_wait(["paste", s])
    if out != "pasted":
        log("helper paste:", out or "(no output)")
        osa_keystroke(s)


def paste_text(s):
    out, _ = inject_wait(["paste", s])
    if out != "pasted":
        osa_keystroke(s)


def handle_input(ev):
    """Translate a browser event into an fminput command."""
    w, h = SCREEN
    kind = ev.get("t")

    def px(x, y):
        return int(max(0, min(1, float(x))) * w), int(max(0, min(1, float(y))) * h)

    if kind in ("move", "drag"):
        x, y = px(ev.get("x", 0), ev.get("y", 0))
        inject(["drag" if kind == "drag" else "move", x, y])
    elif kind in ("down", "up", "click"):
        x, y = px(ev.get("x", 0), ev.get("y", 0))
        inject([kind, x, y, int(ev.get("b", 0))])
    elif kind == "scroll":
        inject(["scroll", int(float(ev.get("dy", 0)))])
    elif kind == "key":
        inject(["key", int(ev.get("code", 0)), int(ev.get("flags", 0))])
    elif kind == "text":
        type_text(str(ev.get("s", "")))
    elif kind == "paste":
        paste_text(str(ev.get("s", "")))
    elif kind == "activate":
        out, _ = inject_wait(["activate"])
        if out != "activated":
            subprocess.Popen(["open", "-a", "/Applications/FreeMilk.app"],
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def jbytes(obj):
    # Windows output can carry bytes UTF-8 has no shape for; replace, not crash.
    return json.dumps(obj, ensure_ascii=False).encode("utf-8", "replace")


def drop_parts(rel):
    """The dropped path as parts that stay inside Downloads: no .., no absolute, no control bytes."""
    out = []
    for part in rel.replace("\\", "/").split("/"):
        if part in ("", ".", ".."):
            continue
        clean = re.sub(r'[\x00-\x1f<>:"|?*]', "_", part).strip()
        if clean:
            out.append(clean[:200])
    return out[:NAME_PARTS]


def drop_target(folder, parts):
    """Downloads/<parts>, numbered the way Finder does when something is already there."""
    base = os.path.join(folder, *parts[:-1])
    name = parts[-1]
    stem, dot, ext = name.rpartition(".")
    if not dot:
        stem, ext = name, ""
    suffix = ("." + ext) if dot else ""
    target = os.path.join(base, name)
    n = 2
    while os.path.exists(target) and n < 1000:
        target = os.path.join(base, "%s (%d)%s" % (stem, n, suffix))
        n += 1
    return target


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        pass

    def authorized(self):
        if not TOKEN:
            return True
        qs = parse_qs(urlparse(self.path).query)
        if qs.get("t", [""])[0] == TOKEN:
            return True
        return self.headers.get("X-Token", "") == TOKEN

    def send_bytes(self, body, ctype, code=200):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        path = urlparse(self.path).path
        if path == "/health":
            with FRAME_LOCK:
                size = len(FRAME) if FRAME else 0
            self.send_bytes(json.dumps({"ok": True, "screen": SCREEN,
                                        "capture": CAPTURE[0],
                                        "frame": size, "seq": FRAME_SEQ}).encode(),
                            "application/json")
            return
        if path == "/":
            try:
                with open(os.path.join(HERE, "ui.html"), "rb") as f:
                    page = f.read()
            except Exception:
                self.send_bytes(b"ui.html missing", "text/plain", 500)
                return
            self.send_bytes(page.replace(b"__TOKEN__", TOKEN.encode()), "text/html; charset=utf-8")
            return
        if path == "/win/status":
            if not self.authorized():
                self.send_bytes(b"no", "text/plain", 403)
                return
            self.send_bytes(jbytes(winchan.status()), "application/json")
            return
        if path == "/win/poll":
            # The Windows agent hangs here: it leaves with a job, or with {}.
            if not self.authorized():
                self.send_bytes(b"no", "text/plain", 403)
                return
            qs = parse_qs(urlparse(self.path).query)
            job = winchan.take(qs.get("h", [""])[0][:64], winchan.WAIT)
            self.send_bytes(jbytes(job or {}), "application/json")
            return
        if path == "/win/exec":
            self.send_win_exec()
            return
        if path == "/stream":
            if not self.authorized():
                self.send_bytes(b"no", "text/plain", 403)
                return
            self.send_response(200)
            self.send_header("Content-Type", "multipart/x-mixed-replace; boundary=fmframe")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            last = -1
            try:
                while True:
                    with FRAME_LOCK:
                        frame, seq = FRAME, FRAME_SEQ
                    if frame is None or seq == last:
                        time.sleep(0.04)
                        continue
                    last = seq
                    self.wfile.write(b"--fmframe\r\nContent-Type: image/jpeg\r\n"
                                     b"Content-Length: " + str(len(frame)).encode() + b"\r\n\r\n")
                    self.wfile.write(frame)
                    self.wfile.write(b"\r\n")
                    self.wfile.flush()
            except Exception:
                return
        self.send_bytes(b"not found", "text/plain", 404)

    def send_win_exec(self):
        """Run a PowerShell command on the PC and return what it printed."""
        if not self.authorized():
            self.send_bytes(b"no", "text/plain", 403)
            return
        qs = parse_qs(urlparse(self.path).query)
        cmd = qs.get("cmd", [""])[0]
        if not cmd.strip():
            self.send_bytes(jbytes({"ok": False, "error": "empty cmd"}), "application/json")
            return
        if len(cmd) > winchan.CMD_MAX:
            self.send_bytes(jbytes({"ok": False,
                                    "error": "cmd over %d chars" % winchan.CMD_MAX}),
                            "application/json")
            return
        try:
            timeout = int(qs.get("timeout", [str(winchan.EXEC_DEFAULT)])[0])
        except ValueError:
            timeout = winchan.EXEC_DEFAULT
        timeout = max(1, min(winchan.EXEC_MAX, timeout))
        jid = winchan.submit(cmd, timeout)
        if not jid:
            self.send_bytes(jbytes({"ok": False, "error": "queue full"}), "application/json")
            return
        # The agent needs the job's own runtime plus a little to post it back.
        res = winchan.wait(jid, timeout + 10)
        if res is None:
            winchan.cancel(jid)
            self.send_bytes(jbytes({"ok": False, "error": "no answer from the PC agent"}),
                            "application/json")
            return
        res["ok"] = res.get("code") == 0
        self.send_bytes(jbytes(res), "application/json")

    def post_win_result(self):
        """The PC agent reporting a finished job."""
        if not self.authorized():
            self.send_bytes(b"no", "text/plain", 403)
            return
        try:
            n = int(self.headers.get("Content-Length", "0"))
            data = json.loads(self.rfile.read(min(n, winchan.BODY_MAX)) or b"{}")
            jid = str(data.get("id", ""))
            try:
                code = int(data.get("code", -1))
            except (TypeError, ValueError):
                code = -1
            winchan.finish(jid, {"code": code,
                                 "out": str(data.get("out", ""))[:winchan.OUT_MAX],
                                 "err": str(data.get("err", ""))[:winchan.OUT_MAX]})
        except Exception as e:
            log("win result error:", e)
        self.send_bytes(b'{"ok":true}', "application/json")

    def read_json(self, most):
        """The body as JSON, bounded: a body over `most` bytes isn't read at all."""
        try:
            n = int(self.headers.get("Content-Length", "0") or 0)
        except ValueError:
            n = 0
        if n <= 0 or n > most:
            return {}
        try:
            return json.loads(self.rfile.read(n) or b"{}")
        except ValueError:
            return {}

    def post_clip(self):
        """The text on the Windows clipboard: onto the Mac's clipboard, then Cmd+V."""
        if not self.authorized():
            self.send_bytes(b"no", "text/plain", 403)
            return
        text = str(self.read_json(CLIP_BODY_CAP).get("s", ""))
        if not text:
            self.send_bytes(jbytes({"ok": False, "error": "the clipboard is empty"}), "application/json")
            return
        if len(text.encode("utf-8", "replace")) > CLIP_CAP:
            self.send_bytes(jbytes({"ok": False, "error": "over the 1 MB paste cap"}), "application/json")
            return
        out, err = inject_wait(["clip"], text=text)
        if out == "pasted":
            self.send_bytes(b'{"ok":true}', "application/json")
            return
        log("clip:", out or err or "(no output)")
        self.send_bytes(jbytes({"ok": False, "error": "the Mac helper did not paste: " + (out or err or "no output")}),
                        "application/json")

    def post_drop(self):
        """A file dragged from Windows: streamed into Downloads on the Mac, never held in memory."""
        if not self.authorized():
            self.send_bytes(b"no", "text/plain", 403)
            return
        qs = parse_qs(urlparse(self.path).query)
        parts = drop_parts(qs.get("path", [""])[0])
        if not parts:
            self.send_bytes(jbytes({"ok": False, "error": "no file name came with it"}), "application/json")
            return
        try:
            length = int(self.headers.get("Content-Length", "0") or 0)
        except ValueError:
            length = 0
        if length <= 0:
            self.send_bytes(jbytes({"ok": False, "error": "empty upload"}), "application/json")
            return
        if length > DROP_CAP:
            self.send_bytes(jbytes({"ok": False, "error": "over the 100 MB cap"}), "application/json")
            return
        target = drop_target(DOWNLOADS, parts)
        temp = target + ".part"
        got = 0
        try:
            os.makedirs(os.path.dirname(target), exist_ok=True)
            with open(temp, "wb") as f:
                while got < length:
                    chunk = self.rfile.read(min(262144, length - got))
                    if not chunk:
                        break
                    f.write(chunk)
                    got += len(chunk)
            if got != length:
                os.remove(temp)
                self.send_bytes(jbytes({"ok": False, "error": "upload stopped at %d of %d bytes" % (got, length)}),
                                "application/json")
                return
            os.replace(temp, target)
        except Exception as e:
            log("drop failed:", e)
            try:
                os.remove(temp)
            except OSError:
                pass
            self.send_bytes(jbytes({"ok": False, "error": str(e)}), "application/json")
            return
        shown = "~/Downloads/" + "/".join(os.path.relpath(target, DOWNLOADS).split(os.sep))
        log("drop:", shown, length, "bytes")
        self.send_bytes(jbytes({"ok": True, "path": shown}), "application/json")

    def do_POST(self):
        path = urlparse(self.path).path
        if path == "/win/result":
            self.post_win_result()
            return
        if path == "/clip":
            self.post_clip()
            return
        if path == "/drop":
            self.post_drop()
            return
        if path != "/input":
            self.send_bytes(b"not found", "text/plain", 404)
            return
        if not self.authorized():
            self.send_bytes(b"no", "text/plain", 403)
            return
        try:
            n = int(self.headers.get("Content-Length", "0"))
            ev = json.loads(self.rfile.read(n) or b"{}")
            handle_input(ev)
        except Exception as e:
            log("input error:", e)
        self.send_bytes(b'{"ok":true}', "application/json")


if __name__ == "__main__":
    detect_screen()
    start_capture()
    srv = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    srv.daemon_threads = True
    log(f"serving on http://127.0.0.1:{PORT}")
    srv.serve_forever()
