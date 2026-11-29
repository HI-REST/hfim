#!/usr/bin/env bash
# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT
# Keep the Docker gateway's socket directory writable after /run is recreated.
set -euo pipefail

action="${1:?expected check, ensure or remove}"
name="${2:?expected an account name}"
[[ "$name" =~ ^[a-zA-Z0-9_][a-zA-Z0-9_.-]*[$]?$ ]] || exit 2
account="fim-$name"
directory="/run/$account"
rule="/etc/tmpfiles.d/hfim-runtime-$name.conf"

case "$action" in
    remove) rm -f -- "$rule"; exit ;;
    check|ensure) ;;
    *) exit 2 ;;
esac

mode="${3:-0700}"
[[ "$mode" =~ ^0?[0-7]{3}$ ]] || exit 2
mode="$(printf '%04o' "$((8#$mode))")"
uid="$(id -u "$account")"
group="${4:-$(id -gn "$account")}"
gid="$(getent group "$group" | cut -d: -f3)"
[[ "$gid" =~ ^[0-9]+$ ]] || exit 2

# Never follow an unexpected link while fixing ownership as root.
if [[ -L "$directory" || -L "$rule" ]]; then
    echo "unexpected symbolic link at $directory or $rule" >&2
    exit 1
fi
contents="d $directory $mode $account $gid -"
if [[ -d "$directory" && -f "$rule" ]] &&
        [[ "$(stat -c '%a:%u:%g' "$directory")" = "${mode#0}:$uid:$gid" ]] &&
        cmp -s "$rule" <(printf '%s\n' "$contents"); then
    exit 0
fi
[[ "$action" = ensure ]] || exit 1

install -d -m "$mode" -o "$uid" -g "$gid" "$directory"
install -d -m 0755 /etc/tmpfiles.d
tmp="$(mktemp /etc/tmpfiles.d/.hfim-runtime.XXXXXXXX)"
trap 'rm -f -- "$tmp"' EXIT
printf '%s\n' "$contents" > "$tmp"
chmod 0644 "$tmp"
mv -T -- "$tmp" "$rule"
