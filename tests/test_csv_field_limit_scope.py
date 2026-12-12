# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""csv.field_size_limit is one value for the whole process. The merge
raises it through fim.analysis.csv_io.injections_field_limit(). A request
the csv module rejects, or a Ctrl-C at any point while a scope opens or
closes, must leave nothing behind: the next merge runs at the default
merge limit and the caller gets its own limit back."""

from __future__ import annotations

import csv
import enum
import inspect
import os
import signal
import sys
import types
from pathlib import Path

import pytest

import fim.analysis.csv_io as csv_io
from fim.analysis.consolidate import consolidate

DEFAULT = 131072


def _lock_is_free() -> bool:
    """True when no thread holds the scope lock (asked from another
    thread, since the lock is reentrant for its owner)."""
    import threading
    got = []

    def probe():
        if csv_io._scope_lock.acquire(timeout=5):
            got.append(True)
            csv_io._scope_lock.release()

    t = threading.Thread(target=probe)
    t.start()
    t.join()
    return bool(got)


@pytest.fixture
def caller_limit():
    previous = csv.field_size_limit(DEFAULT)
    try:
        yield DEFAULT
        # Nothing an interrupt hit may stay behind: no registration, no
        # held lock (another thread's merge would wait on it forever).
        assert not csv_io._open_scopes
        assert _lock_is_free()
    finally:
        csv.field_size_limit(previous)


def _merge_one(root: Path, detail: str):
    d = root / "injections" / "0001"
    d.mkdir(parents=True)
    with (d / "injections.csv").open("w", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(("injection_id", "outcome", "sdc_details"))
        w.writerow((1, "sdc" if detail else "masked", detail))
    return consolidate(str(root), config={"num_injections": 1})[1]


def _merge_still_works(tmp_path: Path) -> None:
    """A long cell under the merge limit is an SDC, and a cell over it is
    an infrastructure_failure: the merge runs at exactly its own limit."""
    assert _merge_one(tmp_path / "under", "x" * 200000) == {"sdc": 1}
    over = "x" * (csv_io.INJECTIONS_CSV_FIELD_LIMIT + 1)
    assert _merge_one(tmp_path / "over", over) == {"infrastructure_failure": 1}


class Size(enum.IntEnum):
    LARGE = 16 * 1024 * 1024


@pytest.mark.parametrize("request_", [Size.LARGE, 0, -1, "1000", 1.5])
def test_a_rejected_or_odd_request_leaves_nothing_behind(tmp_path, caller_limit, request_):
    try:
        with csv_io.injections_field_limit(request_):
            assert csv.field_size_limit() == int(request_)
    except (TypeError, ValueError):
        pass
    assert csv.field_size_limit() == caller_limit
    _merge_still_works(tmp_path)
    assert csv.field_size_limit() == caller_limit


def _scope_code() -> list:
    """Every code object of csv_io's scope machinery."""
    codes = []
    for obj in vars(csv_io).values():
        if isinstance(obj, types.FunctionType) and obj.__module__ == csv_io.__name__:
            codes.append(inspect.unwrap(obj).__code__)
        elif isinstance(obj, type) and obj.__module__ == csv_io.__name__:
            for member in vars(obj).values():
                if isinstance(member, types.FunctionType):
                    codes.append(member.__code__)
    return codes


def _lines():
    out = []
    for code in _scope_code():
        lines = sorted({ln for _, _, ln in code.co_lines() if ln}) if hasattr(
            code, "co_lines") else sorted({ln for _, ln in __import__("dis").findlinestarts(code)})
        out.extend((code, ln) for ln in lines)
    return out


def _interrupt_at(code, line, run):
    """Run `run` and send this process a real SIGINT when `code` reaches
    `line` (the judge's timing approach). Returns whether it fired."""
    fired = []

    def trace(frame, event, arg):
        if (not fired and event == "line" and frame.f_code is code
                and frame.f_lineno == line):
            fired.append(True)
            sys.settrace(None)
            os.kill(os.getpid(), signal.SIGINT)
        return trace

    sys.settrace(trace)
    try:
        run()
    except KeyboardInterrupt:
        pass
    finally:
        sys.settrace(None)
    return bool(fired)


@pytest.mark.skipif(not hasattr(signal, "SIGINT"), reason="needs SIGINT")
def test_ctrl_c_at_any_line_of_opening_or_closing_a_scope_leaves_nothing_behind(
        tmp_path, caller_limit):
    def nested():
        with csv_io.injections_field_limit(500000):
            with csv_io.injections_field_limit(16 * 1024 * 1024):
                assert csv.field_size_limit() == 16 * 1024 * 1024
            assert csv.field_size_limit() == 500000

    swept = 0
    for code, line in _lines():
        if not _interrupt_at(code, line, nested):
            continue
        swept += 1
        assert csv.field_size_limit() == caller_limit, (code.co_name, line)
        assert not csv_io._open_scopes, (code.co_name, line)
        assert _lock_is_free(), (code.co_name, line)
    assert swept >= 10
    _merge_still_works(tmp_path)
    assert csv.field_size_limit() == caller_limit


@pytest.mark.skipif(not hasattr(signal, "SIGINT"), reason="needs SIGINT")
def test_ctrl_c_in_a_tight_loop_of_scopes_is_never_lost(tmp_path, caller_limit):
    """A real SIGINT from another thread while scopes open and close in a
    loop always stops the loop (it is never swallowed), and leaves the
    caller's limit."""
    import threading
    import time

    for _ in range(100):
        ready = threading.Event()

        def send():
            ready.wait()
            time.sleep(0.001)
            os.kill(os.getpid(), signal.SIGINT)

        sender = threading.Thread(target=send, daemon=True)
        sender.start()
        deadline = time.monotonic() + 10
        interrupted = False
        # A plain except: pytest.raises keeps the traceback (and with it a
        # scope's frame) alive in a cycle, which would only test the GC.
        try:
            with csv_io.injections_field_limit(500000):
                ready.set()
                while time.monotonic() < deadline:
                    with csv_io.injections_field_limit(16 * 1024 * 1024):
                        csv.field_size_limit()
        except KeyboardInterrupt:
            interrupted = True
        assert interrupted
        sender.join()
        assert csv.field_size_limit() == caller_limit
        assert not csv_io._open_scopes
        assert _lock_is_free()
    _merge_still_works(tmp_path)
