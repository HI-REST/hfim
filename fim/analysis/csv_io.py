# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""Readers of injections.csv.

Python's csv module rejects a field larger than 131072 bytes. An SDC
detail for a long array used to exceed that. New rows stay under
SDC_DETAILS_CSV_MAX; this limit is what still lets an already-written
long row be read instead of failing the campaign.

The limit is a single process-wide value of the csv module. HFIM treats
INJECTIONS_CSV_FIELD_LIMIT as a floor it raises for its own reads: every
reader of injections.csv calls ensure_injections_field_limit() right
before reading, which raises the limit to at least the floor and never
lowers it. Raising only is monotonic and idempotent, so overlapping reads
in several threads cannot lower each other's limit, and an interrupt has
nothing to leave half done. A lower limit written directly with
csv.field_size_limit() by another thread during a read is not supported.
"""

import csv
import sys

# 8 MiB stays under the platform C long, so field_size_limit does not
# raise OverflowError. A quicksort SDC detail was about 158 KB.
INJECTIONS_CSV_FIELD_LIMIT = 8 * 1024 * 1024


def ensure_injections_field_limit() -> None:
    """Raise the process csv field limit to at least
    INJECTIONS_CSV_FIELD_LIMIT. Never lowers it."""
    target = max(csv.field_size_limit(), INJECTIONS_CSV_FIELD_LIMIT)
    try:
        csv.field_size_limit(target)
    except OverflowError:
        # The platform C long is narrower than the request (Windows).
        csv.field_size_limit(min(target, 2 ** 31 - 1))
