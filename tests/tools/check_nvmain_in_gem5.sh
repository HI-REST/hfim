#!/usr/bin/env bash
# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT
# gem5 binary recognises NVMainMemory as a memory backend.
# REMOTE_HOST selects the SSH destination; REMOTE_USER can override its user.
# GEM5_DIR is the absolute path to the configured gem5 checkout on that host.
set -euo pipefail

: "${REMOTE_HOST:?set REMOTE_HOST to the SSH destination}"
: "${GEM5_DIR:?set GEM5_DIR to the remote gem5 checkout}"
IMAGE="${IMAGE:-ghcr.io/gem5/ubuntu-22.04_all-dependencies:v23-0}"
remote="${REMOTE_USER:+${REMOTE_USER}@}${REMOTE_HOST}"

printf -v remote_args '%q ' "$GEM5_DIR" "$IMAGE"
ssh -o BatchMode=yes -- "$remote" "bash -s -- $remote_args" <<'REMOTE_SCRIPT'
set -euo pipefail
gem5_dir=$1
image=$2
probe=$(mktemp --suffix=.py)
trap 'rm -f "$probe"' EXIT
cat > "$probe" <<'PY'
from m5.objects import NVMainMemory
print("NVMainMemory SimObject AVAILABLE:", NVMainMemory.__name__)
PY
chmod a+r "$probe"
docker run --rm \
    -e "LD_LIBRARY_PATH=$gem5_dir/ext/dramsim3/DRAMsim3" \
    -v "$gem5_dir:$gem5_dir" \
    -v "$probe:/tmp/hfim-probe.py:ro" \
    "$image" "$gem5_dir/build/RISCV/gem5.opt" /tmp/hfim-probe.py
REMOTE_SCRIPT
