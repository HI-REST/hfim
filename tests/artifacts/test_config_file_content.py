# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""A configuration file the Golden run reads (a memory model's config, a
gem5 script) enters the Golden Record by its content: editing it in place
asks for a new Golden, and the same file at another path does not."""
import pytest

from tests.artifacts.conftest import keys


FILES = ["dramsim3_ini", "nvmain_config", "golden_config", "inject_config",
         "mcpat_template", "mcpat_translator"]


@pytest.mark.parametrize("key", FILES)
def test_golden_follows_the_file_content(repo, svc, key):
    a = repo.write(f"configs/a/{key}.cfg", "tRCD = 14\n")
    repo.campaign("c", **{key: str(a)})
    before = keys(svc, repo)

    a.write_text("tRCD = 15\n")
    edited = keys(svc, repo)
    assert edited["golden"] != before["golden"]
    assert edited["build"] == before["build"]

    b = repo.write(f"configs/b/{key}.cfg", "tRCD = 15\n")
    repo.campaign("c", **{key: str(b)})
    moved = keys(svc, repo)
    assert moved["golden"] == edited["golden"]


def test_a_repository_config_file_travels_with_a_snapshot(repo, svc):
    f = repo.write("configs/nvmain.cfg", "tRCD = 14\n")
    repo.campaign("c", nvmain_config=str(f))
    assert f in svc.input_files(repo.request())


def test_a_config_file_outside_the_repository_is_fingerprinted_not_carried(
        repo, svc, tmp_path):
    f = tmp_path / "install" / "fim_golden.py"
    f.parent.mkdir()
    f.write_text("# v1\n")
    repo.campaign("c", golden_config=str(f))
    before = keys(svc, repo)["golden"]
    assert f not in svc.input_files(repo.request())
    f.write_text("# v2\n")
    assert keys(svc, repo)["golden"] != before
