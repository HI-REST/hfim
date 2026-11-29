# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""Remote execution: `hfim run` on a Server.

The Local Machine stays the default. Without a Server selected, `hfim run`
reads `location.resolve()` and nothing else from this package, and opens
no connection. With one, the client sends a Snapshot of the Staleness
input set over Server API v1 through two ports, Transport and Credential, whose
adapters live in access/ and are chosen per Server Entry. Terms:
CONTEXT.md at the repository root.

Importing this package imports nothing else, so the local path stays
light.
"""
