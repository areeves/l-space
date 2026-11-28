"""Account operations that combine the store with password hashing."""

from l_space.core.security import hash_password, needs_rehash, verify_password
from l_space.library.store import LibraryStore, User


def set_password(store: LibraryStore, user_id: int, password: str) -> None:
    """Set an account's password. Raises ``PasswordPolicyError`` or ``UnknownUser``."""
    store.set_password_hash(user_id, hash_password(password))


def authenticate(store: LibraryStore, username: str, password: str) -> User | None:
    """The account for these credentials, or None.

    None covers an unknown user, a wrong password, an account with no password and a disabled
    account alike, and each costs one password verification, so callers cannot tell them apart.
    A correct password on an out-of-date hash is rehashed on the spot.
    """
    user = store.find_user(username)
    stored = store.password_hash_for(user.id) if user else None
    if not verify_password(stored, password) or user is None or user.disabled:
        return None
    if stored is not None and needs_rehash(stored):
        store.set_password_hash(user.id, hash_password(password))
    return user
