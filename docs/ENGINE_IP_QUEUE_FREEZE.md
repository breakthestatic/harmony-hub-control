# Engine IP queue freeze (investigation notes)

Status: **reproduced, not fixed, tabled** (2026-12-31). Hardware: Harmony Hub,
firmware 4.15.600, Melodious 2.6.0 plus the fixes under "Related fixes", Smart
Control remote, NVIDIA SHIELD over `codex_androidtv`.

This note is what a future branch needs to fix it: what freezes, how to make it
happen on demand, what the stock engine code does, what is still unproven, and
the fix options.

## Symptom

Every network-device command (TransportType 64: Android TV, webOS, Home
Assistant, Wake on LAN, Switch 2) stops for about 60 s. Commands are accepted
and the caller gets 200, but nothing goes out. When the freeze ends, the engine
throws all of them away together:

```text
he.c.ipmanager [8]: IP command:  press discarded due to delay of 60168.506695 ms
he.c.ipmanager [8]: IP command:  press discarded due to delay of 60115.057415 ms
...
```

The first discard's delay is always just over 60 s (60103, 60133, 60168 ms seen).
IR and Bluetooth devices are not affected: only `ipmanager`'s queue stops.

## When it happens

Seen only when a **websocket client on :8088 disconnects before the engine has
sent it all its replies**. `codex_webui` does that for every `/api/ir-send` (the
web app, and the apps when they use HTTP). The iOS and Android apps also use the
:8088 websocket directly for key presses (`docs/IOS_APP.md`), so they may
trigger it too, depending on when they close.

Not seen from the physical remote. In three 2–3 minute sessions of fast keyboard
navigation with a Smart Control (`hal` → `control.button?press`, transport
`hal_http`, no websocket client), 714 presses, the engine never froze. The
stalls seen there had other causes, fixed separately (see "Related fixes"
below).

## Reproducing it

`tools/engine-freeze/freeze_probe.py` sends bursts of 6 d-pad presses 60 ms
apart over the :8088 websocket, exactly as `codex_webui` builds them
(`harmony.engine?holdaction`, `status: pressrelease`), and counts the keys
`codex_androidtv` sent. Each client hangs up a chosen way:

```sh
python3 tools/engine-freeze/freeze_probe.py --hub <hub-ip> --hub-id <id in /data/codex/hub_id> \
    --device <Android TV device id> --mode early --rounds 20
```

Results on hardware (2026-12-31, 20 rounds per run, each run starting once the
engine was responsive):

| `--mode` | How the client hangs up | Runs | Froze |
| --- | --- | --- | --- |
| `early` | closes right after the first reply (what `codex_webui` does) | 4 | 4 (rounds 2, 3, 6, 9) |
| `closeframe` | sends a websocket close frame after the first reply | 2 | 2 (rounds 2, 12) |
| `linger` | stays connected 1.5 s without reading, then closes | 2 | 0 |
| `drain` | reads the second reply, then closes | 3 | 0 |

`/api/ir-send` bursts (6 concurrent `curl` calls 60 ms apart) froze it the same
way, usually within 2–10 rounds.

To watch it: `logread -f` on the hub, and grep for `discarded due to delay`.

## What the stock engine does

Decompile the modules with `tools/engine-freeze/decompile.sh` (unluac, plus a
one-byte header patch; the output stays outside the repository). Paths are on
the hub under `/opt/luaworks` and `/opt/share/lua/5.1`.

### One holdaction gets two replies with the same id

`/api/ir-send` → `send_ir_command_action_ex()` (`routes_ir.c`) →
`engine_call_inprocess()` (`proc.c`) opens a websocket to 127.0.0.1:8088, sends
the holdaction, and returns at the first reply whose id matches
(`hub_hbus_recv_reply()` in `hub_hbus.c`), then closes. The engine sends two:

1. The holdaction's own answer, `{"code":200,"msg":"OK"}` (85 bytes with the
   probe's ids).
2. A callback from the IP task once the command is out,
   `{"code":200,"msg":"OK","data":{"deviceId":"<id>"}}` (116 bytes). It comes
   from `ipmanager.sendDeviceCommand()`:
   `args.callback(args.clientId, args.cmd, errorCode, errorString, "deviceId=" .. args.deviceId, args.id)`.

They arrive in either order. The holdaction's answer is sent by the client's own
connection task; the callback goes through the connect-server task (below).
Whichever comes second, the client has usually gone by the time it is sent.

### The callback reaches the client through the connect-server task

- `args.callback` is `connectserver/core/utils.sendResponse` →
  `directResponse()` → `system.sendMessage("connectserver_send_response", ...)`.
  This runs **on the IP task** (task 8 in the logs).
- `connectserver/main.lua` (task 4, logs as `cs.main [4]`) takes the message,
  finds the client in its connection list, and calls
  `websocketconnection:sendResponse()` → `websocket.sync` `send()` →
  `sock_send` → `works/socket.lua` `tcp_send()`, which starts with
  `system.yieldSocketSend(peer, obj._timeout)`.
- Every client socket gets `settimeout(CLIENT_TIMEOUT)` in
  `transport/hbushttpserverconnector.lua`, and **`CLIENT_TIMEOUT = 60`**
  (seconds). A wait or a failed send on such a socket can take up to 60 s.
- If the send fails, `websocket.sync` calls `close()`, which sends a close frame
  and then **waits to receive** the peer's close frame (`self:receive()`), again
  with the 60 s socket timeout.

### Log signature

In every 60 s freeze whose log was checked (4, from `/api/ir-send` and probe bursts), the last line from task 4 before the
freeze is a `sendResponse` of the callback reply (size 116–124, depending on the
id length) to a client that `removeClientConnection` dropped 2–130 ms later:

```text
02:18:43.266 cs.main [4]: Sending data to one client
02:18:43.268 cs.c.websocketconnection [4]: sendResponse: [ clientId: 0185203e ] [ size: 116 ] ...
            (nothing from task 4 or task 8 until)
02:19:46.155 he.c.ipmanager [8]: IP command: ... discarded due to delay of 6xxxx ms
```

Task 4 logs nothing more until the freeze ends, and neither does task 8. During a
freeze, the engine process has no TCP connection to `codex_androidtv`
(127.0.0.1:8095) open, so the IP task is not waiting on the daemon.

Most callback replies to a client that has just closed go through without a
freeze, so it looks like a race with the client's close.

## What is still unproven

- **Where task 4 blocks:** in `tcp_send`'s `yieldSocketSend`, or in
  `websocket.sync` `close()`'s receive after a failed send. Both use the 60 s
  client timeout.
- **Why the IP task stops too.** The working theory: `system.sendMessage` from
  the IP task blocks while task 4 is busy (a full mailbox, or a synchronous
  hand-off), so `ipqueuehandler`'s loop never returns to `popFront()`.
  `system.*` is native code in `luaworks` and was not read.
- Whether the apps' own :8088 clients close early enough to trigger it.

To settle the first two, wrap with timing in `codexactivity.lua` (it already
wraps `ipmanager`; see `HA_FAMILY.callLog.install()`):
- `connectserver.core.utils.sendResponse` / `directResponse`: log the time spent
  in `system.sendMessage` when it is over 100 ms. If this is where the 60 s goes,
  the theory holds.
- `connectserver.core.websocketconnection.sendResponse`: log the time spent and
  the client's state before and after. That runs on task 4 and names the
  blocking call.

Loading a changed `codexactivity.lua` needs the plugin replaced in
`/pkg/codexactivity/` and a reboot.

## Fix options

### A. `codex_webui` waits for both replies (smallest; covers the web app only)

In `engine_call_inprocess()` / `hub_hbus_recv_reply()`, for
`harmony.engine?holdaction` keep reading after the first matching reply until a
second reply with the same id arrives, or about 1.5 s has passed, and only then
close. In testing, clients that waited (`drain`) or simply stayed connected
(`linger`) never froze it.

- To avoid slowing the web app, answer the HTTP caller after the first reply
  and drain the second before the forked child exits. `main.c` forks one child
  per request, so the child can do this without blocking other requests.
- The second reply only comes for network devices. For IR, Bluetooth and
  Bluetooth keyboard devices, find out what the engine sends before choosing a
  wait (otherwise every IR press keeps a child alive for the full wait).
- Doesn't cover the iOS and Android apps' own :8088 clients.

### B. Engine side, in `codexactivity.lua` (covers every client)

For Melodious network devices (`AutoDetectedDevice.Id` starting with
`melodious-`), stop the IP task from waiting on a client, for example:
- wrap `ipmanager.ipProcessCommand` and drop `params.args.callback` before the
  stock code runs (the client already has the holdaction's own 200), or
- wrap `connectserver.core.utils.sendResponse` so that, on the IP task, it
  hands the message off without blocking.

Needs the instrumentation above first, to be sure which call blocks. Also
check what the `data.deviceId` reply is used for: the web app only reads the
first reply, but the apps might rely on it.

### C. Shorter client timeout

Lower `CLIENT_TIMEOUT` for :8088 clients (it's a local in a stock file, so it
would need a patched copy of `hbushttpserverconnector.lua` or a socket wrapper).
That would shorten the freeze rather than prevent it, and would also cut off
slow legitimate clients. Not recommended.

Recommended order: instrument (to confirm), then **B** if it confirms, since it
covers every client; **A** as a quick fix if only the web app matters.

### Acceptance test

`freeze_probe.py --mode early --rounds 20`, run 3 times in a row: no freeze.
Also run `--mode closeframe` (2 runs), and check presses from the physical
remote and the web app still behave (the hold/repeat path in `routes_ir.c`
uses the same calls).

## Related engine behaviour found on the way

These matter to anything that sends network-device commands:

- **500 ms queue limit.** `ipmanager.ipProcessCommand` discards a command that
  waited more than `IP_COMMAND_TIMEOUT_MS = 500` ms in the queue (code 595),
  logged as `IP command: ... discarded due to delay of <ms> ms`. One request to
  a daemon that takes longer than about 400 ms costs the presses queued behind it.
- **The queue is serial.** `ipqueuehandler.lua` runs one command at a time;
  each is a blocking HTTP POST through `works/http.lua` (timeout from the
  protocol's `ControlSection.Timeout`, 2 s for the Melodious daemons).
- **A failed POST can start an SSDP scan in the IP task.** In
  `sendDeviceCommand`, a timeout or a 404 calls
  `ssdp:refreshIpAddress(uid)`. For Melodious devices that fails
  (`refreshIpAddress: missing scan or parameters: melodious-androidtv-<id>`,
  seen when `codex_androidtv` was paused). Then, if the device has no IP or
  the URL uses `{IP}`, the engine runs a full `ssdp:scan()` (15–35 s) **inside
  the IP task**, at most once per 24 h (`lastScanTime`). One such 20 s stall was
  seen on 2026-12-31. The daemons must always answer 200 at once.
- **Cooperative sockets.** `works/socket.lua` yields to other engine tasks
  before each send and while waiting to receive, so a request's headers and
  body can reach a daemon hundreds of milliseconds apart when the engine is
  busy.

## Related fixes

The same investigation found and fixed the missed presses seen from the remote.
Each is its own change; none is needed to reproduce the freeze:

- **Late request bodies** (`codex_androidtv`, `codex_webos`): a request whose
  body arrived more than 300 ms after its headers got 200 "arrived incomplete"
  and no key, with no log line. A shared `payload/source/engine_req.h` waits up
  to 2.5 s for the rest without blocking the daemon, and logs slow and
  incomplete requests.
- **SHIELD reconnects during fast navigation** (`codex_androidtv`): a SHIELD
  stops pinging while it receives keys, so the 20 s silence watchdog reconnected
  every 20 s, and presses queued during each reconnect expired (the 500 ms
  limit). The 15 s ping request from #771 makes it worse: a SHIELD answers it
  with an error and closes the connection (seen three times in 35 s). The fix
  drops the ping request and, at 20 s of silence, keeps a connection when we
  sent something in the last 20 s and the kernel reports every byte
  acknowledged (`TIOCOUTQ`).

With both, a 2–3 minute remote session delivered 211 of 211 presses with no
discards and no reconnects (median 21 ms from the remote's radio packet to the
engine sending the key, slowest 281 ms).
