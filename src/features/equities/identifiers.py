"""Pure validation helpers for exchange identifiers."""

from __future__ import annotations

import re


def is_valid_indian_isin(value: object) -> bool:
    if not isinstance(value, str):
        return False
    isin = value.strip().upper()
    if not re.fullmatch(r"IN[A-Z0-9]{9}[0-9]", isin):
        return False
    digits = "".join(str(int(char, 36)) if char.isalpha() else char for char in isin)
    total = sum(
        sum(divmod(int(char) * (2 if index % 2 else 1), 10))
        for index, char in enumerate(reversed(digits))
    )
    return total % 10 == 0
