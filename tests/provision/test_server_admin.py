# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""Only a host administrator may resolve or apply a shared server release."""

from argparse import Namespace
from types import SimpleNamespace

import pytest

from fim.provision import commands


@pytest.mark.parametrize("verb", ["install", "update"])
def test_member_denial_precedes_release_or_host_access(monkeypatch, verb):
    args = Namespace(server_command=verb, path=None, force=False, dry_run=False,
                     no_update=False, form=None)
    calls = []
    monkeypatch.setattr(commands.os, "geteuid", lambda: 1001)
    monkeypatch.setattr(commands.os.path, "isfile", lambda path: path == "/usr/bin/sudo")
    monkeypatch.setattr(commands.sys.stdin, "isatty", lambda: False)

    def deny(argv):
        calls.append(argv)
        return SimpleNamespace(returncode=1)

    monkeypatch.setattr(commands.subprocess, "run", deny)
    monkeypatch.setattr(commands, "_command_release", lambda *a: pytest.fail("opened feed"))
    monkeypatch.setattr(commands, "MachineLock", lambda *a: pytest.fail("opened lock"))
    assert commands.server_command(args) == 1
    assert calls == [["/usr/bin/sudo", "-n", "--", commands.sys.executable,
                      "-I", "-m", "fim.cli", "server", verb]]


def test_authorized_reexecution_preserves_checkout_and_form(monkeypatch, tmp_path):
    args = Namespace(server_command="install", path=str(tmp_path / "my package"), form="native",
                     force=False, dry_run=True, no_update=True)
    monkeypatch.setattr(commands.os.path, "isfile", lambda path: True)
    monkeypatch.setattr(commands.sys.stdin, "isatty", lambda: True)
    calls = []

    def authorize(argv):
        calls.append(argv)
        return SimpleNamespace(returncode=4)

    monkeypatch.setattr(commands.subprocess, "run", authorize)
    assert commands._sudo_server_command(args) == 4
    assert calls[0][-5:] == ["--native", "--no-update", "--dry-run", "--", args.path]
