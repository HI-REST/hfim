#!/usr/bin/env bash
# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT
# Run the Spike rig's live gates in the rig image, on this tree, and copy
# out the results of each gate that passes.
#
#   tests/hardware/rig_container/run.sh [hw2] [hw4] [hw6] [c3host]   default: all four
#
# c3host is the ESP32-C3 host check: its probe package installs and
# runs, and `hfim doctor --board` checks the C3 station's board.yaml.
#
# The image (Dockerfile beside this script) is built once, tagged by the
# Dockerfile's hash. The tree is copied into the container, so its .venv
# and results never mix with this machine's. A gate's results are copied
# out (host.txt names the machine) only when its live tests passed; a
# failed run leaves its logs in build/rig-container/<gate>/ and the earlier
# results as they were.
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
ROOT="$(cd "$HERE/../../.." && pwd)"
GATES=("$@")
[ ${#GATES[@]} -gt 0 ] || GATES=(hw2 hw4 hw6 c3host)

TAG="$( (sha256sum "$HERE/Dockerfile" 2>/dev/null || shasum -a 256 "$HERE/Dockerfile") | cut -c1-12)"
IMAGE="hfim-spike-rig:$TAG"
if ! docker image inspect "$IMAGE" >/dev/null 2>&1; then
    echo "=== building $IMAGE (once; Spike builds from source, several minutes) ==="
    docker build -t "$IMAGE" "$HERE"
fi

OUT="$ROOT/build/rig-container"
rm -rf "$OUT" && mkdir -p "$OUT"
# Where the probe packages come from: HI-REST on GitHub, or the
# HFIM_PACKAGE_ORG of this shell. A local directory of bare repositories
# is mounted at the same path.
ORG="${HFIM_PACKAGE_ORG:-https://github.com/HI-REST}"
MOUNT=()
[ -d "$ORG" ] && MOUNT=(-v "$ORG:$ORG:ro")
docker run --rm --user "$(id -u):$(id -g)" -e HOST_NAME="$(hostname -s 2>/dev/null || hostname)" -e HFIM_PACKAGE_ORG="$ORG" \
    ${MOUNT[@]+"${MOUNT[@]}"} -v "$ROOT:/src:ro" -v "$OUT:/out" "$IMAGE" \
    bash /src/tests/hardware/rig_container/inside.sh "${GATES[@]}"

status=0
for g in "${GATES[@]}"; do
    case "$g" in
        hw2) phase=phase-HW.2-rig ;;
        hw4) phase=phase-HW.4-pc-trigger ;;
        hw6) phase=phase-HW.6-simultaneous-halts ;;
        c3host) phase=phase-HW.7-reproducible-stations ;;
    esac
    if [ -f "$OUT/$g/PASSED" ]; then
        dest="$ROOT/phases/$phase/evidence/thinkpad"
        [ "$g" = c3host ] && dest="$ROOT/phases/$phase/evidence/esp32c3-host"
        rm -rf "$dest" && mkdir -p "$dest"
        cp "$OUT/$g"/* "$dest/" && rm -f "$dest/PASSED"
        echo "$g: evidence written to ${dest#$ROOT/}"
    else
        echo "$g: FAILED, logs in build/rig-container/$g (evidence unchanged)"
        status=1
    fi
done
exit $status
