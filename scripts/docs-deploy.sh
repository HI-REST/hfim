#!/usr/bin/env bash
# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT
# Build the documentation site and publish it to the gh-pages branch.
#
# Deployment is manual; no GitHub Actions workflow runs it. In the
# repository settings, Pages must be set to "Deploy from a branch:
# gh-pages / root". `mkdocs gh-deploy --force` rewrites that branch with
# the freshly built site and pushes it to origin.
#
# Requirements: python3 -m pip install -r docs/requirements.txt
# Usage: scripts/docs-deploy.sh   (from any directory; MKDOCS overrides
# the mkdocs executable)
set -euo pipefail

cd "$(dirname "$0")/.."
MKDOCS="${MKDOCS:-mkdocs}"

"$MKDOCS" build --strict
"$MKDOCS" gh-deploy --force
