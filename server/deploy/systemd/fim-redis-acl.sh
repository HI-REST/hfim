#!/usr/bin/env bash
# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT
# Create, update or delete one student's redis ACL user. Run as root ON THE
# SERVER; add-user.sh calls it, and re-running add-user.sh on an existing
# student is how a deployment migrates to per-student users.
#
#   sudo deploy/systemd/fim-redis-acl.sh <student>            # create/update
#   sudo deploy/systemd/fim-redis-acl.sh <student> --delete   # remove
#
# The ACL user fim-<student> can reach only campaign_jobs:<student> and
# results:<student>, with only the commands hfim_server issues. The rules come
# from hfim_server.redis_acl (the tests check them against the code), so this
# script never spells them out.
#
# Its password lives in /etc/hfim/<student>.redis, owner fim-<student>, 0600:
# the student's gateway and workers can read it, nobody else can. It is
# generated once and kept; every run re-applies the rules so a rule change
# reaches existing users.
#
# Talks to redis as the admin (default) user, whose password is read from
# FIM_REDIS_ADMIN_PASSWORD_FILE (default /etc/hfim/redis.pass). Passwords go to
# redis-cli through REDISCLI_AUTH and stdin, never argv, since ps shows argv.
# Uses a host redis-cli when there is one, else the one inside the redis
# container (FIM_REDIS_CONTAINER, default fim-redis).
#
# Exit status: 0 on success, non-zero when the ACL user could not be set up.
# On failure a password file this run created is removed again, so the fleet
# env (which switches to the per-student user when the file exists) never
# points at a user redis does not have.
set -euo pipefail

STUDENT="${1:?usage: fim-redis-acl.sh <student> [--delete]}"
DELETE=0
[ "${2:-}" = "--delete" ] && DELETE=1
ACCOUNT="fim-${STUDENT}"

if [ "$(id -u)" != "0" ]; then
    echo "must run as root" >&2
    exit 1
fi

ADMIN_PASS_FILE="${FIM_REDIS_ADMIN_PASSWORD_FILE:-/etc/hfim/redis.pass}"
USER_PASS_FILE="/etc/hfim/${STUDENT}.redis"
PY="${FIM_PYTHON:-/opt/hfim/.venv/bin/python3}"
REDIS_HOST="${FIM_REDIS_HOST:-127.0.0.1}"
REDIS_PORT="${FIM_REDIS_PORT:-6379}"
REDIS_CONTAINER="${FIM_REDIS_CONTAINER:-fim-redis}"

if [ ! -s "$ADMIN_PASS_FILE" ]; then
    echo "no redis admin password at $ADMIN_PASS_FILE; cannot manage ACL users" >&2
    # A removed student's credential file goes either way.
    [ "$DELETE" = "1" ] && rm -f "$USER_PASS_FILE"
    exit 3
fi
ADMIN_PASS="$(cat "$ADMIN_PASS_FILE")"

# redis-cli reading commands from stdin. $1 is the password to authenticate
# with, $2 an optional ACL username (not secret, so argv is fine).
_redis_cli() {
    local pass="$1" user="${2:-}"
    local userargs=()
    [ -n "$user" ] && userargs=(--user "$user")
    if command -v redis-cli >/dev/null 2>&1; then
        REDISCLI_AUTH="$pass" redis-cli --no-auth-warning \
            -h "$REDIS_HOST" -p "$REDIS_PORT" ${userargs[@]+"${userargs[@]}"}
    else
        REDISCLI_AUTH="$pass" docker exec -i -e REDISCLI_AUTH \
            "$REDIS_CONTAINER" redis-cli --no-auth-warning ${userargs[@]+"${userargs[@]}"}
    fi
}

# ACL SAVE only works when redis runs with an aclfile. Without one the user
# still exists, but only until redis restarts; say so loudly, because the
# fleet then loses its credentials at the next redis restart.
_save_acl() {
    local out
    out="$(printf 'ACL SAVE\n' | _redis_cli "$ADMIN_PASS" 2>&1 || true)"
    if [ "$(printf '%s\n' "$out" | head -n1)" != "OK" ]; then
        echo "WARNING: ACL SAVE failed ($out). The ACL change is live but will be" >&2
        echo "         lost when redis restarts; configure an aclfile (README.md)." >&2
    fi
}

if [ "$DELETE" = "1" ]; then
    LINE="$("$PY" -I -m hfim_server.redis_acl deluser "$STUDENT")"
    printf '%s\n' "$LINE" | _redis_cli "$ADMIN_PASS" >/dev/null 2>&1 || true
    _save_acl
    rm -f "$USER_PASS_FILE"
    echo "removed redis ACL user ${ACCOUNT} and ${USER_PASS_FILE}"
    exit 0
fi

if ! id "$ACCOUNT" >/dev/null 2>&1; then
    echo "no such account: $ACCOUNT" >&2
    exit 1
fi

install -d -m 755 /etc/hfim
CREATED=0
if [ ! -s "$USER_PASS_FILE" ]; then
    ( umask 077; head -c 48 /dev/urandom | base64 | tr -d '/+=\n' | head -c 40 \
        > "$USER_PASS_FILE" )
    CREATED=1
fi
# Re-applied on every run: a --recreate gives the account a new uid.
chown "${ACCOUNT}:${ACCOUNT}" "$USER_PASS_FILE"
chmod 600 "$USER_PASS_FILE"

_fail() {
    echo "redis ACL setup for ${ACCOUNT} failed: $1" >&2
    if [ "$CREATED" = "1" ]; then
        rm -f "$USER_PASS_FILE"
    fi
    exit 4
}

# The SETUSER line carries only the password's SHA-256, and goes through
# stdin, so neither the password nor its hash is ever in an argv.
LINE="$("$PY" -I -m hfim_server.redis_acl setuser "$STUDENT" "$USER_PASS_FILE")" \
    || _fail "could not build the ACL rules with $PY"
OUT="$(printf '%s\n' "$LINE" | _redis_cli "$ADMIN_PASS" 2>&1)" \
    || _fail "redis-cli failed: $OUT"
[ "$(printf '%s\n' "$OUT" | head -n1)" = "OK" ] || _fail "ACL SETUSER said: $OUT"

# Prove the new credentials work end to end before anything points at them.
PONG="$(printf 'PING\n' | _redis_cli "$(cat "$USER_PASS_FILE")" "$ACCOUNT" 2>&1 || true)"
[ "$(printf '%s\n' "$PONG" | head -n1)" = "PONG" ] \
    || _fail "PING as ${ACCOUNT} said: $PONG"

_save_acl
echo "redis ACL user ${ACCOUNT}: keys campaign_jobs:${STUDENT} results:${STUDENT}," \
     "password in ${USER_PASS_FILE}"
