#!/usr/bin/env bash
# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT
# Inside the rig image (run.sh starts it): copy the tree under test, install
# it, and run each named gate's live tests, golden and campaign, collecting
# their results into /out/<gate>/.
set -uo pipefail
GATES=("$@")

rsync -a --exclude .venv --exclude context-dumps --exclude reference --exclude .git --exclude build --exclude results \
    --exclude golden --exclude logs --exclude '__pycache__' --exclude .claude /src/ /home/rig/work/
cd /home/rig/work
python3 -m venv .venv
.venv/bin/pip install -q -e '.[dev]' || exit 1
make -s -C tests/hardware/rig/bench || exit 1
export HFIM_HOME=/home/rig/hfim-home
# The package repositories run.sh mounts belong to the host's user, not to
# rig; git refuses a repository another user owns unless it is trusted.
git config --global --add safe.directory '*'
# The probe packages the gates run through, from their release tags
# (HFIM_PACKAGE_ORG, as run.sh passed it).
for p in hfim-probe-openocd@0.12.0 hfim-probe-openocd-esp32@0.12.0-esp32-20260831; do
    .venv/bin/hfim probe install "$p" || exit 1
done
ESP_OCD=$HFIM_HOME/probes/hfim-probe-openocd-esp32/0.12.0-esp32-20260831/bin/openocd
# gdb-multiarch passes pytest's default 4 GiB address-space ceiling on a
# host with many cores, and aborts.
export HFIM_PYTEST_MEMORY_LIMIT_GB=16

host_txt() {
    spike --help 2>&1 | grep -m1 "^Spike RISC-V ISA Simulator"
    "$1" --version 2>&1 | head -1
    gdb-multiarch --version | head -1
    riscv64-unknown-elf-gcc --version | head -1
    . /etc/os-release
    echo "$PRETTY_NAME $(uname -m) $HOST_NAME, hfim rig container (tests/hardware/rig_container, $(date -u +%F))"
}

run_gate() {  # run_gate <gate> <test file> <campaign> <tree_hash.py> <openocd>
    local g="$1" test="$2" campaign="$3" hash="$4" ocd="$5" o="/out/$1"
    mkdir -p "$o"
    echo "=== $g: $test ==="
    echo "HFIM_PYTEST_MEMORY_LIMIT_GB=16 PATH=\$HOME/opt/spike/bin:\$PATH pytest $test -v; hfim run $campaign --local --no-build --allow-stale --workers 1 (the golden, then the campaign)" > "$o/command.txt"
    host_txt "$ocd" > "$o/host.txt"
    .venv/bin/python3 "$hash" > "$o/tree.sha256"
    .venv/bin/pytest "$test" -v -rs -p no:cacheprovider > "$o/pytest.txt" 2>&1
    local rc=$?
    tail -1 "$o/pytest.txt"
    rm -rf golden results
    # One hfim run measures the campaign's keyed Golden and runs it.
    # The rig ELF is built above by make, not by hfim: hfim traces it to no
    # source (it is not under benchmarks/), so it runs against it as it is
    # (--no-build --allow-stale) and says so in the provenance.
    # The live tests stop Spike when they end; the campaign needs the rig
    # up, as the ThinkPad's operator started it by hand.
    SPIKE="$(command -v spike)" tests/hardware/rig/spike-power-cycle.sh
    .venv/bin/hfim run "$campaign" --local --no-build --allow-stale --workers 1 > "$o/campaign.log" 2>&1 || rc=1
    pkill -f "[s]pike .*--rbb-port=9824"
    grep -iE "golden" "$o/campaign.log" > "$o/golden.log"
    tail -3 "$o/campaign.log"
    local trace; trace="$(find golden -name trace.json -newer "$o/command.txt" | head -1)"
    local run; run="$(ls -td results/*/ 2>/dev/null | head -1)"
    if [ -z "$trace" ] || [ -z "$run" ]; then echo "$g: no golden or no campaign directory"; return; fi
    cp "$trace" "$o/golden-trace.json"
    for f in injections.csv faultlist.json provenance.json results.txt; do
        [ -f "$run/$f" ] && cp "$run/$f" "$o/"
    done
    .venv/bin/python3 - "$run" "$o/injection-reports.json" <<'EOF'
import glob, json, os, sys
run, out = sys.argv[1:]
reports = [json.load(open(p)) for p in sorted(glob.glob(os.path.join(run, "injection_*", "injection_report.json")))]
json.dump(reports, open(out, "w"), indent=1)
EOF
    [ $rc = 0 ] && touch "$o/PASSED"
}

for g in "${GATES[@]}"; do
    case "$g" in
        hw2) run_gate hw2 tests/hardware_live/test_rig.py tests/hardware/rig/campaign.yaml \
                 phases/phase-HW.2-rig/tree_hash.py openocd ;;
        hw4) run_gate hw4 tests/hardware_live/test_rig_pc.py tests/hardware/rig/campaign_pc.yaml \
                 phases/phase-HW.2-rig/tree_hash.py openocd ;;
        hw6) run_gate hw6 tests/hardware_live/test_rig_per_hart.py tests/hardware/rig/campaign_per_hart.yaml \
                 phases/phase-HW.6-simultaneous-halts/tree_hash.py "$ESP_OCD" ;;
        c3host)
            # The ESP32-C3 station's host half on a clean machine: its probe
            # package installs and runs, and doctor checks its board.yaml.
            mkdir -p /out/c3host
            "$ESP_OCD" --version > /out/c3host/openocd.txt 2>&1
            .venv/bin/hfim doctor --board tests/hardware/esp32c3/board.yaml > /out/c3host/doctor.txt 2>&1
            echo "doctor exit $?" >> /out/c3host/doctor.txt
            host_txt "$ESP_OCD" > /out/c3host/host.txt
            grep -q "^Open On-Chip Debugger v0.12.0-esp32-20260831" /out/c3host/openocd.txt \
                && grep -q "^station: " /out/c3host/doctor.txt && touch /out/c3host/PASSED
            cat /out/c3host/doctor.txt ;;
        *) echo "unknown gate $g (hw2, hw4, hw6, c3host)"; exit 2 ;;
    esac
done
