#!/usr/bin/env bash
# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT
# Verify a configured remote McPAT executable.
set -euo pipefail

# Allow offline override for tests that just want to skip when the
# remote isn't reachable.
if [ "${FIM_MCPAT_OFFLINE:-0}" = "1" ]; then
    echo "McPAT check skipped (FIM_MCPAT_OFFLINE=1)"
    exit 0
fi

: "${FIM_MCPAT_HOST:?set FIM_MCPAT_HOST to the SSH destination}"
: "${FIM_MCPAT_BIN:?set FIM_MCPAT_BIN to the remote McPAT executable}"
MCPAT_HOST=$FIM_MCPAT_HOST
MCPAT_BIN=$FIM_MCPAT_BIN
SSH_OPTS=(-o ConnectTimeout=10 -o BatchMode=yes)
if [[ -n ${FIM_SSH_KEY:-} ]]; then
    SSH_OPTS+=(-i "$FIM_SSH_KEY")
fi
printf -v remote_bin '%q' "$MCPAT_BIN"
if ! ssh "${SSH_OPTS[@]}" -- "$MCPAT_HOST" "test -x $remote_bin"; then
    echo "McPAT binary NOT FOUND at $MCPAT_HOST:$MCPAT_BIN"
    exit 1
fi

# Probe -h to confirm it's a real mcpat (not a stale stub).
OUT=$(ssh "${SSH_OPTS[@]}" -- "$MCPAT_HOST" "$remote_bin -h 2>&1 | head -5" 2>/dev/null || true)
if ! echo "$OUT" | grep -qiE "mcpat|infile"; then
    echo "McPAT binary at $MCPAT_HOST:$MCPAT_BIN exists but doesn't"
    echo "respond like McPAT. -h output:"
    echo "$OUT"
    exit 1
fi

echo "McPAT binary AVAILABLE at $MCPAT_HOST:$MCPAT_BIN"
exit 0
