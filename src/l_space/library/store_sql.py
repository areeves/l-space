"""SQL persistence on SQLAlchemy Core. Exact questions (counts, filters, series status) are
answered here, with plain code, never by a language model.

``books.data`` (the full Book as JSON) is the source of truth. The other columns and the child
tables (defined in ``tables.py``) are a derived projection of it, built by ``index_rows`` and
nothing else, so they cannot drift from the blob. The store does not create or change the schema;
``migrate.py`` does.

Connection scope is one store call or one transaction, never longer (decision D8): the engine's
SQLite pool holds a single connection, so a call that kept it would block every other request.
"""

import hashlib
import secrets
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta

from sqlalchemy import (
    Connection,
    Engine,
    Integer,
    Table,
    and_,
    delete,
    exists,
    false,
    func,
    insert,
    or_,
    select,
    true,
    update,
)
from sqlalchemy.dialects import postgresql, sqlite
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.sql.elements import ColumnElement
from sqlalchemy.sql.functions import FunctionElement

from l_space.library import queries, tables
from l_space.library.filters import BookFilter
from l_space.library.models import Book
from l_space.library.store import (
    ImportResult,
    LastAdmin,
    LibraryStore,
    NewSession,
    SessionPolicy,
    UnknownUser,
    User,
    UserLibrary,
    UsernameTaken,
)

# Derived scalar columns of ``books``, in the order ``IndexRows.values`` supplies them.
INDEX_COLUMNS = (
    "is_audiobook",
    "format",
    "duration_minutes",
    "my_rating",
    "finished",
    "release_date",
    "parent_category_cf",
    "child_category_cf",
)


@dataclass(frozen=True)
class IndexRows:
    """Everything derived from one Book for querying."""

    values: tuple  # one value per INDEX_COLUMNS entry
    people: list[tuple[str, str, str]]  # (role, name, name_cf)
    series: list[tuple[str, str, float | None, float | None]]  # (name, name_cf, pos, pos_end)
    tags: list[tuple[str]]  # (tag_cf,)


def index_rows(book: Book) -> IndexRows:
    """The single definition of the derived columns and child rows for a book."""
    finished = None if book.finished is None else int(book.finished)
    return IndexRows(
        values=(
            int(book.is_audiobook),
            book.format,
            book.duration_minutes,
            book.my_rating,
            finished,
            book.release_date.isoformat() if book.release_date else None,
            (book.parent_category or "").casefold(),
            (book.child_category or "").casefold(),
        ),
        people=[
            *(("author", n, n.casefold()) for n in book.authors),
            *(("narrator", n, n.casefold()) for n in book.narrators),
        ],
        series=[(s.name, s.name.casefold(), s.position, s.position_end) for s in book.series],
        tags=[(t.casefold(),) for t in book.tags],
    )


def _needle(text: str) -> str:
    """Normalise a search term exactly as ``queries._contains`` does."""
    return text.casefold().strip()


class _Position(FunctionElement):
    """1-based position of ``needle`` in ``haystack``, 0 if absent; the dialect picks the function."""

    type = Integer()
    inherit_cache = True

    def __init__(self, haystack, needle):
        super().__init__(haystack, needle)


@compiles(_Position)
def _position_default(element, compiler, **kw):
    return f"instr({compiler.process(element.clauses, **kw)})"  # SQLite


@compiles(_Position, "postgresql")
def _position_postgresql(element, compiler, **kw):
    return f"strpos({compiler.process(element.clauses, **kw)})"


def contains(column: ColumnElement, text: str) -> ColumnElement[bool]:
    """``column`` contains the normalised ``text``.

    ``instr`` / ``strpos`` rather than LIKE, so ``%`` and ``_`` are ordinary characters and no
    escaping is needed. The column holds casefolded text and the needle is casefolded in Python.
    """
    return _Position(column, _needle(text)) > 0


def code_point_order(column: ColumnElement, dialect_name: str) -> ColumnElement:
    """Order by ``column`` in code-point order, which is what Python's ``sorted`` does.

    SQLite's default collation already is; Postgres follows the database locale unless told
    otherwise (decision D1).
    """
    return column.collate("C") if dialect_name == "postgresql" else column


def title_order(dialect_name: str) -> ColumnElement:
    return code_point_order(tables.books.c.title, dialect_name)


def build_where(f: BookFilter) -> ColumnElement[bool]:
    """Filter condition equivalent to ``queries.filter_books``, as a SQLAlchemy expression.

    Over the derived columns and child tables. The ``*_cf`` values were casefolded in Python when
    written, and search terms are casefolded with the same ``str.casefold``, so matching is
    identical to the pure-Python version (full Unicode).
    """
    books = tables.books

    def exists_in(table: Table, column: str, text: str, role: str | None = None):
        cond = [table.c.book_id == books.c.id, contains(table.c[column], text)]
        if role:
            cond.append(table.c.role == role)
        return exists().where(*cond)

    conditions: list[ColumnElement[bool]] = [books.c.is_audiobook == 1]
    if f.author:
        conditions.append(exists_in(tables.book_people, "name_cf", f.author, "author"))
    if f.narrator:
        conditions.append(exists_in(tables.book_people, "name_cf", f.narrator, "narrator"))
    if f.series:
        conditions.append(exists_in(tables.book_series, "name_cf", f.series))
    if f.category:
        # Parent and child are always present (stored '' when absent), so a whitespace-only term
        # matches every book, as it does in Python.
        conditions.append(
            or_(
                contains(books.c.parent_category_cf, f.category),
                contains(books.c.child_category_cf, f.category),
                exists_in(tables.book_tags, "tag_cf", f.category),
            )
        )
    # NULL never satisfies a comparison, so unknown length / rating never match, as in Python.
    if f.min_minutes is not None:
        conditions.append(books.c.duration_minutes >= f.min_minutes)
    if f.max_minutes is not None:
        conditions.append(books.c.duration_minutes <= f.max_minutes)
    if f.min_my_rating is not None:
        conditions.append(books.c.my_rating >= f.min_my_rating)
    return and_(*conditions)


def _to_book(id_: int, data: str, public_id: str | None = None) -> Book:
    return Book.model_validate_json(data).model_copy(update={"id": id_, "public_id": public_id})


def _blob(book: Book) -> str:
    """The book as stored in ``data``.

    ``id`` and ``public_id`` live in columns, so a rebuild reproduces them; ``public_id`` is left
    out entirely, which keeps the bytes the same as before the field existed.
    """
    return book.model_copy(update={"id": None}).model_dump_json(exclude={"public_id"})


def _row_values(book: Book, blob: str) -> dict:
    """Every ``books`` column except ``id``."""
    return {
        "source_id": book.source_id,
        "title": book.title,
        "data": blob,
        **dict(zip(INDEX_COLUMNS, index_rows(book).values, strict=True)),
    }


def _insert_children(conn: Connection, book_id: int, ix: IndexRows) -> None:
    if ix.people:
        conn.execute(
            insert(tables.book_people),
            [
                {"book_id": book_id, "role": role, "name": name, "name_cf": name_cf}
                for role, name, name_cf in ix.people
            ],
        )
    if ix.series:
        conn.execute(
            insert(tables.book_series),
            [
                {
                    "book_id": book_id,
                    "name": name,
                    "name_cf": name_cf,
                    "position": position,
                    "position_end": position_end,
                }
                for name, name_cf, position, position_end in ix.series
            ],
        )
    if ix.tags:
        conn.execute(
            insert(tables.book_tags),
            [{"book_id": book_id, "tag_cf": tag_cf} for (tag_cf,) in ix.tags],
        )


def new_public_id() -> str:
    """An opaque identifier for the API: 96 random bits, URL-safe (decision D5)."""
    return secrets.token_urlsafe(12)


def insert_books(
    conn: Connection, rows: Iterable[tuple[int | None, Book]], user_id: int
) -> None:
    """Write ``user_id``'s books (``id`` None = assign one) with derived columns and child rows."""
    for id_, book in rows:
        values = {**_row_values(book, _blob(book)), "user_id": user_id, "public_id": new_public_id()}
        if id_ is not None:
            values["id"] = id_
        book_id = conn.execute(insert(tables.books).values(**values)).inserted_primary_key[0]
        _insert_children(conn, book_id, index_rows(book))


def update_book(conn: Connection, id_: int, book: Book, blob: str) -> None:
    """Rewrite one book in place: same ``id``, derived columns and child rows re-derived."""
    conn.execute(update(tables.books).where(tables.books.c.id == id_).values(**_row_values(book, blob)))
    for child in (tables.book_people, tables.book_series, tables.book_tags):
        conn.execute(delete(child).where(child.c.book_id == id_))
    _insert_children(conn, id_, index_rows(book))


TOUCH_INTERVAL = timedelta(minutes=1)  # last_used_at is rewritten at most this often


def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _utcnow() -> datetime:
    return datetime.now(UTC)


def _user(row) -> User:
    return User(
        id=row.id,
        username=row.username,
        is_admin=bool(row.is_admin),
        disabled=bool(row.disabled),
        created_at=row.created_at,
    )


def _insert_for(dialect_name: str):
    """The INSERT construct that has ``ON CONFLICT`` for this database."""
    return postgresql.insert if dialect_name == "postgresql" else sqlite.insert


def _lock_enabled_administrators(conn) -> None:
    """Take a row lock on every enabled administrator, in id order, so that two requests that
    would each leave the other as the last one take turns (on Postgres, READ COMMITTED lets both
    pass a check made inside one statement). The second waits here, then makes its check against
    what the first committed. SQLite has no row locks and needs none: its single writer already
    serializes them (a read first would only make it fail to upgrade to a write when another
    request holds the lock, so nothing is done there)."""
    if conn.dialect.name != "postgresql":
        return
    u = tables.users
    conn.execute(
        select(u.c.id)
        .where(u.c.is_admin == true(), u.c.disabled == false())
        .order_by(u.c.id)
        .with_for_update()
    ).all()


class SqlLibraryStore(LibraryStore):
    def __init__(self, engine: Engine):
        """The tables must already exist: ``migrate(engine)`` creates and upgrades them."""
        self.engine = engine

    def for_user(self, user_id: int) -> "SqlUserLibrary":
        if self.get_user(user_id) is None:
            raise UnknownUser(user_id)
        return SqlUserLibrary(self.engine, user_id)

    def create_user(
        self, username: str, *, is_admin: bool = False, password_hash: str | None = None
    ) -> User:
        name = username.strip()
        if not name:
            raise ValueError("A username can't be blank")
        values = {
            "username": name,
            "username_cf": name.casefold(),
            "created_at": datetime.now(UTC),
            "is_admin": is_admin,
            "disabled": False,
            "password_hash": password_hash,
        }
        try:
            with self.engine.begin() as conn:
                user_id = conn.execute(insert(tables.users).values(**values)).inserted_primary_key[0]
        except IntegrityError as exc:
            raise UsernameTaken(name) from exc
        return self.get_user(user_id)  # type: ignore[return-value]

    def get_user(self, user_id: int) -> User | None:
        return self._one(tables.users.c.id == user_id)

    def find_user(self, username: str) -> User | None:
        return self._one(tables.users.c.username_cf == username.strip().casefold())

    def set_disabled(self, user_id: int, disabled: bool, now: datetime | None = None) -> User:
        u, s = tables.users, tables.sessions
        with self.engine.begin() as conn:
            where = [u.c.id == user_id]
            if disabled:
                # One conditional UPDATE, after the administrators' rows are locked, so the "last
                # administrator" check and the change cannot be separated by another request.
                _lock_enabled_administrators(conn)
                other_admin = u.alias("other")
                where.append(
                    or_(
                        u.c.is_admin == false(),
                        exists().where(
                            other_admin.c.is_admin == true(),
                            other_admin.c.disabled == false(),
                            other_admin.c.id != user_id,
                        ),
                    )
                )
            changed = conn.execute(update(u).where(*where).values(disabled=disabled))
            if changed.rowcount == 0:
                if conn.execute(select(u.c.id).where(u.c.id == user_id)).first() is None:
                    raise UnknownUser(user_id)
                raise LastAdmin(user_id)
            if disabled:
                conn.execute(
                    update(s)
                    .where(s.c.user_id == user_id, s.c.revoked_at.is_(None))
                    .values(revoked_at=now or _utcnow())
                )
        return self.get_user(user_id)  # type: ignore[return-value]

    def set_password_hash(self, user_id: int, password_hash: str) -> None:
        with self.engine.begin() as conn:
            changed = conn.execute(
                update(tables.users)
                .where(tables.users.c.id == user_id)
                .values(password_hash=password_hash)
            )
        if changed.rowcount == 0:
            raise UnknownUser(user_id)

    def password_hash_for(self, user_id: int) -> str | None:
        with self.engine.connect() as conn:
            return conn.execute(
                select(tables.users.c.password_hash).where(tables.users.c.id == user_id)
            ).scalar_one_or_none()

    def create_session(
        self, user_id: int, policy: SessionPolicy, now: datetime | None = None
    ) -> NewSession:
        now = now or _utcnow()
        token = secrets.token_urlsafe(32)
        values = {
            "token_hash": _token_hash(token),
            "user_id": user_id,
            "created_at": now,
            "expires_at": now + policy.lifetime,
            "last_used_at": now,
        }
        try:
            with self.engine.begin() as conn:
                conn.execute(insert(tables.sessions).values(**values))
        except IntegrityError as exc:  # the user does not exist (a token clash is not realistic)
            raise UnknownUser(user_id) from exc
        return NewSession(token=token, expires_at=values["expires_at"])

    def user_for_token(
        self, token: str, policy: SessionPolicy, now: datetime | None = None
    ) -> User | None:
        now = now or _utcnow()
        s, u = tables.sessions, tables.users
        with self.engine.begin() as conn:
            row = conn.execute(
                select(u, s.c.id.label("session_id"))
                .join(s, s.c.user_id == u.c.id)
                .where(
                    s.c.token_hash == _token_hash(token),
                    s.c.revoked_at.is_(None),
                    s.c.expires_at > now,
                    s.c.last_used_at > now - policy.idle,
                    u.c.disabled == false(),
                )
            ).first()
            if row is None:
                return None
            conn.execute(  # compared in SQL: SQLite hands datetimes back without a timezone
                update(s)
                .where(s.c.id == row.session_id, s.c.last_used_at <= now - TOUCH_INTERVAL)
                .values(last_used_at=now)
            )
        return _user(row)

    def revoke_session(self, token: str, now: datetime | None = None) -> bool:
        s = tables.sessions
        with self.engine.begin() as conn:
            ended = conn.execute(
                update(s)
                .where(s.c.token_hash == _token_hash(token), s.c.revoked_at.is_(None))
                .values(revoked_at=now or _utcnow())
            )
        return ended.rowcount > 0

    def revoke_all_sessions(
        self, user_id: int, *, except_token: str | None = None, now: datetime | None = None
    ) -> int:
        s = tables.sessions
        where = [s.c.user_id == user_id, s.c.revoked_at.is_(None)]
        if except_token is not None:
            where.append(s.c.token_hash != _token_hash(except_token))
        with self.engine.begin() as conn:
            ended = conn.execute(update(s).where(*where).values(revoked_at=now or _utcnow()))
        return ended.rowcount

    def purge_sessions(self, policy: SessionPolicy, now: datetime | None = None) -> int:
        now = now or _utcnow()
        s = tables.sessions
        with self.engine.begin() as conn:
            gone = conn.execute(
                delete(s).where(
                    or_(
                        s.c.revoked_at.is_not(None),
                        s.c.expires_at <= now,
                        s.c.last_used_at <= now - policy.idle,
                    )
                )
            )
        return gone.rowcount

    def questions_used(self, user_id: int, day: date) -> int:
        u = tables.ask_usage
        query = select(u.c.used).where(u.c.user_id == user_id, u.c.day == day)
        with self.engine.connect() as conn:
            return conn.execute(query).scalar_one_or_none() or 0

    def charge_question(self, user_id: int, day: date, limit: int) -> bool:
        if limit < 1:
            return False
        u = tables.ask_usage
        # One statement: add the day's row, or count one more on it while there is room. It is
        # the test and the count at once, and a concurrent first question of the day updates the
        # row the other just made instead of colliding with it. It returns the row, and nothing
        # only when the limit is reached (RETURNING, since Postgres reports no row count for an
        # INSERT).
        upsert = _insert_for(self.engine.dialect.name)(u).values(user_id=user_id, day=day, used=1)
        upsert = upsert.on_conflict_do_update(
            index_elements=[u.c.user_id, u.c.day],
            set_={"used": u.c.used + 1},
            where=u.c.used < limit,
        ).returning(u.c.used)
        try:
            with self.engine.begin() as conn:
                return conn.execute(upsert).first() is not None
        except IntegrityError as exc:  # the user does not exist
            raise UnknownUser(user_id) from exc

    def refund_question(self, user_id: int, day: date) -> None:
        u = tables.ask_usage
        with self.engine.begin() as conn:
            conn.execute(
                update(u)
                .where(u.c.user_id == user_id, u.c.day == day, u.c.used > 0)
                .values(used=u.c.used - 1)
            )

    def default_owner(self) -> User:
        with self.engine.connect() as conn:
            row = conn.execute(select(tables.users).order_by(tables.users.c.id).limit(1)).first()
        if row is None:
            raise RuntimeError("There are no accounts yet. Run: l-space migrate")
        return _user(row)

    def delete_user(self, user_id: int) -> None:
        # Books, child rows, sessions and usage go with the account (ON DELETE CASCADE).
        u = tables.users
        other_admin = u.alias("other")
        with self.engine.begin() as conn:
            # One conditional DELETE after the locks, like ``set_disabled``: the last-administrator
            # check and the removal cannot be separated by another request.
            _lock_enabled_administrators(conn)
            deleted = conn.execute(
                delete(u).where(
                    u.c.id == user_id,
                    or_(
                        u.c.is_admin == false(),
                        u.c.disabled == true(),
                        exists().where(
                            other_admin.c.is_admin == true(),
                            other_admin.c.disabled == false(),
                            other_admin.c.id != user_id,
                        ),
                    ),
                )
            )
            if deleted.rowcount == 0:
                if conn.execute(select(u.c.id).where(u.c.id == user_id)).first() is None:
                    raise UnknownUser(user_id)
                raise LastAdmin(user_id)

    def _one(self, where: ColumnElement[bool]) -> User | None:
        with self.engine.connect() as conn:
            row = conn.execute(select(tables.users).where(where)).first()
        return _user(row) if row else None


class SqlUserLibrary(UserLibrary):
    """One user's books in SQL. Every query below is restricted to ``user_id``."""

    def __init__(self, engine: Engine, user_id: int):
        self.engine = engine
        self.user_id = user_id
        self._mine = tables.books.c.user_id == user_id

    @classmethod
    def in_memory(cls, books: Iterable[Book] = ()) -> "SqlUserLibrary":
        """A throwaway migrated database; the library of its default owner (for the evals)."""
        from l_space.library.engine import create_db_engine
        from l_space.library.migrate import migrate

        engine = create_db_engine("sqlite://")
        migrate(engine)
        library = SqlLibraryStore(engine).for_user(SqlLibraryStore(engine).default_owner().id)
        library.import_books(books)
        return library

    def import_books(self, books: Iterable[Book]) -> ImportResult:
        incoming = {b.source_id: b for b in books}  # the last duplicate wins
        added: list[Book] = []
        updated = unchanged = 0
        with self.engine.begin() as conn:
            existing = {
                source_id: (id_, data)
                for id_, source_id, data in conn.execute(
                    select(tables.books.c.id, tables.books.c.source_id, tables.books.c.data).where(
                        self._mine
                    )
                )
            }
            for source_id, book in incoming.items():
                if source_id not in existing:
                    added.append(book)
                    continue
                id_, stored = existing[source_id]
                blob = _blob(book)
                if blob == stored:
                    unchanged += 1
                else:
                    update_book(conn, id_, book, blob)
                    updated += 1
            gone = [id_ for source_id, (id_, _) in existing.items() if source_id not in incoming]
            for start in range(0, len(gone), 500):  # stay under SQLite's variable limit
                ids = gone[start : start + 500]
                conn.execute(delete(tables.books).where(tables.books.c.id.in_(ids), self._mine))
            # Children go with a delete (ON DELETE CASCADE).
            insert_books(conn, ((None, b) for b in added), self.user_id)
        return ImportResult(len(added), updated, unchanged, len(gone))

    def all_books(self) -> list[Book]:
        return self._select_books(None)

    def filter_books(self, f: BookFilter | None = None) -> list[Book]:
        """Filtering happens in SQL, so only matching rows are parsed into Books."""
        return self._select_books(build_where(f or BookFilter()))

    def _select_books(self, where: ColumnElement[bool] | None) -> list[Book]:
        query = (
            select(tables.books.c.id, tables.books.c.public_id, tables.books.c.data)
            .where(self._mine)
            .order_by(title_order(self.engine.dialect.name))
        )
        if where is not None:
            query = query.where(where)
        with self.engine.connect() as conn:
            rows = conn.execute(query).all()
        # Parsed after the connection is released: CPU work never holds the pool's only slot.
        return [_to_book(id_, data, public_id) for id_, public_id, data in rows]

    def books_page(self, after: tuple[str, str] | None, limit: int) -> list[Book]:
        """Keyset: the rows after ``after`` in ``(title, public_id)`` order, found by comparing
        those two columns, so the cost of a page does not grow with how far in it is."""
        dialect = self.engine.dialect.name
        title = code_point_order(tables.books.c.title, dialect)
        public_id = code_point_order(tables.books.c.public_id, dialect)
        query = (
            select(tables.books.c.id, tables.books.c.public_id, tables.books.c.data)
            .where(self._mine)
            .order_by(title, public_id)
            .limit(limit)
        )
        if after is not None:
            last_title, last_id = after
            query = query.where(or_(title > last_title, and_(title == last_title, public_id > last_id)))
        with self.engine.connect() as conn:
            rows = conn.execute(query).all()
        return [_to_book(id_, data, public_id) for id_, public_id, data in rows]

    def get_book(self, public_id: str) -> Book | None:
        books = self._select_books(tables.books.c.public_id == public_id)
        return books[0] if books else None

    def narrator_counts(self, f: BookFilter | None = None) -> list[tuple[str, int]]:
        return self._people_counts("narrator", f)

    def author_counts(self, f: BookFilter | None = None) -> list[tuple[str, int]]:
        return self._people_counts("author", f)

    def _people_counts(self, role: str, f: BookFilter | None) -> list[tuple[str, int]]:
        """Names with their number of matching books, most first, ties by name.

        Counts rows, so a name listed twice on one book counts twice, as ``Counter.update``
        does. Names are grouped exactly as written (not casefolded). Starts from the user's own
        books and looks their people up by ``book_id``, so other users' rows are never read.
        """
        # An alias, so the filter's own EXISTS on book_people does not auto-correlate into it.
        people = tables.book_people.alias("counted")
        name = people.c.name
        count = func.count()
        query = (
            select(name, count)
            .select_from(tables.books.join(people, people.c.book_id == tables.books.c.id))
            .where(self._mine, people.c.role == role, build_where(f or BookFilter()))
            .group_by(name)
            .order_by(count.desc(), code_point_order(name, self.engine.dialect.name))
        )
        with self.engine.connect() as conn:
            return [(n, c) for n, c in conn.execute(query)]

    def in_progress(self, f: BookFilter | None = None) -> list[Book]:
        where = and_(build_where(f or BookFilter()), tables.books.c.finished == 0)
        return self._select_books(where)

    def series_gaps(self) -> list[dict]:
        """Reads only the series rows, not the books' JSON."""
        series = tables.book_series
        query = (
            select(series.c.name, series.c.position, series.c.position_end)
            .select_from(tables.books.join(series, series.c.book_id == tables.books.c.id))
            .where(self._mine, series.c.position.is_not(None))
        )
        with self.engine.connect() as conn:
            entries = [tuple(row) for row in conn.execute(query)]
        return queries.gaps_from_entries(entries)

    def count_books(self, f: BookFilter | None = None) -> int:
        query = (
            select(func.count())
            .select_from(tables.books)
            .where(self._mine, build_where(f or BookFilter()))
        )
        with self.engine.connect() as conn:
            return conn.execute(query).scalar_one()
