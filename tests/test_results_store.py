# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""Restructure step 5: the results store.

A campaign repository commits the small tier (injections.csv, faultlist,
metadata, provenance, report). The per-injection tree goes to a store
addressed by campaign id, so the manifest can point at it and a rerun can
ask whether it is already there.
"""

from __future__ import annotations

import tarfile
from pathlib import Path

import pytest

from fim.core.results_store import (
    ARCHIVE_SUFFIX, RESERVED_SCHEMES, FileStore, ResultsStoreError, SSHStore,
    open_store, split_tier, store_from_config,
)

CID = "fibonacci_riscv64_20260904_120000_123456"


@pytest.fixture
def campaign(tmp_path):
    """A campaign directory shaped like a real one: small tier at the root,
    bulk in per-injection directories."""
    d = tmp_path / "campaigns" / CID
    (d / "injection_0001").mkdir(parents=True)
    (d / "injections.csv").write_text("injection_id,outcome\n1,masked\n")
    (d / "metadata.json").write_text('{"seed": 7}')
    (d / "provenance.json").write_text('{"manifest_hash": "abc"}')
    (d / "injection_0001" / "gem5_stderr.log").write_text("x" * 4096)
    (d / "injection_0001" / "state_dump.json").write_text('{"variables": {}}')
    return d


def test_scheme_resolution():
    assert isinstance(open_store("file:///srv/archive"), FileStore)
    assert isinstance(open_store("ssh://user@host/srv/archive"), SSHStore)
    assert isinstance(open_store("/srv/archive"), FileStore)   # bare path is a file store


@pytest.mark.parametrize("scheme", RESERVED_SCHEMES)
def test_reserved_schemes_refuse_rather_than_pretend(scheme):
    with pytest.raises(ResultsStoreError, match="reserved but not implemented"):
        open_store(f"{scheme}://team/results")


def test_unknown_scheme_and_empty_uri():
    with pytest.raises(ResultsStoreError, match="unknown results store scheme"):
        open_store("carrier-pigeon://x")
    with pytest.raises(ResultsStoreError, match="no results store configured"):
        open_store("")


def test_file_store_round_trip(campaign, tmp_path):
    store = open_store(f"file://{tmp_path / 'archive'}")
    assert store.exists(CID) is False
    store.put(CID, str(campaign))
    assert store.exists(CID) is True
    assert store.url(CID).endswith(f"{CID}{ARCHIVE_SUFFIX}")

    restored = Path(store.get(CID, str(tmp_path / "restored")))
    assert (restored / "injections.csv").read_text() == "injection_id,outcome\n1,masked\n"
    assert (restored / "injection_0001" / "state_dump.json").is_file()
    assert len((restored / "injection_0001" / "gem5_stderr.log").read_text()) == 4096


def test_fetching_something_absent_says_so(tmp_path):
    store = open_store(f"file://{tmp_path / 'archive'}")
    with pytest.raises(ResultsStoreError, match="is not in"):
        store.get(CID, str(tmp_path / "out"))


def test_put_refuses_a_path_that_is_not_a_campaign(tmp_path):
    store = open_store(f"file://{tmp_path / 'archive'}")
    with pytest.raises(ResultsStoreError, match="not a campaign directory"):
        store.put(CID, str(tmp_path / "nowhere"))


def test_archive_cannot_escape_the_destination(tmp_path):
    """A tarball whose members climb out of the destination is refused."""
    archive_dir = tmp_path / "archive"
    archive_dir.mkdir()
    evil = tmp_path / "evil.txt"
    evil.write_text("pwned")
    with tarfile.open(archive_dir / f"{CID}{ARCHIVE_SUFFIX}", "w:gz") as tar:
        tar.add(evil, arcname="../escaped.txt")
    store = open_store(f"file://{archive_dir}")
    with pytest.raises(ResultsStoreError, match="escapes the destination"):
        store.get(CID, str(tmp_path / "out"))


def test_split_tier_separates_committable_from_bulk(campaign):
    small, bulk = split_tier(str(campaign))
    assert sorted(Path(p).name for p in small) == ["injections.csv", "metadata.json", "provenance.json"]
    assert [Path(p).name for p in bulk] == ["injection_0001"]


def test_store_from_config(tmp_path, monkeypatch):
    monkeypatch.delenv("HFIM_RESULTS_STORE", raising=False)
    assert store_from_config({}) is None
    assert isinstance(store_from_config({"results_store": f"file://{tmp_path}"}), FileStore)
    monkeypatch.setenv("HFIM_RESULTS_STORE", f"file://{tmp_path}")
    assert isinstance(store_from_config({}), FileStore)
    # A Neutral Setting, so the Operator Override wins.
    assert isinstance(store_from_config({"results_store": "ssh://h/p"}), FileStore)
    monkeypatch.delenv("HFIM_RESULTS_STORE")
    assert isinstance(store_from_config({"results_store": "ssh://h/p"}), SSHStore)


def test_ssh_store_needs_a_host():
    with pytest.raises(ResultsStoreError, match="needs a host"):
        SSHStore("ssh:///srv/archive").exists(CID)


def test_cli_results_round_trip(campaign, tmp_path, capsys):
    from fim.cli import main
    uri = f"file://{tmp_path / 'archive'}"
    assert main(["results", "--store", uri, "push", CID, str(campaign)]) == 0
    assert main(["results", "--store", uri, "url", CID]) == 0
    assert CID in capsys.readouterr().out
    assert main(["results", "--store", uri, "fetch", CID, str(tmp_path / "back")]) == 0
    assert (tmp_path / "back" / CID / "injections.csv").is_file()


def test_cli_url_of_an_absent_campaign_fails(tmp_path, capsys):
    from fim.cli import main
    assert main(["results", "--store", f"file://{tmp_path}", "url", CID]) == 1
    assert "is not in" in capsys.readouterr().err


def test_cli_without_a_store_says_how_to_set_one(tmp_path, capsys, monkeypatch):
    from fim.cli import main
    monkeypatch.delenv("HFIM_RESULTS_STORE", raising=False)
    assert main(["results", "push", CID, str(tmp_path)]) == 1
    assert "no results store" in capsys.readouterr().err
