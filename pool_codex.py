"""Codex app-server telemetry. Only the Codex CLI handles login and credentials."""
from __future__ import annotations

import json
import os
import select
import subprocess
import time

MAX_LINE = 1024 * 1024


def window(raw):
    if not isinstance(raw, dict):
        return None
    minutes, used, reset = (raw.get(k) for k in ("windowDurationMins", "usedPercent", "resetsAt"))
    if not (type(minutes) is int and 0 < minutes <= 525600
            and type(used) in (float, int) and 0 <= used <= 100
            and type(reset) is int and 0 < reset < 2**53):
        return None
    name = {300: "five_hour", 10080: "seven_day"}.get(minutes, f"{minutes}m")
    return name, {"used_percent": used, "resets_at": reset, "window_minutes": minutes}


def limits(result):
    """The legacy view can duplicate a bucket. Never combine unrelated meters."""
    if not isinstance(result, dict):
        raise ValueError("invalid Codex response")
    buckets = result.get("rateLimitsByLimitId")
    view = buckets.get("codex") if isinstance(buckets, dict) else None
    if view is None:
        view = result.get("rateLimits")
    if not isinstance(view, dict) or view.get("limitId") not in (None, "codex"):
        raise ValueError("no Codex quota available")
    out = {}
    for key in ("primary", "secondary"):
        if view.get(key) is None:
            continue
        entry = window(view[key])
        if entry is None or entry[0] in out:
            raise ValueError("invalid Codex quota window")
        out[entry[0]] = entry[1]
    if not out:
        raise ValueError("no Codex quota available")
    return out


def refresh(home=None, timeout=15):
    """One bounded JSON-RPC round trip over stdio. Ignore unrelated notifications."""
    env = os.environ.copy()
    if home is not None:
        if not home.is_dir():
            raise ValueError("Codex home must be an existing directory")
        env["CODEX_HOME"] = str(home.resolve())
    proc = subprocess.Popen(["codex", "app-server"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                            stderr=subprocess.DEVNULL, env=env, bufsize=0)
    deadline = time.monotonic() + timeout
    pending = bytearray()

    def send(message):
        proc.stdin.write(json.dumps(message).encode() + b"\n")

    def reply(request_id):
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise ValueError("Codex app-server timed out")
            if b"\n" not in pending:
                if not select.select([proc.stdout], [], [], remaining)[0]:
                    raise ValueError("Codex app-server timed out")
                data = os.read(proc.stdout.fileno(), 65536)
                if not data:
                    raise ValueError("Codex app-server closed before replying")
                pending.extend(data)
                if len(pending) > MAX_LINE:
                    raise ValueError("oversized Codex response")
                continue
            line, _, rest = pending.partition(b"\n")
            pending[:] = rest
            try:
                msg = json.loads(line)
            except (ValueError, RecursionError):
                raise ValueError("invalid Codex app-server output") from None
            if isinstance(msg, dict) and msg.get("id") == request_id and "method" not in msg:
                if "error" in msg or "result" not in msg:
                    raise ValueError("Codex request failed; check login and plan eligibility")
                return msg["result"]

    try:
        send({"method": "initialize", "id": 1, "params": {
            "clientInfo": {"name": "ccpool", "version": "1.0"}}})
        reply(1)
        send({"method": "initialized", "params": {}})
        send({"method": "account/rateLimits/read", "id": 2})
        return limits(reply(2))
    finally:
        proc.stdin.close()
        proc.stdout.close()
        try:
            proc.wait(timeout=0.5)
        except subprocess.TimeoutExpired:
            proc.terminate()
            try:
                proc.wait(timeout=1)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
