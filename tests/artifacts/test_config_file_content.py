# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""A configuration file the Golden run reads (a memory model's config, a
gem5 script) enters the Golden Record by its content: editing it in place
asks for a new Golden, and the same file at another path does not."""
import pytest

from tests.artifacts.conftest import keys


FILES = ["dramsim3_ini", "nvmain_config", "golden_config", "inject_config",
         "mcpat_template", "mcpat_translator"]
# A gem5 campaign: every one of these settings applies to gem5.
GEM5 = {"simulator_backend": "gem5"}
# The McPAT files are read only with mcpat on.
ENABLE = {"mcpat_template": {"mcpat": True}, "mcpat_translator": {"mcpat": True}}


@pytest.mark.parametrize("key", FILES)
def test_golden_follows_the_file_content(repo, svc, key):
    a = repo.write(f"configs/a/{key}.cfg", "tRCD = 14\n")
    repo.campaign("c", **GEM5, **ENABLE.get(key, {}), **{key: str(a)})
    before = keys(svc, repo)

    a.write_text("tRCD = 15\n")
    edited = keys(svc, repo)
    assert edited["golden"] != before["golden"]
    assert edited["build"] == before["build"]

    b = repo.write(f"configs/b/{key}.cfg", "tRCD = 15\n")
    repo.campaign("c", **GEM5, **ENABLE.get(key, {}), **{key: str(b)})
    moved = keys(svc, repo)
    assert moved["golden"] == edited["golden"]


def test_a_repository_config_file_travels_with_a_snapshot(repo, svc):
    f = repo.write("configs/nvmain.cfg", "tRCD = 14\n")
    repo.campaign("c", **GEM5, nvmain_config=str(f))
    assert f in svc.input_files(repo.request())


def test_a_config_file_outside_the_repository_is_fingerprinted_not_carried(
        repo, svc, tmp_path):
    f = tmp_path / "install" / "fim_golden.py"
    f.parent.mkdir()
    f.write_text("# v1\n")
    repo.campaign("c", **GEM5, golden_config=str(f))
    before = keys(svc, repo)["golden"]
    assert f not in svc.input_files(repo.request())
    f.write_text("# v2\n")
    assert keys(svc, repo)["golden"] != before


@pytest.mark.parametrize("key", ["mcpat_template", "mcpat_translator"])
def test_a_mcpat_file_with_mcpat_off_is_not_read(repo, svc, key):
    """With mcpat off the run reads no McPAT file: an edit keeps the Golden."""
    f = repo.write(f"configs/{key}.xml", "<first/>")
    repo.campaign("c", **GEM5, mcpat=False, **{key: str(f)})
    before = keys(svc, repo)["golden"]
    f.write_text("<second/>")
    assert keys(svc, repo)["golden"] == before


def test_an_nvmain_channel_file_is_an_input(repo, svc):
    """NVMain reads each CONFIG_CHANNEL<n> file the top configuration names:
    an edit to one asks for a new Golden, and the file travels with a
    Snapshot."""
    from pathlib import Path
    import fim
    src = Path(fim.__file__).parent / "configs" / "nvmain"
    for name in ("Hybrid_example.config", "Hybrid_DRAM_channel.config",
                 "Hybrid_NVM_channel.config"):
        repo.write("nvmain/" + name, (src / name).read_text())
    repo.campaign("c", **GEM5, mem_backend="nvmain",
                  nvmain_config="nvmain/Hybrid_example.config")
    channel = repo.root / "nvmain" / "Hybrid_DRAM_channel.config"
    before = keys(svc, repo)["golden"]
    assert channel in svc.input_files(repo.request())
    channel.write_text(channel.read_text().replace("tRCD 9", "tRCD 15", 1))
    assert keys(svc, repo)["golden"] != before


def test_a_native_gem5_package_golden_script_is_an_input(tmp_path, monkeypatch):
    """A native gem5 package runs its own golden script, whatever
    golden_config says: an edit to that script asks for a new Golden."""
    from pathlib import Path
    from fim.core.artifacts.adapters.simulator import PackageSimulator
    from fim.core.artifacts.hashing import ContentHasher
    from fim.core.gem5_launch import gem5_launch
    from fim.core.simulator_manifest import resolve_simulator
    from tests.artifacts.conftest import Repo, make_service
    from tests.test_simulator_manifest import MANIFEST
    pkg = tmp_path / "package"
    pkg.mkdir()
    manifest = pkg / "manifest.yaml"
    manifest.write_text(MANIFEST)
    monkeypatch.setenv("HFIM_SIM_GEM5", str(pkg))
    monkeypatch.setenv("HFIM_RUNTIME", "native")
    repo = Repo(tmp_path / "repo")
    repo.campaign("c", simulator_backend="gem5", simulator="hfim-sim-gem5@23.0.1",
                  simulator_manifest=str(manifest))
    svc = make_service(repo)
    lc = svc.loader.load(repo.request().campaign)
    script = Path(gem5_launch(lc.config, resolve_simulator(lc.config, "1.18.2")).golden_config)
    script.parent.mkdir(parents=True)
    script.write_text("# native golden v1\n")
    svc.simulator = PackageSimulator(ContentHasher(), "1.18.2")
    before = svc.record("golden", repo.request()).key
    script.write_text("# native golden v2\n")
    svc.simulator = PackageSimulator(ContentHasher(), "1.18.2")
    assert svc.record("golden", repo.request()).key != before
