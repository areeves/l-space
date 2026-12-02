"""Cursors for paged lists.

A cursor is the position after the last item of a page: the item's sort key, which for books is
``(title, public_id)``. It is URL-safe base64 of that as JSON. It is opaque to clients, and holds
nothing but values the caller was already given about their own books (never the internal id,
D5). It is not signed: a made-up cursor only chooses a place in the caller's own list.
"""

import base64
import binascii
import json

MAX_CURSOR_LENGTH = 4096


class BadCursor(ValueError):
    """The cursor is not one this API issued."""


def encode_cursor(title: str, public_id: str) -> str:
    raw = json.dumps([title, public_id], ensure_ascii=False, separators=(",", ":"))
    return base64.urlsafe_b64encode(raw.encode()).decode().rstrip("=")


def decode_cursor(cursor: str) -> tuple[str, str]:
    if len(cursor) > MAX_CURSOR_LENGTH:
        raise BadCursor("The cursor is too long")
    try:
        value = json.loads(base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)))
    except (binascii.Error, ValueError) as exc:  # includes bad UTF-8 and bad JSON
        raise BadCursor("The cursor is not valid") from exc
    if (
        not isinstance(value, list)
        or len(value) != 2
        or not all(isinstance(part, str) for part in value)
    ):
        raise BadCursor("The cursor is not valid")
    return value[0], value[1]
