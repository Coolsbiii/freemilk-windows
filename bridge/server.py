#!/usr/bin/env python3
"""FreeMilk web desktop.

Runs on the Mac: streams the screen as MJPEG and forwards mouse/keyboard to
CoreGraphics through the compiled `fminput` helper. Lets a Windows browser
drive the genuine FreeMilk app with no VNC/ARD authentication involved.
"""
import base64
import hashlib
import json
import os
import re
import struct
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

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

# Capture rate. The first version capped the stream at 8 fps; 15 fps halves the
# age of every frame (a 1024x768 frame is ~70 KB, about 1 MB/s up the tunnel).
STREAM_FPS = max(1, min(30, int(os.environ.get("FM_FPS", "15"))))
JPEG_Q = os.environ.get("FM_JPEG_Q", "6")
MAX_WIDTH = int(os.environ.get("FM_MAX_WIDTH", "1800"))

FRAME = None
FRAME_LOCK = threading.Lock()
# Stream readers sleep on this instead of polling every 40 ms, so a new frame
# leaves the Mac the moment ffmpeg produces it.
FRAME_COND = threading.Condition(FRAME_LOCK)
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
    with FRAME_COND:
        FRAME = frame
        FRAME_SEQ += 1
        FRAME_COND.notify_all()


def capture_ffmpeg(index):
    cmd = [
        "ffmpeg", "-hide_banner", "-loglevel", "error",
        "-f", "avfoundation", "-capture_cursor", "1", "-framerate", str(STREAM_FPS),
        "-i", f"{index}:none",
        "-vf", f"fps={STREAM_FPS},scale='min({MAX_WIDTH},iw)':-2",
        "-q:v", JPEG_Q, "-f", "mjpeg", "-",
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


# Fire-and-forget input goes to one long-lived `fminput serve` process. The old
# path started a fresh Swift process per event; at 30 mouse moves a second that
# queued ~30 processes on a 3-core runner and starved ffmpeg, which turned a
# ~0.3 s round-trip into seconds of lag. A helper without `serve` exits at
# once, so inject() falls back to spawning per event.
INJECTOR = None
INJECTOR_LOCK = threading.Lock()


def start_injector():
    global INJECTOR
    try:
        INJECTOR = subprocess.Popen(
            [HELPER, "serve"], stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL, text=True, bufsize=1)
        log("injector: persistent helper")
    except Exception as e:
        INJECTOR = None
        log("injector: persistent helper unavailable:", e)


def inject(args):
    line = " ".join(str(x) for x in args) + "\n"
    with INJECTOR_LOCK:
        p = INJECTOR
        if p is not None and p.poll() is None:
            try:
                p.stdin.write(line)
                p.stdin.flush()
                return
            except Exception as e:
                log("injector write failed:", e)
    try:
        subprocess.Popen([HELPER] + [str(x) for x in args],
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except Exception as e:
        log("inject failed:", e)


def inject_wait(args, timeout=8):
    try:
        p = subprocess.run([HELPER] + [str(x) for x in args],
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


WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
MAX_WS_BYTES = 1_000_000


def ws_frame(opcode, data=b""):
    n = len(data)
    if n < 126:
        head = bytes([0x80 | opcode, n])
    elif n < 65536:
        head = bytes([0x80 | opcode, 126]) + struct.pack(">H", n)
    else:
        head = bytes([0x80 | opcode, 127]) + struct.pack(">Q", n)
    return head + data


def ws_read(rfile):
    """One client frame as (opcode, payload); None on EOF or an oversized frame."""
    hdr = rfile.read(2)
    if len(hdr) < 2:
        return None
    opcode = hdr[0] & 0x0F
    masked = hdr[1] & 0x80
    n = hdr[1] & 0x7F
    if n == 126:
        ext = rfile.read(2)
        if len(ext) < 2:
            return None
        n = struct.unpack(">H", ext)[0]
    elif n == 127:
        ext = rfile.read(8)
        if len(ext) < 8:
            return None
        n = struct.unpack(">Q", ext)[0]
    if n > MAX_WS_BYTES:
        return None
    mask = rfile.read(4) if masked else b""
    if masked and len(mask) < 4:
        return None
    data = rfile.read(n)
    if len(data) < n:
        return None
    if masked:
        data = bytes(b ^ mask[i & 3] for i, b in enumerate(data))
    return opcode, data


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

    def handle_ws(self):
        """Input over one ordered WebSocket: no HTTP request per mouse move."""
        if not self.authorized():
            self.send_bytes(b"no", "text/plain", 403)
            return
        key = self.headers.get("Sec-WebSocket-Key", "")
        if not key or self.headers.get("Upgrade", "").lower() != "websocket":
            self.send_bytes(b"websocket only", "text/plain", 400)
            return
        accept = base64.b64encode(hashlib.sha1((key + WS_GUID).encode()).digest()).decode()
        self.wfile.write(("HTTP/1.1 101 Switching Protocols\r\n"
                          "Upgrade: websocket\r\n"
                          "Connection: Upgrade\r\n"
                          f"Sec-WebSocket-Accept: {accept}\r\n\r\n").encode())
        self.wfile.flush()
        self.close_connection = True
        try:
            while True:
                got = ws_read(self.rfile)
                if got is None:
                    return
                opcode, data = got
                if opcode == 0x8:          # close
                    return
                if opcode == 0x9:          # ping
                    self.wfile.write(ws_frame(0xA, data))
                    self.wfile.flush()
                    continue
                if opcode != 0x1:          # only text JSON events
                    continue
                try:
                    ev = json.loads(data.decode("utf-8", "replace") or "{}")
                except ValueError:
                    continue
                if isinstance(ev, dict):
                    handle_input(ev)
        except Exception as e:
            log("ws closed:", e)

    def do_GET(self):
        path = urlparse(self.path).path
        if path == "/ws":
            self.handle_ws()
            return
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
                    with FRAME_COND:
                        if FRAME is not None and FRAME_SEQ != last:
                            frame, seq = FRAME, FRAME_SEQ
                        else:
                            FRAME_COND.wait(timeout=1.0)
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

    def do_POST(self):
        path = urlparse(self.path).path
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
    start_injector()
    start_capture()
    srv = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    srv.daemon_threads = True
    log(f"serving on http://127.0.0.1:{PORT}")
    srv.serve_forever()
