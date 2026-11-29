# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""`hfim template update` never costs uncommitted work.

Without .git the update would run with no review and no undo, so it needs
--force. With --allow-dirty it would mix with the user's uncommitted
edits, and the undo it suggests (git checkout) would throw those edits
away too, so --allow-dirty copies every file it changes before changing it.
"""
import shutil

from fim.cli import main
from tests.test_cli import _git, template_and_copy  # noqa: F401  (fixture)


def test_without_git_the_update_refuses(template_and_copy, capsys):
    _, dest = template_and_copy
    shutil.rmtree(dest / ".git")
    before = (dest / "campaigns" / "a.yaml").read_text()
    assert main(["template", "update"]) == 1
    assert "--force" in capsys.readouterr().out
    assert (dest / "campaigns" / "a.yaml").read_text() == before


def test_without_git_force_updates(template_and_copy):
    _, dest = template_and_copy
    shutil.rmtree(dest / ".git")
    main(["template", "update", "--force"])
    assert "num_injections: 20" in (dest / "campaigns" / "a.yaml").read_text()


def test_allow_dirty_keeps_a_copy_of_every_file_it_changes(template_and_copy, capsys):
    _, dest = template_and_copy
    mine = (dest / "README.md").read_text() + "an edit I have not committed\n"
    (dest / "README.md").write_text(mine)
    a_before = (dest / "campaigns" / "a.yaml").read_bytes()
    old_before = (dest / "old.txt").read_bytes()
    main(["template", "update", "--allow-dirty"])
    out = capsys.readouterr().out
    backups = list((dest / ".hfim" / "backup").iterdir())
    assert len(backups) == 1 and "cp .hfim/backup/" in out
    b = backups[0]
    # restoring the copy gives back the uncommitted edit, byte for byte
    assert (b / "README.md").read_text() == mine
    assert (b / "campaigns" / "a.yaml").read_bytes() == a_before
    assert (b / "old.txt").read_bytes() == old_before        # a file the update removed
    shutil.copy2(b / "README.md", dest / "README.md")
    assert (dest / "README.md").read_text() == mine


def test_a_clean_update_makes_no_backup(template_and_copy):
    _, dest = template_and_copy
    main(["template", "update"])
    assert not (dest / ".hfim" / "backup").exists()
