#!/bin/sh
# Copy stock engine modules off a hub and decompile them, to read the code
# docs/ENGINE_IP_QUEUE_FREEZE.md refers to. Output stays outside the repository:
# it is Logitech's code.
#
#   sh tools/engine-freeze/decompile.sh <hub-ip> <ssh-key> <unluac.jar> <out-dir>
#
# unluac: https://sourceforge.net/projects/unluac/ (the download is a zip
# holding unluac.jar). The hub's Lua 5.1 bytecode has a non-standard byte 11
# in its header (04, "number integrality"); a copy with it set to 00 decompiles,
# since numbers in these files are 8-byte doubles. The originals are untouched.
set -eu
HUB=$1 KEY=$2 UNLUAC=$3 OUT=$4
mkdir -p "$OUT"
for f in \
  /opt/luaworks/tasks/harmonyengine/core/ipmanager.lua \
  /opt/luaworks/tasks/harmonyengine/model/device.lua \
  /opt/luaworks/tasks/eventqueue/ipqueuehandler.lua \
  /opt/luaworks/tasks/eventqueue/core/ipactionqueue.lua \
  /opt/luaworks/tasks/connectserver/main.lua \
  /opt/luaworks/tasks/connectserver/core/utils.lua \
  /opt/luaworks/tasks/connectserver/core/websocketconnection.lua \
  /opt/luaworks/tasks/connectserver/transport/hbushttpserverconnector.lua \
  /opt/luaworks/tasks/connectserver/apihandler/ssdp.lua \
  /opt/luaworks/tasks/connectserver/plugins/ssdp.lua \
  /opt/luaworks/works/socket.lua \
  /opt/luaworks/works/http.lua \
  /opt/luaworks/works/log.lua \
  /opt/share/lua/5.1/socket/http.lua \
  /opt/share/lua/5.1/websocket/sync.lua
do
  name=$(echo "$f" | sed 's|^/opt/||; s|/|_|g')
  ssh -i "$KEY" -o IdentitiesOnly=yes "root@$HUB" "cat $f" > "$OUT/$name.luac"
  python3 - "$OUT/$name.luac" "$OUT/$name.patched" <<'EOF'
import sys
b = bytearray(open(sys.argv[1], "rb").read())
if b[:4] == b"\x1bLua":
    b[11] = 0
open(sys.argv[2], "wb").write(b)
EOF
  java -jar "$UNLUAC" "$OUT/$name.patched" > "$OUT/$name" 2>/dev/null || cp "$OUT/$name.luac" "$OUT/$name"
  rm -f "$OUT/$name.patched"
  echo "$OUT/$name"
done
