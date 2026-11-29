# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""gem5 installable by its release tag.

`hfim sim install hfim-sim-gem5` installs the package from its release tag.
The dry run asks the package's remote, as the install does, and names the tag it would
install, or says there is none; an install without a tag is refused before
anything is cloned. The organisation is the install tests' fake one
(tests/install/conftest.py): bare repositories with release tags.
"""

import pytest

from fim.install import simulators
from tests.install.conftest import Org, run, sim_files


def test_the_dry_run_names_the_tag_it_would_install(machine, packages, capsys):
    rc, out, _ = run(capsys, "sim", "install", "hfim-sim-gem5", "--dry-run")
    commit = packages.tag_commit("hfim-sim-gem5", "v23.0.2")
    assert rc == 0
    assert out.strip() == (f"would install hfim-sim-gem5@23.0.2 from its release tag "
                           f"v23.0.2 ({commit[:7]})")
    assert not (machine.home / "simulators").exists()
    assert machine.docker_calls() == []


def test_the_dry_run_of_a_version_names_that_tag(machine, packages, capsys):
    rc, out, _ = run(capsys, "sim", "install", "hfim-sim-qemu@9.2.2", "--dry-run")
    commit = packages.tag_commit("hfim-sim-qemu", "v9.2.2")
    assert rc == 0
    assert f"hfim-sim-qemu@9.2.2 from its release tag v9.2.2 ({commit[:7]})" in out


def test_the_dry_run_of_a_version_without_its_tag_says_which_tags_there_are(machine, capsys):
    rc, out, _ = run(capsys, "sim", "install", "hfim-sim-gem5@23.0.3", "--dry-run")
    assert rc == 1
    assert out.strip() == "hfim-sim-gem5 has no release v23.0.3 (its tags: v23.0.2)."


@pytest.fixture
def untagged(machine, tmp_path, monkeypatch):
    """An organisation where hfim-sim-gem5 has commits and no release tag,
    as GitHub had it before v23.0.2."""
    org = Org(tmp_path / "untagged")
    org.commit("hfim-sim-gem5", sim_files("hfim-sim-gem5", "23.0.2", "gem5", "23.0.2"),
               "hfim-sim-gem5, no release yet")
    monkeypatch.setenv("HFIM_PACKAGE_ORG", org.url)
    return org


def test_the_dry_run_says_the_package_has_no_release_tag(untagged, capsys):
    rc, out, _ = run(capsys, "sim", "install", "hfim-sim-gem5", "--dry-run")
    assert rc == 1
    assert out.startswith("hfim-sim-gem5 has no release tag (v<version>) at ")
    assert "cannot be installed by name" in out and "would install" not in out


def test_an_install_without_a_tag_is_refused_before_anything_is_cloned(
        untagged, machine, monkeypatch, capsys):
    cloned = []
    monkeypatch.setattr(simulators, "clone_tag", lambda *a, **k: cloned.append(a))
    rc, out, _ = run(capsys, "sim", "install", "hfim-sim-gem5")
    assert rc == 1
    assert "hfim-sim-gem5 has no release tag (v<version>)" in out
    assert cloned == []
    assert not (machine.home / "simulators").exists()
    assert not machine.build_log.exists() and machine.docker_calls() == []
