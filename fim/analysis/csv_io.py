# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""Readers of injections.csv.

Python's csv module rejects a field larger than 131072 bytes. An SDC
detail for a long array used to exceed that. New rows stay under
SDC_DETAILS_CSV_MAX; this limit is what still lets an already-written
long row be read instead of failing the campaign.

The limit is a single process-wide value of the csv module. Every change
to it that can overlap another reader must go through
injections_field_limit(), which coordinates open scopes across threads.
A direct csv.field_size_limit() call from another thread is not
coordinated: it changes the limit under every open scope until the next
scope opens or closes.
"""

import csv
import operator
import signal
import sys
import threading
import weakref
from typing import Dict, Optional, Tuple

try:  # the C module under signal.py
    from _signal import SIGINT, getsignal as _getsignal, signal as _signal_handler
except ImportError:  # pragma: no cover - an interpreter without _signal
    from signal import SIGINT, getsignal as _getsignal, signal as _signal_handler

# 8 MiB stays under the platform C long, so field_size_limit does not
# raise OverflowError. A quicksort SDC detail was about 158 KB.
INJECTIONS_CSV_FIELD_LIMIT = 8 * 1024 * 1024


# The open scopes, by id of their _Scope: the limit each asked for and a
# weak reference to the scope. While any is open the process runs under
# the largest; when the last one closes, the limit the caller had before
# the first opened comes back. Every change happens under the lock (see
# _bookkeeping), and only bookkeeping does: the reads run outside it, so
# concurrent merges do not wait for each other.
_scope_lock = threading.RLock()
_open_scopes: Dict[int, Tuple[int, "weakref.ref"]] = {}
_caller_limit: Optional[int] = None


def _set_limit(limit: int) -> None:
    try:
        csv.field_size_limit(limit)
    except OverflowError:
        # The platform C long is narrower than sys.maxsize (Windows).
        csv.field_size_limit(2 ** 31 - 1)


def _bookkeeping(step, *args):
    """Run one registry step under the lock, with no KeyboardInterrupt
    able to land while the lock is held.

    A `with lock:` (or try/finally) is not proof against Ctrl-C: CPython
    can raise a pending KeyboardInterrupt after the block ends and before
    the lock's release runs, which leaves the lock held for good. Python
    raises KeyboardInterrupt only in the main thread, from the SIGINT
    handler, so there the step runs with a handler that records SIGINT
    instead; the original handler is put back once the lock is released
    and the registry is consistent, and a recorded SIGINT is delivered to
    it then. Other threads get no KeyboardInterrupt from a signal.
    """
    held_back = []
    previous = None
    if threading.current_thread() is threading.main_thread():
        # The C functions: one call each, with no Python code (signal.py's
        # enum wrappers) inside which a pending SIGINT could be raised.
        if _getsignal(SIGINT) is not None:  # None: a handler Python cannot restore
            previous = _signal_handler(
                SIGINT, lambda signum, frame: held_back.append(signum))
    try:
        with _scope_lock:
            return step(*args)
    finally:
        if previous is not None:
            _signal_handler(SIGINT, previous)
            if held_back:
                signal.raise_signal(SIGINT)


def _register(key: int, limit: int, ref) -> None:
    global _caller_limit
    if not _open_scopes:
        _caller_limit = csv.field_size_limit()
    _open_scopes[key] = (limit, ref)
    _set_limit(max(v for v, _ in _open_scopes.values()))


def _unregister(key: int) -> None:
    global _caller_limit
    if key in _open_scopes:
        rest = [v for k, (v, _) in _open_scopes.items() if k != key]
        _set_limit(max(rest) if rest else _caller_limit)
        del _open_scopes[key]
        if not _open_scopes:
            _caller_limit = None


def _open(scope: "_Scope") -> None:
    """Register one scope and run under the largest open request.

    If opening fails, a held-back Ctrl-C included, the registration is
    undone here. The weak reference covers what is left: a Ctrl-C after
    _open returned but before the with statement took hold of __exit__
    releases the scope when the scope object is freed. A normal release drops the reference first, so that fallback
    runs only for such a scope.
    """
    key = id(scope)
    ref = weakref.ref(scope, lambda _ref, key=key: _release(key))
    try:
        _bookkeeping(_register, key, scope._limit, ref)
    except BaseException:
        # A SIGINT held back during the registration is delivered as the
        # step ends: the block does not run, so the scope is not open.
        _release(key)
        raise


def _release(key: int) -> None:
    """Drop one scope and apply what the remaining ones need, or give the
    caller its limit back. Idempotent: releasing a scope that is not
    registered changes nothing. A KeyboardInterrupt raised here (before
    the SIGINT hold starts, or the held-back one delivered at its end) is
    raised again only after the scope is released."""
    interrupted = None
    while True:
        try:
            _bookkeeping(_unregister, key)
            break
        except KeyboardInterrupt as exc:
            interrupted = exc
    if interrupted is not None:
        raise interrupted


class _Scope:
    """One injections_field_limit() block."""

    __slots__ = ("_limit", "__weakref__")

    def __init__(self, limit: int) -> None:
        self._limit = limit

    def __enter__(self) -> None:
        _open(self)

    def __exit__(self, *exc_info) -> bool:
        _release(id(self))
        return False


def injections_field_limit(limit: Optional[int] = None) -> _Scope:
    """Read injections.csv files under a raised csv field limit.

    Use as `with injections_field_limit(): ...`. Scopes may nest or
    overlap across threads. While any is open the limit is the largest one
    an open scope asked for, so one scope ending never lowers the limit
    under another that is still reading. When the last one ends, normally,
    by an exception or by KeyboardInterrupt, the limit is the one the
    caller had before the first scope opened.

    The request is checked before anything shared changes: it must be a
    positive integer (an int or anything with __index__, an IntEnum for
    example). A value past the platform maximum reads as that maximum.
    """
    if limit is None:
        limit = INJECTIONS_CSV_FIELD_LIMIT
    limit = operator.index(limit)
    if limit <= 0:
        raise ValueError(f"csv field limit must be positive, got {limit}")
    return _Scope(min(int(limit), sys.maxsize))
