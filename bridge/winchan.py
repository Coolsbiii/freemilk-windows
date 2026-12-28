"""Job channel for the Windows PC agent.

The PC sits behind NAT and dials the bridge; this module is the queue between
the two ends: the agent long-polls take(), the chat side submits a command with
submit() and blocks in wait() for the answer the agent posts to finish().
Pure in-process state — the HTTP routes live in server.py.
"""
import os
import threading
import time

WAIT = 20.0           # seconds take() hangs before answering "no job"
SEEN_TTL = WAIT + 15  # an agent that polled this recently counts as present
EXEC_DEFAULT = 60     # seconds a command waits for an answer by default
EXEC_MAX = 600        # ceiling on a job's runtime, whatever the caller asks
CMD_MAX = 8000        # command characters per job (PowerShell EncodedCommand bound)
OUT_MAX = 64000       # chars kept per stream, stdout and stderr each
BODY_MAX = 512_000    # bytes accepted for one result post
QUEUE_LIMIT = 16      # jobs outstanding before a new one is refused

_lock = threading.Condition()
_queue = []           # jobs waiting for the agent, oldest first
_jobs = {}            # id -> True while the job is outstanding
_done = {}            # id -> result until the waiting request collects it
_seen = [0.0, ""]     # last poll time, agent hostname


def submit(cmd, timeout):
    """Queue a job; returns its id, or None when the queue is already full."""
    with _lock:
        if len(_jobs) >= QUEUE_LIMIT:
            return None
        jid = os.urandom(6).hex()
        _jobs[jid] = True
        _queue.append({"id": jid, "cmd": cmd, "timeout": timeout})
        _lock.notify_all()
        return jid


def cancel(jid):
    """Drop a job that timed out, so it cannot run late behind our back."""
    with _lock:
        _jobs.pop(jid, None)
        _done.pop(jid, None)
        _queue[:] = [j for j in _queue if j["id"] != jid]


def take(host, timeout):
    """Hand the oldest queued job to an agent, waiting up to timeout seconds."""
    deadline = time.time() + timeout
    with _lock:
        while True:
            # Any poll, empty or not, is the agent telling us it is alive.
            _seen[0], _seen[1] = time.time(), host
            if _queue:
                return _queue.pop(0)
            left = deadline - time.time()
            if left <= 0:
                return None
            _lock.wait(min(left, 0.5))


def finish(jid, result):
    """Accept an agent's answer; unknown or cancelled ids are ignored."""
    with _lock:
        if jid in _jobs:
            _done[jid] = result
            _lock.notify_all()


def wait(jid, timeout):
    """Block until the agent answers, or timeout; None when it never did."""
    deadline = time.time() + timeout
    with _lock:
        while jid not in _done and time.time() < deadline:
            _lock.wait(max(0.1, deadline - time.time()))
        _jobs.pop(jid, None)
        return _done.pop(jid, None)


def status():
    """What /win/status reports: is the PC agent up, and is work in flight."""
    with _lock:
        ago = time.time() - _seen[0] if _seen[0] else -1.0
        return {"agent": 0 <= ago < SEEN_TTL, "last_seen": int(ago),
                "host": _seen[1], "queued": len(_queue), "running": len(_jobs)}
