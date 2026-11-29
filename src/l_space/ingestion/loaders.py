"""Loader for the CSV export of the Audible Library Extractor (ALE) browser extension.

Only the columns l-space uses are read; the complete source row is kept in ``Book.raw``.
Reading the file with ``csv`` also handles the multi-line blurbs ALE exports.
"""

import csv
from collections.abc import Iterator
from datetime import date
from pathlib import Path
from typing import TextIO

from l_space.ingestion.normalize import (
    clean_text,
    parse_duration_minutes,
    parse_progress,
    parse_series,
    split_list,
    split_people,
)
from l_space.library.models import Book

# Blurbs and summaries are long publisher text, but 1 MB is far beyond any real field. The csv
# module keeps this limit process-wide (it cannot be set per reader), so it is set once, here.
MAX_FIELD_SIZE = 1_000_000
csv.field_size_limit(MAX_FIELD_SIZE)


class InvalidLibraryFile(ValueError):
    """The file is not a usable ALE export. The message is safe to show the person who sent it:
    it never contains a path or file contents."""


def _text(row: dict[str, str], key: str) -> str | None:
    return clean_text(row.get(key)) or None


def _float(row: dict[str, str], key: str) -> float | None:
    try:
        return float(row[key]) if row.get(key) else None
    except ValueError:
        return None


def _int(row: dict[str, str], key: str) -> int | None:
    value = _float(row, key)
    return int(value) if value is not None else None


def _date(row: dict[str, str], key: str) -> date | None:
    try:
        return date.fromisoformat(row[key]) if row.get(key) else None
    except ValueError:
        return None


def _flag(row: dict[str, str], key: str) -> bool:
    return clean_text(row.get(key)).lower() == "true"


def load_ale_csv(path: Path) -> Iterator[Book]:
    """Books from an export on disk (used by the CLI)."""
    with path.open(newline="", encoding="utf-8-sig") as fh:
        yield from read_ale_csv(fh)


def read_ale_books(stream: TextIO, *, max_rows: int | None = None) -> list[Book]:
    """Read a whole export and return its books, or raise ``InvalidLibraryFile``.

    Everything is read before anything is returned, so a bad file fails before the caller has
    touched a library. ``max_rows`` counts rows in the file, valid or not.
    """
    try:
        return list(read_ale_csv(stream, max_rows=max_rows))
    except UnicodeDecodeError as exc:
        raise InvalidLibraryFile("The file is not UTF-8 text") from exc
    except csv.Error as exc:
        raise InvalidLibraryFile("The file is not valid CSV (or a field is too large)") from exc


def read_ale_csv(stream: TextIO, *, max_rows: int | None = None) -> Iterator[Book]:
    reader = csv.DictReader(stream)
    header = set(reader.fieldnames or [])
    missing = ["ASIN"] * ("ASIN" not in header) + ["Title"] * (not {"Title", "Title Short"} & header)
    if missing:
        raise InvalidLibraryFile(
            "This is not an Audible Library Extractor CSV export (missing: " + ", ".join(missing) + ")"
        )
    for count, row in enumerate(reader, start=1):
        if max_rows is not None and count > max_rows:
            raise InvalidLibraryFile(f"The file has too many rows (the limit is {max_rows})")
        asin, title = _text(row, "ASIN"), _text(row, "Title Short") or _text(row, "Title")
        if not asin or not title:
            continue
        finished, minutes_left = parse_progress(row.get("Progress"))
        yield Book(
            source_id=asin,
            title=title,
            full_title=_text(row, "Title"),
            subtitle=_text(row, "Subtitle"),
            authors=split_people(row.get("Authors")),
            narrators=split_people(row.get("Narrators")),
            series=parse_series(row.get("Series")),
            tags=split_list(row.get("Tags")),
            parent_category=_text(row, "Parent Category"),
            child_category=_text(row, "Child Category"),
            duration_minutes=parse_duration_minutes(row.get("Length")),
            finished=finished,
            minutes_left=minutes_left,
            my_rating=_float(row, "My Rating"),
            community_rating=_float(row, "Rating"),
            rating_count=_int(row, "Ratings"),
            publisher=_text(row, "Publishers"),
            format=_text(row, "Format"),
            release_date=_date(row, "Release Date"),
            plus_catalog=_flag(row, "From Plus Catalog"),
            unavailable=_flag(row, "Unavailable"),
            raw=dict(row),
        )
