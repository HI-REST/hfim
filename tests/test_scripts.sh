#!/usr/bin/env bash
# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT
# Basic integration tests for sync.sh and remote-test.sh scripts

set -uo pipefail  # Don't use -e, as we're testing failures

readonly SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
readonly PROJECT_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"

# Color codes
readonly COLOR_GREEN='\033[0;32m'
readonly COLOR_RED='\033[0;31m'
readonly COLOR_RESET='\033[0m'

# Test counters
TESTS_RUN=0
TESTS_PASSED=0
TESTS_FAILED=0

# Test helper functions
pass() {
    echo -e "${COLOR_GREEN}✓ $1${COLOR_RESET}"
    ((TESTS_PASSED++))
}

fail() {
    echo -e "${COLOR_RED}✗ $1${COLOR_RESET}"
    ((TESTS_FAILED++))
}

test_start() {
    ((TESTS_RUN++))
}

# Test sync.sh
test_sync_help() {
    test_start
    local output
    output=$("${PROJECT_ROOT}/sync.sh" --help 2>&1) || true
    if echo "$output" | grep -q "Usage"; then
        pass "sync.sh --help displays help"
    else
        fail "sync.sh --help failed"
    fi
}

test_sync_unknown_option() {
    test_start
    local output
    output=$("${PROJECT_ROOT}/sync.sh" --invalid-option 2>&1) || true
    if echo "$output" | grep -q "Unknown option"; then
        pass "sync.sh rejects unknown options"
    else
        fail "sync.sh should reject unknown options"
    fi
}

test_sync_executable() {
    test_start
    if [ -x "${PROJECT_ROOT}/sync.sh" ]; then
        pass "sync.sh is executable"
    else
        fail "sync.sh is not executable"
    fi
}

test_sync_bash_syntax() {
    test_start
    if bash -n "${PROJECT_ROOT}/sync.sh" 2>&1; then
        pass "sync.sh has valid bash syntax"
    else
        fail "sync.sh has bash syntax errors"
    fi
}

test_sync_has_shebang() {
    test_start
    if head -1 "${PROJECT_ROOT}/sync.sh" | grep -q "^#!/"; then
        pass "sync.sh has proper shebang"
    else
        fail "sync.sh missing shebang"
    fi
}

test_sync_has_set_flags() {
    test_start
    if grep -q "set -euo pipefail" "${PROJECT_ROOT}/sync.sh"; then
        pass "sync.sh uses set -euo pipefail"
    else
        fail "sync.sh missing set -euo pipefail"
    fi
}

# Test remote-test.sh
test_remote_help() {
    test_start
    local output
    output=$("${PROJECT_ROOT}/remote-test.sh" --help 2>&1) || true
    if echo "$output" | grep -q "Usage"; then
        pass "remote-test.sh --help displays help"
    else
        fail "remote-test.sh --help failed"
    fi
}

test_remote_no_args() {
    test_start
    local output
    output=$("${PROJECT_ROOT}/remote-test.sh" 2>&1) || true
    if echo "$output" | grep -q "Usage"; then
        pass "remote-test.sh with no args shows help"
    else
        fail "remote-test.sh with no args should show help"
    fi
}

test_remote_unknown_command() {
    test_start
    local output
    output=$("${PROJECT_ROOT}/remote-test.sh" invalid-command 2>&1) || true
    if echo "$output" | grep -q "Unknown command"; then
        pass "remote-test.sh rejects unknown commands"
    else
        fail "remote-test.sh should reject unknown commands"
    fi
}

test_remote_executable() {
    test_start
    if [ -x "${PROJECT_ROOT}/remote-test.sh" ]; then
        pass "remote-test.sh is executable"
    else
        fail "remote-test.sh is not executable"
    fi
}

test_remote_bash_syntax() {
    test_start
    if bash -n "${PROJECT_ROOT}/remote-test.sh" 2>&1; then
        pass "remote-test.sh has valid bash syntax"
    else
        fail "remote-test.sh has bash syntax errors"
    fi
}

test_remote_has_shebang() {
    test_start
    if head -1 "${PROJECT_ROOT}/remote-test.sh" | grep -q "^#!/"; then
        pass "remote-test.sh has proper shebang"
    else
        fail "remote-test.sh missing shebang"
    fi
}

test_remote_has_set_flags() {
    test_start
    if grep -q "set -euo pipefail" "${PROJECT_ROOT}/remote-test.sh"; then
        pass "remote-test.sh uses set -euo pipefail"
    else
        fail "remote-test.sh missing set -euo pipefail"
    fi
}

# Run all tests
main() {
    echo "Running script tests..."
    echo ""

    echo "=== Testing sync.sh ==="
    test_sync_executable
    test_sync_has_shebang
    test_sync_has_set_flags
    test_sync_bash_syntax
    test_sync_help
    test_sync_unknown_option

    echo ""
    echo "=== Testing remote-test.sh ==="
    test_remote_executable
    test_remote_has_shebang
    test_remote_has_set_flags
    test_remote_bash_syntax
    test_remote_help
    test_remote_no_args
    test_remote_unknown_command

    echo ""
    echo "================================"
    echo "Tests run: ${TESTS_RUN}"
    echo -e "${COLOR_GREEN}Passed: ${TESTS_PASSED}${COLOR_RESET}"
    if [ ${TESTS_FAILED} -gt 0 ]; then
        echo -e "${COLOR_RED}Failed: ${TESTS_FAILED}${COLOR_RESET}"
        exit 1
    else
        echo "All tests passed!"
        exit 0
    fi
}

main "$@"
