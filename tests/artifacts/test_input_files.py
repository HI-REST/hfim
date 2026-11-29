# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""input_files() on a PolarFire-shaped repository read through the real
adapters lists every Input file of the campaign and no Build output,
Golden or result."""


def test_polarfire_input_files(real):
    real.ready()
    faultlist = real.write("faultlists/replay.csv", "injection_id,instruction_count\n1,100\n")
    real.campaign(faultlist_csv=str(faultlist))
    real.write("results/run1/injections.csv", "x\n")
    files = {p.resolve() for p in real.svc().input_files(real.request())}
    r = real.root.resolve()
    expected = {
        r / "campaigns/c.yaml", r / "hfim.yaml", r / "board.yaml",
        r / "benchmarks/app/src/main.c", r / "campaigns/app/app.yaml",
        r / "benchmarks/common/fim.c",
        r / "tools/build_all.sh", r / "tools/Dockerfile.build",
        faultlist.resolve(),
    }
    assert expected <= files
    for f in files:
        rel = f.relative_to(r).parts
        assert rel[0] not in ("build", "golden", "results"), f
