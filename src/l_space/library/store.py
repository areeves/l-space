"""Persistence. Exact questions (counts, filters, series status) are answered here,
with plain code, never by a language model.

Two interfaces, so that no book can be read without saying whose it is:

- ``LibraryStore``: accounts, and ``for_user(user_id)``. It has no book methods.
- ``UserLibrary``: one user's books. Everything that reads or writes books lives here, and an
  instance only ever sees the books of the user it was made for.
"""

from abc import ABC, abstractmethod
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date, datetime, timedelta

from l_space.core.settings import Settings
from l_space.library import queries
from l_space.library.filters import BookFilter
from l_space.library.models import Book


@dataclass(frozen=True)
class ImportResult:
    """What an import changed."""

    added: int = 0
    updated: int = 0
    unchanged: int = 0
    removed: int = 0

    @property
    def total(self) -> int:
        """Books in the library after the import."""
        return self.added + self.updated + self.unchanged

    def summary(self) -> str:
        return (
            f"{self.total} books: {self.added} added, {self.updated} updated, "
            f"{self.unchanged} unchanged, {self.removed} removed"
        )


@dataclass(frozen=True)
class User:
    id: int
    username: str
    is_admin: bool
    disabled: bool
    created_at: datetime


@dataclass(frozen=True)
class SessionPolicy:
    """How long a login lasts: ``idle`` since last use, ``lifetime`` since it was issued."""

    idle: timedelta = timedelta(days=7)
    lifetime: timedelta = timedelta(days=30)

    @classmethod
    def from_settings(cls, settings: Settings) -> "SessionPolicy":
        return cls(
            idle=timedelta(days=settings.session_idle_days),
            lifetime=timedelta(days=settings.session_lifetime_days),
        )


@dataclass(frozen=True)
class NewSession:
    """A freshly issued login. ``token`` exists only here: the store keeps its hash."""

    token: str
    expires_at: datetime


class UsernameTaken(ValueError):
    """Another account already has this username (usernames are unique ignoring case)."""


class UnknownUser(LookupError):
    """There is no account with this id."""


class LastAdmin(ValueError):
    """The change would leave no enabled administrator."""


class LibraryStore(ABC):
    """Accounts, and the way to a user's library."""

    @classmethod
    def from_settings(cls, settings: Settings) -> "LibraryStore":
        from l_space.library.engine import get_engine
        from l_space.library.store_sql import SqlLibraryStore

        return SqlLibraryStore(get_engine(settings))

    @abstractmethod
    def for_user(self, user_id: int) -> "UserLibrary":
        """The library of ``user_id``. Raises ``UnknownUser`` if there is no such account."""

    @abstractmethod
    def create_user(
        self, username: str, *, is_admin: bool = False, password_hash: str | None = None
    ) -> User:
        """Add an account, with its password hash in the same insert if given (without one it
        cannot log in yet). Raises ``UsernameTaken``."""

    @abstractmethod
    def get_user(self, user_id: int) -> User | None: ...

    @abstractmethod
    def find_user(self, username: str) -> User | None:
        """Look an account up by username, ignoring case."""

    @abstractmethod
    def set_password_hash(self, user_id: int, password_hash: str) -> None:
        """Store an already-hashed password. Raises ``UnknownUser``. The store never sees a
        plaintext password."""

    @abstractmethod
    def password_hash_for(self, user_id: int) -> str | None:
        """The stored hash, or None if the account has no password yet. It is deliberately not
        a field of ``User``, so it cannot end up in a response by accident."""

    @abstractmethod
    def set_disabled(self, user_id: int, disabled: bool, now: datetime | None = None) -> User:
        """Disable or enable an account. Disabling also revokes all its sessions, in the same
        transaction, so enabling the account later does not bring old tokens back. Raises
        ``UnknownUser``, and ``LastAdmin`` if it would disable the only enabled administrator."""

    @abstractmethod
    def create_session(
        self, user_id: int, policy: SessionPolicy, now: datetime | None = None
    ) -> NewSession:
        """Issue a new login token for ``user_id`` (every login gets its own). Raises
        ``UnknownUser``. ``now`` is for tests."""

    @abstractmethod
    def user_for_token(
        self, token: str, policy: SessionPolicy, now: datetime | None = None
    ) -> User | None:
        """The account a token belongs to, or None for a token that is unknown, expired, idle
        for too long, revoked, or whose account is disabled. A valid use is recorded (at most
        once a minute) so the idle limit counts from it."""

    @abstractmethod
    def revoke_session(self, token: str, now: datetime | None = None) -> bool:
        """End one login. True if a live session was ended."""

    @abstractmethod
    def revoke_all_sessions(
        self, user_id: int, *, except_token: str | None = None, now: datetime | None = None
    ) -> int:
        """End every live login of an account (optionally keeping one). Returns how many."""

    @abstractmethod
    def purge_sessions(self, policy: SessionPolicy, now: datetime | None = None) -> int:
        """Delete sessions that can never be used again (expired, idle too long, or revoked).
        Returns how many. Housekeeping only: ``user_for_token`` already ignores them."""

    @abstractmethod
    def questions_used(self, user_id: int, day: date) -> int:
        """How many questions are counted against ``user_id`` on ``day`` (a UTC date)."""

    @abstractmethod
    def charge_question(self, user_id: int, day: date, limit: int) -> bool:
        """Count one more question for ``user_id`` on ``day``, unless ``limit`` are counted
        already. Returns whether it was counted. The test and the count are one step. Raises
        ``UnknownUser``."""

    @abstractmethod
    def refund_question(self, user_id: int, day: date) -> None:
        """Take one question off the count for ``day`` (which never goes below zero)."""

    @abstractmethod
    def default_owner(self) -> User:
        """The first account: who the app acts as until login exists (phase 2)."""

    @abstractmethod
    def delete_user(self, user_id: int) -> None:
        """Remove an account and, with it, all of that user's books, logins and usage.
        Raises ``UnknownUser``, and ``LastAdmin`` if it is the only enabled administrator."""


class UserLibrary(ABC):
    """One user's books."""

    user_id: int

    def get_book(self, public_id: str) -> Book | None:
        """One of this user's books by its public id; None if it is not theirs or does not exist."""
        return next((b for b in self.all_books() if b.public_id == public_id), None)

    @abstractmethod
    def import_books(self, books: Iterable[Book]) -> ImportResult:
        """Make the library match ``books``, matching rows by ``source_id``.

        New books are added, changed ones updated in place (they keep their ``id``), identical
        ones left alone, and books missing from ``books`` removed. All or nothing. If a
        ``source_id`` appears twice, the last one wins.
        """

    @abstractmethod
    def all_books(self) -> list[Book]:
        """Return every book, ordered by title."""

    def books_page(self, after: tuple[str, str] | None, limit: int) -> list[Book]:
        """Up to ``limit`` books following the position ``after`` (a ``(title, public_id)``
        pair, or None for the start), in ``(title, public_id)`` order, which is a total order
        because ``public_id`` is unique per user. Titles compare by code point."""
        books = sorted(self.all_books(), key=lambda b: (b.title, b.public_id or ""))
        if after is not None:
            books = [b for b in books if (b.title, b.public_id or "") > after]
        return books[:limit]

    # Concrete methods below are the reference behaviour, built on all_books(). Subclasses may
    # override them with something faster, but must return the same books in the same order.

    def filter_books(self, f: BookFilter | None = None) -> list[Book]:
        """Audiobooks matching every given filter, in all_books() order."""
        return queries.filter_books(self.all_books(), **(f or BookFilter()).as_kwargs())

    def count_books(self, f: BookFilter | None = None) -> int:
        return len(self.filter_books(f))

    def narrator_counts(self, f: BookFilter | None = None) -> list[tuple[str, int]]:
        """Narrators of the matching audiobooks, most books first (ties by name)."""
        return queries.narrator_counts(self.filter_books(f))

    def author_counts(self, f: BookFilter | None = None) -> list[tuple[str, int]]:
        """Authors of the matching audiobooks, most books first (ties by name)."""
        return queries.author_counts(self.filter_books(f))

    def in_progress(self, f: BookFilter | None = None) -> list[Book]:
        """Matching audiobooks that are started but not finished, in all_books() order."""
        return queries.in_progress(self.filter_books(f))

    def series_gaps(self) -> list[dict]:
        """Numbered series with a missing earlier book. Covers every format, not only audiobooks."""
        return queries.series_gaps(self.all_books())
