#!/bin/bash
# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT
# Build all benchmarks
# Usage: ./build_all.sh

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SIM_DIR="$(dirname "$SCRIPT_DIR")"
BENCHMARKS_DIR="$SIM_DIR/benchmarks"

echo "Building all benchmarks..."
echo ""

FAILED=0
for dir in "$BENCHMARKS_DIR"/*/; do
    BENCHMARK=$(basename "$dir")
    
    # Skip template
    if [ "$BENCHMARK" = "template" ]; then
        continue
    fi
    
    echo "=== Building $BENCHMARK ==="
    if "$SCRIPT_DIR/build.sh" "$BENCHMARK"; then
        echo "✓ $BENCHMARK built successfully"
    else
        echo "✗ $BENCHMARK failed"
        FAILED=$((FAILED + 1))
    fi
    echo ""
done

if [ $FAILED -eq 0 ]; then
    echo "All benchmarks built successfully!"
else
    echo "$FAILED benchmark(s) failed to build"
    exit 1
fi
