#!/usr/bin/env bash
# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT
# Manage FIM users (run as root on the server)
#
# Usage:
#   sudo ./add-user.sh enrique                  # create user (or update in place)
#   sudo ./add-user.sh enrique --workers 4      # create/update with max 4 workers
#   sudo ./add-user.sh enrique --recreate       # WIPE the user + data, create fresh
#   sudo ./add-user.sh enrique --allow-docker   # also add to the docker group
#   sudo ./add-user.sh enrique --allow-tunnel   # no effect any more: see the sshd rule below
#   sudo ./add-user.sh enrique --remove         # remove user completely
#   sudo ./add-user.sh enrique --ssh-key FILE   # install this public key, make no key pair
#   sudo ./add-user.sh enrique --machine-env FILE [--form docker]
#                                               # what `hfim server install` runs
#
# --machine-env FILE is handed to fim-fleet-enable.sh (the Machine Environment
# and the socket access of the Access Policy). --form docker makes the account
# for docker-compose.yml: no units and no slices (the compose limits replace
# them), no Feeder Venv (the account's containers run the Server Image's
# Python), and the env file docker-compose.yml reads.
#
# Re-running on an existing user updates it IN PLACE: worker count, limits,
# groups, authorized_keys options and the fleet units. Their workspace
# (benchmarks, results, golden) and their SSH key are kept. Only --recreate
# (or --remove) deletes data.
#
# Creates:
#   - Linux user: fim-<name> (home at /srv/hfim/users/<name>)
#   - SSH key pair in /srv/hfim/keys/<name>/
#   - User workspace with benchmarks/, results/, golden/
#   - Redis ACL user fim-<name>, password in /etc/hfim/<name>.redis (0600)
#   - fim-<name>.slice with the fleet's CPU/memory/task limits
#
set -euo pipefail

USAGE="$0 <username> [--workers N] [--recreate] [--allow-docker] [--allow-tunnel] [--remove] [--ssh-key FILE] [--machine-env FILE] [--form native|docker]"
if [ "$(id -u)" -ne 0 ]; then
    echo "Run as root: sudo $USAGE"
    exit 1
fi

USERNAME="${1:?Usage: $USAGE}"
MAX_WORKERS=""          # empty: keep the existing value on update, 1 on create
REMOVE=false
RECREATE=false
ALLOW_DOCKER=false
ALLOW_TUNNEL=false
SSH_KEY=""
MACHINE_ENV=""
FORM=native

shift
while [[ $# -gt 0 ]]; do
    case "$1" in
        --workers) MAX_WORKERS="$2"; shift 2 ;;
        --remove) REMOVE=true; shift ;;
        --recreate) RECREATE=true; shift ;;
        --allow-docker) ALLOW_DOCKER=true; shift ;;
        --allow-tunnel) ALLOW_TUNNEL=true; shift ;;
        --ssh-key) SSH_KEY="$2"; shift 2 ;;
        --machine-env) MACHINE_ENV="$2"; shift 2 ;;
        --form) FORM="$2"; shift 2 ;;
        *) echo "Unknown option: $1"; echo "Usage: $USAGE"; exit 1 ;;
    esac
done
case "$FORM" in native|docker) ;; *) echo "Unknown form: $FORM"; echo "Usage: $USAGE"; exit 1 ;; esac
if [ -n "$SSH_KEY" ] && [ ! -r "$SSH_KEY" ]; then
    echo "cannot read the public key $SSH_KEY"; exit 1
fi

FIM_USER="fim-${USERNAME}"
FIM_BASE="/srv/hfim"
USER_DIR="${FIM_BASE}/users/${USERNAME}"
KEYS_DIR="${FIM_BASE}/keys/${USERNAME}"

# Everything inside USER_DIR belongs to the account, so its owner can replace
# any of it, between two runs of this script or while it runs: a file by a
# symlink to /etc/shadow, .venv/bin/python3 by a program of their own. This
# script runs as root, so root never executes, reads, writes or chowns a path
# inside USER_DIR. The account does that itself, through as_member, with its
# own rights, as fim/provision/forms/native.py does for the Feeder Venv probe.
# Root only acts on USER_DIR itself (its entry is in root's /srv/hfim/users)
# and on paths outside it.
as_member() {  # run a command as the account, with its own home
    runuser -u "$FIM_USER" -- env HOME="$USER_DIR" "$@"
}
member_write() {  # stdin -> file in USER_DIR, written by the account (mode $2)
    # A new file renamed over the old name: a symlink planted there is
    # replaced, never followed. mv -T takes the name as a file even when it
    # is a link to a directory (mv alone would put the file inside); a real
    # directory there stops the script.
    as_member sh -c 'umask 077; t="$(mktemp "$1.XXXXXX")" && cat >"$t" && chmod "$2" "$t" \
            && { mv -f -T "$t" "$1" || { rm -f "$t"; echo "cannot replace $1 with a file" >&2; exit 1; }; }' \
        _ "$1" "$2"
}
member_dir() {  # a directory in USER_DIR, made by the account
    # Anything else at that name (a symlink, a file) is moved aside, so the
    # directory the fleet uses is always a real one of the account.
    as_member sh -c 'if [ -L "$1" ] || { [ -e "$1" ] && [ ! -d "$1" ]; }; then
            mv -f "$1" "$1.not-a-directory-$(date -u +%Y%m%dT%H%M%SZ)"
            echo "moved $1 aside: it was not a directory"
        fi
        mkdir -p "$1"' _ "$1"
}

# ── Remove user ──────────────────────────────────────────────────
if [ "$REMOVE" = true ]; then
    echo "Removing FIM user: ${USERNAME}"
    # Stop the always-on fleet first so no unit references the account we are
    # about to delete. --purge drops /etc/hfim/<user>.env; it never touches data.
    DISABLE_SH="$(cd "$(dirname "$0")" && pwd)/deploy/systemd/fim-fleet-disable.sh"
    if [ -x "$DISABLE_SH" ]; then
        "$DISABLE_SH" "$USERNAME" --purge || true
    fi
    ACL_SH="$(cd "$(dirname "$0")" && pwd)/deploy/systemd/fim-redis-acl.sh"
    if [ -x "$ACL_SH" ]; then
        "$ACL_SH" "$USERNAME" --delete || true
    fi
    if [ -f "/etc/systemd/system/fim-${USERNAME}.slice" ]; then
        rm -f "/etc/systemd/system/fim-${USERNAME}.slice"
        systemctl daemon-reload
        echo "  Deleted slice: fim-${USERNAME}.slice"
    fi
    if id "$FIM_USER" &>/dev/null; then
        userdel "$FIM_USER" 2>/dev/null || true
        echo "  Deleted Linux user: ${FIM_USER}"
    fi
    if [ -d "$USER_DIR" ]; then
        rm -rf "$USER_DIR"
        echo "  Deleted workspace: ${USER_DIR}"
    fi
    if [ -d "$KEYS_DIR" ]; then
        rm -rf "$KEYS_DIR"
        echo "  Deleted keys: ${KEYS_DIR}"
    fi
    echo "Done."
    exit 0
fi

# ── Shared FIM tools setup ───────────────────────────────────────

# Create fim-users group if it doesn't exist
if ! getent group fim-users &>/dev/null; then
    groupadd fim-users
    echo "Created group: fim-users"
fi

# /opt/hfim is not linked to this checkout any more: `hfim server install`
# owns /opt/hfim (its Server Releases), and a source tree there shadowed the
# installed packages (fim-gateway@.service).

# Install the per-student fleet template units once (idempotent). These are
# global templates -- fim-gateway@<user> / fim-worker@<user> instantiate them
# per student. Copying again on every add-user is harmless; daemon-reload picks
# up any change to the shipped unit files.
SYSTEMD_SRC="$(cd "$(dirname "$0")" && pwd)/deploy/systemd"
if [ "$FORM" = "native" ] && [ -f "${SYSTEMD_SRC}/fim-gateway@.service" ]; then
    cp "${SYSTEMD_SRC}/fim-gateway@.service" /etc/systemd/system/
    cp "${SYSTEMD_SRC}/fim-worker@.service"  /etc/systemd/system/
    systemctl daemon-reload
    echo "Installed fleet template units (fim-gateway@, fim-worker@)"
fi

# ── Create or update user ────────────────────────────────────────

EXISTS=false
id "$FIM_USER" &>/dev/null && EXISTS=true

if [ "$EXISTS" = true ] && [ "$RECREATE" = true ]; then
    # Explicit request only: this deletes the student's results and key.
    echo "User ${FIM_USER} exists - --recreate given, WIPING account, workspace and keys..."
    userdel "$FIM_USER" 2>/dev/null || true
    [ -d "$USER_DIR" ] && rm -rf "$USER_DIR"
    [ -d "$KEYS_DIR" ] && rm -rf "$KEYS_DIR"
    EXISTS=false
elif [ "$EXISTS" = true ]; then
    echo "User ${FIM_USER} exists - updating in place (data and key kept; --recreate wipes)."
fi

# Worker count: explicit flag wins; an update keeps the recorded value. The
# record is the fleet env file fim-fleet-enable.sh writes (root's, in
# /etc/hfim), never .fim_user.json: the account can edit that one, and the
# count sets the CPU, memory and task limits of the account.
if [ -z "$MAX_WORKERS" ]; then
    MAX_WORKERS="$(sed -n 's/^FIM_WORKER_COUNT=\([0-9][0-9]*\)$/\1/p' "/etc/hfim/${USERNAME}.env" 2>/dev/null | tail -n1 || true)"
    [ -n "$MAX_WORKERS" ] || MAX_WORKERS=1
fi
case "$MAX_WORKERS" in ''|*[!0-9]*|0) echo "--workers must be a positive integer"; exit 1 ;; esac

# Create base directories
mkdir -p "$FIM_BASE/users" "$FIM_BASE/keys"

# Linux user with home at the workspace, in the fim-users group.
#
# docker group membership is root-equivalent (anyone in it can start a
# container that mounts / and edit anything on the host), so students are NOT
# added by default. gem5 backends in docker_hostbin mode need it to run
# gem5.opt against its matching libpython container (without it --simulator
# gem5 campaigns fail with "permission denied on /var/run/docker.sock"); grant
# it per student with --allow-docker, knowing it hands them root.
SUPPLEMENTARY_GROUPS="fim-users"
if [ "$ALLOW_DOCKER" = true ]; then
    if getent group docker >/dev/null 2>&1; then
        SUPPLEMENTARY_GROUPS="${SUPPLEMENTARY_GROUPS},docker"
        echo "  Adding docker group (--allow-docker: this is root-equivalent)"
    else
        echo "  --allow-docker given but no docker group exists; skipping"
    fi
fi
if [ "$EXISTS" = true ]; then
    usermod -a -G "$SUPPLEMENTARY_GROUPS" "$FIM_USER"
    echo "Updated user: ${FIM_USER} (added groups: ${SUPPLEMENTARY_GROUPS})"
    if [ "$ALLOW_DOCKER" != true ] && id -nG "$FIM_USER" | tr ' ' '\n' | grep -qx docker; then
        echo "  NOTE: ${FIM_USER} is still in the docker group (root-equivalent)."
        echo "        Remove with: gpasswd -d ${FIM_USER} docker"
    fi
else
    useradd -r -s /bin/bash -d "$USER_DIR" -m -G "$SUPPLEMENTARY_GROUPS" "$FIM_USER"
    echo "Created user: ${FIM_USER} (home: ${USER_DIR}, groups: ${SUPPLEMENTARY_GROUPS})"
fi

# Workspace subdirectories, made by the account itself. On an update only
# USER_DIR is chowned, and never through a link: everything below it is the
# account's own already.
if [ "$EXISTS" = true ]; then
    chown -h "$FIM_USER:$FIM_USER" "$USER_DIR"
else
    chown -R -P "$FIM_USER:$FIM_USER" "$USER_DIR"
fi
chmod 700 "$USER_DIR"
for sub in benchmarks results golden logs; do
    member_dir "$USER_DIR/$sub"
done

# Per-user Python venv for benchmark dependencies (pybullet, etc.): the Feeder
# Venv. The docker form has none on the host: the account's containers run the
# Server Image's Python, so a host venv would not run there.
#
# A venv whose interpreter no longer runs (a Python upgrade removed it, or
# python3 now names another version than the one the venv was made with) is
# made again with the packages it held. Their list comes from the venv's own
# dist-info directories, which stay readable when the interpreter is gone. The
# old venv is moved aside, never deleted.
VENV="$USER_DIR/.venv"
BASE_PACKAGES="pybullet pyserial pyyaml numpy"
# Both probes run as the account (as_member): the venv is the account's, so
# its interpreter and its files are the account's to run and read.
_venv_runs() {  # the interpreter starts and is the version the venv was made for
    local want have
    [ -x "$VENV/bin/python3" ] || return 1
    want="$(sed -n 's/^version[_a-z]* *= *\([0-9]*\.[0-9]*\).*/\1/p' "$VENV/pyvenv.cfg" 2>/dev/null | head -n1)"
    have="$("$VENV/bin/python3" -c 'import sys; print("%d.%d" % sys.version_info[:2])' 2>/dev/null)" || return 1
    [ -z "$want" ] || [ "$want" = "$have" ]
}
_venv_packages() {  # name==version of each package the venv holds, from dist-info
    local d meta name ver
    for d in "$VENV"/lib/python3*/site-packages/*.dist-info; do
        [ -f "$d/METADATA" ] || continue
        meta="$d/METADATA"
        name="$(sed -n 's/^Name: *//p' "$meta" | head -n1 | tr -d '\r')"
        ver="$(sed -n 's/^Version: *//p' "$meta" | head -n1 | tr -d '\r')"
        case "$(echo "$name" | tr 'A-Z_' 'a-z-')" in ""|pip|setuptools|wheel|pkg-resources) continue ;; esac
        printf '%s==%s\n' "$name" "$ver"
    done
}
if [ "$FORM" = "docker" ]; then
    echo "docker form: no Feeder Venv on the host"
elif as_member env VENV="$VENV" bash -c "$(declare -f _venv_runs); _venv_runs"; then
    echo "Keeping existing Python venv at ${VENV}"
else
    PACKAGES=""
    if as_member test -e "$VENV" || as_member test -L "$VENV"; then
        PACKAGES="$(as_member env VENV="$VENV" bash -c "$(declare -f _venv_packages); _venv_packages")"
        AWAY="${VENV}.broken-$(date -u +%Y%m%dT%H%M%SZ)"
        as_member mv "$VENV" "$AWAY"
        echo "The Python venv at ${VENV} does not run; moved it to ${AWAY}"
    fi
    as_member python3 -m venv "$VENV"
    as_member "$VENV/bin/pip" install --upgrade pip -q
    if [ -n "$PACKAGES" ]; then
        # The exact versions first. When that fails (a package has no build
        # for the new Python), each package on its own, at its version, else
        # its newest release. A package that still does not install is named
        # and left out: the fleet does not depend on the Feeder Venv, so the
        # account goes on.
        MISSING=""
        # shellcheck disable=SC2086
        if ! as_member "$VENV/bin/pip" install -q $PACKAGES; then
            for pkg in $PACKAGES; do
                as_member "$VENV/bin/pip" install -q "$pkg" \
                    || as_member "$VENV/bin/pip" install -q "${pkg%%==*}" \
                    || MISSING="$MISSING ${pkg%%==*}"
            done
        fi
        echo "Made the Python venv at ${VENV} again with its packages:" $(printf '%s\n' $PACKAGES | sed 's/==.*//')
        if [ -n "$MISSING" ]; then
            echo "WARNING: these packages did not install on $(as_member "$VENV/bin/python3" -V 2>&1):${MISSING};" \
                 "${USERNAME}'s campaigns that need them fail until they do"
        fi
    else
        # shellcheck disable=SC2086
        as_member "$VENV/bin/pip" install $BASE_PACKAGES -q
        echo "Created Python venv at ${VENV} (with base packages)"
    fi
fi

# Set resource limits via systemd cgroups, in two places.
#
# user-<uid>.slice holds the student's ssh sessions (rsync, a shell). Unchanged here: the fork EAGAINs once blamed on limits
# were leaked workers exhausting RLIMIT_NPROC, not these caps.
# CPUQuota: 100% = 1 core, so max_workers * 100% = cores allocated
# MemoryMax: 1GB per worker (QEMU + GDB + feeder per instance)
# TasksMax: cap total processes to prevent fork bombs
CPU_QUOTA=$((MAX_WORKERS * 100))
MEM_MAX=$((MAX_WORKERS * 1024))
TASKS_MAX=$((MAX_WORKERS * 20 + 10))

mkdir -p /etc/systemd/system/user-$(id -u "$FIM_USER").slice.d
cat > /etc/systemd/system/user-$(id -u "$FIM_USER").slice.d/limits.conf <<SLICEEOF
[Slice]
CPUQuota=${CPU_QUOTA}%
MemoryMax=${MEM_MAX}M
TasksMax=${TASKS_MAX}
SLICEEOF
echo "Resource limits (ssh sessions): ${MAX_WORKERS} cores, ${MEM_MAX}MB RAM, ${TASKS_MAX} max tasks"

# fim-<user>.slice holds the always-on fleet (fim-gateway@ and fim-worker@
# name it with Slice=), which is where QEMU, GDB and the feeders run. Those
# are system units, so the user slice above never covered them.
# CPUQuota: one core per worker, as above; the gateway is idle between
#   submits and shares it.
# MemoryMax: 1GB per worker as above, plus 512MB for the gateway (uvicorn,
#   and the runner of an inline campaign when no worker is live). Hitting it
#   OOM-kills a QEMU, which a campaign reports as a crash, so raise --workers
#   rather than trim this if heavy benchmarks need more.
# TasksMax counts threads, not processes, and each worker's job is thread
#   heavy: QEMU is a main loop, a vCPU thread, an RCU thread and a block I/O
#   pool that grows to 64 threads under load on the qcow2 drive; GDB starts
#   one worker thread per CPU for symbol loading; a numpy/pybullet feeder gets
#   one OpenBLAS thread per CPU; plus the python runner and the worker itself.
#   128 + 2 * nproc per worker covers that with headroom, and 256 more covers
#   the gateway, the pool parent and an inline campaign. It is a fork-bomb
#   guard, not a tuning knob: too low shows up as EAGAIN on fork/clone.
#   The docker form sets the same three totals as compose limits, from the
#   env file fim-fleet-enable.sh --form docker writes.
NCPU=$(nproc 2>/dev/null || echo 8)
FLEET_CPU_QUOTA=$((MAX_WORKERS * 100))
FLEET_MEM_MAX=$((MAX_WORKERS * 1024 + 512))
FLEET_TASKS_MAX=$((256 + MAX_WORKERS * (128 + 2 * NCPU)))
if [ "$FORM" = "native" ]; then
cat > "/etc/systemd/system/fim-${USERNAME}.slice" <<SLICEEOF
# Generated by add-user.sh for ${USERNAME} (--workers ${MAX_WORKERS}); re-run it to change.
[Unit]
Description=FIM fleet of student ${USERNAME} (gateway + workers)

[Slice]
CPUQuota=${FLEET_CPU_QUOTA}%
MemoryMax=${FLEET_MEM_MAX}M
TasksMax=${FLEET_TASKS_MAX}
SLICEEOF
systemctl daemon-reload
echo "Resource limits (fleet slice fim-${USERNAME}.slice): ${MAX_WORKERS} cores," \
     "${FLEET_MEM_MAX}MB RAM, ${FLEET_TASKS_MAX} max tasks"
fi

# SSH key: the Member's own public key with --ssh-key (the private half never
# reaches the Server), else a pair generated once and kept across updates (the
# student already has the private half).
mkdir -p "$KEYS_DIR"
if [ -n "$SSH_KEY" ]; then
    PUB_FILE="$SSH_KEY"
    echo "Using the Member's public key $SSH_KEY"
elif [ -f "$KEYS_DIR/id_ed25519" ] && [ -f "$KEYS_DIR/id_ed25519.pub" ]; then
    PUB_FILE="$KEYS_DIR/id_ed25519.pub"
    echo "Keeping existing SSH key pair"
else
    ssh-keygen -t ed25519 -f "$KEYS_DIR/id_ed25519" -N "" -C "fim-${USERNAME}@$(hostname)"
    PUB_FILE="$KEYS_DIR/id_ed25519.pub"
    echo "Generated SSH key pair"
fi

# authorized_keys: the student key carries restrictions: no agent or X11
# forwarding, no ~/.ssh/rc. Port forwarding is not blocked here any more: the
# key must carry the Unix socket forward of `hfim remote` (ssh -L to
# /run/fim-<name>/api.sock), and `no-port-forwarding` blocks that too. What may
# be forwarded is decided by the sshd rule `hfim server install` writes for the
# group fim-users (/etc/ssh/sshd_config.d/50-hfim.conf): Unix sockets yes, TCP
# no. That rule replaces --allow-tunnel (a TCP forward to the TUI port). A
# forced command is NOT used: the client drives rsync, scp and short shell
# commands over this key, which a forced command would break unless it
# re-implemented that whole surface.
KEY_OPTS="no-agent-forwarding,no-X11-forwarding,no-user-rc"
if [ "$ALLOW_TUNNEL" = true ]; then
    echo "NOTE: --allow-tunnel has no effect: the sshd rule of hfim server install decides forwarding"
fi
member_dir "$USER_DIR/.ssh"
as_member chmod 700 "$USER_DIR/.ssh"
AUTH_KEYS="$USER_DIR/.ssh/authorized_keys"
PUB_BLOB=$(awk '{print $2}' "$PUB_FILE")
# Drop any previous line for this key (with or without options), keep lines an
# admin added by hand, then append the key with the current options. The
# account reads and writes the file; root only supplies the key line. A file
# the account cannot read (an admin made it root's) would lose those lines,
# so the script stops and names the migration instead of replacing it.
if ! OLD_KEYS="$(as_member sh -c 'if [ -e "$1" ]; then cat -- "$1"; fi' _ "$AUTH_KEYS")"; then
    echo "ERROR: ${FIM_USER} cannot read ${AUTH_KEYS}, so updating it would drop" >&2
    echo "  the lines it holds. Give it to the account and run this script again:" >&2
    echo "    chown ${FIM_USER}:${FIM_USER} ${AUTH_KEYS} && chmod 600 ${AUTH_KEYS}" >&2
    echo "  (check first that it is a file, not a link: ls -l ${AUTH_KEYS})" >&2
    exit 1
fi
{
    [ -z "$OLD_KEYS" ] || printf '%s\n' "$OLD_KEYS" | grep -vF "$PUB_BLOB" || true
    printf '%s %s\n' "$KEY_OPTS" "$(cat "$PUB_FILE")"
} | member_write "$AUTH_KEYS" 600

# Write user config (keep the original creation time on an update). The file
# is the account's: it reads the old one and writes the new one itself. Only
# a creation time of the expected form is kept.
CREATED="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
OLD_CREATED="$(as_member sed -n 's/^ *"created": *"\([0-9TZ:-]*\)".*/\1/p' "$USER_DIR/.fim_user.json" 2>/dev/null | head -n1 || true)"
[ -z "$OLD_CREATED" ] || CREATED="$OLD_CREATED"
member_write "$USER_DIR/.fim_user.json" 644 <<EOF
{
  "username": "${USERNAME}",
  "max_workers": ${MAX_WORKERS},
  "created": "${CREATED}"
}
EOF

# Per-student redis ACL user, set up BEFORE the fleet: fim-fleet-enable.sh
# points the fleet at it, and refuses to start a fleet without one (redis down,
# no admin password). Re-running this script later sets it up.
ACL_SH="$(cd "$(dirname "$0")" && pwd)/deploy/systemd/fim-redis-acl.sh"
if [ -x "$ACL_SH" ]; then
    "$ACL_SH" "$USERNAME" \
        || echo "WARNING: redis ACL user not set up; ${USERNAME}'s fleet will not start"
fi
if [ -f /etc/hfim/redis.pass ] && [ -n "$(find /etc/hfim/redis.pass -perm -g+r 2>/dev/null)" ]; then
    echo "NOTE: /etc/hfim/redis.pass is still group-readable, so every student can act as"
    echo "      the redis admin. Lock it down once every student is migrated (README.md)."
fi

# Stand up the student's always-on distributed backend: gateway + worker fleet
# running as fim-<user>, private namespace, results under their own home. This
# is what makes the distributed path the DEFAULT; the socket is named in
# /etc/hfim/<user>.env. Sized to max_workers so the fleet never
# exceeds the cgroup limits set above.
ENABLE_SH="$(cd "$(dirname "$0")" && pwd)/deploy/systemd/fim-fleet-enable.sh"
if [ -x "$ENABLE_SH" ]; then
    ENABLE_ARGS=("$USERNAME" "$MAX_WORKERS" --form "$FORM")
    [ -n "$MACHINE_ENV" ] && ENABLE_ARGS+=(--machine-env "$MACHINE_ENV")
    "$ENABLE_SH" "${ENABLE_ARGS[@]}"
else
    echo "WARNING: ${ENABLE_SH} missing -- fleet NOT started; campaigns will run inline."
fi

# Verify SSH will work: check sshd config allows PubkeyAuthentication
if ! sshd -T 2>/dev/null | grep -qi "pubkeyauthentication yes"; then
    echo ""
    echo "WARNING: PubkeyAuthentication may not be enabled in sshd_config"
    echo "  Add or verify: PubkeyAuthentication yes"
    echo "  Then: systemctl restart sshd"
fi

# Test that the user's home matches passwd entry
ACTUAL_HOME=$(getent passwd "$FIM_USER" | cut -d: -f6)
if [ "$ACTUAL_HOME" != "$USER_DIR" ]; then
    echo ""
    echo "WARNING: home mismatch - passwd says $ACTUAL_HOME, expected $USER_DIR"
    echo "  Fix: usermod -d $USER_DIR $FIM_USER"
fi

SERVER_IP=$(hostname -I 2>/dev/null | awk '{print $1}' || echo "<SERVER_IP>")

echo ""
echo "========================================="
if [ "$EXISTS" = true ]; then
    echo " FIM User Updated: ${USERNAME}"
else
    echo " FIM User Created: ${USERNAME}"
fi
echo "========================================="
echo ""
echo " Linux user:  ${FIM_USER}"
echo " Home:        ${USER_DIR}/"
echo " Private key: ${KEYS_DIR}/id_ed25519"
echo " Max workers: ${MAX_WORKERS}"
echo " Fleet:       gateway + ${MAX_WORKERS} workers (always-on, private namespace)"
echo " Socket:      /run/fim-${USERNAME}/api.sock"
echo ""
echo " Hand the student the private key file and these details:"
echo ""
echo "   Server:   ${SERVER_IP}"
echo "   Username: ${USERNAME}"
echo ""
echo " Student saves key as ~/.ssh/fim-${USERNAME}, then config.yaml:"
echo ""
echo "   user: ${USERNAME}"
echo "   server: ${SERVER_IP}"
echo "   ssh_key: ~/.ssh/fim-${USERNAME}"
echo ""
echo " Test: ssh -i ~/.ssh/fim-${USERNAME} fim-${USERNAME}@${SERVER_IP} 'echo OK'"
echo ""
echo " To display the private key (for copy/paste to student):"
echo "   sudo cat ${KEYS_DIR}/id_ed25519"
echo ""
