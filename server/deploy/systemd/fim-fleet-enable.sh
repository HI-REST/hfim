#!/usr/bin/env bash
# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT
# Stand up a student's always-on FIM fleet: write their per-user env file and
# enable+start the gateway and worker systemd instances. Run as root ON THE
# SERVER after the two template units are installed in /etc/systemd/system.
#
#   sudo deploy/systemd/fim-fleet-enable.sh <student> [worker_count]
#       [--machine-env FILE] [--form native|docker]
#
# Idempotent: re-running rewrites the env file and restarts the units. Each
# student gets a PRIVATE namespace (FIM_QUEUE_NS=<student>) and a results /
# ledger / work tree under their own home, so no student can see or steal
# another's jobs or results -- the isolation guarantee.
#
# --machine-env FILE  (written by `hfim server install`): KEY=VALUE lines that
#     are the same for every account (the Machine Environment, the socket
#     access of the Access Policy, the Server Image in the docker form). They
#     are copied into the env file as one block.
# --form docker  writes the env file for docker-compose.yml instead of
#     starting units: the account uid, the limits, the socket directory.
# In both forms the account must have its own Redis user (/etc/hfim/<student>.redis);
# without it the script exits 1 and starts nothing. The shared password is
# never used.
#
# Rollback for one student:  deploy/systemd/fim-fleet-disable.sh <student>
set -euo pipefail

USAGE="usage: fim-fleet-enable.sh <student> [worker_count] [--machine-env FILE] [--form native|docker]"
STUDENT="${1:?$USAGE}"
shift
COUNT=2
MACHINE_ENV=""
FORM=native
while [ $# -gt 0 ]; do
    case "$1" in
        --machine-env) MACHINE_ENV="${2:?$USAGE}"; shift 2 ;;
        --form) FORM="${2:?$USAGE}"; shift 2 ;;
        [0-9]*) COUNT="$1"; shift ;;
        *) echo "$USAGE" >&2; exit 2 ;;
    esac
done
case "$FORM" in native|docker) ;; *) echo "$USAGE" >&2; exit 2 ;; esac
ACCOUNT="fim-${STUDENT}"

if [ "$(id -u)" != "0" ]; then
    echo "must run as root (writes /etc/hfim and calls systemctl)" >&2
    exit 1
fi
if ! id "$ACCOUNT" >/dev/null 2>&1; then
    echo "no such account: $ACCOUNT" >&2
    exit 1
fi

# Per-student state lives under their home so files are owned by fim-<student>
# (mode 700), which is the isolation boundary. Redis is the only shared surface
# and the namespace keeps that partitioned.
HOME_DIR="$(getent passwd "$ACCOUNT" | cut -d: -f6)"
STATE_HOME="${HOME_DIR}/.fim-stage"
RUNDIR="/run/fim-${STUDENT}"   # matches RuntimeDirectory=fim-%i in the units
SOCK="${RUNDIR}/api.sock"

install -d -m 755 /etc/hfim
ENVFILE="/etc/hfim/${STUDENT}.env"

# The Redis admin secret: the password of redis's default (admin) user, read
# only by root (fim-redis-acl.sh). `hfim server install` creates it; a box set
# up by hand gets it here, 0600 root, the first time. No account reads it: each
# account authenticates as its own Redis user.
REDIS_PASS_FILE="/etc/hfim/redis.pass"
if [ ! -s "$REDIS_PASS_FILE" ]; then
    ( umask 077; head -c 48 /dev/urandom | base64 | tr -d '/+=\n' | head -c 40 \
        > "$REDIS_PASS_FILE" )
    chown root:root "$REDIS_PASS_FILE"
    chmod 600 "$REDIS_PASS_FILE"
    echo "generated the redis admin secret at $REDIS_PASS_FILE (0600 root; configure redis with it)"
fi

# Per-student redis ACL user (fim-redis-acl.sh, run by add-user.sh). The fleet
# authenticates as fim-<student> and can only reach its own streams. An
# account without its own Redis user is not started: the shared admin password
# is never handed to a fleet. The env file is world-readable, so it names the
# password file, never the password itself.
USER_REDIS_PASS_FILE="/etc/hfim/${STUDENT}.redis"
if [ -s "$USER_REDIS_PASS_FILE" ]; then
    REDIS_AUTH_ENV="FIM_REDIS_USERNAME=${ACCOUNT}
FIM_REDIS_PASSWORD_FILE=${USER_REDIS_PASS_FILE}"
else
    echo "no ${USER_REDIS_PASS_FILE}: ${STUDENT} has no Redis user of its own, so its fleet" \
         "is not started (the shared password is never used). Run add-user.sh ${STUDENT}" \
         "again once redis answers." >&2
    exit 1
fi
OLD_ENV="$(cat "$ENVFILE" 2>/dev/null || true)"

# The block hfim hands over: the same for every account.
MACHINE_BLOCK=""
if [ -n "$MACHINE_ENV" ]; then
    [ -r "$MACHINE_ENV" ] || { echo "cannot read $MACHINE_ENV" >&2; exit 1; }
    MACHINE_BLOCK="$(grep -E '^[A-Za-z_][A-Za-z0-9_]*=' "$MACHINE_ENV" || true)"
fi
_machine() {  # the value of one key of the block, empty when absent
    printf '%s\n' "$MACHINE_BLOCK" | sed -n "s/^$1=//p" | tail -n1
}

# The native form: the values the Gateway's peer check and socket need
# (python3 -P -m hfim_server.api reads them), and the drain marker directory.
NATIVE_ENV=""
if [ "$FORM" = "native" ]; then
    # PYTHONSAFEPATH=1 gives every Python the units start (the campaign
    # runners too) what -P gives the Gateway and the workers: no working
    # directory on sys.path, as the Server Image does in the docker form.
    NATIVE_ENV="FIM_ACCOUNT_UID=$(id -u "$ACCOUNT")
FIM_DRAIN_DIR=/etc/hfim/drain
PYTHONSAFEPATH=1"
    SOCKET_GROUP="$(_machine FIM_SOCKET_GROUP)"
    if [ -n "$SOCKET_GROUP" ]; then
        SOCKET_GID="$(getent group "$SOCKET_GROUP" | cut -d: -f3)"
        [ -n "$SOCKET_GID" ] || { echo "no group $SOCKET_GROUP" >&2; exit 1; }
        NATIVE_ENV="${NATIVE_ENV}
FIM_SOCKET_GID=${SOCKET_GID}"
    fi
fi

# The docker form: what docker-compose.yml reads from this file. The account
# uid comes from here, not from a passwd file inside the image.
DOCKER_ENV=""
if [ "$FORM" = "docker" ]; then
    ACCOUNT_UID="$(id -u "$ACCOUNT")"
    ACCOUNT_GID="$(id -g "$ACCOUNT")"
    SOCKET_GROUP="$(_machine FIM_SOCKET_GROUP)"
    SOCKET_GID="$ACCOUNT_GID"
    if [ -n "$SOCKET_GROUP" ]; then
        SOCKET_GID="$(getent group "$SOCKET_GROUP" | cut -d: -f3)"
        [ -n "$SOCKET_GID" ] || { echo "no group $SOCKET_GROUP" >&2; exit 1; }
    fi
    NCPU=$(nproc 2>/dev/null || echo 8)
    DOCKER_ENV="FIM_ENV_FILE=${ENVFILE}
FIM_USER_BASE=${HOME_DIR}
FIM_ACCOUNT_UID=${ACCOUNT_UID}
FIM_ACCOUNT_GID=${ACCOUNT_GID}
FIM_SOCKET_GID=${SOCKET_GID}
FIM_DRAIN_DIR=/etc/hfim/drain
FIM_CPUS=${COUNT}
FIM_WORKER_MEMORY=$((COUNT * 1024))m
FIM_GATEWAY_MEMORY=512m
FIM_WORKER_TASKS=$((COUNT * (128 + 2 * NCPU)))
FIM_GATEWAY_TASKS=256"
fi

# The gateway and BOTH worker units read this one file, so the namespace, Redis
# URL, ledger DB and work root are declared once and always agree. Mismatched
# namespaces between gateway and worker = jobs that never drain.
cat >"$ENVFILE" <<EOF
# Generated by fim-fleet-enable.sh for student ${STUDENT}. Do not hand-edit;
# re-run the enable script to change worker_count or paths.
FIM_QUEUE_NS=${STUDENT}
FIM_USE_QUEUE=1
FIM_PARALLEL=1
FIM_PERSIST=1
FIM_REDIS_URL=redis://127.0.0.1:6379
${REDIS_AUTH_ENV}
FIM_DB_PATH=${STATE_HOME}/fim.db
FIM_WORK_ROOT=${STATE_HOME}/work
FIM_LOG_DIR=${STATE_HOME}/logs
FIM_RUNDIR=${RUNDIR}
FIM_SOCKET_PATH=${SOCK}
FIM_WORKER_COUNT=${COUNT}
EOF
[ -z "$NATIVE_ENV" ] || printf '# native Server Form\n%s\n' "$NATIVE_ENV" >>"$ENVFILE"
[ -z "$DOCKER_ENV" ] || printf '# docker Server Form\n%s\n' "$DOCKER_ENV" >>"$ENVFILE"
[ -z "$MACHINE_BLOCK" ] || printf '# From hfim server install (%s)\n%s\n' \
    "$MACHINE_ENV" "$MACHINE_BLOCK" >>"$ENVFILE"
chmod 644 "$ENVFILE"
echo "wrote $ENVFILE (namespace=${STUDENT}, workers=${COUNT})"

# Pre-create the student-owned state tree so the first gateway start does not
# race on mkdir; systemd RuntimeDirectory handles $RUNDIR. An account that was
# made again has a new uid: its state tree follows it (no file is removed).
# The tree is in the account's home, so root never follows a link there: a
# symlink at STATE_HOME is left alone and chown -R -P changes links, not
# what they name.
if [ -d "$STATE_HOME" ] && [ ! -L "$STATE_HOME" ] \
        && [ "$(stat -c %u "$STATE_HOME")" != "$(id -u "$ACCOUNT")" ]; then
    chown -R -P "$ACCOUNT:$ACCOUNT" "$STATE_HOME"
    echo "gave ${STATE_HOME} to ${ACCOUNT} (its uid changed)"
fi
sudo -u "$ACCOUNT" mkdir -p \
    "$STATE_HOME" "${STATE_HOME}/work" "${STATE_HOME}/logs"

if [ "$FORM" = "docker" ]; then
    # No systemd RuntimeDirectory here: the socket directory is made with the
    # mode and group of the Access Policy, and the drain marker directory is
    # mounted read-only into the gateway.
    RUNDIR_MODE="$(_machine FIM_RUNDIR_MODE)"
    "$(dirname "$0")/fim-runtime-directory.sh" ensure "$STUDENT" "${RUNDIR_MODE:-0700}" "$SOCKET_GID"
    install -d -m 755 /etc/hfim/drain
    echo "docker form: start it with docker compose -p fim-${STUDENT} --env-file ${ENVFILE} up -d"
    exit 0
fi

systemctl daemon-reload
# enable --now starts stopped units but leaves running ones alone, so a
# running fleet would keep its old env (redis credentials, worker count) and
# its old cgroup slice. Restart it when either changed. Jobs a restarted
# worker was running stay pending in redis and are re-run; an inline campaign
# running inside the gateway is killed (see fim-gateway@.service).
RESTART=0
if systemctl is-active --quiet "fim-gateway@${STUDENT}.service" \
   || systemctl is-active --quiet "fim-worker@${STUDENT}.service"; then
    [ "$OLD_ENV" != "$(cat "$ENVFILE")" ] && RESTART=1
    # The cgroup a running unit actually sits in, not its Slice= property:
    # after daemon-reload the property already names the new slice while
    # the processes are still in system.slice.
    for unit in "fim-gateway@${STUDENT}.service" "fim-worker@${STUDENT}.service"; do
        cg="$(systemctl show -p ControlGroup --value "$unit" 2>/dev/null || true)"
        case "$cg" in
            ""|*"/fim-${STUDENT}.slice/"*) ;;
            *) RESTART=1 ;;
        esac
    done
fi
systemctl enable --now "fim-gateway@${STUDENT}.service"
systemctl enable --now "fim-worker@${STUDENT}.service"
if [ "$RESTART" = "1" ]; then
    echo "env or slice changed; restarting ${STUDENT}'s fleet"
    systemctl restart "fim-gateway@${STUDENT}.service" "fim-worker@${STUDENT}.service"
fi

echo ""
echo "UP for ${STUDENT}:"
systemctl --no-pager --lines=0 status \
    "fim-gateway@${STUDENT}.service" "fim-worker@${STUDENT}.service" || true
echo ""
echo "socket: ${SOCK}"
