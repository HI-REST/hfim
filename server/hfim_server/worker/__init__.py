# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""FIM worker package.

A long-running agent that pulls campaign jobs off a Redis Stream and runs
them through the run_campaign.py code path. This decouples submit
from execute: the gateway XADDs a job and returns instantly; the worker
drains the stream at its own pace.

A job is a whole campaign, or one injection of a campaign the expander
split up. Either way the worker shells out to the same runner the gateway
runs inline when no fleet is up.
"""
