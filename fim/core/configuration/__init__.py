# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""Configuration resolution.

One Key Schema (schema.py) declares every Setting a campaign (or a file it
includes, includes.py), a template's hfim.yaml or a board.yaml may state.
Every other key list in hfim is a projection of it.

This package imports only the standard library at module level, because the
loader (fim.utils.config) imports it while fim.core may still be
initialising.
"""
