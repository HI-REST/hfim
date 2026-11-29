#!/usr/bin/env bash
# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT
# Stub native install: writes the binaries into the prefix it is given.
set -euo pipefail
echo "install.sh HFIM_SIM_STUB=${HFIM_SIM_STUB}" >> "${STUB_LOG:-/dev/null}"
mkdir -p "$HFIM_SIM_STUB/bin" "$HFIM_SIM_STUB/lib"
printf '#!/bin/sh\n' > "$HFIM_SIM_STUB/bin/qemu-system-riscv64"
touch "$HFIM_SIM_STUB/lib/libicount_breakpoint.so"
