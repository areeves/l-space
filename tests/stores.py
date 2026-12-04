"""Stores for tests. The schema comes straight from ``tables.metadata`` (fast); the real
migration path is covered in test_migrate.py.

Postgres is used when ``L_SPACE_TEST_POSTGRES_URL`` names a database the tests may fill (for
example ``postgresql+psycopg://postgres@127.0.0.1:54329/lspace_test``). Each store gets a schema
of its own in it, dropped when the test session ends; without the variable those tests are
skipped.
"""

import os
import uuid
from pathlib import Path

import pytest
from sqlalchemy import URL, create_engine, make_url, text

from l_space.library.engine import create_db_engine
from l_space.library.store_sql import SqlLibraryStore, SqlUserLibrary
from l_space.library.tables import metadata

POSTGRES_URL_VARIABLE = "L_SPACE_TEST_POSTGRES_URL"
_schemas: list[str] = []
_by_path: dict[str, URL] = {}


def postgres_url() -> str | None:
    return os.environ.get(POSTGRES_URL_VARIABLE) or None


def skip_without_postgres() -> str:
    url = postgres_url()
    if url is None:
        pytest.skip(f"set {POSTGRES_URL_VARIABLE} to run against Postgres")
    return url


def new_postgres_schema(key: str | None = None) -> URL:
    """A URL for a new, empty schema of the test database (every connection of an engine made
    from it has that schema first on its search path). Asking again with the same ``key``
    gives the same schema, the way opening the same SQLite file twice gives the same database."""
    if key is not None and key in _by_path:
        return _by_path[key]
    base = make_url(skip_without_postgres())
    name = f"t_{uuid.uuid4().hex[:12]}"
    admin = create_engine(base, isolation_level="AUTOCOMMIT")
    with admin.connect() as conn:
        conn.execute(text(f'CREATE SCHEMA "{name}"'))
    admin.dispose()
    _schemas.append(name)
    url = base.update_query_dict({"options": f"-csearch_path={name}"})
    if key is not None:
        _by_path[key] = url
    return url


def drop_postgres_schemas() -> None:
    """Called once, when the session ends."""
    if not _schemas:
        return
    admin = create_engine(make_url(skip_without_postgres()), isolation_level="AUTOCOMMIT")
    with admin.connect() as conn:
        for name in _schemas:
            conn.execute(text(f'DROP SCHEMA IF EXISTS "{name}" CASCADE'))
    admin.dispose()
    _schemas.clear()
    _by_path.clear()


def whole_suite_on_postgres() -> bool:
    """``L_SPACE_TEST_DATABASE=postgres`` runs every test that makes a store on Postgres."""
    return os.environ.get("L_SPACE_TEST_DATABASE") == "postgres"


def new_store(path: Path | str = ":memory:", *, postgres: bool | None = None) -> SqlLibraryStore:
    """A store on its own engine (SQLite, or a fresh Postgres schema), with the default owner
    migration 0002 would create. Unless ``postgres`` says, SQLite is used, or Postgres when the
    whole suite runs on it."""
    if postgres is None:
        postgres = whole_suite_on_postgres()
    if postgres:
        # A file path names a database; the same path is the same schema (a "restart").
        key = None if str(path) == ":memory:" else str(path)
        engine = create_db_engine(new_postgres_schema(key))
    else:
        engine = create_db_engine(URL.create("sqlite", database=str(path)))
    metadata.create_all(engine)
    store = SqlLibraryStore(engine)
    if store.find_user("owner") is None:
        store.create_user("owner", is_admin=True)
    return store


def new_library(path: Path | str = ":memory:") -> SqlUserLibrary:
    """The default owner's (empty) library: ``":memory:"`` is a throwaway database."""
    store = new_store(path)
    return store.for_user(store.default_owner().id)
