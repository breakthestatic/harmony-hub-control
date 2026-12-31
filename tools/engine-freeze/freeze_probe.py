#!/usr/bin/env python3
"""Reproduce the engine IP-queue freeze (docs/ENGINE_IP_QUEUE_FREEZE.md).

Sends bursts of d-pad presses to an Android TV device over the engine's :8088
websocket, the way codex_webui and the phone apps do, and counts the keys
codex_androidtv sent (GET /api/androidtv/status, keysSent). A round in which no
key arrives means the engine's IP task is frozen.

Each client hangs up in one of these ways (--mode):
  early       close right after the first reply (codex_webui today)
  closeframe  send a websocket close frame after the first reply, then close
  linger      keep the connection 1.5 s without reading, then close
  drain       read the engine's second reply too, then close

    python3 tools/engine-freeze/freeze_probe.py --hub 10.10.18.37 --hub-id 20263550 \\
        --device 39000050 --mode early --rounds 20

Presses alternate right and left, so the TV's cursor ends where it started.
The hub id is /data/codex/hub_id; the device is the Android TV device's Harmony
id (GET /api/activity-config). Python 3 standard library only.
"""
import argparse
import base64
import json
import os
import socket
import struct
import sys
import threading
import time
import urllib.request

DOMAIN = "svcs.myharmony.com"   # the stock domain; see hub_hbus_domain() for custom ones


def ws_open(hub, hub_id):
    s = socket.create_connection((hub, 8088), timeout=5)
    key = base64.b64encode(os.urandom(16)).decode()
    s.sendall((f"GET /?domain={DOMAIN}&hubId={hub_id} HTTP/1.1\r\nHost: {hub}:8088\r\n"
               f"Upgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Key: {key}\r\n"
               "Sec-WebSocket-Version: 13\r\n\r\n").encode())
    buf = b""
    while b"\r\n\r\n" not in buf:
        chunk = s.recv(1)
        if not chunk:
            raise EOFError("closed during the upgrade")
        buf += chunk
    if b" 101 " not in buf:
        raise RuntimeError(buf.decode(errors="replace"))
    return s


def ws_send(s, text, opcode=0x1):
    data = text if isinstance(text, bytes) else text.encode()
    mask = os.urandom(4)
    n = len(data)
    hdr = bytes([0x80 | opcode]) + (bytes([0x80 | n]) if n < 126 else bytes([0x80 | 126]) + struct.pack(">H", n))
    s.sendall(hdr + mask + bytes(b ^ mask[i % 4] for i, b in enumerate(data)))


def ws_recv(s):
    def need(k):
        out = b""
        while len(out) < k:
            c = s.recv(k - len(out))
            if not c:
                raise EOFError
            out += c
        return out
    _, b1 = need(2)
    n = b1 & 0x7F
    if n == 126:
        n = struct.unpack(">H", need(2))[0]
    elif n == 127:
        n = struct.unpack(">Q", need(8))[0]
    return need(n).decode(errors="replace")


def press(args, command, mode):
    """One holdaction pressrelease, as codex_webui sends it (routes_ir.c). Returns the replies read."""
    s = ws_open(args.hub, args.hub_id)
    action = json.dumps({"type": "IRCommand", "deviceId": args.device, "command": command})
    ws_send(s, json.dumps({"hubId": args.hub_id, "timeout": 30, "hbus": {
        "id": f"{mode}-{time.time():.3f}", "cmd": "harmony.engine?holdaction",
        "params": {"status": "pressrelease", "count": 1, "action": action}}}))
    replies = [ws_recv(s)]
    try:
        if mode == "drain":
            s.settimeout(3)
            replies.append(ws_recv(s))
        elif mode == "linger":
            time.sleep(1.5)
        elif mode == "closeframe":
            ws_send(s, struct.pack(">H", 1000), opcode=0x8)
    except (socket.timeout, EOFError):
        pass
    s.close()
    return replies


def keys_sent(args):
    with urllib.request.urlopen(f"http://{args.hub}:8080/api/androidtv/status", timeout=5) as r:
        return json.load(r)["tvs"][0]["keysSent"]


def wait_responsive(args):
    """Start only once a single press gets through (a freeze from an earlier run has ended)."""
    for _ in range(40):
        before = keys_sent(args)
        press(args, "DirectionUp", "drain")
        time.sleep(1.0)
        if keys_sent(args) != before:
            press(args, "DirectionDown", "drain")
            time.sleep(1.0)
            return
        time.sleep(4)
    sys.exit("the engine never became responsive")


def burst(args, mode):
    threads = []
    for command in ["DirectionRight"] * 3 + ["DirectionLeft"] * 3:
        t = threading.Thread(target=press, args=(args, command, mode), daemon=True)
        t.start()
        threads.append(t)
        time.sleep(0.06)
    for t in threads:
        t.join(10)


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--hub", required=True)
    ap.add_argument("--hub-id", required=True)
    ap.add_argument("--device", required=True, help="Harmony device id of the Android TV device")
    ap.add_argument("--mode", choices=["early", "closeframe", "linger", "drain"], default="early")
    ap.add_argument("--rounds", type=int, default=20)
    ap.add_argument("--once", action="store_true", help="send one press, print the replies, and exit")
    args = ap.parse_args()
    if args.once:
        for r in press(args, "DirectionRight", "drain"):
            print(len(r), r)
        return 0
    wait_responsive(args)
    got = 0
    for n in range(1, args.rounds + 1):
        before = keys_sent(args)
        burst(args, args.mode)
        time.sleep(2.5)
        d = keys_sent(args) - before
        got += d
        if d == 0:
            print(f"{args.mode}: FROZE in round {n} ({got}/{6 * n} keys) at "
                  f"{time.strftime('%H:%M:%S', time.gmtime())} UTC")
            return 1
    print(f"{args.mode}: no freeze in {args.rounds} rounds ({got}/{6 * args.rounds} keys)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
