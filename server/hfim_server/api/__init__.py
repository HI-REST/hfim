# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""FIM server-side API gateway.

A FastAPI app on a Unix domain socket that sits between its clients
(the hfim client over an ssh tunnel, the Public Endpoint) and
fim/scripts/run_campaign.py.
"""
