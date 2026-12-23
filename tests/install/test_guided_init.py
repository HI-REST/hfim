# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""`hfim init` with no arguments, and the installs `init` and `run` make.

On a terminal, `hfim init` offers the index's templates in an arrow-key
picker, asks for the folder, copies, installs what the template pins, runs
doctor quietly and prints only the next commands. Without a terminal it
never asks. `hfim run` installs a missing pin first, one line each.
"""

import io
import os
import pty
import select
import subprocess
import sys
import time
from pathlib import Path

import pytest
import yaml

from fim.core.simulator_manifest import find_manifest
from fim.utils import picker
from fim.utils.picker import CANCEL, DOWN, ENTER, UP, frame, keys, render, step
from tests.install.conftest import run

ROOT = Path(__file__).resolve().parents[2]


# -- the picker, as pure functions --------------------------------------------

@pytest.mark.parametrize("data, expected", [
    (b"\x1b[A", [UP]), (b"\x1b[B", [DOWN]),
    (b"\x1bOA", [UP]), (b"\x1bOB", [DOWN]),          # application cursor mode
    (b"\r", [ENTER]), (b"\n", [ENTER]),
    (b"\x1b", [CANCEL]), (b"\x03", [CANCEL]), (b"\x04", [CANCEL]),
    (b"\x1b[B\x1b[B\x1b[A\r", [DOWN, DOWN, UP, ENTER]),
    (b"1", []), (b"x", []),                           # no numbers, no letters
    (b"\x1b[C\x1b[D", []),                            # left and right do nothing
    (b"\x1b[1;5A", [UP]),                             # a CSI with parameters
    (b"\x1b[", []),                                   # an unfinished sequence
])
def test_keys_decodes_what_a_terminal_sends(data, expected):
    assert keys(data) == expected


def test_step_moves_and_wraps():
    assert step(0, 3, DOWN) == 1
    assert step(2, 3, DOWN) == 0
    assert step(0, 3, UP) == 2
    assert step(1, 3, ENTER) == 1
    assert step(0, 0, DOWN) == 0


ITEMS = [("nezha-c906-qemu", "Nezha on QEMU"), ("polarfire-zephyr-qemu", "PolarFire on QEMU")]


def test_render_marks_the_highlighted_line_and_fits_the_width():
    lines = render("Pick one", ITEMS, 1, width=80, color=False)
    assert lines == ["Pick one",
                     "  nezha-c906-qemu        Nezha on QEMU",
                     "> polarfire-zephyr-qemu  PolarFire on QEMU"]
    colored = render("Pick one", ITEMS, 0, width=80)
    assert colored[1].startswith(picker.REVERSE) and colored[1].endswith(picker.RESET)
    assert picker.REVERSE not in colored[2]
    narrow = render("Pick one", ITEMS, 0, width=20, color=False)
    assert all(len(line) <= 19 for line in narrow)


def test_frame_redraws_over_the_lines_it_drew():
    assert frame(["a", "b"], 0) == "a\nb\n"
    assert frame(["a", "b"], 3) == "\x1b[3A\r\x1b[Ja\nb\n"
    assert frame([], 2) == "\x1b[2A\r\x1b[J"


class _Stream(io.StringIO):
    def __init__(self, tty):
        super().__init__()
        self._tty = tty

    def isatty(self):
        return self._tty


def test_interactive_needs_two_ttys_and_a_real_term():
    tty, pipe = _Stream(True), _Stream(False)
    assert picker.interactive(tty, tty, {"TERM": "xterm-256color"})
    assert not picker.interactive(pipe, tty, {"TERM": "xterm"})
    assert not picker.interactive(tty, pipe, {"TERM": "xterm"})
    assert not picker.interactive(tty, tty, {"TERM": "dumb"})
    assert not picker.interactive(tty, tty, {})


def test_ask_takes_the_default_on_enter_and_none_on_end_of_input():
    out = io.StringIO()
    assert picker.ask("Project folder", "x", io.StringIO("\n"), out) == "x"
    assert out.getvalue() == "Project folder [x]: "
    assert picker.ask("Project folder", "x", io.StringIO("mine\n"), io.StringIO()) == "mine"
    assert picker.ask("Project folder", "x", io.StringIO(""), io.StringIO()) is None


# -- hfim init ----------------------------------------------------------------

def _index_with_test_template(path: Path) -> str:
    """An index file whose templates include the test template, so the
    picker offers something the fake organisation holds."""
    from fim.install import index
    entries = [e.__dict__ for e in index.snapshot()]
    entries.insert(0, {"kind": "template", "name": "test",
                       "repo": "https://example.invalid/hfim-template-test",
                       "description": "The install tests' template", "tier": "official"})
    path.write_text(yaml.safe_dump({"schema": 1, "entries": entries}, sort_keys=False))
    return path.as_uri()


def _never(*a, **k):
    raise AssertionError("asked without a terminal")


def test_without_a_terminal_init_never_asks_and_needs_a_template(machine, capsys, monkeypatch):
    monkeypatch.setattr(picker, "choose", _never)
    monkeypatch.setattr(picker, "ask", _never)
    rc, out, err = run(capsys, "init")
    assert rc == 2
    assert "hfim init <template> [<folder>]" in err
    assert "nezha-c906-qemu" in err and "polarfire-zephyr-hardware" in err
    assert list(machine.work.iterdir()) == []


def test_term_dumb_on_a_tty_never_asks(machine, capsys, monkeypatch):
    monkeypatch.setattr(picker, "choose", _never)
    monkeypatch.setattr(picker, "ask", _never)
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True, raising=False)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True, raising=False)
    monkeypatch.setenv("TERM", "dumb")
    machine.template()
    rc, out, _ = run(capsys, "init", "test", "--no-install")
    assert rc == 0 and (machine.work / "test" / "hfim.yaml").is_file()


def test_on_a_terminal_init_picks_asks_and_does_the_rest(machine, capsys, monkeypatch, tmp_path):
    monkeypatch.setenv("HFIM_INDEX_URL", _index_with_test_template(tmp_path / "index.yaml"))
    monkeypatch.setattr(picker, "interactive", lambda *a, **k: True)
    offered = {}

    def choose(title, items, **kw):
        offered["items"] = items
        return 0

    def ask(prompt, default, **kw):
        offered["default"] = (prompt, default)
        return default

    monkeypatch.setattr(picker, "choose", choose)
    monkeypatch.setattr(picker, "ask", ask)
    machine.template()
    rc, out, err = run(capsys, "init")
    assert rc == 0, out + err
    assert offered["items"][0] == ("test", "The install tests' template")
    assert ("nezha-c906-qemu", "Allwinner Nezha C906 (RV64) on XuanTie QEMU") in offered["items"]
    assert offered["default"] == ("Project folder", "test")
    assert find_manifest("hfim-sim-qemu-xuantie", "9.0.0").is_file()
    assert out.splitlines()[-3:] == ["Next:", "  cd test", "  hfim run campaigns/c.yaml"]


def test_cancelling_the_picker_makes_nothing(machine, capsys, monkeypatch):
    monkeypatch.setattr(picker, "interactive", lambda *a, **k: True)
    monkeypatch.setattr(picker, "choose", lambda *a, **k: None)
    rc, out, _ = run(capsys, "init")
    assert rc == 1 and "Cancelled" in out
    assert list(machine.work.iterdir()) == []


def test_yes_asks_nothing_on_a_terminal(machine, capsys, monkeypatch):
    monkeypatch.setattr(picker, "interactive", lambda *a, **k: True)
    monkeypatch.setattr(picker, "choose", _never)
    monkeypatch.setattr(picker, "ask", _never)
    machine.template()
    rc, out, _ = run(capsys, "init", "test", "--yes", "--no-install")
    assert rc == 0 and (machine.work / "test" / "hfim.yaml").is_file()


def test_a_failed_install_says_why_and_names_setup(machine, capsys, monkeypatch):
    machine.template(simulator="hfim-sim-qemu-xuantie@8.0.0")    # no such release
    rc, out, _ = run(capsys, "init", "test", "mine")
    assert rc == 1
    assert "installing simulator qemu-xuantie@8.0.0 ... failed" in out
    assert "`hfim setup` tries again" in out
    assert out.splitlines()[-3:] == ["  cd mine", "  hfim setup", "  hfim run campaigns/c.yaml"]
    assert (machine.work / "mine" / "hfim.yaml").is_file()      # the copy stays


def _read_until(fd, marker: bytes, timeout: float = 60.0) -> bytes:
    data = b""
    end = time.time() + timeout
    while marker not in data and time.time() < end:
        ready, _, _ = select.select([fd], [], [], 0.5)
        if ready:
            try:
                chunk = os.read(fd, 4096)
            except OSError:
                break
            if not chunk:
                break
            data += chunk
    return data


def test_the_picker_on_a_real_terminal(machine, tmp_path, monkeypatch):
    """`hfim init` in a pseudo-terminal, driven by the keys a person
    presses: Down, Up, Down to the second template, Enter, Enter for the
    default folder. The transcript is written beside the test's files."""
    machine.template()
    url = _index_with_test_template(tmp_path / "index.yaml")
    # The fake organisation holds only hfim-template-test; the second entry
    # of the picker is made to be it as well.
    data = yaml.safe_load((tmp_path / "index.yaml").read_text())
    data["entries"].insert(1, {**data["entries"][0], "name": "hfim-template-test",
                               "description": "The same template by its full name"})
    (tmp_path / "index.yaml").write_text(yaml.safe_dump(data, sort_keys=False))
    env = {**os.environ, "HFIM_INDEX_URL": url, "TERM": "xterm-256color",
           "PYTHONPATH": str(ROOT), "COLUMNS": "80", "LINES": "30"}
    main, sub = pty.openpty()
    proc = subprocess.Popen([sys.executable, "-m", "fim.cli", "init"], cwd=machine.work,
                            stdin=sub, stdout=sub, stderr=sub, env=env, close_fds=True)
    os.close(sub)
    try:
        # The header and the list can come in separate reads on a loaded
        # host: wait for an entry of the list, not for the header.
        shown = _read_until(main, b"nezha-c906-qemu")
        assert b"Esc to cancel" in shown and b"nezha-c906-qemu" in shown
        os.write(main, b"\x1b[B")
        time.sleep(0.2)
        os.write(main, b"\x1b[A")
        time.sleep(0.2)
        os.write(main, b"\x1b[B")
        time.sleep(0.2)
        os.write(main, b"\r")
        shown += _read_until(main, b"Project folder")
        os.write(main, b"\r")
        shown += _read_until(main, b"hfim run campaigns/c.yaml", timeout=120)
        assert proc.wait(timeout=60) == 0
    finally:
        if proc.poll() is None:
            proc.kill()
        os.close(main)
    text = shown.decode(errors="replace")
    (tmp_path / "transcript.txt").write_text(text)
    assert "Template: hfim-template-test" in text
    assert "Project folder [test]: " in text
    assert "installing simulator qemu-xuantie@9.0.0 ... done" in text
    assert "  cd test" in text
    assert (machine.work / "test" / ".hfim" / "template.yaml").is_file()
    assert find_manifest("hfim-sim-qemu-xuantie", "9.0.0").is_file()


# -- hfim run installs what is missing ----------------------------------------

def _stub_run(monkeypatch):
    import fim.cli
    monkeypatch.setattr(fim.cli, "_resolve_for_run", lambda *a: None)
    monkeypatch.setattr(fim.cli, "_prepare_campaign", lambda *a, **k: 0)
    monkeypatch.setattr("fim.scripts.run_campaign.main", lambda: 0)
    monkeypatch.setattr("sys.argv", list(sys.argv))


def test_run_installs_a_missing_pin_first_one_line_each(machine, capsys, monkeypatch):
    repo = machine.repository()
    os.chdir(repo)
    _stub_run(monkeypatch)
    rc, out, _ = run(capsys, "run", "campaigns/c.yaml")
    assert rc == 0, out
    assert [l for l in out.splitlines() if l.startswith("installing ")] == [
        "installing simulator qemu-xuantie@9.0.0 ... done",
        "installing sdk >=1.1,<2 ... done"]
    assert find_manifest("hfim-sim-qemu-xuantie", "9.0.0").is_file()
    # the next run has nothing to install
    rc, out, _ = run(capsys, "run", "campaigns/c.yaml")
    assert rc == 0 and "installing " not in out


def test_run_no_install_installs_nothing(machine, capsys, monkeypatch):
    repo = machine.repository()
    os.chdir(repo)
    _stub_run(monkeypatch)
    rc, out, _ = run(capsys, "run", "campaigns/c.yaml", "--no-install")
    assert "installing " not in out
    assert not (machine.home / "simulators").exists()


def test_run_stops_when_an_install_fails(machine, capsys, monkeypatch):
    repo = machine.repository(simulator="hfim-sim-qemu-xuantie@8.0.0")
    os.chdir(repo)
    _stub_run(monkeypatch)
    rc, out, _ = run(capsys, "run", "campaigns/c.yaml")
    assert rc == 1
    assert "installing simulator qemu-xuantie@8.0.0 ... failed" in out
    assert "hfim: not run: a package the template pins is not installed" in out


def test_run_on_a_server_host_installs_nothing(machine, capsys, monkeypatch):
    repo = machine.repository()
    os.chdir(repo)
    _stub_run(monkeypatch)
    machine.server_plan.parent.mkdir(parents=True)
    machine.server_plan.write_text("{}\n")
    run(capsys, "run", "campaigns/c.yaml")
    assert not (machine.home / "simulators").exists()
