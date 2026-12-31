"""Validate complete payloads before exposing them to a cache."""

from typing import Any


def complete(size: int, headers: Any) -> bool:
    if not size:
        return False
    length = headers.get("Content-Length")
    # requests transparently decompresses encoded bodies.
    if length is None or headers.get("Content-Encoding", "identity") != "identity":
        return True
    value = str(length).strip()
    return value.isascii() and value.isdecimal() and value.lstrip("0") == str(size)
