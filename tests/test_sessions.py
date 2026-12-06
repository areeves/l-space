"""Login sessions in the store: issue, look up, expire, revoke."""

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select, update

from l_space.library import tables
from l_space.library.store import SessionPolicy, UnknownUser
from stores import new_store

T0 = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
POLICY = SessionPolicy(idle=timedelta(days=7), lifetime=timedelta(days=30))


@pytest.fixture
def store():
    return new_store()


@pytest.fixture
def alice(store):
    return store.create_user("alice")


def login(store, user, now=T0):
    return store.create_session(user.id, POLICY, now).token


def test_a_token_finds_its_account(store, alice):
    token = login(store, alice)
    assert store.user_for_token(token, POLICY, T0).username == "alice"


def test_every_login_gets_its_own_token(store, alice):
    assert login(store, alice) != login(store, alice)


def test_tokens_are_long_and_random(store, alice):
    tokens = {login(store, alice) for _ in range(20)}
    assert len(tokens) == 20 and all(len(t) >= 43 for t in tokens)


@pytest.mark.parametrize("bad", ["", "nope", "a" * 43])
def test_an_unknown_token_is_none(store, alice, bad):
    login(store, alice)
    assert store.user_for_token(bad, POLICY, T0) is None


def test_the_plaintext_token_is_nowhere_in_the_database(store, alice):
    token = login(store, alice)
    with store.engine.connect() as conn:
        dump = conn.exec_driver_sql("SELECT * FROM sessions").fetchall()
    assert token not in repr(dump)
    assert len(dump[0][1]) == 64  # a SHA-256 hex digest


def test_the_result_reports_the_absolute_expiry(store, alice):
    assert store.create_session(alice.id, POLICY, T0).expires_at == T0 + POLICY.lifetime


def test_a_session_for_an_unknown_account_is_refused(store):
    with pytest.raises(UnknownUser):
        store.create_session(999, POLICY, T0)


# --- expiry --------------------------------------------------------------------------------


def test_a_session_ends_at_its_absolute_limit_however_busy(store, alice):
    token = login(store, alice)
    for day in (6, 12, 18, 24, 29):  # used at least every 6 days: never idle
        assert store.user_for_token(token, POLICY, T0 + timedelta(days=day)) is not None
    assert store.user_for_token(token, POLICY, T0 + POLICY.lifetime) is None


def test_a_session_ends_when_idle_too_long(store, alice):
    token = login(store, alice)
    assert store.user_for_token(token, POLICY, T0 + POLICY.idle - timedelta(seconds=1))
    # that use counted, so the idle clock restarted from it
    assert store.user_for_token(token, POLICY, T0 + POLICY.idle * 2 - timedelta(seconds=2))
    assert store.user_for_token(token, POLICY, T0 + POLICY.idle * 4) is None


def test_an_idle_session_stays_dead(store, alice):
    token = login(store, alice)
    assert store.user_for_token(token, POLICY, T0 + POLICY.idle + timedelta(seconds=1)) is None
    assert store.user_for_token(token, POLICY, T0 + timedelta(seconds=1)) is not None  # not "reset"


def last_used(store):
    with store.engine.connect() as conn:
        value = conn.execute(select(tables.sessions.c.last_used_at)).scalar_one()
    # SQLite hands back the UTC time without a zone; Postgres an aware one, in its own zone.
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def test_use_is_recorded_at_most_once_a_minute(store, alice):
    token = login(store, alice)
    store.user_for_token(token, POLICY, T0 + timedelta(seconds=30))
    assert last_used(store) == T0
    store.user_for_token(token, POLICY, T0 + timedelta(minutes=2))
    assert last_used(store) == T0 + timedelta(minutes=2)


# --- revocation ----------------------------------------------------------------------------


def test_a_revoked_session_is_dead(store, alice):
    token = login(store, alice)
    assert store.revoke_session(token, T0)
    assert store.user_for_token(token, POLICY, T0) is None


def test_revoking_twice_or_an_unknown_token_reports_false(store, alice):
    token = login(store, alice)
    assert store.revoke_session(token, T0)
    assert not store.revoke_session(token, T0)
    assert not store.revoke_session("nope", T0)


def test_revoking_one_login_leaves_the_others(store, alice):
    first, second = login(store, alice), login(store, alice)
    store.revoke_session(first, T0)
    assert store.user_for_token(second, POLICY, T0)


def test_revoke_all_ends_every_login_of_one_account_only(store, alice):
    bob = store.create_user("bob")
    mine = [login(store, alice) for _ in range(3)]
    theirs = login(store, bob)
    assert store.revoke_all_sessions(alice.id, now=T0) == 3
    assert all(store.user_for_token(t, POLICY, T0) is None for t in mine)
    assert store.user_for_token(theirs, POLICY, T0)


def test_revoke_all_can_keep_the_current_login(store, alice):
    keep, other = login(store, alice), login(store, alice)
    assert store.revoke_all_sessions(alice.id, except_token=keep, now=T0) == 1
    assert store.user_for_token(keep, POLICY, T0)
    assert store.user_for_token(other, POLICY, T0) is None


# --- accounts ------------------------------------------------------------------------------


def test_disabling_the_account_ends_its_logins_and_enabling_does_not_revive_them(store, alice):
    token = login(store, alice)
    with store.engine.begin() as conn:
        conn.execute(update(tables.users).values(disabled=True))
    assert store.user_for_token(token, POLICY, T0) is None
    with store.engine.begin() as conn:
        conn.execute(update(tables.users).values(disabled=False))
    assert store.user_for_token(token, POLICY, T0)  # the session itself was never revoked


def test_deleting_the_account_deletes_its_sessions(store, alice):
    bob = store.create_user("bob")
    login(store, alice)
    login(store, bob)
    store.delete_user(alice.id)
    with store.engine.connect() as conn:
        owners = conn.execute(select(tables.sessions.c.user_id)).scalars().all()
    assert owners == [bob.id]


# --- housekeeping --------------------------------------------------------------------------


def test_purge_removes_only_sessions_that_can_never_work_again(store, alice):
    live = login(store, alice, T0 + timedelta(days=39))
    revoked = login(store, alice, T0 + timedelta(days=39))
    store.revoke_session(revoked, T0 + timedelta(days=39))
    login(store, alice, T0)  # expired by day 40
    now = T0 + timedelta(days=40)
    assert store.purge_sessions(POLICY, now) == 2
    assert store.user_for_token(live, POLICY, now)
    assert store.purge_sessions(POLICY, now) == 0


def test_purge_also_removes_a_busy_session_past_its_absolute_limit(store, alice):
    token = login(store, alice)
    for day in (6, 12, 18, 24, 29):
        assert store.user_for_token(token, POLICY, T0 + timedelta(days=day))  # last use: day 29
    assert store.purge_sessions(POLICY, T0 + timedelta(days=31)) == 1  # ...but expired
