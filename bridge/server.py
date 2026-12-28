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

import winchan

HERE = os.path.dirname(os.path.abspath(__file__))
PORT = int(os.environ.get("FM_PORT", "8080"))
TOKEN = os.environ.get("FM_TOKEN", "")
HELPER = os.environ.get("FM_INPUT", "/tmp/fminput")
# auto: ScreenCaptureKit helper first, then ffmpeg when it works, screencapture
# otherwise. screencapture: always the WindowServer path (slower, but
# avfoundation can miss GPU-composited layers).
CAPTURE_MODE = os.environ.get("FM_CAPTURE", "auto")
CAPTURE_HELPER = os.environ.get("FM_CAPTURE_HELPER", "/tmp/fmcapture")
SCK_QUALITY = os.environ.get("FM_QUALITY", "0.55")

# screencapture itself takes ~0.15 s per shot, so this pause sets the fallback
# rate (~3 fps). The ffmpeg path is preferred when it has screen permission.
FALLBACK_FRAME_INTERVAL = 0.12

# Capture rate. The first version capped the stream at 8 fps; 15 fps halved the
# age of every frame and 20 fps (with the ScreenCaptureKit helper) trims the
# wait for the next frame again (~65 KB per frame, about 1.3 MB/s up the tunnel).
STREAM_FPS = max(1, min(30, int(os.environ.get("FM_FPS", "20"))))
JPEG_Q = os.environ.get("FM_JPEG_Q", "6")
MAX_WIDTH = int(os.environ.get("FM_MAX_WIDTH", "1800"))

# Where a file dragged from Windows lands on the Mac, and the caps these paths
# share: Cloudflare takes a 100 MB request body.
DOWNLOADS = os.environ.get("FM_DOWNLOADS", os.path.expanduser("~/Downloads"))
DROP_CAP = 100 * 1024 * 1024
NAME_PARTS = 16  # a dragged tree's path is cut to this many parts, never unbounded

FRAME = None
FRAME_LOCK = threading.Lock()
# Stream readers sleep on this instead of polling every 40 ms, so a new frame
# leaves the Mac the moment ffmpeg produces it.
FRAME_COND = threading.Condition(FRAME_LOCK)
FRAME_SEQ = 0
FRAME_TS = 0.0
SCREEN = [1440, 900]
CAPTURE = ["starting"]
WS_CLIENTS = 0
INPUTS = 0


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
    global FRAME, FRAME_SEQ, FRAME_TS
    with FRAME_COND:
        FRAME = frame
        FRAME_SEQ += 1
        FRAME_TS = time.time()
        FRAME_COND.notify_all()


def pump_frames(p, label):
    """Store each JPEG frame (SOI..EOI) a capture helper writes to stdout."""
    buf = b""
    try:
        while True:
            # read1 returns what has arrived; read(n) would wait to fill 64 KB,
            # which is a whole frame, so every frame waited for the next one.
            chunk = p.stdout.read1(65536)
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
        err = p.stderr.read(400).decode("utf-8", "replace") if p.stderr else ""
        if err:
            log(label + " stderr:", err)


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
    pump_frames(p, "ffmpeg")


def wait_first_frame(timeout):
    deadline = time.time() + timeout
    while True:
        with FRAME_LOCK:
            if FRAME is not None:
                return True
        if time.time() >= deadline:
            return False
        time.sleep(0.1)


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
        # 1) ScreenCaptureKit helper: change-driven frames, short queue, about
        #    0.3 s fresher than ffmpeg's avfoundation screen input.
        if CAPTURE_MODE in ("auto", "sck") and os.path.exists(CAPTURE_HELPER):
            try:
                CAPTURE[0] = "sck"
                p = subprocess.Popen([CAPTURE_HELPER, str(STREAM_FPS), SCK_QUALITY, str(MAX_WIDTH)],
                                     stdout=subprocess.PIPE, stderr=subprocess.PIPE)
                threading.Thread(target=pump_frames, args=(p, "fmcapture"), daemon=True).start()
                if wait_first_frame(10):
                    log("fmcapture capture OK")
                    return
                log("fmcapture produced no frames; trying ffmpeg")
                try:
                    p.kill()
                except Exception:
                    pass
            except Exception as e:
                log("fmcapture failed to start:", e)
        # 2) ffmpeg avfoundation.
        if CAPTURE_MODE in ("auto", "sck", "ffmpeg"):
            idx = ffmpeg_screen_index()
            if idx is not None:
                CAPTURE[0] = "ffmpeg"
                t = threading.Thread(target=capture_ffmpeg, args=(idx,), daemon=True)
                t.start()
                if wait_first_frame(12):
                    log("ffmpeg capture OK")
                    return
                log("ffmpeg produced no frames, falling back")
    # 3) screencapture loop.
    CAPTURE[0] = "screencapture"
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


def paste_text(s):
    """Clipboard + Cmd+V on the Mac, through the persistent helper when it is up."""
    if not s:
        return
    inject(["paste64", base64.b64encode(s.encode("utf-8")).decode("ascii")])


def type_text(s):
    # Clipboard + Cmd+V: Chromium's renderer ignores posted unicode key events,
    # so a paste is the one path that lands in web fields (sign-in pages) as
    # well as native ones. `paste64` carries the text base64-encoded so the
    # persistent helper's space-split line protocol can pass any string.
    paste_text(s)


def handle_input(ev):
    """Translate a browser event into an fminput command."""
    global INPUTS
    INPUTS += 1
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

    def handle_ws(self):
        """Input over one ordered WebSocket: no HTTP request per mouse move."""
        global WS_CLIENTS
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
        WS_CLIENTS += 1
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
        finally:
            WS_CLIENTS -= 1

    def do_GET(self):
        path = urlparse(self.path).path
        if path == "/ws":
            self.handle_ws()
            return
        if path == "/health":
            with FRAME_LOCK:
                size = len(FRAME) if FRAME else 0
                age = int((time.time() - FRAME_TS) * 1000) if FRAME_TS else -1
            try:
                load = [round(x, 2) for x in os.getloadavg()]
            except Exception:
                load = []
            self.send_bytes(json.dumps({"ok": True, "screen": SCREEN,
                                        "capture": CAPTURE[0],
                                        "frame": size, "seq": FRAME_SEQ,
                                        "age_ms": age, "ws": WS_CLIENTS,
                                        "inputs": INPUTS, "load": load}).encode(),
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
                    with FRAME_COND:
                        if FRAME is not None and FRAME_SEQ != last:
                            frame, seq = FRAME, FRAME_SEQ
                        else:
                            FRAME_COND.wait(timeout=1.0)
                            continue
                    last = seq
                    head = (b"--fmframe\r\nContent-Type: image/jpeg\r\nContent-Length: "
                            + str(len(frame)).encode() + b"\r\n\r\n")
                    self.wfile.write(head + frame + b"\r\n")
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
    start_injector()
    start_capture()
    srv = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    srv.daemon_threads = True
    log(f"serving on http://127.0.0.1:{PORT}")
    srv.serve_forever()
