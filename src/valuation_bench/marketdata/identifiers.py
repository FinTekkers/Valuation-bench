"""CUSIP and ISIN detection, so no security identifier reaches an extract file.

A value is identifier-shaped only when the whole string is one: 9 characters for a CUSIP (8 of
[0-9A-Z*@#] then a check digit), 12 for an ISIN (2 letters, 9 of [0-9A-Z], a check digit). Substrings
never count, so a URL holding an accession number or a note quoting a ticker does not match.
Extracts write every quantity with a decimal point ("7000.00"), which rules out a chance match.
"""
from __future__ import annotations

import re

_CUSIP = re.compile(r"[0-9A-Z*@#]{8}[0-9]")
_ISIN = re.compile(r"[A-Z]{2}[0-9A-Z]{9}[0-9]")
ID_KEYS = {"cusip", "isin"}


def _cusip_char(c: str) -> int:
    if c.isdigit():
        return int(c)
    if c.isalpha():
        return ord(c) - ord("A") + 10
    return {"*": 36, "@": 37, "#": 38}[c]


def is_cusip(s: str) -> bool:
    if not isinstance(s, str) or not _CUSIP.fullmatch(s):
        return False
    total = 0
    for i, c in enumerate(s[:8]):
        v = _cusip_char(c) * (2 if i % 2 else 1)
        total += v // 10 + v % 10
    return (10 - total % 10) % 10 == int(s[8])


def is_isin(s: str) -> bool:
    if not isinstance(s, str) or not _ISIN.fullmatch(s):
        return False
    digits = "".join(str(int(c, 36)) for c in s[:11])
    total = 0
    for i, c in enumerate(reversed(digits)):
        v = int(c) * (1 if i % 2 else 2)
        total += v // 10 + v % 10
    return (10 - total % 10) % 10 == int(s[11])


def find(obj, path: str = "$") -> list[str]:
    """Paths of every `cusip`/`isin` key (any letter case) and every CUSIP- or ISIN-valued string."""
    hits: list[str] = []
    if isinstance(obj, dict):
        for k, v in obj.items():
            if isinstance(k, str) and k.lower() in ID_KEYS:
                hits.append(f"{path}.{k}")
            hits += find(v, f"{path}.{k}")
    elif isinstance(obj, list):
        for i, v in enumerate(obj):
            hits += find(v, f"{path}[{i}]")
    elif isinstance(obj, str) and (is_cusip(obj) or is_isin(obj)):
        hits.append(f"{path}={obj}")
    return hits
