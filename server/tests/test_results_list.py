# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""The results list of the TCP server names every outcome a campaign had."""

import json

from hfim_server.tcp import fim_server


def test_results_list_counts_the_target_specific_outcomes(tmp_path, monkeypatch):
    from fim.analysis.classifier import outcome_statistics
    counts = {"masked": 4, "sdc": 1, "latent_clean": 3, "latent_dirty": 2,
              "infrastructure_failure": 1}
    campaign = tmp_path / "camp"
    campaign.mkdir()
    (campaign / "metadata.json").write_text(json.dumps({
        "benchmark": "b",
        "statistics": outcome_statistics(o for o, n in counts.items() for _ in range(n))}))
    monkeypatch.setattr(fim_server, "RESULTS_DIR", tmp_path)

    (entry,) = fim_server.list_results()
    assert entry["outcomes"] == counts
    assert sum(entry["outcomes"].values()) == entry["total"] == 11
