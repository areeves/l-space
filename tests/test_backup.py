"""``l-space backup``: a consistent, checked, private copy of a SQLite database in use."""

import os
import sqlite3
import stat
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine

from l_space import cli
from l_space.library import backup as backup_module
from l_space.library.backup import BackupError, backup_sqlite
from l_space.library.engine import create_db_engine

SAMPLE = Path(__file__).parent.parent / "data" / "sample" / "library.csv"


def run(monkeypatch, *argv):
    monkeypatch.setattr("sys.argv", ["l-space", *argv])
    cli.main()


@pytest.fixture
def library(tmp_path, monkeypatch):
    """A migrated database with the sample library imported through the CLI."""
    db = tmp_path / "live.db"
    monkeypatch.setenv("L_SPACE_DB_PATH", str(db))
    run(monkeypatch, "import", str(SAMPLE))
    return db


def rows(path, table):
    with sqlite3.connect(f"file:{path}?mode=ro", uri=True) as conn:
        return conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0]


def test_the_cli_writes_a_private_complete_copy_and_reports_it(library, tmp_path, monkeypatch, capsys):
    target = tmp_path / "backup.db"
    capsys.readouterr()
    run(monkeypatch, "backup", str(target))
    out = capsys.readouterr().out
    assert "Backed up 1 account(s) and 12 book(s), schema revision 0006" in out
    assert str(target) in out
    assert rows(target, "books") == 12
    assert stat.S_IMODE(os.stat(target).st_mode) == 0o600  # it holds password and token hashes
    assert not list(tmp_path.glob("*.partial"))
    assert rows(library, "books") == 12  # the live database is untouched


def test_the_copy_is_a_working_database(library, tmp_path, monkeypatch, capsys):
    target = tmp_path / "backup.db"
    run(monkeypatch, "backup", str(target))
    monkeypatch.setenv("L_SPACE_DB_PATH", str(target))  # "restore": point the app at the copy
    capsys.readouterr()
    run(monkeypatch, "narrators")
    assert capsys.readouterr().out.strip()  # the first account's narrators, read from the copy
    run(monkeypatch, "import", str(SAMPLE))  # and it migrates and imports like any database
    assert "0 added, 0 updated, 12 unchanged" in capsys.readouterr().out


def test_a_writer_in_the_middle_of_a_transaction_does_not_block_or_leak_into_the_copy(
    library, tmp_path
):
    writer = sqlite3.connect(library, isolation_level=None)
    writer.execute("BEGIN IMMEDIATE")
    writer.execute("DELETE FROM books")  # uncommitted
    try:
        result = backup_sqlite(create_db_engine(f"sqlite:///{library}"), tmp_path / "b.db")
    finally:
        writer.execute("ROLLBACK")
        writer.close()
    assert result.books == 12  # the committed state, not the half-finished one
    assert rows(tmp_path / "b.db", "books") == 12


def test_it_refuses_to_overwrite_and_leaves_the_existing_file_alone(library, tmp_path, monkeypatch):
    target = tmp_path / "taken.db"
    target.write_bytes(b"precious")
    with pytest.raises(SystemExit, match="already exists"):
        run(monkeypatch, "backup", str(target))
    assert target.read_bytes() == b"precious"


def test_it_refuses_a_missing_folder_and_a_leftover_partial(library, tmp_path):
    engine = create_db_engine(f"sqlite:///{library}")
    with pytest.raises(BackupError, match="does not exist"):
        backup_sqlite(engine, tmp_path / "nope" / "b.db")
    (tmp_path / "b.db.partial").write_bytes(b"x")
    with pytest.raises(BackupError, match="left over"):
        backup_sqlite(engine, tmp_path / "b.db")
    assert not (tmp_path / "b.db").exists()


def test_backing_up_a_database_that_does_not_exist_creates_nothing(tmp_path, monkeypatch):
    missing = tmp_path / "missing.db"
    monkeypatch.setenv("L_SPACE_DB_PATH", str(missing))
    with pytest.raises(SystemExit, match="no database file"):
        run(monkeypatch, "backup", str(tmp_path / "b.db"))
    assert not missing.exists()  # unlike every other command, it never creates or migrates
    assert not (tmp_path / "b.db").exists()


def test_an_in_memory_database_cannot_be_backed_up(tmp_path):
    with pytest.raises(BackupError, match="no database file"):
        backup_sqlite(create_db_engine("sqlite://"), tmp_path / "b.db")


def test_postgres_is_pointed_at_pg_dump(tmp_path):
    engine = create_engine("postgresql+psycopg://u:p@localhost/db")  # never connected to
    with pytest.raises(BackupError, match="pg_dump"):
        backup_sqlite(engine, tmp_path / "b.db")


def test_a_failed_snapshot_leaves_nothing_behind(library, tmp_path, monkeypatch):
    def fail(engine, partial):
        partial.write_bytes(b"half")
        raise sqlite3.OperationalError("disk full")

    monkeypatch.setattr(backup_module, "_snapshot", fail)
    with pytest.raises(BackupError, match="disk full"):
        backup_sqlite(create_db_engine(f"sqlite:///{library}"), tmp_path / "b.db")
    assert sorted(p.name for p in tmp_path.iterdir()) == ["live.db"]


def test_a_copy_that_is_not_a_database_is_never_given_the_final_name(library, tmp_path, monkeypatch):
    monkeypatch.setattr(backup_module, "_snapshot", lambda engine, partial: partial.write_bytes(b"junk" * 100))
    with pytest.raises(BackupError, match="not a database"):
        backup_sqlite(create_db_engine(f"sqlite:///{library}"), tmp_path / "b.db")
    assert sorted(p.name for p in tmp_path.iterdir()) == ["live.db"]


def test_a_copy_that_fails_the_integrity_check_is_rejected(library, tmp_path, monkeypatch):
    class Cursor:
        def fetchone(self):
            return ("row 3 missing from index",)

    real = sqlite3.connect

    class Connection:
        def __init__(self, *args, **kwargs):
            self.inner = real(*args, **kwargs)

        def execute(self, sql, *args):
            return Cursor() if "integrity_check" in sql else self.inner.execute(sql, *args)

        def close(self):
            self.inner.close()

    # Only this module's view of sqlite3 is swapped; the engine's own driver is left alone.
    fake = SimpleNamespace(connect=Connection, Error=sqlite3.Error)
    monkeypatch.setattr(backup_module, "sqlite3", fake)
    with pytest.raises(BackupError, match="integrity check"):
        backup_sqlite(create_db_engine(f"sqlite:///{library}"), tmp_path / "b.db")
    assert not (tmp_path / "b.db").exists()


def test_the_copy_is_a_rebuilt_snapshot_not_a_byte_copy_of_the_file(library, tmp_path):
    with sqlite3.connect(library) as conn:  # deleting leaves free pages in the live file
        conn.execute("DELETE FROM books")
    result = backup_sqlite(create_db_engine(f"sqlite:///{library}"), tmp_path / "b.db")
    assert result.books == 0
    assert result.size < library.stat().st_size  # VACUUM INTO drops the free pages
