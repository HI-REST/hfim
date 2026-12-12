# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""Readers of injections.csv.

Python's csv module rejects a field larger than 131072 bytes. An SDC
detail for a long array used to exceed that. New rows stay under
SDC_DETAILS_CSV_MAX; this limit is what still lets an already-written
long row be read instead of failing the campaign.
"""

import csv
import sys
import threading
from collections import Counter
from contextlib import contextmanager
from typing import Iterator, Optional

# 8 MiB stays under the platform C long, so field_size_limit does not
# raise OverflowError. A quicksort SDC detail was about 158 KB.
INJECTIONS_CSV_FIELD_LIMIT = 8 * 1024 * 1024


# csv.field_size_limit is one value for the whole process, shared by every
# thread. The scopes below coordinate on it: the first to open saves the
# caller's limit, every open scope registers the limit it needs, the
# process runs under the largest of them, and the last to close gives the
# caller's limit back. The lock covers only that bookkeeping, never the
# reads, so concurrent merges do not wait for each other.
_scope_lock = threading.Lock()
_scope_limits: Counter = Counter()
_caller_limit: Optional[int] = None


def _set_limit(limit: int) -> int:
    try:
        return csv.field_size_limit(limit)
    except OverflowError:
        return csv.field_size_limit(min(limit, sys.maxsize))


@contextmanager
def injections_field_limit(limit: Optional[int] = None) -> Iterator[None]:
    """Read injections.csv files under a raised csv field limit.

    Scopes may nest or overlap across threads. While any is open the limit
    is the largest one an open scope asked for, so one scope ending never
    lowers the limit under another that is still reading. When the last
    one ends, normally, by an exception or by KeyboardInterrupt, the limit
    is the one the caller had before the first scope opened.
    """
    global _caller_limit
    if limit is None:
        limit = INJECTIONS_CSV_FIELD_LIMIT
    with _scope_lock:
        if not _scope_limits:
            _caller_limit = csv.field_size_limit()
        _scope_limits[limit] += 1
        _set_limit(max(_scope_limits))
    try:
        yield
    finally:
        with _scope_lock:
            _scope_limits[limit] -= 1
            if not _scope_limits[limit]:
                del _scope_limits[limit]
            if _scope_limits:
                _set_limit(max(_scope_limits))
            else:
                _set_limit(_caller_limit)
                _caller_limit = None
