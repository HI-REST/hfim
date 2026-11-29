#!/bin/bash
# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT
# Create a new benchmark from template
# Usage: ./new_benchmark.sh <benchmark_name>

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SIM_DIR="$(dirname "$SCRIPT_DIR")"
BENCHMARKS_DIR="$SIM_DIR/benchmarks"
TEMPLATE_DIR="$BENCHMARKS_DIR/template"

if [ -z "$1" ]; then
    echo "Usage: $0 <benchmark_name>"
    exit 1
fi

NAME="$1"
TARGET_DIR="$BENCHMARKS_DIR/$NAME"

if [ -d "$TARGET_DIR" ]; then
    echo "Error: Benchmark '$NAME' already exists"
    exit 1
fi

echo "Creating benchmark: $NAME"

# Copy template
cp -r "$TEMPLATE_DIR" "$TARGET_DIR"

# Replace TEMPLATE_BENCHMARK with actual name
sed -i "s/TEMPLATE_BENCHMARK/$NAME/g" "$TARGET_DIR/main.c"
sed -i "s/TEMPLATE_BENCHMARK/$NAME/g" "$TARGET_DIR/README.md"

echo ""
echo "Benchmark created: $TARGET_DIR"
echo ""
echo "Next steps:"
echo "  1. Edit $TARGET_DIR/main.c with your benchmark code"
echo "  2. Build: hfim-sdk/build.sh benchmarks/$NAME"
echo "  3. Run:   ./fim/scripts/fim.sh golden $NAME"
