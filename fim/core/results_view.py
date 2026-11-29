# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""The results View.

Where a campaign's results go and what is kept: the output directory, the
Golden directory a campaign without a binding falls back to, the results:
section (per-injection files, UART output, register dumps, observable state,
cleanup), the results store, and whether a failed injection stops the run.
The campaign, the runner, the injection file writer and the results store
read these fields and no key.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Any, Mapping, Optional

DEFAULT_OUTPUT_DIR = "results"


@dataclass(frozen=True)
class ResultsSpec:
    benchmark: Optional[str]
    output_dir: str
    golden_dir: Optional[str]           # as stated; see golden_dir_for
    save_per_injection: bool
    save_uart_output: bool
    save_register_dump: bool
    save_observable_state: bool
    cleanup_injections: bool
    results_store: Optional[str]
    continue_on_error: bool

    def golden_dir_for(self, bound: Optional[str] = None) -> str:
        """The Golden directory a run uses: its binding (a Run Fact), else
        the golden_dir Setting, else golden/<benchmark>."""
        return bound or self.golden_dir or os.path.join("golden", self.benchmark or "")

    def campaign_dir(self, campaign_id: str) -> str:
        return os.path.join(self.output_dir, campaign_id)


SAVE_SWITCHES = ("save_per_injection", "save_uart_output", "save_register_dump",
                 "save_observable_state")


def results_section(results: Mapping[str, Any]) -> ResultsSpec:
    """A ResultsSpec from a results: section alone (the injection file
    writer is handed one). Raises TypeError for a section that is not a
    mapping or a save switch that is not a boolean."""
    if not isinstance(results, dict):
        raise TypeError("Configuration must be a dictionary")
    for field in SAVE_SWITCHES:
        if field in results and not isinstance(results[field], bool):
            raise TypeError(
                f"Configuration field '{field}' must be boolean, got {type(results[field])}")
    return results_spec({"results": results})


def results_store_uri(config, template: Optional[Mapping[str, Any]] = None,
                      environ: Optional[Mapping[str, str]] = None) -> Optional[str]:
    """The results store: HFIM_RESULTS_STORE, else the campaign's
    results_store, else the template's. A Neutral Setting, so the Operator
    Override wins."""
    environ = os.environ if environ is None else environ
    return (environ.get("HFIM_RESULTS_STORE") or results_spec(config).results_store
            or (template or {}).get("results_store"))


def results_dir_default() -> str:
    """HFIM_RESULTS_DIR, else results: where `hfim report` and `hfim
    results list` look for campaigns, and where retention counts them."""
    return os.environ.get("HFIM_RESULTS_DIR", DEFAULT_OUTPUT_DIR)


def results_spec(config: Optional[Mapping[str, Any]]) -> ResultsSpec:
    config = config or {}
    g = config.get
    results = g("results") or {}
    r = results.get
    return ResultsSpec(
        benchmark=g("benchmark"),
        output_dir=g("output_dir") or DEFAULT_OUTPUT_DIR,
        golden_dir=g("golden_dir"),
        save_per_injection=r("save_per_injection", True),
        save_uart_output=r("save_uart_output", True),
        save_register_dump=r("save_register_dump", False),
        save_observable_state=r("save_observable_state", True),
        cleanup_injections=r("cleanup_injections", False),
        results_store=g("results_store"),
        continue_on_error=bool(g("continue_on_error", True)),
    )
