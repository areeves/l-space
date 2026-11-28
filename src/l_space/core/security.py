"""Password hashing. Pure functions: nothing here knows about accounts or the database."""

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError

MIN_PASSWORD_LENGTH = 12
MAX_PASSWORD_LENGTH = 1024  # keeps hashing time bounded for a hostile request

_hasher = PasswordHasher()  # argon2id with the library's current recommended parameters
_dummy_hash: str | None = None


class PasswordPolicyError(ValueError):
    """The password is not acceptable; the message says why and is safe to show."""


def check_password_policy(password: str) -> None:
    """Length only: no composition rules, any characters. Raises ``PasswordPolicyError``."""
    if len(password) < MIN_PASSWORD_LENGTH:
        raise PasswordPolicyError(f"The password must be at least {MIN_PASSWORD_LENGTH} characters")
    if len(password) > MAX_PASSWORD_LENGTH:
        raise PasswordPolicyError(f"The password must be at most {MAX_PASSWORD_LENGTH} characters")


def hash_password(password: str) -> str:
    """An argon2id hash (salted, with its parameters inside the string). Applies the policy."""
    check_password_policy(password)
    return _hasher.hash(password)


def verify_password(stored_hash: str | None, password: str) -> bool:
    """Whether ``password`` matches ``stored_hash``.

    With no stored hash (an unknown user, or an account without a password) it still does a
    full verification against a dummy hash, so the time taken does not reveal which case it is.
    Malformed hashes and over-long passwords are a plain False, never an exception.
    """
    global _dummy_hash
    if stored_hash is None:
        if _dummy_hash is None:
            _dummy_hash = _hasher.hash("not a real password")
        _check(_dummy_hash, password)
        return False
    return _check(stored_hash, password)


def _check(stored_hash: str, password: str) -> bool:
    if len(password) > MAX_PASSWORD_LENGTH:
        return False
    try:
        return _hasher.verify(stored_hash, password)
    except (VerificationError, InvalidHashError):
        return False


def needs_rehash(stored_hash: str) -> bool:
    """True when the hash was made with weaker parameters than the current ones."""
    return _hasher.check_needs_rehash(stored_hash)
