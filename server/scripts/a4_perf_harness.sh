#!/usr/bin/env bash
# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT
# Parallel speedup harness (isolated; does NOT touch the student stack).
# For each worker count W: fresh state + Redis DB, start gateway + W workers,
# submit the 24-injection robot_arm campaign, time wall-clock to `done`,
# record the outcome tally, tear down. Prints a speedup table at the end.
#
# Teardown is by EXACT PID only (never pkill -f hfim_server.worker -- that would also
# kill the student worker).
set -u

CFG=/tmp/robot_arm_perf.yaml
WORKER_COUNTS="1 2 4 8"
BASE=/tmp/a4perf
VENV=/opt/hfim/.venv/bin/python3
RESULTS=$BASE/RESULTS.txt

rm -rf "$BASE"; mkdir -p "$BASE"
: > "$RESULTS"

# redis requires auth; pass the password to redis-cli via
# env, never argv, and point the gateway/workers at the same secret file.
FIM_REDIS_PASSWORD_FILE="${FIM_REDIS_PASSWORD_FILE:-$HOME/.fim-stage/redis.pass}"
_rcli() {
  REDISCLI_AUTH="$(cat "$FIM_REDIS_PASSWORD_FILE" 2>/dev/null)" \
    docker exec -e REDISCLI_AUTH fim-redis redis-cli "$@"
}

for W in $WORKER_COUNTS; do
  RUN=$BASE/w$W
  mkdir -p "$RUN"/{out,work,logs}
  SOCK=$RUN/api.sock
  DB=$RUN/fim.db
  REDIS_DB=$((5 + W))
  REDIS_URL="redis://127.0.0.1:6379/$REDIS_DB"

  _rcli -n "$REDIS_DB" FLUSHDB >/dev/null 2>&1

  E="FIM_PERSIST=1 FIM_USE_QUEUE=1 FIM_PARALLEL=1 FIM_DB_PATH=$DB \
     FIM_REDIS_URL=$REDIS_URL FIM_REDIS_PASSWORD_FILE=$FIM_REDIS_PASSWORD_FILE \
     FIM_WORK_ROOT=$RUN/work FIM_LOG_DIR=$RUN/logs \
     FIM_SOCKET_PATH=$SOCK"

  cd /opt/hfim
  env $E "$VENV" -m uvicorn hfim_server.api.server:app --uds "$SOCK" \
    >"$RUN/gateway.log" 2>&1 &
  GW=$!
  for _ in $(seq 1 50); do [ -S "$SOCK" ] && break; sleep 0.2; done

  WPIDS=""
  for i in $(seq 0 $((W-1))); do
    env $E FIM_WORKER_INDEX=$i "$VENV" -m hfim_server.worker \
      >"$RUN/worker$i.log" 2>&1 &
    WPIDS="$WPIDS $!"
  done

  SUBMIT=$(env $E FIM_SOCKET_PATH=$SOCK "$VENV" - "$CFG" <<'PY'
import os, sys, json, socket, http.client
cfg = sys.argv[1]
class UDS(http.client.HTTPConnection):
    def __init__(s): super().__init__("localhost"); s._p=os.environ["FIM_SOCKET_PATH"]
    def connect(s):
        s.sock=socket.socket(socket.AF_UNIX, socket.SOCK_STREAM); s.sock.connect(s._p)
c=UDS(); c.request("POST","/v1/campaigns",
    body=json.dumps({"config_path":cfg,"user":"enrique"}),
    headers={"Content-Type":"application/json"})
print(c.getresponse().read().decode())
PY
)
  echo "W=$W SUBMIT: $SUBMIT"
  CID=$(printf '%s' "$SUBMIT" | "$VENV" -c 'import sys,json;print(json.load(sys.stdin)["campaign_id"])')

  # Poll the ledger. The framework logger prints "FIM logging initialized"
  # to stdout on import, so we MUST NOT pattern-match the raw python stdout.
  # Instead the query prints a single sentinel line "STATUS=<status>|<tally>"
  # to fd 3 (redirected to stdout) and silences everything else to /dev/null.
  T0=$(date +%s.%N)
  STATUS=""; DONE=0
  for _ in $(seq 1 1200); do
    OUT=$(env $E "$VENV" - "$CID" 3>&1 >/dev/null 2>/dev/null <<'PY'
import os, sys
from hfim_server.api.db import Ledger
fd3 = os.fdopen(3, "w")
L = Ledger.open(os.environ["FIM_DB_PATH"])
c = L.get_campaign(sys.argv[1], "enrique")
fd3.write(f'STATUS={c["status"]}|{c.get("completed")}|{c.get("outcomes_json")}\n' if c else "STATUS=none\n")
fd3.flush()
PY
)
    S=$(printf '%s' "$OUT" | sed -n 's/^STATUS=//p')
    case "$S" in
      done*) DONE=1; STATUS="$S"; break;;
    esac
    sleep 3
  done
  T1=$(date +%s.%N)
  WALL=$(echo "$T1 - $T0" | bc)

  echo "W=$W done=$DONE wall=${WALL}s tally=[$STATUS]" | tee -a "$RESULTS"
  PCSV="$RUN/out/$CID/injections.csv"
  [ -f "$PCSV" ] && echo "  PCSV=$PCSV rows=$(($(wc -l < "$PCSV")-1))" | tee -a "$RESULTS"

  # Teardown by EXACT PID. Also reap any QEMU children the workers spawned so
  # they cannot hold ports into the next worker-count run.
  kill $GW $WPIDS 2>/dev/null
  wait $GW $WPIDS 2>/dev/null
  pkill -P $$ qemu-system-riscv64 2>/dev/null
  _rcli -n "$REDIS_DB" FLUSHDB >/dev/null 2>&1
  sleep 2
done

echo "===================== SPEEDUP TABLE ====================="
cat "$RESULTS"
echo "========================================================="
