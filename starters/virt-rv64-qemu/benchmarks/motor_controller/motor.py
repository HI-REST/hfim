# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""One deterministic first-order motor update per controller tick."""


def advance(speed, drive):
    """Return the next speed, on the same integer 0..100 scale as drive."""
    return (3 * speed + drive + 2) // 4
