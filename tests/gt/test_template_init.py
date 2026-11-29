# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""`hfim init nezha-c906-gem5`.

The gem5 template pairs with hfim-template-nezha-c906-qemu: the same C906
and the same benchmarks, so a campaign compares the two backends. Its
short name is in the package index beside the QEMU one, named for its backend
as every template is. The organisation here is a directory of bare
repositories (HFIM_TEMPLATE_ORG), as tests/xt/test_template_rename.py
fakes GitHub.
"""

import subprocess

import pytest
import yaml

from fim.cli import _template_entries, _template_name, _template_url, main
from tests.test_cli import _git

NAME = "hfim-template-nezha-c906-gem5"
HFIM_YAML = {"template": NAME, "version": "0.1.0", "core": ">=1.15,<2",
             "description": "Nezha D1 C906 on gem5: MinorCPU, classic, Ruby and NVMain",
             "simulator": "hfim-sim-gem5@23.0.3", "sdk": "hfim-sdk>=1.5,<2",
             "board": "board.yaml"}


@pytest.fixture
def org(tmp_path, monkeypatch):
    """file://<org> holding the gem5 template, and only it."""
    for k, v in (("GIT_AUTHOR_NAME", "t"), ("GIT_AUTHOR_EMAIL", "t@t"),
                 ("GIT_COMMITTER_NAME", "t"), ("GIT_COMMITTER_EMAIL", "t@t")):
        monkeypatch.setenv(k, v)
    monkeypatch.setenv("HFIM_HOME", str(tmp_path / "hfim-home"))
    work = tmp_path / "work"
    (work / "campaigns").mkdir(parents=True)
    (work / "hfim.yaml").write_text(yaml.safe_dump(HFIM_YAML, sort_keys=False))
    (work / "board.yaml").write_text("cpu: {model: MinorCPU}\n")
    (work / "campaigns" / "register.yaml").write_text("simulator_backend: gem5\n")
    _git(tmp_path, "init", "-q", str(work))
    _git(work, "add", "-A")
    _git(work, "commit", "-qm", "the gem5 template")
    head = subprocess.run(["git", "-C", str(work), "rev-parse", "HEAD"],
                          capture_output=True, text=True).stdout.strip()
    org = tmp_path / "org"
    org.mkdir()
    subprocess.run(["git", "clone", "-q", "--bare", str(work), str(org / f"{NAME}.git")],
                   check=True)
    monkeypatch.setenv("HFIM_TEMPLATE_ORG", f"file://{org}")
    return org, head


def test_the_short_name_says_the_backend():
    assert _template_name("nezha-c906-gem5") == NAME
    assert _template_name("nezha-c906-qemu") == "hfim-template-nezha-c906-qemu"
    assert {"nezha-c906-gem5", "nezha-c906-qemu"} <= {e.name for e in _template_entries()}


def test_the_short_name_reaches_the_organisation(monkeypatch):
    monkeypatch.setenv("HFIM_TEMPLATE_ORG", "git@github.com:HI-REST")
    assert _template_url("nezha-c906-gem5") == f"git@github.com:HI-REST/{NAME}.git"


def test_init_clones_the_gem5_template(org, tmp_path, capsys):
    org_dir, head = org
    dest = tmp_path / "mine"
    assert main(["init", "nezha-c906-gem5", str(dest), "--no-install"]) == 0
    assert yaml.safe_load((dest / "hfim.yaml").read_text()) == HFIM_YAML
    assert (dest / "campaigns" / "register.yaml").is_file()
    record = yaml.safe_load((dest / ".hfim" / "template.yaml").read_text())
    assert record == {"template": NAME, "url": f"file://{org_dir}/{NAME}.git", "commit": head}
    out = capsys.readouterr().out
    assert out.splitlines()[-2:] == [f"  cd {dest}", "  hfim run campaigns/register.yaml"]
