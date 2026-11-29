# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""The NVM endurance matrix reads hfim's results location, never the results
directory of a sibling checkout."""
from pathlib import Path

from fim.analysis import nvm_endurance_matrix as m


def test_results_dir_is_hfims_own(tmp_path, monkeypatch):
    # A results directory in a sibling checkout must not be picked up.
    (tmp_path / "sibling" / "results").mkdir(parents=True)
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("HFIM_RESULTS_DIR", raising=False)
    assert m._default_results_dir() == Path("results")
    monkeypatch.setenv("HFIM_RESULTS_DIR", str(tmp_path / "elsewhere"))
    assert m._default_results_dir() == tmp_path / "elsewhere"
