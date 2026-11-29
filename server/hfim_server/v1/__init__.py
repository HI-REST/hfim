# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""Server API v1.

The request and response shapes are the ones the fake Gateway of the client
tests uses (tests/remote/fake_gateway.py of this repo):

    api.py      the endpoints, mounted on the Gateway app
    store.py    the blob store, Workspaces, Snapshots and Run Trees
    ledger.py   Submissions, campaigns, events and Jobs in the account Ledger
    jobs.py     what a worker does with a Preparation Job and an Injection
                Job of a Submission, and the Concurrency Cap
    identity.py the Server Identity of a request and the Core Identity

Every build, Golden and Checkpoint decision is the hfim core's: the Preparation
Job runs `hfim prepare --json` in the Run Tree and Injection Jobs pass the
Golden Record Key it printed (`--golden-key`). Nothing here hashes a source
tree or decides staleness on its own.
"""
