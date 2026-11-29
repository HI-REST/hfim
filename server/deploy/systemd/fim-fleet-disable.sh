#!/usr/bin/env bash
# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT
# Tear down one student's FIM fleet. Run as root ON THE SERVER.
#
#   sudo deploy/systemd/fim-fleet-disable.sh <student> [--purge]
#
# Stops + disables the gateway and worker units. --purge also removes the
# generated env file. It NEVER touches the student's results/ledger under their
# home -- that is their data; delete it manually if you really mean to.
set -euo pipefail

STUDENT="${1:?usage: fim-fleet-disable.sh <student> [--purge]}"
PURGE=0
[ "${2:-}" = "--purge" ] && PURGE=1

if [ "$(id -u)" != "0" ]; then
    echo "must run as root" >&2
    exit 1
fi

systemctl disable --now "fim-worker@${STUDENT}.service" 2>/dev/null || true
systemctl disable --now "fim-gateway@${STUDENT}.service" 2>/dev/null || true

"$(dirname "$0")/fim-runtime-directory.sh" remove "$STUDENT"

if [ "$PURGE" = "1" ]; then
    rm -f "/etc/hfim/${STUDENT}.env"
    echo "removed /etc/hfim/${STUDENT}.env"
fi

echo "down for ${STUDENT} (results + ledger under their home left intact)"
