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
from contextlib import contextmanager
from typing import Iterator, Optional

# 8 MiB stays under the platform C long, so field_size_limit does not
# raise OverflowError. A quicksort SDC detail was about 158 KB.
INJECTIONS_CSV_FIELD_LIMIT = 8 * 1024 * 1024


@contextmanager
def injections_field_limit(limit: Optional[int] = None) -> Iterator[None]:
    """Read injections.csv files under a raised csv field limit.

    The limit is process-wide state of the csv module, so it is raised
    only for the reads inside the block and the caller's limit is given
    back when the block ends, normally or by an exception.
    """
    if limit is None:
        limit = INJECTIONS_CSV_FIELD_LIMIT
    try:
        previous = csv.field_size_limit(limit)
    except OverflowError:
        previous = csv.field_size_limit(min(limit, sys.maxsize))
    try:
        yield
    finally:
        csv.field_size_limit(previous)
