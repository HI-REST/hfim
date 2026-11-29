#!/usr/bin/env bash
# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT
# Print the server source directory or exit 2.
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
for c in "${HFIM_SERVER:-}" "$ROOT/server"; do
    [ -n "$c" ] && [ -f "$c/manifest.yaml" ] && { cd "$c" && pwd; exit 0; }
done
echo "hfim-server not found: set HFIM_SERVER to the server source directory" >&2
exit 2
