# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""Every template has a short name.

A short name is the repository name without hfim-template-, for every
template, not only those in the package index:
`hfim init polarfire-zephyr-hardware` clones
HI-REST/hfim-template-polarfire-zephyr-hardware.git, and a new template
needs no entry in hfim to be reached.
"""
import subprocess

import pytest
import yaml

from fim.cli import _template_name, _template_url, main
from tests.test_cli import _git

NAME = "hfim-template-polarfire-zephyr-hardware"
ORG = "git@github.com:HI-REST"


@pytest.fixture
def github(monkeypatch):
    monkeypatch.setenv("HFIM_TEMPLATE_ORG", ORG)


def test_a_short_name_not_in_any_list_reaches_its_repository(github):
    assert _template_url("polarfire-zephyr-hardware") == f"{ORG}/{NAME}.git"


def test_a_full_name_is_taken_as_it_is(github):
    assert _template_url(NAME) == f"{ORG}/{NAME}.git"


def test_a_url_or_a_local_checkout_is_not_renamed(github, tmp_path):
    url = "https://example.org/lab/my-template.git"
    assert _template_url(url) == url
    assert _template_name(str(tmp_path)) == str(tmp_path)
    assert _template_url(str(tmp_path)) == str(tmp_path)


def test_init_by_short_name_records_the_full_name(tmp_path, monkeypatch, capsys):
    for k, v in (("GIT_AUTHOR_NAME", "t"), ("GIT_AUTHOR_EMAIL", "t@t"),
                 ("GIT_COMMITTER_NAME", "t"), ("GIT_COMMITTER_EMAIL", "t@t")):
        monkeypatch.setenv(k, v)
    monkeypatch.setenv("HFIM_HOME", str(tmp_path / "hfim-home"))
    work = tmp_path / "work"
    work.mkdir()
    (work / "hfim.yaml").write_text(yaml.safe_dump(
        {"template": NAME, "version": "0.1.0", "core": ">=1.15,<2", "board": "board.yaml"}))
    _git(tmp_path, "init", "-q", str(work))
    _git(work, "add", "-A")
    _git(work, "commit", "-qm", "the hardware template")
    head = subprocess.run(["git", "-C", str(work), "rev-parse", "HEAD"],
                          capture_output=True, text=True).stdout.strip()
    org = tmp_path / "org"
    org.mkdir()
    subprocess.run(["git", "clone", "-q", "--bare", str(work), str(org / f"{NAME}.git")],
                   check=True)
    monkeypatch.setenv("HFIM_TEMPLATE_ORG", f"file://{org}")

    dest = tmp_path / "mine"
    assert main(["init", "polarfire-zephyr-hardware", str(dest), "--no-install"]) == 0
    record = yaml.safe_load((dest / ".hfim" / "template.yaml").read_text())
    assert record == {"template": NAME, "url": f"file://{org}/{NAME}.git", "commit": head}
    assert capsys.readouterr().out.splitlines()[-1] == f"  cd {dest}"
