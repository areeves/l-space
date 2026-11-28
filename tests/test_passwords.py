"""Password hashing, authentication and the account CLI."""

import pytest

from l_space import accounts, cli
from l_space.core import security
from l_space.core.security import (
    MAX_PASSWORD_LENGTH,
    MIN_PASSWORD_LENGTH,
    PasswordPolicyError,
    hash_password,
    needs_rehash,
    verify_password,
)
from l_space.library.store import UnknownUser
from stores import new_store

GOOD = "correct horse battery"


def test_a_hash_verifies_only_its_own_password():
    stored = hash_password(GOOD)
    assert verify_password(stored, GOOD)
    assert not verify_password(stored, GOOD + "x")
    assert not verify_password(stored, "")


def test_the_hash_is_argon2id_and_salted():
    first, second = hash_password(GOOD), hash_password(GOOD)
    assert first.startswith("$argon2id$")
    assert first != second
    assert GOOD not in first


@pytest.mark.parametrize("length", [MIN_PASSWORD_LENGTH - 1, MAX_PASSWORD_LENGTH + 1])
def test_the_policy_is_a_length_range(length):
    with pytest.raises(PasswordPolicyError):
        hash_password("a" * length)


@pytest.mark.parametrize("length", [MIN_PASSWORD_LENGTH, MAX_PASSWORD_LENGTH])
def test_the_ends_of_the_range_are_allowed(length):
    assert verify_password(hash_password("a" * length), "a" * length)


def test_the_documented_limits_are_the_real_ones():
    """README and MULTI_USER_TODO.md promise 12 to 1024; the tests above use the constants."""
    assert (MIN_PASSWORD_LENGTH, MAX_PASSWORD_LENGTH) == (12, 1024)


def test_there_are_no_composition_rules():
    hash_password("a" * MIN_PASSWORD_LENGTH)
    hash_password("pässwörd ☃ with spaces")


def test_verifying_never_raises_on_bad_input():
    assert not verify_password("not a hash at all", GOOD)
    assert not verify_password(hash_password(GOOD), "x" * (MAX_PASSWORD_LENGTH + 1))


class CountingHasher:
    """Wraps the module's hasher (a slotted object, so it can't be patched in place)."""

    def __init__(self, real):
        self.real, self.verifications = real, 0

    def verify(self, stored, password):
        self.verifications += 1
        return self.real.verify(stored, password)

    def __getattr__(self, name):
        return getattr(self.real, name)


def test_no_stored_hash_still_costs_a_verification(monkeypatch):
    """The time for an unknown user must not differ from a known one's: it does one verify."""
    counting = CountingHasher(security._hasher)
    monkeypatch.setattr(security, "_hasher", counting)
    assert not verify_password(None, GOOD)
    assert counting.verifications == 1
    assert not verify_password(hash_password(GOOD), "wrong password here")
    assert counting.verifications == 2


def test_an_old_hash_is_recognised_as_needing_a_rehash():
    from argon2 import PasswordHasher

    weak = PasswordHasher(time_cost=1, memory_cost=8, parallelism=1).hash(GOOD)
    assert needs_rehash(weak)
    assert not needs_rehash(hash_password(GOOD))


# --- the store ---------------------------------------------------------------------------


def test_a_new_account_has_no_password():
    store = new_store()
    assert store.password_hash_for(store.default_owner().id) is None


def test_the_store_keeps_the_hash_and_the_hash_is_not_a_user_field():
    store = new_store()
    user = store.create_user("alice")
    accounts.set_password(store, user.id, GOOD)
    stored = store.password_hash_for(user.id)
    assert stored and stored != GOOD and verify_password(stored, GOOD)
    assert "password" not in {name for name in vars(store.get_user(user.id))}


def test_setting_a_password_touches_only_that_account():
    store = new_store()
    alice, bob = store.create_user("alice"), store.create_user("bob")
    accounts.set_password(store, alice.id, GOOD)
    assert store.password_hash_for(bob.id) is None
    accounts.set_password(store, bob.id, "another long password")
    assert verify_password(store.password_hash_for(alice.id), GOOD)


def test_unknown_accounts_are_refused():
    store = new_store()
    with pytest.raises(UnknownUser):
        store.set_password_hash(999, "x")
    assert store.password_hash_for(999) is None


def test_a_weak_password_is_refused_and_changes_nothing():
    store = new_store()
    user = store.create_user("alice")
    accounts.set_password(store, user.id, GOOD)
    before = store.password_hash_for(user.id)
    with pytest.raises(PasswordPolicyError):
        accounts.set_password(store, user.id, "short")
    assert store.password_hash_for(user.id) == before


# --- authenticate ------------------------------------------------------------------------


@pytest.fixture
def store():
    s = new_store()
    accounts.set_password(s, s.create_user("Alice").id, GOOD)
    return s


def test_the_right_credentials_find_the_account(store):
    assert accounts.authenticate(store, "Alice", GOOD).username == "Alice"


def test_the_username_ignores_case_and_outer_spaces(store):
    assert accounts.authenticate(store, "  aLICE ", GOOD) is not None


@pytest.mark.parametrize(
    "username, password",
    [("Alice", "wrong password!"), ("nobody", GOOD), ("", GOOD), ("Alice", "")],
)
def test_anything_else_is_none(store, username, password):
    assert accounts.authenticate(store, username, password) is None


def test_an_account_without_a_password_cannot_log_in(store):
    store.create_user("bob")
    assert accounts.authenticate(store, "bob", "") is None
    assert accounts.authenticate(store, "bob", GOOD) is None


def test_a_disabled_account_cannot_log_in_even_with_the_right_password(store):
    from sqlalchemy import update

    from l_space.library import tables

    with store.engine.begin() as conn:
        conn.execute(update(tables.users).values(disabled=True))
    assert accounts.authenticate(store, "Alice", GOOD) is None


def test_every_failure_costs_one_verification(store, monkeypatch):
    store.create_user("bob")
    counting = CountingHasher(security._hasher)
    monkeypatch.setattr(security, "_hasher", counting)
    for username, password in [("nobody", GOOD), ("bob", GOOD), ("Alice", "wrong password!")]:
        counting.verifications = 0
        assert accounts.authenticate(store, username, password) is None
        assert counting.verifications == 1, username


def test_a_login_with_an_out_of_date_hash_upgrades_it(store):
    from argon2 import PasswordHasher

    user = store.find_user("alice")
    weak = PasswordHasher(time_cost=1, memory_cost=8, parallelism=1).hash(GOOD)
    store.set_password_hash(user.id, weak)
    assert accounts.authenticate(store, "alice", GOOD) is not None
    upgraded = store.password_hash_for(user.id)
    assert upgraded != weak and not needs_rehash(upgraded)
    assert accounts.authenticate(store, "alice", GOOD) is not None


def test_a_failed_login_never_rehashes(store):
    from argon2 import PasswordHasher

    user = store.find_user("alice")
    weak = PasswordHasher(time_cost=1, memory_cost=8, parallelism=1).hash(GOOD)
    store.set_password_hash(user.id, weak)
    assert accounts.authenticate(store, "alice", "wrong password!") is None
    assert store.password_hash_for(user.id) == weak


# --- the CLI -----------------------------------------------------------------------------


@pytest.fixture
def run(tmp_path, monkeypatch):
    """Run the CLI against its own database, answering password prompts from ``answers``."""
    from l_space.core.settings import get_settings
    from l_space.library.store import LibraryStore

    monkeypatch.setenv("L_SPACE_DB_PATH", str(tmp_path / "cli.db"))

    def call(*argv, answers=()):
        replies = iter(answers)
        monkeypatch.setattr(cli.getpass, "getpass", lambda prompt="": next(replies))
        monkeypatch.setattr("sys.argv", ["l-space", *argv])
        cli.main()

    call.store = lambda: LibraryStore.from_settings(get_settings())
    call("migrate")
    return call


def test_create_user_sets_a_working_password(run):
    run("create-user", "carol", answers=[GOOD, GOOD])
    assert accounts.authenticate(run.store(), "carol", GOOD).is_admin is False


def test_create_user_can_make_an_administrator(run):
    run("create-user", "carol", "--admin", answers=[GOOD, GOOD])
    assert run.store().find_user("carol").is_admin


def test_create_user_with_a_weak_password_creates_nothing(run):
    with pytest.raises(SystemExit):
        run("create-user", "carol", answers=["short"])
    assert run.store().find_user("carol") is None


def test_create_user_with_mismatched_passwords_creates_nothing(run):
    with pytest.raises(SystemExit, match="do not match"):
        run("create-user", "carol", answers=[GOOD, GOOD + "!"])
    assert run.store().find_user("carol") is None


def test_create_user_refuses_a_taken_name_ignoring_case(run):
    with pytest.raises(SystemExit, match="Could not create"):
        run("create-user", "OWNER", answers=[GOOD, GOOD])


def test_set_password_gives_the_migrated_owner_a_login(run):
    assert accounts.authenticate(run.store(), "owner", GOOD) is None
    run("set-password", "owner", answers=[GOOD, GOOD])
    assert accounts.authenticate(run.store(), "owner", GOOD).is_admin


def test_set_password_changes_an_existing_password(run):
    run("set-password", "owner", answers=[GOOD, GOOD])
    run("set-password", "owner", answers=["a different password", "a different password"])
    assert accounts.authenticate(run.store(), "owner", GOOD) is None
    assert accounts.authenticate(run.store(), "owner", "a different password")


def test_set_password_for_an_unknown_account_says_so(run):
    with pytest.raises(SystemExit, match="No such account"):
        run("set-password", "nobody", answers=[GOOD, GOOD])


def test_the_cli_takes_no_password_argument(run):
    with pytest.raises(SystemExit):
        run("set-password", "owner", "--password", GOOD)
