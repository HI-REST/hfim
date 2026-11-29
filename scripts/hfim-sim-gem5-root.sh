#!/usr/bin/env bash
# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT
# Print the hfim-sim-gem5 package checkout (source tree) or exit 2.
# Used by tests that assert on the injector's C++, which lives in
# HI-REST/hfim-sim-gem5.
#   order: $HFIM_SIM_GEM5, ~/.hfim/simulators/hfim-sim-gem5/<latest>, ../hfim-sim-gem5
#
# A caller may demand a minimum package version, either as $1 or via
# $FIM_REQUIRE_SIM_GEM5. A gate asserts on injector source, so the claim
# it defends is only meaningful against the simulator it was sealed
# against: finding an older checkout must refuse rather than quietly
# test different C++ and report green. Phases record the version they
# need in their STATUS as require_sim.
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
REQUIRE="${1:-${FIM_REQUIRE_SIM_GEM5:-}}"

_ver() { sed -n 's/^version:[[:space:]]*\([0-9][0-9.]*\).*/\1/p' "$1/manifest.yaml" 2>/dev/null | head -1; }

# An explicit export is an instruction, not a hint: if it names something
# that is not a package, say so rather than quietly testing a different
# checkout that happens to be lying around.
if [ -n "${HFIM_SIM_GEM5:-}" ] && { [ ! -f "$HFIM_SIM_GEM5/manifest.yaml" ] || [ ! -d "$HFIM_SIM_GEM5/integration" ]; }; then
    echo "HFIM_SIM_GEM5=$HFIM_SIM_GEM5 is not an hfim-sim-gem5 package (no manifest.yaml + integration/)" >&2
    exit 2
fi

for c in "${HFIM_SIM_GEM5:-}" "$(ls -d "${HFIM_HOME:-$HOME/.hfim}"/simulators/hfim-sim-gem5/*/ 2>/dev/null | sort -V | tail -1)" "$ROOT/../hfim-sim-gem5"; do
    [ -n "$c" ] && [ -f "$c/manifest.yaml" ] && [ -d "$c/integration" ] || continue
    if [ -n "$REQUIRE" ]; then
        have="$(_ver "$c")"
        if [ -z "$have" ]; then
            echo "hfim-sim-gem5 at $c has no readable version; this gate needs >= $REQUIRE" >&2
            exit 2
        fi
        # sort -V puts the smaller first; if that is not REQUIRE, have < REQUIRE.
        if [ "$have" != "$REQUIRE" ] && \
           [ "$(printf '%s\n%s\n' "$REQUIRE" "$have" | sort -V | head -1)" != "$REQUIRE" ]; then
            echo "hfim-sim-gem5 $have is older than the $REQUIRE this gate was sealed against ($c)" >&2
            echo "Its claim was verified against injector C++ this checkout does not have." >&2
            exit 2
        fi
    fi
    cd "$c" && pwd; exit 0
done
echo "hfim-sim-gem5 source not found: clone https://github.com/HI-REST/hfim-sim-gem5.git next to this checkout or set HFIM_SIM_GEM5" >&2
exit 2
