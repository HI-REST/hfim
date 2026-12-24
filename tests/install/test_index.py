# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""The package index: fetched for listings, the built-in copy otherwise.

hfim reads https://raw.githubusercontent.com/HI-REST/hfim-index/main/index.yaml
for `hfim init` with no template and `hfim sim install` / `hfim probe
install` with no name, and falls back to the copy in the package, without a
word, when that fails. The copy is the hfim-index repository's entries.
"""

import os
import urllib.error
import urllib.request
from pathlib import Path

import pytest
import yaml

from fim.install import index
from tests.install.conftest import run

ROOT = Path(__file__).resolve().parents[2]


def _write(path: Path, entries) -> str:
    path.write_text(yaml.safe_dump({"schema": 1, "entries": entries}, sort_keys=False))
    return path.as_uri()


EXTRA = {"kind": "simulator", "name": "spike", "repo": "https://github.com/acme/hfim-sim-spike",
         "description": "A simulator only the published index lists", "tier": "community"}


def test_the_built_in_copy_lists_every_official_entry():
    names = {(e.kind, e.name) for e in index.snapshot()}
    assert names == {
        ("template", "nezha-c906-qemu"), ("template", "nezha-c906-gem5"),
        ("template", "polarfire-zephyr-qemu"), ("template", "polarfire-zephyr-hardware"),
        ("simulator", "qemu"), ("simulator", "qemu-xuantie"), ("simulator", "gem5"),
        ("simulator", "ovp"), ("simulator", "rtl"), ("template", "picorv32-baremetal-rtl"),
        ("template", "c906-baremetal-rtl"), ("template", "polarfire-zephyr-rtl"),
        ("probe", "openocd"), ("probe", "openocd-esp32"),
        ("sdk", "sdk")}
    assert all(e.tier == "official" and e.repo.startswith("https://github.com/HI-REST/")
               for e in index.snapshot())
    assert index.descriptions("simulator")["hfim-sim-ovp"].startswith("HFIM's OVP driver")


def test_online_reads_the_published_index(monkeypatch, tmp_path):
    url = _write(tmp_path / "index.yaml", [e.__dict__ for e in index.snapshot()] + [EXTRA])
    monkeypatch.setenv("HFIM_INDEX_URL", url)
    assert "hfim-sim-spike" in index.descriptions("simulator", online=True)
    # offline callers never read it
    assert "hfim-sim-spike" not in index.descriptions("simulator")


def test_the_default_url_is_hfim_index_on_github(monkeypatch):
    monkeypatch.delenv("HFIM_INDEX_URL")
    asked = []

    def urlopen(url, timeout):
        asked.append((url, timeout))
        raise OSError("no network in tests")

    monkeypatch.setattr(urllib.request, "urlopen", urlopen)
    assert index.entries(online=True) == index.snapshot()
    assert asked == [("https://raw.githubusercontent.com/HI-REST/hfim-index/main/index.yaml",
                      index.TIMEOUT)]
    assert index.TIMEOUT <= 5


@pytest.mark.parametrize("failure", ["timeout", "404", "bad"])
def test_any_failure_falls_back_to_the_built_in_copy_silently(monkeypatch, capsys, failure):
    monkeypatch.setenv("HFIM_INDEX_URL", "https://example.invalid/index.yaml")
    error = {"timeout": OSError("timed out"),
             # the repository not published yet
             "404": urllib.error.HTTPError("u", 404, "Not Found", {}, None),
             "bad": ValueError("x")}[failure]

    def urlopen(url, timeout):
        raise error

    monkeypatch.setattr(urllib.request, "urlopen", urlopen)
    assert index.entries(online=True) == index.snapshot()
    out = capsys.readouterr()
    assert out.out == "" and out.err == ""


def test_a_file_that_is_not_an_index_falls_back(monkeypatch, tmp_path):
    bad = tmp_path / "page.html"
    bad.write_text("<html>a proxy's login page</html>")
    monkeypatch.setenv("HFIM_INDEX_URL", bad.as_uri())
    assert index.entries(online=True) == index.snapshot()


def test_off_never_reaches_the_network(monkeypatch):
    monkeypatch.setenv("HFIM_INDEX_URL", "off")
    monkeypatch.setattr(urllib.request, "urlopen",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError("fetched")))
    assert index.entries(online=True) == index.snapshot()


def test_sim_install_without_a_name_lists_the_published_index(machine, capsys, monkeypatch,
                                                              tmp_path):
    url = _write(tmp_path / "index.yaml", [e.__dict__ for e in index.snapshot()] + [EXTRA])
    monkeypatch.setenv("HFIM_INDEX_URL", url)
    rc, out, _ = run(capsys, "sim", "install")
    assert rc == 1
    assert "hfim-sim-spike" in out and "A simulator only the published index lists" in out
    assert "hfim-sim-ovp" in out


def test_probe_install_without_a_name_lists_the_index(machine, capsys):
    rc, out, _ = run(capsys, "probe", "install")
    assert rc == 2
    assert "hfim-probe-openocd " in out and "hfim-probe-openocd-esp32" in out


# -- the built-in copy is the hfim-index repository ----------------------------

def _index_checkout():
    for candidate in (os.environ.get("HFIM_INDEX_CHECKOUT"), ROOT.parent / "hfim-index"):
        if candidate and (Path(candidate) / "index.yaml").is_file():
            return Path(candidate)
    return None


def test_the_built_in_copy_equals_the_hfim_index_entries():
    """The copy in the package against the entry files of an hfim-index
    checkout (HFIM_INDEX_CHECKOUT, else ../hfim-index beside this
    repository); skipped where there is none."""
    checkout = _index_checkout()
    if checkout is None:
        pytest.skip("no hfim-index checkout (set HFIM_INDEX_CHECKOUT)")
    files = []
    for directory in ("templates", "simulators", "probes", "sdk"):
        for path in sorted((checkout / directory).glob("*.yaml")):
            files.append(index.Entry(**yaml.safe_load(path.read_text())))
    key = lambda e: (e.kind, e.name)
    assert sorted(index.snapshot(), key=key) == sorted(files, key=key)
    assert index.SNAPSHOT.read_text() == (checkout / "index.yaml").read_text()
