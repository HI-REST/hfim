# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""Provenance whose key means something.

Two runs of the same campaign, a day apart, in two directories on two
machines, against two builds of the same code (the tests/rb fixtures: the same
loaded image, different files). Their content_hash is equal; their
record_hash, their times and their paths are not.
"""
import json
import shutil
import sys
from pathlib import Path

import pytest

import fim.utils.provenance as provenance
from fim.analysis.consolidate import _write_fleet_provenance
from fim.core.artifacts import InputFingerprint, InputRecord
from fim.utils.provenance import (CampaignProvenance, _compute_content_hash,
                                  _compute_record_hash, content_view)

FIXTURES = Path(__file__).with_name("fixtures")
RISCV_A = FIXTURES / "checksum_riscv64_a.elf"
RISCV_B = FIXTURES / "checksum_riscv64_b.elf"

CONFIG = {
    "benchmark": "checksum", "seed": 42, "num_injections": 100,
    "fault_model": "single_bit_flip", "injection_mode": "icount",
    "target_types": ["register"], "target_registers": ["x1", "x5", "x10"],
    "bit_width": 64, "timeout": 30,
}


class _Clock:
    """Stands in for the time module provenance reads its timestamps from."""

    def __init__(self, stamp: str):
        self.stamp = stamp

    def gmtime(self):
        return None

    def strftime(self, fmt, t=None):
        return self.stamp


def workspace(root: Path, elf: Path) -> Path:
    """A campaign directory: the ELF, a Golden, the campaign file, results."""
    (root / "build").mkdir(parents=True)
    shutil.copyfile(elf, root / "build" / "checksum_riscv64.elf")
    golden = root / "golden" / "checksum"
    golden.mkdir(parents=True)
    (golden / "trace.json").write_text('{"total_instructions": 3356}')
    (golden / "expected_output.txt").write_text("checksum ok\n")
    (root / "campaigns").mkdir()
    (root / "campaigns" / "c.yaml").write_text("benchmark: checksum\nseed: 42\n")
    (root / "results").mkdir()
    return root


def artifacts(at: str, machine: str, faultlist: str) -> dict:
    """The Records a run was made from, as GoldenBinding.provenance()
    writes them: created_by and the Neutral entries say when and where."""
    build = InputRecord("build", (InputFingerprint("benchmark_source", "src/main.c",
                                                   "sha256:" + "1" * 64),),
                        created_by={"hfim_core": "1.14.0", "at": at})
    golden = InputRecord("golden", (InputFingerprint("measurement", "measurement_version", "2"),),
                         build.key, created_by={"hfim_core": "1.14.0", "at": at})
    campaign = InputRecord("campaign", (InputFingerprint("injection_plan", "seed", "42"),),
                           golden.key, created_by={"hfim_core": "1.14.0", "at": at},
                           neutral={"machine": machine, "output_dir": f"results/{machine}"})
    out = {"records": {}}
    for kind, rec in (("build", build), ("golden", golden), ("campaign", campaign)):
        out["records"][kind] = rec.to_dict()
        out[f"{kind}_key"] = rec.key
    out["golden_key"] = golden.key
    out["faultlist"] = {"source": faultlist, "build_key": build.key}
    return out


def run(monkeypatch, root: Path, *, when: str, campaign_id: str, host: str,
        python: str, qemu: str, dirty: bool, machine: dict, completed: int = 100,
        config: dict = None) -> dict:
    """One campaign run in `root`, as run_campaign does it."""
    monkeypatch.chdir(root)
    monkeypatch.setattr(provenance, "time", _Clock(when))
    monkeypatch.setattr(provenance.platform, "node", lambda: host)
    monkeypatch.setattr(sys, "executable", python)
    monkeypatch.setattr(provenance, "_git_info", lambda d: {"commit": "abc", "dirty": dirty})
    if machine:
        monkeypatch.setenv("HFIM_CAMPAIGN_MACHINE", json.dumps(machine))
    else:
        monkeypatch.delenv("HFIM_CAMPAIGN_MACHINE", raising=False)
    cfg = dict(config or CONFIG, qemu_path=f"{qemu}/bin/qemu-system-riscv64")
    prov = CampaignProvenance(campaign_id=campaign_id, config=cfg,
                              config_path=str(root / "campaigns" / "c.yaml"),
                              elf_path=str(root / "build" / "checksum_riscv64.elf"))
    prov.record_simulator({"simulator": "hfim-sim-qemu@9.2.3", "form": "native", "image": None,
                           "qemu_path": f"{qemu}/bin/qemu-system-riscv64",
                           "gdb_path": "gdb-multiarch",
                           "icount_plugin": f"{qemu}/lib/libicount_breakpoint.so"})
    prov.record_artifacts(artifacts(when, host, str(root / "results" / "faultlist.csv")))
    out = root / "results" / campaign_id
    out.mkdir(parents=True)
    (out / "injections.csv").write_text("injection_id,outcome\n1,masked\n")
    prov.finalize(results_csv_path=str(out / "injections.csv"), num_completed=completed)
    prov.save(str(out / "provenance.json"))
    return prov.manifest


@pytest.fixture
def two_runs(tmp_path, monkeypatch):
    laptop = workspace(tmp_path / "Users" / "me" / "campaigns", RISCV_A)
    server = workspace(tmp_path / "srv" / "fim" / "users" / "labowner" / "ws-7f3a", RISCV_B)
    first = run(monkeypatch, laptop, when="2026-10-21T09:00:00Z",
                campaign_id="checksum_20261021_090000", host="laptop",
                python="/Users/me/.venv/bin/python3", qemu="/opt/homebrew/hfim-sim-qemu",
                dirty=True, machine={})
    second = run(monkeypatch, server, when="2026-10-22T17:30:05Z",
                 campaign_id="checksum_20261022_173005", host="lab1",
                 python="/opt/hfim/.venv/bin/python3", qemu="/srv/hfim/sim/hfim-sim-qemu",
                 dirty=False, machine={"machine": "lab1", "submission_id": "s-1"})
    return laptop, server, first, second


def test_content_hash_is_the_same_at_another_time_and_place(two_runs):
    laptop, server, first, second = two_runs
    # Times, paths, host, campaign id and the exact ELF file all differ ...
    assert first["execution"]["started_at"] != second["execution"]["started_at"]
    assert first["campaign_id"] != second["campaign_id"]
    assert first["inputs"]["benchmark"]["elf_path"] != second["inputs"]["benchmark"]["elf_path"]
    assert first["inputs"]["benchmark"]["elf_sha256"] != second["inputs"]["benchmark"]["elf_sha256"]
    assert first["environment"] != second["environment"]
    # ... the program does not.
    assert (first["inputs"]["benchmark"]["elf_image_sha256"]
            == second["inputs"]["benchmark"]["elf_image_sha256"])
    assert first["integrity"]["content_hash"] == second["integrity"]["content_hash"]
    assert first["integrity"]["record_hash"] != second["integrity"]["record_hash"]
    assert "manifest_hash" not in first["integrity"]
    # What the key covers carries no time and no path of either run.
    text = json.dumps(content_view(second))
    for gone in ("2026-10-22", "checksum_20261022", str(server), "lab1", "/srv/hfim",
                 "/opt/hfim", "started_at", "elf_path"):
        assert gone not in text, gone


def test_content_hash_follows_what_decides_the_results(tmp_path, monkeypatch, two_runs):
    _, _, first, _ = two_runs
    kw = dict(when="2026-10-21T09:00:00Z", campaign_id="checksum_20261021_090000",
              host="laptop", python="/Users/me/.venv/bin/python3",
              qemu="/opt/homebrew/hfim-sim-qemu", dirty=True, machine={})
    # What the run produced is not part of the key: a different count under
    # the same key is the non-determinism the key exists to expose.
    same = run(monkeypatch, workspace(tmp_path / "again", RISCV_A), completed=97, **kw)
    assert same["integrity"]["content_hash"] == first["integrity"]["content_hash"]
    # Another seed, or another loaded byte, is another key.
    seed = run(monkeypatch, workspace(tmp_path / "seed", RISCV_A),
               config=dict(CONFIG, seed=43), **kw)
    assert seed["integrity"]["content_hash"] != first["integrity"]["content_hash"]
    root = workspace(tmp_path / "patched", RISCV_A)
    _flip_text_byte(root / "build" / "checksum_riscv64.elf")
    patched = run(monkeypatch, root, **kw)
    assert patched["integrity"]["content_hash"] != first["integrity"]["content_hash"]


def _flip_text_byte(elf: Path) -> None:
    from elftools.elf.elffile import ELFFile
    with open(elf, "rb") as fh:
        offset = ELFFile(fh).get_section_by_name(".text")["sh_offset"]
    data = bytearray(elf.read_bytes())
    data[offset] ^= 0x01
    elf.write_bytes(bytes(data))


def test_consolidate_compares_the_loaded_image(tmp_path, monkeypatch):
    """The workers of one fleet campaign, while the ELF is rebuilt under
    them: index 2 reads a rebuild of the same code, index 3 a changed one."""
    root = workspace(tmp_path / "ws", RISCV_A)
    elf = root / "build" / "checksum_riscv64.elf"
    kw = dict(when="2026-10-21T09:00:00Z", host="lab1", python="/opt/hfim/.venv/bin/python3",
              qemu="/srv/hfim/sim/hfim-sim-qemu", dirty=False, machine={})
    manifests = {1: run(monkeypatch, root, campaign_id="i1", **kw)}
    shutil.copyfile(RISCV_B, elf)
    manifests[2] = run(monkeypatch, root, campaign_id="i2", **kw)
    _flip_text_byte(elf)
    manifests[3] = run(monkeypatch, root, campaign_id="i3", **kw)
    files = [m["inputs"]["benchmark"]["elf_sha256"] for m in manifests.values()]
    assert len(set(files)) == 3, "three different files"
    out = tmp_path / "fleet"
    for i, m in manifests.items():
        d = out / "injections" / str(i)
        d.mkdir(parents=True)
        (d / "provenance.json").write_text(json.dumps(m))
    _write_fleet_provenance(str(out))
    fleet = json.loads((out / "provenance.json").read_text())["fleet"]
    # 1 and 2 ran one program from two files: consistent. 3 ran another.
    assert fleet["differing_indices"] == [3]


def test_verify_compares_the_loaded_image(two_runs):
    laptop, server, first, second = two_runs
    path = str(laptop / "results" / "checksum_20261021_090000" / "provenance.json")
    elf = laptop / "build" / "checksum_riscv64.elf"
    result = CampaignProvenance.verify(path)
    assert result["passed"], result
    names = {c["name"]: c for c in result["checks"]}
    assert names["content_hash"]["passed"] and names["manifest_integrity"]["passed"]
    assert "loaded image matches" in names["benchmark_elf"]["detail"]
    assert result["content_hash"] == first["integrity"]["content_hash"]

    # The other build of the same code: the program is the one that ran.
    shutil.copyfile(RISCV_B, elf)
    result = CampaignProvenance.verify(path)
    assert result["passed"], result
    assert any("same loaded image" in w for w in result["warnings"])
    # A changed loaded byte is another program.
    _flip_text_byte(elf)
    result = CampaignProvenance.verify(path)
    elf_check = next(c for c in result["checks"] if c["name"] == "benchmark_elf")
    assert not elf_check["passed"] and not result["passed"]

    # A tampered content_hash shows, although record_hash leaves it out.
    shutil.copyfile(RISCV_A, elf)
    data = json.loads(Path(path).read_text())
    data["integrity"]["content_hash"] = "0" * 64
    Path(path).write_text(json.dumps(data))
    result = CampaignProvenance.verify(path)
    assert not next(c for c in result["checks"] if c["name"] == "content_hash")["passed"]


def test_an_old_manifest_stays_readable(two_runs):
    """A manifest an older core wrote: manifest_hash, no content_hash,
    no record_hash, no elf_image_sha256. verify() checks what it has."""
    laptop, server, first, second = two_runs
    old = json.loads(json.dumps(first))
    del old["inputs"]["benchmark"]["elf_image_sha256"]
    old.pop("integrity")
    old["integrity"] = {"manifest_hash": _compute_record_hash(old)}
    path = laptop / "results" / "old-provenance.json"
    path.write_text(json.dumps(old))
    result = CampaignProvenance.verify(str(path))
    assert result["passed"], result
    names = {c["name"]: c for c in result["checks"]}
    assert names["manifest_integrity"]["detail"] == "manifest_hash matches"
    assert "content_hash" not in names
    assert "file matches" in names["benchmark_elf"]["detail"]
    assert any("predates the reproducibility key" in w for w in result["warnings"])
    assert result["record_hash"] == old["integrity"]["manifest_hash"]
    assert result["content_hash"] is None
    text = CampaignProvenance.format_verification(result)
    assert "Content hash: N/A" in text and old["integrity"]["manifest_hash"] in text
    # An old manifest's record hash is its manifest_hash; a key can still be
    # computed from what it holds.
    assert _compute_content_hash(old)


def test_the_docstring_names_content_hash_the_reproducibility_key():
    doc = provenance.__doc__
    assert "content_hash is the reproducibility key" in doc
    assert "manifest_hash field is the single reproducibility key" not in doc
    assert "record_hash covers the whole manifest" in doc
