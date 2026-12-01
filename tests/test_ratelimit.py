"""Per-user limits on questions: the token bucket, the daily quota in the database, and what each
question is charged. Every clock is injected."""

import random
import threading
import time
from contextlib import contextmanager
from datetime import UTC, date, datetime, timedelta, timezone

import httpx2
import pytest

from fakes import FakeProvider
from l_space.ask.cache import ModelCache
from l_space.ask.gate import AlreadyAsking, QueueFull, WaitedTooLong
from l_space.ask.ratelimit import AskingTooFast, DailyQuota, DailyQuotaUsed, TokenBucket
from l_space.ask.service import AskService, EmptyLibrary, ModelTimedOut, ModelUnavailable
from l_space.core.settings import Settings
from l_space.library.models import Book
from l_space.library.store import UnknownUser
from stores import new_store

LIST = '{"op": "list_books"}'
TEXT = "You have Dune."
DAY = date(2026, 3, 1)
NOON = datetime(2026, 3, 1, 12, tzinfo=UTC)


class Clock:
    def __init__(self, now=0.0):
        self.now = now

    def __call__(self):
        return self.now


# --- the token bucket ------------------------------------------------------------------------


def bucket(capacity=5, refill=12.0, now=1000.0):
    clock = Clock(now)
    return TokenBucket(capacity, refill, clock=clock), clock


def refusal(limiter, user_id=1):
    """The retry time of a refused take, or None if a token was taken."""
    try:
        limiter.take(user_id)
    except AskingTooFast as exc:
        return exc.retry_after
    return None


def taken(limiter, user_id=1, most=100):
    """How many tokens can be had right now."""
    count = 0
    while count < most and refusal(limiter, user_id) is None:
        count += 1
    return count


def test_a_burst_of_the_capacity_then_a_wait_for_one_token():
    limiter, _ = bucket()
    assert taken(limiter) == 5
    assert refusal(limiter) == 12


def test_one_token_returns_every_interval():
    limiter, clock = bucket()
    taken(limiter)
    clock.now += 11
    assert refusal(limiter) == 1
    clock.now += 1
    assert taken(limiter) == 1
    clock.now += 24
    assert taken(limiter) == 2


def test_the_wait_is_rounded_up_to_whole_seconds():
    limiter, clock = bucket()
    taken(limiter)
    clock.now += 0.5
    assert refusal(limiter) == 12  # 11.5 s to go
    clock.now += 11.25
    assert refusal(limiter) == 1  # 0.25 s to go


def test_parts_of_an_interval_add_up():
    limiter, clock = bucket()
    taken(limiter)
    for _ in range(3):
        assert refusal(limiter) is not None
        clock.now += 4
    assert taken(limiter) == 1


@pytest.mark.parametrize("capacity, refill", [(3, 7.3), (5, 0.1), (5, 12.0), (32, 1.7)])
def test_rounding_never_cuts_a_burst_short(capacity, refill):
    # A coarse clock gives several takes the same reading, where float sums are least forgiving.
    uptimes = random.Random(0)
    for _ in range(500):
        limiter, _ = bucket(capacity, refill, now=uptimes.uniform(0, 3e6))
        assert taken(limiter) == capacity


@pytest.mark.parametrize("refill", [2.0, 7.0, 12.0])
def test_rounding_never_adds_a_second_to_the_wait(refill):
    uptimes = random.Random(0)
    for _ in range(500):
        limiter, clock = bucket(32, refill, now=uptimes.uniform(0, 3e6))
        taken(limiter)
        assert refusal(limiter) == refill
        clock.now += refill - 1
        assert refusal(limiter) == 1


def test_a_refusal_spends_nothing():
    limiter, clock = bucket()
    taken(limiter)
    for _ in range(50):
        assert refusal(limiter) == 12
    clock.now += 12
    assert refusal(limiter) is None


def test_a_long_rest_fills_it_no_fuller_than_the_capacity():
    limiter, clock = bucket()
    taken(limiter)
    clock.now += 10_000
    assert taken(limiter) == 5


def test_a_returned_token_can_be_taken_again():
    limiter, _ = bucket()
    taken(limiter)
    limiter.give_back(1)
    assert taken(limiter) == 1


@pytest.mark.parametrize("later", [0.0, 6.0, 500.0])
def test_returning_tokens_never_overfills(later):
    limiter, clock = bucket()
    limiter.take(1)
    clock.now += later  # perhaps the token has refilled by itself meanwhile
    for _ in range(3):
        limiter.give_back(1)
    assert taken(limiter) == 5


def test_returning_a_token_keeps_the_progress_towards_the_next():
    limiter, clock = bucket()
    taken(limiter)
    clock.now += 6
    limiter.give_back(1)
    assert taken(limiter) == 1
    assert refusal(limiter) == 6


def test_returning_to_someone_who_never_asked_changes_nothing():
    limiter, _ = bucket()
    limiter.give_back(9)
    assert taken(limiter, 9) == 5


def test_users_have_their_own_buckets():
    limiter, _ = bucket()
    taken(limiter, 1)
    assert taken(limiter, 2) == 5
    limiter.give_back(2)
    assert refusal(limiter, 1) == 12


def test_a_capacity_of_zero_is_no_limit():
    limiter, _ = bucket(capacity=0)
    assert taken(limiter) == 100
    limiter.give_back(1)


def test_simultaneous_takes_cannot_share_a_token():
    class SlowDict(dict):
        def get(self, *args):
            value = super().get(*args)
            time.sleep(0.005)  # room for another thread to read the same value
            return value

    limiter, _ = bucket(capacity=3)
    limiter._full_at = SlowDict()
    results = run_together(12, lambda _: refusal(limiter))
    assert results.count(None) == 3


def run_together(count, work):
    barrier, results = threading.Barrier(count), [None] * count

    def run(i):
        barrier.wait()
        try:
            results[i] = work(i)
        except BaseException as exc:  # noqa: BLE001 - handed to the assertion
            results[i] = exc

    threads = [threading.Thread(target=run, args=(i,)) for i in range(count)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(30)
    return results


# --- the daily quota -------------------------------------------------------------------------


@pytest.fixture
def store():
    store = new_store()
    yield store
    store.engine.dispose()


@pytest.fixture
def users(store):
    return store.create_user("alice").id, store.create_user("bob").id


def test_so_many_a_day_then_refused_until_midnight_utc(store, users):
    alice, _ = users
    quota = DailyQuota(store, 3, clock=Clock(NOON))
    assert [quota.charge(alice) for _ in range(3)] == [DAY] * 3
    for method in (quota.check, quota.charge):
        with pytest.raises(DailyQuotaUsed) as caught:
            method(alice)
        assert caught.value.retry_after == 12 * 3600
    assert store.questions_used(alice, DAY) == 3  # refusals are not counted


@pytest.mark.parametrize(
    "moment, seconds",
    [
        (datetime(2026, 3, 1, tzinfo=UTC), 86400),
        (datetime(2026, 3, 1, 23, 59, 30, tzinfo=UTC), 30),
        (datetime(2026, 3, 1, 23, 59, 59, 500_000, tzinfo=UTC), 1),
        (datetime(2026, 12, 31, 23, 0, tzinfo=UTC), 3600),
    ],
)
def test_retry_after_is_the_time_to_the_next_utc_midnight(store, users, moment, seconds):
    quota = DailyQuota(store, 1, clock=Clock(moment))
    quota.charge(users[0])
    with pytest.raises(DailyQuotaUsed) as caught:
        quota.check(users[0])
    assert caught.value.retry_after == seconds


def test_the_quota_starts_again_at_midnight(store, users):
    alice, _ = users
    clock = Clock(datetime(2026, 3, 1, 23, 59, 59, tzinfo=UTC))
    quota = DailyQuota(store, 1, clock=clock)
    quota.charge(alice)
    with pytest.raises(DailyQuotaUsed):
        quota.charge(alice)
    clock.now += timedelta(seconds=1)
    quota.check(alice)
    assert quota.charge(alice) == date(2026, 3, 2)
    assert store.questions_used(alice, DAY) == 1


def test_days_are_utc_days_whatever_zone_the_clock_uses(store, users):
    # 03:00 on 2 March at UTC+5 is still 22:00 on 1 March.
    local = datetime(2026, 3, 2, 3, tzinfo=timezone(timedelta(hours=5)))
    quota = DailyQuota(store, 1, clock=Clock(local))
    assert quota.charge(users[0]) == DAY
    with pytest.raises(DailyQuotaUsed) as caught:
        quota.charge(users[0])
    assert caught.value.retry_after == 2 * 3600


def test_each_user_has_their_own_count(store, users):
    alice, bob = users
    quota = DailyQuota(store, 1, clock=Clock(NOON))
    quota.charge(alice)
    quota.check(bob)
    quota.charge(bob)
    quota.refund(bob, DAY)
    assert (store.questions_used(alice, DAY), store.questions_used(bob, DAY)) == (1, 0)


def test_checking_charges_nothing(store, users):
    quota = DailyQuota(store, 1, clock=Clock(NOON))
    for _ in range(3):
        quota.check(users[0])
    assert store.questions_used(users[0], DAY) == 0


def test_a_refund_frees_one_place_on_the_day_it_names(store, users):
    alice, _ = users
    clock = Clock(NOON)
    quota = DailyQuota(store, 2, clock=clock)
    quota.charge(alice)
    quota.charge(alice)
    clock.now += timedelta(days=1)
    quota.charge(alice)
    quota.refund(alice, DAY)
    assert store.questions_used(alice, DAY) == 1
    assert store.questions_used(alice, date(2026, 3, 2)) == 1


def test_the_count_never_goes_below_zero(store, users):
    alice, _ = users
    store.charge_question(alice, DAY, 5)
    for _ in range(3):
        store.refund_question(alice, DAY)
    assert store.questions_used(alice, DAY) == 0
    store.refund_question(alice, date(2020, 1, 1))  # nothing there at all
    assert store.questions_used(alice, date(2020, 1, 1)) == 0


def test_a_lowered_limit_applies_to_what_is_already_counted(store, users):
    for _ in range(4):
        store.charge_question(users[0], DAY, 10)
    assert store.charge_question(users[0], DAY, 2) is False
    assert store.questions_used(users[0], DAY) == 4


def test_a_limit_of_zero_counts_nothing(store, users):
    quota = DailyQuota(store, 0, clock=Clock(NOON))
    for _ in range(3):
        quota.check(users[0])
        assert quota.charge(users[0]) is None
    assert store.questions_used(users[0], DAY) == 0
    assert store.charge_question(users[0], DAY, 0) is False  # to the store, 0 allows none


def test_an_account_that_does_not_exist_cannot_be_charged(store):
    with pytest.raises(UnknownUser):
        store.charge_question(999, DAY, 5)


def test_deleting_an_account_removes_its_usage_only(store, users):
    alice, bob = users
    for user in users:
        store.charge_question(user, DAY, 5)
    store.delete_user(alice)
    with store.engine.connect() as conn:
        rows = conn.exec_driver_sql("SELECT user_id FROM ask_usage").fetchall()
    assert rows == [(bob,)]


def test_the_count_survives_a_restart(tmp_path):
    first = new_store(tmp_path / "t.db")
    alice = first.create_user("alice").id
    DailyQuota(first, 1, clock=Clock(NOON)).charge(alice)
    first.engine.dispose()
    second = new_store(tmp_path / "t.db")
    with pytest.raises(DailyQuotaUsed):
        DailyQuota(second, 1, clock=Clock(NOON)).charge(alice)
    second.engine.dispose()


@pytest.mark.parametrize("already", [0, 1])
def test_simultaneous_charges_cannot_spend_the_same_place(tmp_path, already):
    # Separate engines, so separate connections really do race for the file.
    stores = [new_store(tmp_path / "t.db") for _ in range(6)]
    alice = stores[0].create_user("alice").id
    for _ in range(already):  # with and without the day's row in place
        stores[0].charge_question(alice, DAY, 4)
    for _ in range(5):
        results = run_together(24, lambda i: stores[i % 6].charge_question(alice, DAY, 4))
        assert sorted(results, key=repr) == [False] * (20 + already) + [True] * (4 - already)
        assert stores[0].questions_used(alice, DAY) == 4
        with stores[0].engine.begin() as conn:
            conn.exec_driver_sql("DELETE FROM ask_usage")
        for _ in range(already):
            stores[0].charge_question(alice, DAY, 4)
    for each in stores:
        each.engine.dispose()


# --- what a question costs -------------------------------------------------------------------


class World:
    """One user with a book, and every limit, with injected clocks."""

    def __init__(self, store, burst=5, daily=5):
        self.store = store
        self.user = store.create_user("reader").id
        self.library = store.for_user(self.user)
        self.library.import_books([Book(source_id="B1", title="Dune")])
        self.bucket, self.seconds = bucket(burst)
        self.now = Clock(NOON)
        self.quota = DailyQuota(store, daily, clock=self.now)
        self.cache = ModelCache()
        self.gate = Slots(self)

    def ask(self, question="Which books do I have?", provider=None, **overrides):
        parts = {"gate": self.gate, "cache": self.cache, "bucket": self.bucket, "quota": self.quota}
        parts.update(overrides)
        service = AskService(provider or Model(self), **parts)
        return service.run(self.user, self.library, question)

    def used(self, day=DAY):
        return self.store.questions_used(self.user, day)

    def tokens(self):
        """How many tokens are left (looked at without spending them)."""
        before = dict(self.bucket._full_at)
        left = taken(self.bucket, self.user)
        self.bucket._full_at = before
        return left


class Model(FakeProvider):
    def __init__(self, world, plan=LIST, text=TEXT):
        super().__init__(plan, text)
        self.world = world

    def generate(self, prompt, system=None, schema=None, max_tokens=None):
        stage = "route" if schema is not None else "write"
        self.world.gate.events.append(f"{stage}:{self.world.used()}")
        return super().generate(prompt, system, schema, max_tokens)


class Slots:
    """Stands in for the gate; notes the quota count at each step."""

    def __init__(self, world):
        self.world, self.events, self.refuse, self.on_entry = world, [], None, None

    @contextmanager
    def slot(self, user_id):
        if self.refuse:
            raise self.refuse(7)
        self.events.append(f"taken:{self.world.used()}")
        if self.on_entry:
            self.on_entry()
        try:
            yield
        finally:
            self.events.append("released")


@pytest.fixture
def world(store):
    return World(store)


def test_a_question_is_charged_once_after_admission_and_before_the_model(world):
    world.ask()
    assert world.gate.events == ["taken:0", "route:1", "write:1", "released"]
    assert (world.used(), world.tokens()) == (1, 4)


def test_a_retried_plan_is_still_one_question(world):
    world.ask(provider=FakeProvider(["nonsense", LIST], TEXT))
    assert (world.used(), world.tokens()) == (1, 4)


def test_a_cached_question_costs_a_token_but_no_quota(world):
    world.ask()
    answer = world.ask()
    assert answer.draft_cached
    assert (world.used(), world.tokens()) == (1, 3)


def test_a_question_that_only_needs_the_writer_is_charged(world):
    world.ask()
    answer = world.ask("which books do i have?")
    assert answer.plan_cached and not answer.draft_cached
    assert (world.used(), world.tokens()) == (2, 3)


def test_with_the_quota_used_up_cached_answers_still_come(store):
    world = World(store, daily=1)
    world.ask()
    world.gate.events.clear()
    with pytest.raises(DailyQuotaUsed):
        world.ask("Something new?")
    assert world.gate.events == []  # refused before waiting in line or reaching the model
    assert world.ask().draft_cached
    assert (world.used(), world.tokens()) == (1, 2)  # the refused question cost a token too


def test_the_quota_can_refuse_at_the_writer_call(store):
    world = World(store, daily=1)
    world.ask()
    with pytest.raises(DailyQuotaUsed):
        world.ask("which books do i have?")  # plan cached, draft not


def test_losing_the_last_place_while_waiting_gives_the_slot_back(store):
    world = World(store, daily=1)
    world.gate.on_entry = lambda: store.charge_question(world.user, DAY, 1)
    with pytest.raises(DailyQuotaUsed):
        world.ask()
    assert world.gate.events == ["taken:0", "released"]
    assert world.used() == 1


def test_an_empty_bucket_stops_a_question_before_anything_else(store):
    world = World(store, burst=1)
    world.ask()
    world.gate.events.clear()
    for question in ("Which books do I have?", "Something new?"):  # cached or not
        with pytest.raises(AskingTooFast):
            world.ask(question)
    assert world.gate.events == [] and world.used() == 1
    world.seconds.now += 12
    assert world.ask().draft_cached


@pytest.mark.parametrize("refused", [QueueFull, WaitedTooLong, AlreadyAsking])
def test_a_question_the_gate_refuses_costs_a_token_but_no_quota(world, refused):
    world.gate.refuse = refused
    with pytest.raises(refused):
        world.ask()
    assert (world.used(), world.tokens()) == (0, 4)


class Failing:
    model = "fake"

    def __init__(self, error, before=lambda: None):
        self.error, self.before = error, before

    def generate(self, *args, **kwargs):
        self.before()
        raise self.error


@pytest.mark.parametrize(
    "error, raised",
    [(httpx2.ConnectError("down"), ModelUnavailable), (httpx2.ReadTimeout("slow"), ModelTimedOut)],
)
def test_a_question_the_model_fails_costs_nothing(world, error, raised):
    world.ask()
    with pytest.raises(raised):
        world.ask("Something new?", Failing(error))
    assert (world.used(), world.tokens()) == (1, 4)  # only the first question is paid for
    assert world.gate.events[-1] == "released"


def test_an_outage_never_runs_into_a_limit(store):
    world = World(store, burst=1, daily=1)
    for _ in range(5):
        with pytest.raises(ModelUnavailable):
            world.ask(provider=Failing(httpx2.ConnectError("down")))
    assert world.ask().grounded


def test_the_refund_goes_to_the_day_that_was_charged(world):
    def midnight_passes():
        world.now.now += timedelta(days=1)

    store, tomorrow = world.store, date(2026, 3, 2)
    store.charge_question(world.user, tomorrow, 5)
    with pytest.raises(ModelTimedOut):
        world.ask(provider=Failing(httpx2.ReadTimeout("slow"), midnight_passes))
    assert (world.used(DAY), world.used(tomorrow)) == (0, 1)


def test_the_day_charged_is_the_one_on_which_the_slot_arrived(world):
    def midnight_passes():
        world.now.now += timedelta(days=1)

    world.gate.on_entry = midnight_passes
    world.ask(provider=FakeProvider(LIST, TEXT))
    assert (world.used(DAY), world.used(date(2026, 3, 2))) == (0, 1)


def test_a_writer_outage_still_answers_and_is_charged(world):
    class WriterDown(FakeProvider):
        def generate(self, prompt, system=None, schema=None, max_tokens=None):
            if schema is None:
                raise httpx2.ConnectError("down")
            return super().generate(prompt, system, schema, max_tokens)

    assert world.ask(provider=WriterDown(LIST)).used_fallback
    assert (world.used(), world.tokens()) == (1, 4)


def test_a_bug_in_the_pipeline_stays_charged(world):
    with pytest.raises(RuntimeError, match="a bug"):
        world.ask(provider=Failing(RuntimeError("a bug")))
    assert (world.used(), world.tokens()) == (1, 4)


def test_an_empty_library_costs_nothing(world):
    world.library.import_books([])
    for _ in range(10):
        with pytest.raises(EmptyLibrary):
            world.ask()
    assert (world.used(), world.tokens()) == (0, 5)


@pytest.mark.parametrize("missing", ["gate", "cache", "bucket", "quota"])
def test_each_limit_works_without_the_others(world, missing):
    world.ask(**{missing: None})
    with pytest.raises(ModelUnavailable):
        world.ask("Something new?", Failing(httpx2.ConnectError("down")), **{missing: None})
    assert world.used() == (0 if missing == "quota" else 1)
    assert world.tokens() == (5 if missing == "bucket" else 4)


# --- settings --------------------------------------------------------------------------------


def test_the_defaults():
    settings = Settings(_env_file=None)
    assert (settings.ask_burst, settings.ask_refill_seconds, settings.ask_daily_quota) == (
        5, 12.0, 200,
    )


def test_the_bucket_comes_from_the_settings(monkeypatch):
    monkeypatch.setenv("L_SPACE_ASK_BURST", "2")
    monkeypatch.setenv("L_SPACE_ASK_REFILL_SECONDS", "30")
    limiter = TokenBucket.from_settings(Settings(_env_file=None))
    assert (limiter.capacity, limiter.refill_seconds) == (2, 30.0)


@pytest.mark.parametrize(
    "bad",
    [
        {"ask_burst": -1},
        {"ask_daily_quota": -1},
        {"ask_refill_seconds": 0},
        {"ask_refill_seconds": -1},
        {"ask_refill_seconds": float("inf")},
    ],
)
def test_impossible_limits_are_refused(bad):
    with pytest.raises(ValueError):
        Settings(_env_file=None, **bad)
