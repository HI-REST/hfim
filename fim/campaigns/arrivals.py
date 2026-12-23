# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""Whether a campaign records the arrival columns of hfim 1.26.0.

`arrival_core` and `harts_at_pc` (which hart reached the breakpoint, and
every hart at it) and `inject_symbol` (the symbol a row's point was given
by) are written only by a campaign that opts into one of the features that
need them, so an existing campaign writes the injections.csv, report.tsv
and faultlist.json of hfim 1.25.x:

- `target_core: arriving` (the fault goes to the arriving hart);
- a design of several cores on RTL (hfim-sim-rtl 0.9.0, rocket4);
- a `faultlist_csv` whose rows name their point by `inject_symbol`.
"""
import csv
from typing import Any, Mapping


def reports_arrivals(config: Mapping[str, Any]) -> bool:
    from fim.campaigns.campaign_view import campaign_spec
    from fim.campaigns.fault_plan import fault_plan
    from fim.utils.board_view import board_settings
    board = board_settings(config or {})
    if board.target_core == "arriving":
        return True
    if campaign_spec(config or {}).backend == "rtl" and board.num_cores > 1:
        return True
    return csv_names_symbols(fault_plan(config or {}).faultlist_csv)


def csv_names_symbols(path: Any) -> bool:
    """Whether a faultlist CSV has an inject_symbol column."""
    if not path:
        return False
    try:
        with open(str(path), newline="") as fh:
            return "inject_symbol" in (next(csv.reader(fh), None) or [])
    except OSError:
        return False
