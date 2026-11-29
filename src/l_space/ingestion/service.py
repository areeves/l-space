"""Importing a file into a library: the checks that sit between a file and the store."""

from typing import TextIO

from l_space.ingestion.loaders import InvalidLibraryFile, read_ale_books
from l_space.library.store import ImportResult, UserLibrary


class EmptyImport(InvalidLibraryFile):
    """The file holds no books. Importing it would delete the whole library, which is far more
    likely a wrong or truncated file than a wish, so it is refused unless explicitly allowed."""


def import_ale_file(
    library: UserLibrary,
    stream: TextIO,
    *,
    max_rows: int | None = None,
    allow_empty: bool = False,
) -> ImportResult:
    """Read, check and import an ALE export.

    The whole file is read and validated first, so any ``InvalidLibraryFile`` (including
    ``EmptyImport``) is raised before the library has been touched.
    """
    books = read_ale_books(stream, max_rows=max_rows)
    if not books and not allow_empty:
        raise EmptyImport("The file contains no books, so nothing was changed")
    return library.import_books(books)
