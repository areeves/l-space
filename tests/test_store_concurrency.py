"""Requests that race: the last administrator (D-2) and the first question of a day, on every
database the store supports. Each store here has an engine of its own, so the connections are
really separate, as workers' would be."""

import threading
import time
from datetime import date

import pytest
from sqlalchemy import event

from l_space.library import tables
from l_space.library.store import LastAdmin, UnknownUser
from stores import new_store

BACKENDS = ["sqlite-file", "postgres"]
DAY = date(2026, 1, 1)
PAUSE = 0.3  # seconds a statement lingers before its transaction commits, to make races certain


@pytest.fixture(params=BACKENDS)
def stores(request, tmp_path):
    """Four stores on one database, with two enabled administrators, ``a`` and ``b``, and no
    other (the default owner is disabled)."""
    postgres = request.param == "postgres"
    made = [new_store(tmp_path / "t.db", postgres=postgres) for _ in range(4)]
    first = made[0]
    first.create_user("a", is_admin=True)
    first.create_user("b", is_admin=True)
    first.set_disabled(first.find_user("owner").id, True)
    yield made
    for each in made:
        each.engine.dispose()


def run_together(work):
    """Start every callable at once; return what each returned or raised."""
    barrier, results = threading.Barrier(len(work)), [None] * len(work)

    def run(i):
        barrier.wait()
        try:
            results[i] = work[i]()
        except BaseException as exc:  # noqa: BLE001 - handed to the assertion
            results[i] = exc

    threads = [threading.Thread(target=run, args=(i,)) for i in range(len(work))]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(60)
    return results


def slow_users_writes(stores):
    """Make each write to ``users`` linger before its transaction ends. A check that is not
    protected by a lock is then certain to be made on stale data by the other request."""
    for each in stores:

        @event.listens_for(each.engine, "after_cursor_execute")
        def linger(conn, cursor, statement, parameters, context, executemany):
            head = statement.lstrip().upper()
            if head.startswith(("UPDATE USERS", "DELETE FROM USERS")):
                time.sleep(PAUSE)


def enabled_admins(store):
    return [u for u in (store.find_user("a"), store.find_user("b")) if u and not u.disabled]


def outcomes(results):
    return sorted(type(r).__name__ if isinstance(r, BaseException) else "done" for r in results)


def test_two_administrators_cannot_disable_each_other(stores):
    slow_users_writes(stores)
    a, b = stores[0].find_user("a").id, stores[1].find_user("b").id
    results = run_together([lambda: stores[0].set_disabled(b, True),
                            lambda: stores[1].set_disabled(a, True)])
    assert outcomes(results) == ["LastAdmin", "done"]
    assert len(enabled_admins(stores[2])) == 1


def test_two_administrators_cannot_delete_each_other(stores):
    slow_users_writes(stores)
    a, b = stores[0].find_user("a").id, stores[1].find_user("b").id
    results = run_together([lambda: stores[0].delete_user(b), lambda: stores[1].delete_user(a)])
    assert outcomes(results) == ["LastAdmin", "done"]
    assert len(enabled_admins(stores[2])) == 1


def test_one_cannot_disable_while_the_other_deletes(stores):
    slow_users_writes(stores)
    a, b = stores[0].find_user("a").id, stores[1].find_user("b").id
    results = run_together([lambda: stores[0].set_disabled(b, True),
                            lambda: stores[1].delete_user(a)])
    assert outcomes(results) == ["LastAdmin", "done"]
    assert len(enabled_admins(stores[2])) == 1


def test_a_third_administrator_lets_both_go(stores):
    stores[0].create_user("c", is_admin=True)
    slow_users_writes(stores)
    a, b = stores[0].find_user("a").id, stores[1].find_user("b").id
    results = run_together([lambda: stores[0].set_disabled(b, True),
                            lambda: stores[1].set_disabled(a, True)])
    assert outcomes(results) == ["done", "done"]
    assert stores[2].find_user("c").disabled is False


def test_the_same_administrator_removed_twice_at_once(stores):
    slow_users_writes(stores)
    b = stores[1].find_user("b").id
    results = run_together([lambda: stores[0].delete_user(b), lambda: stores[1].delete_user(b)])
    assert outcomes(results) == ["UnknownUser", "done"]
    assert [u.username for u in [stores[2].find_user("a")]] == ["a"]


def test_a_user_who_is_not_an_administrator_is_never_blocked(stores):
    stores[0].create_user("plain")
    plain = stores[0].find_user("plain").id
    slow_users_writes(stores)
    results = run_together([lambda: stores[0].set_disabled(plain, True),
                            lambda: stores[1].delete_user(plain)])
    assert {outcomes(results)[0], outcomes(results)[1]} <= {"done", "UnknownUser"}
    assert len(enabled_admins(stores[2])) == 2


def test_the_errors_stay_what_they_were(stores):
    with pytest.raises(UnknownUser):
        stores[0].delete_user(99999)
    with pytest.raises(UnknownUser):
        stores[0].set_disabled(99999, True)
    stores[0].delete_user(stores[0].find_user("b").id)
    with pytest.raises(LastAdmin):
        stores[0].delete_user(stores[0].find_user("a").id)
    with pytest.raises(LastAdmin):
        stores[0].set_disabled(stores[0].find_user("a").id, True)
    assert tables.users is not None


# --- the first question of a day ---------------------------------------------------------------


@pytest.mark.parametrize("already", [0, 1])
def test_simultaneous_first_questions_are_counted_exactly(stores, already):
    alice = stores[0].create_user("alice").id
    for _ in range(already):
        stores[0].charge_question(alice, DAY, 4)
    for _ in range(5):
        results = run_together([lambda i=i: stores[i % 4].charge_question(alice, DAY, 4)
                                for i in range(24)])
        assert sorted(results, key=repr) == [False] * (20 + already) + [True] * (4 - already)
        assert stores[0].questions_used(alice, DAY) == 4
        with stores[0].engine.begin() as conn:
            conn.exec_driver_sql("DELETE FROM ask_usage")
        for _ in range(already):
            stores[0].charge_question(alice, DAY, 4)


def test_a_question_for_a_missing_user_is_unknown_not_a_collision(stores):
    with pytest.raises(UnknownUser):
        stores[0].charge_question(99999, DAY, 4)
