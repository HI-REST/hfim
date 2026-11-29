#!/usr/bin/env bash
# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT
# Build the HFIM public release image.
#
# Run from the repo root (or anywhere - this script cds there itself).
# The build context is the repo root so the Dockerfile's COPY lines
# resolve; -f points at this Dockerfile specifically so unrelated repo
# clutter doesn't need to move.
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
TAG="${1:-hfim:release-local}"

echo "Building $TAG from $ROOT"
docker build -f "$ROOT/docker/release/Dockerfile" -t "$TAG" "$ROOT"
echo
echo "Built: $TAG"
echo "Try it:   docker run --rm $TAG"
echo "Inspect:  docker run --rm -it --entrypoint /bin/bash $TAG"
