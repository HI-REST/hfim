#!/usr/bin/env bash
# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT
# Build the C3 benchmark and flash it (once per change). Needs ESP-IDF in
# ~/esp/esp-idf and no OpenOCD holding the board.
set -euo pipefail
cd "$(dirname "$0")/bench"
. "${IDF_PATH:-$HOME/esp/esp-idf}/export.sh" >/dev/null
idf.py build
idf.py -p "${PORT:-/dev/ttyACM0}" flash
