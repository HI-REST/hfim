#!/usr/bin/env bash
# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT
# Restart Spike: the rig's stand-in for a relay power cycle.
set -euo pipefail
cd "$(dirname "$0")"
SPIKE=${SPIKE:-$HOME/opt/spike/bin/spike}
pkill -f "[s]pike .*--rbb-port=9824" || true
sleep 0.5
nohup "$SPIKE" -p4 --rbb-port=9824 -m0x80000000:0x10000000 --halted bench/rig_bench.elf \
    > spike.log 2>&1 &
sleep 1
