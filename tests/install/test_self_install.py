# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT
"""How the running hfim was installed decides how `hfim update` reinstalls
it, and whether `hfim doctor` warns that its command is not on PATH."""

import os
import sys

from fim.install import self_install as S


def test_each_install_kind_is_told_apart(tmp_path):
    pipx = tmp_path / "pipx" / "venvs" / "hfim-cli"
    pipx.mkdir(parents=True)
    (pipx / "pipx_metadata.json").write_text("{}")
    user_site = tmp_path / "home" / "lib" / "site-packages"
    module = user_site / "fim" / "__init__.py"
    module.parent.mkdir(parents=True)
    module.write_text("")
    scripts = tmp_path / "home" / "bin"

    assert S.classify(str(pipx), "/usr", str(module), None, None).method == S.PIPX
    assert S.classify("/venv", "/usr", "/venv/lib/fim/__init__.py", None, None).method == S.VENV
    user = S.classify("/usr", "/usr", str(module), str(user_site), str(scripts))
    assert user.method == S.USER and user.scripts == scripts
    assert S.classify("/usr", "/usr", "/usr/lib/python3/dist-packages/fim/__init__.py",
                      str(user_site), str(scripts)).method == S.SYSTEM


def test_on_path_compares_real_directories(tmp_path):
    d = tmp_path / "bin"
    d.mkdir()
    link = tmp_path / "link"
    link.symlink_to(d)
    assert S.on_path(d, os.pathsep.join(["/nowhere", str(link)]))
    assert not S.on_path(d, "/usr/bin" + os.pathsep + "/bin")


def test_path_hint_names_the_shell_file(monkeypatch, tmp_path):
    monkeypatch.setenv("SHELL", "/bin/zsh")
    assert S.path_hint(tmp_path).endswith(">> ~/.zshrc")
    monkeypatch.setenv("SHELL", "/bin/bash")
    hint = S.path_hint(tmp_path)
    assert hint.startswith(f"echo 'export PATH=\"{tmp_path}:$PATH\"'") and hint.endswith("~/.bashrc")
    monkeypatch.setenv("HOME", str(tmp_path))
    assert S.path_hint(tmp_path / "Library" / "Python" / "3.9" / "bin").startswith(
        "echo 'export PATH=\"$HOME/Library/Python/3.9/bin:$PATH\"'")
