# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""Readers of injections.csv.

Python's csv module rejects a field larger than 131072 bytes. An SDC
detail for a long array used to exceed that, and the worker then failed
the whole campaign. New rows stay short; this limit is what still lets
an already-written long row be read, so its outcome is kept.
"""

import csv
import sys
from typing import Optional

# 8 MiB stays under the platform C long, so field_size_limit does not
# raise OverflowError. A quicksort SDC detail was about 158 KB.
INJECTIONS_CSV_FIELD_LIMIT = 8 * 1024 * 1024


def raise_injections_field_limit(limit: Optional[int] = None) -> int:
    """Raise the process-wide csv field limit. Returns the previous limit."""
    if limit is None:
        limit = INJECTIONS_CSV_FIELD_LIMIT
    try:
        return csv.field_size_limit(limit)
    except OverflowError:
        return csv.field_size_limit(min(limit, sys.maxsize))
