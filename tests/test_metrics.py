"""What is reported about each question: the log line, the counters and ``GET /admin/metrics``."""

import json
import logging
import threading
from contextlib import contextmanager
from datetime import UTC, datetime

import httpx2
import pytest
from fastapi.testclient import TestClient

from fakes import FakeProvider
from l_space.accounts import set_password
from l_space.api.routes import get_provider
from l_space.ask.cache import ModelCache
from l_space.ask.gate import AlreadyAsking, LlmGate, QueueFull, WaitedTooLong
from l_space.ask.metrics import OUTCOMES, AskMetrics, QuestionReport
from l_space.ask.ratelimit import AskingTooFast, DailyQuota, DailyQuotaUsed, TokenBucket
from l_space.ask.service import AskService, EmptyLibrary, ModelTimedOut, ModelUnavailable
from l_space.core.settings import get_settings
from l_space.library.models import Book
from l_space.library.store import LibraryStore, UnknownUser
from l_space.main import create_app
from stores import new_store

LIST = '{"op": "list_books"}'
TEXT = "You have Xylophone Dreams."
QUESTION = "Which zanzibar books do I have?"
TITLE = "Xylophone Dreams"
LOGGER = "l_space.ask.questions"


class Clock:
    def __init__(self):
        self.now = 100.0

    def __call__(self):
        return self.now


class Model(FakeProvider):
    """Takes ``seconds`` of the injected clock for each call."""

    def __init__(self, clock=None, seconds=0.0, plan=LIST, text=TEXT):
        super().__init__(plan, text)
        self.clock, self.seconds = clock, seconds

    def generate(self, prompt, system=None, schema=None, max_tokens=None):
        if self.clock:
            self.clock.now += self.seconds
        return super().generate(prompt, system, schema, max_tokens)


class Failing:
    model = "fake"

    def __init__(self, error):
        self.error = error

    def generate(self, *args, **kwargs):
        raise self.error


class Gate:
    """A gate that makes every question wait ``wait`` seconds of the injected clock, then lets
    it in (``depth`` ahead of it) or refuses it."""

    def __init__(self, clock, wait=0.0, depth=0, refuse=None):
        self.clock, self.wait, self.depth, self.refuse = clock, wait, depth, refuse

    @contextmanager
    def slot(self, user_id):
        self.clock.now += self.wait
        if self.refuse:
            raise self.refuse(7, self.depth)
        yield self.depth


class World:
    def __init__(self):
        self.store = new_store()
        self.user = self.store.create_user("reader").id
        self.library = self.store.for_user(self.user)
        self.library.import_books([Book(source_id="B1", title=TITLE)])
        self.clock = Clock()
        self.metrics = AskMetrics()
        self.cache = ModelCache()

    def ask(self, provider=None, question=QUESTION, gate=None, **parts):
        service = AskService(
            provider or Model(self.clock),
            gate=gate or Gate(self.clock),
            cache=parts.pop("cache", self.cache),
            metrics=self.metrics,
            clock=self.clock,
            **parts,
        )
        return service.run(self.user, self.library, question)


@pytest.fixture
def world():
    world = World()
    yield world
    world.store.engine.dispose()


@pytest.fixture
def lines(caplog):
    """The question reports logged so far."""
    caplog.set_level(logging.INFO, logger=LOGGER)

    def read():
        records = [r for r in caplog.records if r.name == LOGGER]
        assert all(r.levelno == logging.INFO for r in records)
        assert all(r.getMessage().startswith("question {") for r in records)
        assert all("\n" not in r.getMessage() for r in records)
        return [json.loads(r.getMessage().removeprefix("question ")) for r in records]

    return read


# --- one line per question -------------------------------------------------------------------


def test_the_line_says_how_the_question_went(world, lines):
    answer = world.ask(Model(world.clock, 2.0), gate=Gate(world.clock, wait=1.5, depth=2))
    assert lines() == [
        {
            "user_id": world.user,
            "outcome": "answered",
            "queue_depth": 2,
            "queue_wait_ms": 1500.0,
            "total_ms": 5500.0,  # the wait and two calls
            "model_called": True,
            "plan_cached": False,
            "draft_cached": False,
        }
    ]
    assert answer.timings_ms["queue_wait"] == 1500.0


def test_a_question_that_never_came_to_the_gate_has_no_wait(world, lines):
    world.ask()
    answer = world.ask(gate=Gate(world.clock, wait=9.0))
    line = lines()[-1]
    assert (line["queue_depth"], line["queue_wait_ms"], line["model_called"]) == (None, None, False)
    assert (line["plan_cached"], line["draft_cached"]) == (True, True)
    assert "queue_wait" not in answer.timings_ms


def test_without_a_gate_there_is_no_wait_to_report(world, lines):
    answer = AskService(Model()).run(world.user, world.library, QUESTION)
    assert "queue_wait" not in answer.timings_ms
    assert lines()[0]["queue_wait_ms"] is None and lines()[0]["model_called"] is True


def failures():
    clock_free = [
        ("model_unavailable", ModelUnavailable, {"provider": Failing(httpx2.ConnectError("x"))}),
        ("model_timeout", ModelTimedOut, {"provider": Failing(httpx2.ReadTimeout("x"))}),
        ("error", RuntimeError, {"provider": Failing(RuntimeError("x"))}),
        ("account_deleted", UnknownUser, {"provider": Failing(UnknownUser(1))}),
    ]
    return [pytest.param(*case, id=case[0]) for case in clock_free]


@pytest.mark.parametrize("outcome, raised, parts", failures())
def test_a_failed_question_is_logged_and_counted(world, lines, outcome, raised, parts):
    with pytest.raises(raised):
        world.ask(**parts, gate=Gate(world.clock, wait=0.25))
    (line,) = lines()
    assert (line["outcome"], line["queue_wait_ms"], line["model_called"]) == (outcome, 250.0, True)
    snapshot = world.metrics.snapshot()
    assert snapshot.asked == snapshot.outcomes[outcome] == 1
    assert snapshot.queue_wait_ms.samples == 1  # it did wait, whatever came after
    assert snapshot.total_ms.samples == 0 and snapshot.answered_without_model == 0


@pytest.mark.parametrize(
    "refuse, outcome, waits",
    [(QueueFull, "queue_full", 0), (AlreadyAsking, "already_asking", 0),
     (WaitedTooLong, "waited_too_long", 1)],
)
def test_a_question_the_gate_refuses(world, lines, refuse, outcome, waits):
    with pytest.raises(refuse):
        world.ask(gate=Gate(world.clock, wait=3.0, depth=1, refuse=refuse))
    (line,) = lines()
    assert (line["outcome"], line["queue_depth"], line["queue_wait_ms"]) == (outcome, 1, 3000.0)
    assert line["model_called"] is False
    snapshot = world.metrics.snapshot()
    assert snapshot.outcomes[outcome] == 1
    # Only a question that stood in the queue says anything about how long the wait is.
    assert snapshot.queue_wait_ms.samples == waits
    assert snapshot.total_ms.samples == 0


def test_the_limits_and_an_empty_library_are_outcomes_too(world, lines):
    bucket = TokenBucket(1, 60)
    world.ask(bucket=bucket)
    with pytest.raises(AskingTooFast):
        world.ask(bucket=bucket)
    quota = DailyQuota(world.store, 1)
    world.ask(quota=quota, question="Another one?")
    with pytest.raises(DailyQuotaUsed):
        world.ask(quota=quota, question="A third one?")
    world.library.import_books([])
    with pytest.raises(EmptyLibrary):
        world.ask()
    assert [line["outcome"] for line in lines()] == [
        "answered", "too_fast", "answered", "quota_used", "empty_library",
    ]
    for line in (lines()[1], lines()[3], lines()[4]):
        assert (line["queue_wait_ms"], line["model_called"]) == (None, False)


def test_losing_the_last_of_the_quota_in_the_queue_calls_no_model(world, lines):
    quota = DailyQuota(world.store, 1)

    class Taken(Gate):
        @contextmanager
        def slot(self, user_id):
            quota.charge(user_id)
            yield 0

    with pytest.raises(DailyQuotaUsed):
        world.ask(gate=Taken(world.clock), quota=quota)
    assert (lines()[0]["outcome"], lines()[0]["model_called"]) == ("quota_used", False)


def test_a_reused_plan_is_reported_even_when_the_writer_is_refused(world, lines):
    world.ask()
    world.library.import_books([Book(source_id="B2", title=TITLE)])
    world.library.import_books([Book(source_id="B1", title=TITLE), Book(source_id="B2", title="C")])
    with pytest.raises(QueueFull):
        world.ask(gate=Gate(world.clock, refuse=QueueFull))
    line = lines()[-1]
    assert (line["plan_cached"], line["draft_cached"], line["model_called"]) == (True, False, False)
    assert world.metrics.snapshot().plan_hits == 1


def test_neither_the_line_nor_the_counts_hold_questions_or_books(world, caplog):
    caplog.set_level(logging.DEBUG)
    world.ask()
    world.ask()
    with pytest.raises(RuntimeError):
        world.ask(Failing(RuntimeError(f"{QUESTION} {TITLE}")), question="zanzibar again?")
    with pytest.raises(ModelUnavailable):
        world.ask(Failing(httpx2.ConnectError(QUESTION)), question="zanzibar once more?")
    said = "\n".join(r.getMessage() for r in caplog.records if r.name.startswith("l_space"))
    said += world.metrics.snapshot().model_dump_json()
    assert said.count("question {") == 4
    for secret in ("zanzibar", "xylophone", "reader"):
        assert secret not in said.casefold()
    assert all(r.exc_info is None for r in caplog.records if r.name == LOGGER)


# --- the counters ----------------------------------------------------------------------------


def report(outcome="answered", **values):
    return QuestionReport(1, outcome, **values)


def test_nothing_counted_yet():
    moment = datetime(2026, 3, 1, tzinfo=UTC)
    snapshot = AskMetrics(clock=lambda: moment).snapshot()
    assert snapshot.since == moment
    assert snapshot.asked == snapshot.plan_hits == snapshot.draft_hits == 0
    assert snapshot.answered_without_model == 0
    assert list(snapshot.outcomes) == list(OUTCOMES)
    assert set(snapshot.outcomes.values()) == {0}
    for times in (snapshot.queue_wait_ms, snapshot.total_ms):
        assert (times.samples, times.p50, times.p95) == (0, None, None)


def test_hits_and_answers_without_the_model(world):
    world.ask()  # generated
    world.ask()  # both reused
    world.ask(question=QUESTION.upper())  # plan reused, draft written
    world.ask(Model(plan='{"op": "unsupported"}'), question="Why?")
    world.ask(question="Why?")  # a reused "unsupported" plan: nothing to call
    snapshot = world.metrics.snapshot()
    assert (snapshot.asked, snapshot.outcomes["answered"]) == (5, 5)
    assert (snapshot.plan_hits, snapshot.draft_hits) == (3, 1)
    assert snapshot.answered_without_model == 2
    assert snapshot.total_ms.samples == 3  # only those that used the model
    assert snapshot.queue_wait_ms.samples == 3


@pytest.mark.parametrize(
    "values, p50, p95",
    [
        ([7.0], 7.0, 7.0),
        ([2.0, 1.0], 1.0, 2.0),
        ([3.0, 1.0, 2.0], 2.0, 3.0),
        ([float(n) for n in range(100, 0, -1)], 50.0, 95.0),
        ([float(n) for n in range(1, 22)], 11.0, 20.0),
    ],
)
def test_percentiles_are_nearest_rank(values, p50, p95):
    metrics = AskMetrics()
    for value in values:
        metrics.record(report(model_called=True, total_ms=value, queue_wait_ms=value * 2))
    snapshot = metrics.snapshot()
    assert (snapshot.total_ms.p50, snapshot.total_ms.p95) == (p50, p95)
    assert (snapshot.queue_wait_ms.p50, snapshot.queue_wait_ms.p95) == (p50 * 2, p95 * 2)


def test_a_wait_of_zero_is_a_sample():
    metrics = AskMetrics()
    metrics.record(report(model_called=True, queue_wait_ms=0.0))
    assert metrics.snapshot().queue_wait_ms.samples == 1


def test_only_the_most_recent_times_are_kept_but_every_question_is_counted():
    metrics = AskMetrics(samples=3)
    for value in (900.0, 900.0, 1.0, 2.0, 3.0):
        metrics.record(report(model_called=True, total_ms=value, queue_wait_ms=value))
    snapshot = metrics.snapshot()
    assert snapshot.asked == 5
    for times in (snapshot.total_ms, snapshot.queue_wait_ms):
        assert (times.samples, times.p50, times.p95) == (3, 2.0, 3.0)


def test_a_thousand_times_are_kept_by_default():
    metrics = AskMetrics()
    for _ in range(1005):
        metrics.record(report(model_called=True, total_ms=1.0, queue_wait_ms=1.0))
    snapshot = metrics.snapshot()
    assert snapshot.total_ms.samples == snapshot.queue_wait_ms.samples == 1000


def test_simultaneous_records_are_all_counted():
    import sys

    metrics, interval = AskMetrics(), sys.getswitchinterval()
    sys.setswitchinterval(1e-6)
    try:
        def work():
            for _ in range(2000):
                metrics.record(report(model_called=True, plan_cached=True, queue_wait_ms=1.0))

        threads = [threading.Thread(target=work) for _ in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(60)
    finally:
        sys.setswitchinterval(interval)
    snapshot = metrics.snapshot()
    assert snapshot.asked == snapshot.plan_hits == 16000


# --- the real gate ---------------------------------------------------------------------------


def test_the_real_gate_says_how_many_were_waiting():
    gate = LlmGate(parallelism=1, queue_depth=2, max_wait=5)
    entered, release, depths = threading.Event(), threading.Event(), {}

    def hold(user_id):
        with gate.slot(user_id) as depth:
            depths[user_id] = depth
            entered.set()
            release.wait(5)

    threads = []
    for user_id, waiting in ((1, 0), (2, 1), (3, 2)):
        threads.append(threading.Thread(target=hold, args=(user_id,), daemon=True))
        threads[-1].start()
        assert entered.wait(5)
        while gate.waiting != waiting:
            pass
    for refused, error in ((4, QueueFull), (2, AlreadyAsking)):
        with pytest.raises(error) as caught, gate.slot(refused):
            pass
        assert caught.value.queue_depth == 2
    release.set()
    for thread in threads:
        thread.join(5)
    assert depths == {1: 0, 2: 0, 3: 1}  # found on arrival, not on getting in


def test_the_real_gate_says_how_many_were_waiting_when_the_wait_ran_out():
    gate = LlmGate(parallelism=1, queue_depth=3, max_wait=0.05)
    with gate.slot(1), pytest.raises(WaitedTooLong) as caught, gate.slot(2):
        pass
    assert caught.value.queue_depth == 0


# --- through the app -------------------------------------------------------------------------

PASSWORD = "correct horse battery"


@pytest.fixture
def api(tmp_path, monkeypatch):
    monkeypatch.setenv("L_SPACE_DB_PATH", str(tmp_path / "t.db"))
    app = create_app()
    app.dependency_overrides[get_provider] = lambda: Model()
    with TestClient(app) as anonymous:
        store = LibraryStore.from_settings(get_settings())
        clients = {}
        for name, admin in (("boss", True), ("alice", False)):
            user = store.create_user(name, is_admin=admin)
            set_password(store, user.id, PASSWORD)
            store.for_user(user.id).import_books([Book(source_id=name, title=TITLE)])
            token = anonymous.post(
                "/auth/token", data={"username": name, "password": PASSWORD}
            ).json()["access_token"]
            clients[name] = TestClient(app, headers={"Authorization": f"Bearer {token}"})
        yield app, anonymous, clients
    store.engine.dispose()


def test_an_administrator_sees_everyones_questions_counted(api, lines):
    _, _, clients = api
    for name in ("alice", "alice", "boss"):
        response = clients[name].post("/ask", json={"question": QUESTION})
        assert response.status_code == 200
    body = clients["boss"].get("/admin/metrics").json()
    assert set(body) == {
        "since", "asked", "outcomes", "plan_hits", "draft_hits", "answered_without_model",
        "queue_wait_ms", "total_ms",
    }
    assert (body["asked"], body["outcomes"]["answered"]) == (3, 3)
    assert (body["plan_hits"], body["draft_hits"], body["answered_without_model"]) == (2, 1, 1)
    assert body["queue_wait_ms"]["samples"] == 2 == body["total_ms"]["samples"]
    assert body["total_ms"]["p50"] >= 0
    assert [line["model_called"] for line in lines()] == [True, False, True]


def test_the_first_answer_reports_its_wait_and_a_cached_one_has_none(api):
    _, _, clients = api
    first, again = (
        clients["alice"].post("/ask", json={"question": QUESTION}).json() for _ in range(2)
    )
    assert set(first["timings_ms"]) == {"route", "write", "queue_wait"}
    assert set(again["timings_ms"]) == {"route", "write"}


def test_only_an_administrator_may_read_the_metrics(api):
    _, anonymous, clients = api
    assert anonymous.get("/admin/metrics").status_code == 401
    assert clients["alice"].get("/admin/metrics").status_code == 403
    assert clients["boss"].get("/admin/metrics").status_code == 200


def test_requests_that_never_become_questions_are_not_counted(api):
    app, anonymous, clients = api
    assert anonymous.post("/ask", json={"question": QUESTION}).status_code == 401
    assert clients["alice"].post("/ask", json={"question": ""}).status_code == 422
    assert app.state.ask_metrics.snapshot().asked == 0


def test_each_app_counts_for_itself(api):
    app, _, clients = api
    clients["alice"].post("/ask", json={"question": QUESTION})
    assert app.state.ask_metrics.snapshot().asked == 1
    assert create_app().state.ask_metrics.snapshot().asked == 0


def test_a_snapshot_and_a_record_never_overlap():
    """Counting and reading take turns: neither goes ahead while the other holds the lock."""
    metrics = AskMetrics()
    for act in (lambda: metrics.record(report()), metrics.snapshot):
        done = threading.Event()

        def run(act=act, done=done):
            act()
            done.set()

        with metrics._lock:
            threading.Thread(target=run, daemon=True).start()
            assert not done.wait(0.2)
        assert done.wait(5)
