"""A consistent copy of a SQLite database that is in use (``l-space backup``).

Copying the file while the app runs can capture it half-written; ``VACUUM INTO`` writes a
complete, self-consistent snapshot through SQLite itself, taking only a read lock. The copy is
written under a temporary name, checked, restricted to its owner (it holds password hashes and
session-token hashes) and only then given its final name, so a file at the final name is always
a good backup. Postgres is backed up with ``pg_dump`` instead (see docs/DEPLOYMENT.md).
"""

import os
import sqlite3
from dataclasses import dataclass
from pathlib import Path

from sqlalchemy import Engine


class BackupError(Exception):
    """The backup was not made; the message says why and nothing was left behind."""


@dataclass(frozen=True)
class BackupResult:
    path: Path
    size: int
    revision: str | None
    users: int
    books: int

    def summary(self) -> str:
        return (
            f"Backed up {self.users} account(s) and {self.books} book(s), schema revision "
            f"{self.revision or 'none'}, {self.size:,} bytes, to {self.path}"
        )


def backup_sqlite(engine: Engine, destination: Path) -> BackupResult:
    if engine.dialect.name != "sqlite":
        raise BackupError(
            f"This command backs up SQLite only; this database is {engine.dialect.name}. "
            "Use pg_dump (see docs/DEPLOYMENT.md)."
        )
    source = engine.url.database
    if source in (None, "", ":memory:") or not Path(source).is_file():
        raise BackupError(f"There is no database file to back up at {source or ':memory:'}")
    if destination.exists():
        raise BackupError(f"{destination} already exists; choose a new name (nothing was changed)")
    if not destination.parent.is_dir():
        raise BackupError(f"The folder {destination.parent} does not exist")

    partial = destination.with_name(destination.name + ".partial")
    if partial.exists():
        raise BackupError(f"{partial} is left over from an earlier attempt; delete it first")
    try:
        _snapshot(engine, partial)
        os.chmod(partial, 0o600)
        revision, users, books = _check(partial)
        size = partial.stat().st_size
        os.replace(partial, destination)
    except BackupError:
        partial.unlink(missing_ok=True)
        raise
    except (sqlite3.Error, OSError) as exc:
        partial.unlink(missing_ok=True)
        raise BackupError(f"The backup failed: {exc}") from exc
    return BackupResult(destination, size, revision, users, books)


def _snapshot(engine: Engine, partial: Path) -> None:
    connection = engine.raw_connection()  # outside a transaction: VACUUM cannot run inside one
    try:
        connection.driver_connection.execute("VACUUM INTO ?", (str(partial),))
    finally:
        connection.close()


def _check(path: Path) -> tuple[str | None, int, int]:
    """Open the copy read-only; it must pass SQLite's integrity check. Returns what it holds."""
    copy = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        (verdict,) = copy.execute("PRAGMA integrity_check").fetchone()
        if verdict != "ok":
            raise BackupError(f"The copy failed SQLite's integrity check ({verdict})")
        tables = {name for (name,) in copy.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        revision = None
        if "alembic_version" in tables:
            row = copy.execute("SELECT version_num FROM alembic_version").fetchone()
            revision = row[0] if row else None

        def count(table: str) -> int:  # the names are this function's literals, never input
            return copy.execute(f"SELECT count(*) FROM {table}").fetchone()[0] if table in tables else 0

        return revision, count("users"), count("books")
    finally:
        copy.close()
