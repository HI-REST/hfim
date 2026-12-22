#!/usr/bin/env bash
# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT
# Run a command inside the Test Host (tests/provision/host): a
# disposable Debian 12 container with systemd as PID 1 and its own Docker
# Engine. The live tests of the docker form and the native form run
# there as root, so nothing they install touches the machine that runs them.
# The image creates /etc/hfim-disposable-host, the marker without which
# these tests skip (tests/disposable_host.py); this script never creates it
# on the machine that runs it.
#
#   tests/provision/live/run-in-host.sh pytest tests/provision/live -k docker
#
# The machine needs Docker; without it this script fails (a missing docker
# counts as a failure, never as a skip).
#
#   HFIM_TEST_HOST     name of the image, the container and the two volumes
#                      that hold the Test Host's own docker and containerd
#                      data (default hfim-test-host; the volumes keep the
#                      Server Images between runs, so the loopback tests reuse them, and
#                      keep the inner overlay mounts off the container's own
#                      overlay root)
#   HFIM_TEST_SANDBOX  directory mounted at /sandbox (default: the parent of
#                      this checkout). It holds this checkout, the hfim-server
#                      and hfim-sim-qemu checkouts beside it, and the venv.
#   HFIM_TEST_RESET=1  remove the container first (the volume stays)
set -euo pipefail

command -v docker >/dev/null 2>&1 || { echo "FAIL: docker is not installed; the live provision tests need it"; exit 1; }
docker info >/dev/null 2>&1 || { echo "FAIL: the docker engine does not answer"; exit 1; }

REPO="$(cd "$(dirname "$0")/../../.." && pwd)"
NAME="${HFIM_TEST_HOST:-hfim-test-host}"
SANDBOX="$(cd "${HFIM_TEST_SANDBOX:-$(dirname "$REPO")}" && pwd)"
case "$REPO/" in "$SANDBOX"/*) ;; *) echo "FAIL: $REPO is not inside $SANDBOX"; exit 1 ;; esac
INNER_REPO="/sandbox/${REPO#"$SANDBOX"/}"

docker build -q -t "$NAME" "$REPO/tests/provision/host" >/dev/null

if [ "${HFIM_TEST_RESET:-0}" = "1" ]; then
    docker rm -f "$NAME" >/dev/null 2>&1 || true
fi
if [ "$(docker inspect -f '{{.State.Running}}' "$NAME" 2>/dev/null || true)" != "true" ]; then
    docker rm -f "$NAME" >/dev/null 2>&1 || true
    docker run -d --name "$NAME" --hostname "$NAME" --privileged --cgroupns=private \
        --tmpfs /run --tmpfs /run/lock \
        -v "$NAME-docker:/var/lib/docker" -v "$NAME-containerd:/var/lib/containerd" \
        -v "$SANDBOX:/sandbox" \
        "$NAME" >/dev/null
fi

# systemd up, then the inner Docker Engine.
for _ in $(seq 1 120); do
    state="$(docker exec "$NAME" systemctl is-system-running 2>/dev/null || true)"
    case "$state" in running|degraded) break ;; esac
    sleep 1
done
for _ in $(seq 1 60); do
    docker exec "$NAME" docker info >/dev/null 2>&1 && break
    sleep 1
done
docker exec "$NAME" docker info >/dev/null 2>&1 || { echo "FAIL: the Test Host's docker engine did not start"; exit 1; }
# A Test Host started from an image older than the marker: the tests would only skip.
docker exec "$NAME" test -f /etc/hfim-disposable-host || {
    echo "FAIL: $NAME has no /etc/hfim-disposable-host (started from an older image);" \
         "run again with HFIM_TEST_RESET=1"; exit 1; }

# The Admin Account's hfim: this checkout, in a venv in the sandbox.
docker exec -e PIP_DEFAULT_TIMEOUT=120 -e PIP_RETRIES=10 "$NAME" sh -c \
    "[ -x /sandbox/venv/bin/pytest ] || ( ( [ -x /sandbox/venv/bin/pip ] || python3 -m venv /sandbox/venv ) \
     && /sandbox/venv/bin/pip install -q -e '$INNER_REPO[dev]')"

exec docker exec -w "$INNER_REPO" -e HFIM_TEST_HOST_RUN=1 -e HFIM_PYTEST_ALLOW_PARALLEL=1 \
    -e PIP_DEFAULT_TIMEOUT=120 -e PIP_RETRIES=10 \
    "$NAME" "/sandbox/venv/bin/$1" "${@:2}"
