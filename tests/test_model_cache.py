"""The model-output cache: which calls are skipped, what is worth keeping, and why nothing
needs to be invalidated."""

import time
from contextlib import contextmanager

import httpx2
import pytest

from fakes import FakeProvider
from l_space.ask.answer import _writer_prompt, answer_question
from l_space.ask.cache import ModelCache, normalize_question
from l_space.ask.executor import execute
from l_space.ask.gate import QueueFull
from l_space.ask.plan import QueryPlan
from l_space.ask.service import AskService, ModelTimedOut, ModelUnavailable
from l_space.core.settings import Settings
from l_space.library.models import Book
from stores import new_store

LIST = '{"op": "list_books"}'
COUNT = '{"op": "count_books"}'
QUESTION = "Which books do I have?"
TEXT = "You have Dune and Emma."


def book(source_id, title, **kw):
    return Book(source_id=source_id, title=title, **kw)


BOOKS = [book("B1", "Dune"), book("B2", "Emma")]


@pytest.fixture
def mine():
    """A library of two books that the test may change."""
    store = new_store()
    library = store.for_user(store.default_owner().id)
    library.import_books(BOOKS)
    yield library
    store.engine.dispose()


def model(plan=LIST, text=TEXT, name="fake"):
    return FakeProvider(plan, text, model=name)


class MustNotBeCalled:
    def __init__(self, name="fake"):
        self.model = name

    def generate(self, *args, **kwargs):
        pytest.fail("the model was called for output that should have been cached")


class Slots:
    """Stands in for the gate and records what happens to it."""

    def __init__(self, refuse=False):
        self.events, self.refuse = [], refuse

    @contextmanager
    def slot(self, user_id):
        if self.refuse:
            raise QueueFull(7)
        self.events.append("taken")
        try:
            yield
        except BaseException as exc:
            self.events.append(f"failed:{type(exc).__name__}")
            raise
        finally:
            self.events.append("released")


def ask(library, cache, provider, question=QUESTION, router=None, gate=None):
    return AskService(provider, router, gate, cache).run(library.user_id, library, question)


def calls(provider):
    return len(provider.plan_calls), len(provider.write_calls)


# --- a repeat --------------------------------------------------------------------------------


def test_a_repeated_question_needs_no_model_call(mine):
    cache = ModelCache()
    first = ask(mine, cache, model())
    again = ask(mine, cache, MustNotBeCalled())
    assert (first.plan_cached, first.draft_cached) == (False, False)
    assert (again.plan_cached, again.draft_cached) == (True, True)
    assert again.grounded and not again.used_fallback and again.text == TEXT
    exclude = {"plan_cached", "draft_cached", "timings_ms"}
    assert again.model_dump(exclude=exclude) == first.model_dump(exclude=exclude)


def test_the_timings_are_this_requests_own(mine):
    class Slow(FakeProvider):
        def generate(self, *args, **kwargs):
            time.sleep(0.2)
            return super().generate(*args, **kwargs)

    cache = ModelCache()
    first = ask(mine, cache, Slow(LIST, TEXT))
    again = ask(mine, cache, MustNotBeCalled())
    assert first.timings_ms["route"] >= 200 and first.timings_ms["write"] >= 200
    assert set(again.timings_ms) == {"route", "write"} and max(again.timings_ms.values()) < 100


def test_the_library_is_read_every_time(mine, monkeypatch):
    cache = ModelCache()
    ask(mine, cache, model())
    reads = []
    original = type(mine).filter_books
    monkeypatch.setattr(
        type(mine), "filter_books", lambda self, *a: reads.append(1) or original(self, *a)
    )
    ask(mine, cache, MustNotBeCalled())
    assert reads == [1]


def test_without_a_cache_every_question_reaches_the_model(mine):
    provider = model()
    for _ in range(2):
        answer = AskService(provider).run(mine.user_id, mine, QUESTION)
        assert not answer.plan_cached and not answer.draft_cached
    assert calls(provider) == (2, 2)


def test_the_pipeline_alone_uses_no_cache(mine):
    provider = model()
    for _ in range(2):
        answer_question(QUESTION, mine, provider)
    assert calls(provider) == (2, 2)


# --- plans -----------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "variant", ["which books do i have?", "  WHICH   books \n do I\thave?  "]
)
def test_case_and_spacing_share_a_plan_but_the_writer_sees_the_new_wording(mine, variant):
    cache = ModelCache()
    ask(mine, cache, model())
    provider = model()
    answer = ask(mine, cache, provider, variant)
    assert (answer.plan_cached, answer.draft_cached) == (True, False)
    assert calls(provider) == (0, 1) and variant in provider.write_calls[0]
    assert answer.question == variant


@pytest.mark.parametrize(
    "other", ["Which books do I have", "Which book do I have?", "Whichbooks do I have?"]
)
def test_punctuation_and_words_need_a_new_plan(mine, other):
    cache = ModelCache()
    ask(mine, cache, model())
    assert not ask(mine, cache, model(), other).plan_cached


def test_composed_and_decomposed_letters_are_the_same_question():
    assert normalize_question("Renée") == normalize_question("Renée")
    assert normalize_question("x²") != normalize_question("x2")  # not compatibility folding


def test_one_users_routing_serves_another_but_the_draft_is_their_own(two_users):
    _, alice, bob = two_users
    cache = ModelCache()
    ask(alice, cache, model(text="Only Alice."))
    provider = model(text="Only Bob.")
    answer = ask(bob, cache, provider)
    assert (answer.plan_cached, answer.draft_cached) == (True, False)
    assert calls(provider) == (0, 1)
    assert answer.text == "Only Bob." and "Alice" not in repr(answer.rows)


def test_identical_libraries_still_do_not_share_drafts():
    store = new_store()
    a, b = (store.for_user(store.create_user(name).id) for name in ("a", "b"))
    for library in (a, b):
        library.import_books(BOOKS)
    cache = ModelCache()
    ask(a, cache, model())
    provider = model()
    assert not ask(b, cache, provider).draft_cached  # the very same prompt, another user
    assert provider.write_calls and len(cache.drafts) == 2


def test_a_plan_belongs_to_the_router_model(mine):
    cache = ModelCache()
    ask(mine, cache, model(), router=model(name="r1"))
    assert ask(mine, cache, model(), router=model(name="r1")).plan_cached
    assert not ask(mine, cache, model(), router=model(name="r2")).plan_cached
    assert not ask(mine, cache, model()).plan_cached  # now the writer routes


def test_a_router_that_is_the_writer_is_the_same_setup_as_no_router(mine):
    cache = ModelCache()
    ask(mine, cache, model())
    assert ask(mine, cache, MustNotBeCalled(), router=MustNotBeCalled()).plan_cached


def test_changing_the_writer_keeps_the_plan_and_rewrites_the_draft(mine):
    cache = ModelCache()
    router = model(name="r")
    ask(mine, cache, model(name="w1"), router=router)
    writer = model(name="w2")
    answer = ask(mine, cache, writer, router=MustNotBeCalled("r"))
    assert (answer.plan_cached, answer.draft_cached) == (True, False)
    assert len(writer.write_calls) == 1


@pytest.mark.parametrize(
    "plan",
    [
        pytest.param('{"op": "unsupported", "reason": "No plots."}', id="unsupported"),
        pytest.param('{"op": "count_books", "reason": "Not recorded."}', id="contradictory"),
        pytest.param('{"op": "count_books", "author": "Nobody"}', id="no-results"),
    ],
)
def test_an_answer_that_needs_no_writer_needs_no_model_the_second_time(mine, plan):
    cache, gate = ModelCache(), Slots()
    first = ask(mine, cache, model(plan))
    again = ask(mine, cache, MustNotBeCalled(), gate=gate)
    assert again.plan_cached and not again.draft_cached and gate.events == []
    assert (again.text, again.abstained, again.total) == (first.text, first.abstained, 0)
    assert len(cache.drafts) == 0


def test_callers_cannot_change_a_kept_plan():
    cache = ModelCache()
    plan = QueryPlan(op="count_books")
    cache.keep_plan("m", "q", plan)
    plan.op = "series_gaps"
    kept = cache.plan("m", "q")
    assert kept.op == "count_books"
    kept.op = "in_progress"
    assert cache.plan("m", "q").op == "count_books"


def test_an_invalid_plan_is_not_kept(mine):
    cache = ModelCache()
    assert ask(mine, cache, model("nonsense")).router_error
    assert len(cache.plans) == 0
    better = ask(mine, cache, model())
    assert better.grounded and not better.plan_cached


def test_a_plan_made_valid_by_the_retry_is_kept(mine):
    cache = ModelCache()
    ask(mine, cache, FakeProvider(["nonsense", LIST], TEXT))
    assert ask(mine, cache, MustNotBeCalled()).plan_cached


# --- drafts ----------------------------------------------------------------------------------


class WriterDown(FakeProvider):
    def generate(self, prompt, system=None, schema=None, max_tokens=None):
        if schema is None:
            raise httpx2.ConnectError("down")
        return super().generate(prompt, system, schema, max_tokens)


@pytest.mark.parametrize(
    "provider, check",
    [
        pytest.param(WriterDown(LIST), lambda a: a.used_fallback, id="writer-failed"),
        pytest.param(model(text="   "), lambda a: a.used_fallback, id="writer-empty"),
        pytest.param(
            model(text="You have 97 books."), lambda a: a.grounded is False, id="ungrounded"
        ),
    ],
)
def test_a_rejected_draft_is_not_kept_but_its_plan_is(mine, provider, check):
    cache = ModelCache()
    assert check(ask(mine, cache, provider))
    assert (len(cache.plans), len(cache.drafts)) == (1, 0)
    retry = model()
    better = ask(mine, cache, retry)
    assert better.grounded and calls(retry) == (0, 1)


def test_a_cached_draft_is_checked_again(mine):
    cache = ModelCache()
    plan = QueryPlan(op="list_books")
    prompt = _writer_prompt(QUESTION, execute(plan, mine))
    cache.keep_plan("fake", QUESTION, plan)
    cache.keep_draft(mine.user_id, "fake", prompt, "You also own 97 books.")
    answer = ask(mine, cache, MustNotBeCalled())
    assert answer.draft_cached and answer.grounded is False and answer.used_fallback
    assert "97" not in answer.text


@pytest.mark.parametrize(
    "books",
    [
        pytest.param([*BOOKS, book("B3", "Ivanhoe")], id="added"),
        pytest.param([BOOKS[0], book("B2", "Emma", narrators=["New Voice"])], id="updated"),
        pytest.param([BOOKS[0]], id="removed"),
    ],
)
def test_an_import_that_changes_the_rows_calls_the_writer_again(mine, books):
    cache = ModelCache()
    ask(mine, cache, model())
    mine.import_books(books)
    writer = model(text="Dune is one of them.")
    answer = ask(mine, cache, writer)
    assert (answer.plan_cached, answer.draft_cached) == (True, False)
    assert calls(writer) == (0, 1) and len(answer.rows) == len(books)


@pytest.mark.parametrize(
    "books",
    [
        pytest.param(BOOKS, id="identical"),
        pytest.param(
            [BOOKS[0], book("B2", "Emma", raw={"Rating": "4.7"})], id="unused-column-changed"
        ),
    ],
)
def test_an_import_that_leaves_the_rows_alone_keeps_the_draft(mine, books):
    cache = ModelCache()
    ask(mine, cache, model())
    mine.import_books(books)
    assert ask(mine, cache, MustNotBeCalled()).draft_cached


def test_going_back_to_earlier_rows_finds_the_earlier_draft(mine):
    cache = ModelCache()
    ask(mine, cache, model())
    mine.import_books([BOOKS[0]])
    ask(mine, cache, model(text="Dune."))
    mine.import_books(BOOKS)
    assert ask(mine, cache, MustNotBeCalled()).text == TEXT


@pytest.mark.parametrize(
    "error, raised",
    [(httpx2.ConnectError("down"), ModelUnavailable), (httpx2.ReadTimeout("slow"), ModelTimedOut)],
)
def test_a_router_outage_keeps_nothing(mine, error, raised):
    class Failing:
        model = "fake"

        def generate(self, *args, **kwargs):
            raise error

    cache = ModelCache()
    with pytest.raises(raised):
        ask(mine, cache, Failing())
    assert (len(cache.plans), len(cache.drafts)) == (0, 0)


def test_with_the_plan_cached_a_writer_outage_still_answers(mine):
    cache = ModelCache()
    ask(mine, cache, model())
    mine.import_books([BOOKS[0]])
    answer = ask(mine, cache, WriterDown(LIST))
    assert answer.plan_cached and answer.used_fallback and "Dune" in answer.text


# --- the gate --------------------------------------------------------------------------------


def logging_model(gate, **kw):
    class Logging(FakeProvider):
        def generate(self, prompt, system=None, schema=None, max_tokens=None):
            gate.events.append("route" if schema is not None else "write")
            return super().generate(prompt, system, schema, max_tokens)

    return Logging(kw.get("plan", LIST), TEXT)


def test_one_slot_covers_both_calls(mine):
    gate = Slots()
    ask(mine, ModelCache(), logging_model(gate), gate=gate)
    assert gate.events == ["taken", "route", "write", "released"]


def test_with_the_plan_cached_the_slot_is_taken_only_to_write(mine, monkeypatch):
    cache, gate = ModelCache(), Slots()
    ask(mine, cache, model())
    mine.import_books([BOOKS[0]])
    original = type(mine).filter_books

    def read(self, *args):
        gate.events.append("read")
        return original(self, *args)

    monkeypatch.setattr(type(mine), "filter_books", read)
    ask(mine, cache, logging_model(gate), gate=gate)
    assert gate.events == ["read", "taken", "write", "released"]


def test_a_fully_cached_question_never_reaches_the_gate(mine):
    cache = ModelCache()
    ask(mine, cache, model())
    answer = ask(mine, cache, MustNotBeCalled(), gate=Slots(refuse=True))
    assert answer.draft_cached


@pytest.mark.parametrize("stage", ["route", "write"])
def test_the_wait_for_a_slot_is_not_part_of_the_timings(mine, stage):
    class SlowToEnter(Slots):
        @contextmanager
        def slot(self, user_id):
            time.sleep(0.2)
            with super().slot(user_id):
                yield

    cache = ModelCache()
    if stage == "write":  # plan cached, rows changed: the wait comes just before the writer
        ask(mine, cache, model())
        mine.import_books([BOOKS[0]])
    gate = SlowToEnter()
    answer = ask(mine, cache, model(), gate=gate)
    assert gate.events == ["taken", "released"]
    assert max(answer.timings_ms["route"], answer.timings_ms["write"]) < 100
    assert answer.timings_ms["queue_wait"] >= 200


@pytest.mark.parametrize("stage", ["route", "write"])
def test_the_gate_can_refuse_at_either_call(mine, stage):
    cache = ModelCache()
    if stage == "write":
        ask(mine, cache, model())
        mine.import_books([BOOKS[0]])
    with pytest.raises(QueueFull):
        ask(mine, cache, MustNotBeCalled(), gate=Slots(refuse=True))
    assert len(cache.drafts) == (stage == "write")  # nothing new was made


@pytest.mark.parametrize("stage", ["route", "write"])
def test_the_gate_hears_of_a_failure_and_gets_its_slot_back(mine, stage):
    class Breaks(FakeProvider):
        def generate(self, prompt, system=None, schema=None, max_tokens=None):
            if (schema is None) == (stage == "write"):
                raise RuntimeError("a bug")
            return super().generate(prompt, system, schema, max_tokens)

    gate = Slots()
    with pytest.raises(RuntimeError, match="a bug"):
        ask(mine, ModelCache(), Breaks(LIST, TEXT), gate=gate)
    assert gate.events == ["taken", "failed:RuntimeError", "released"]


# --- size ------------------------------------------------------------------------------------


def test_the_least_recently_used_entry_is_dropped_first():
    cache = ModelCache(3)
    for n in (1, 2, 3):
        cache.keep_draft(1, "m", f"p{n}", f"d{n}")
    assert cache.draft(1, "m", "p1") == "d1"  # reading counts as use
    cache.keep_draft(1, "m", "p4", "d4")
    assert [key[2] for key in cache.drafts._entries] == ["p3", "p1", "p4"]
    cache.keep_draft(1, "m", "p3", "d3")  # so does writing again
    cache.keep_draft(1, "m", "p5", "d5")
    assert [key[2] for key in cache.drafts._entries] == ["p4", "p3", "p5"]


def test_each_kind_has_its_own_room():
    cache = ModelCache(2)
    cache.keep_plan("m", "q", QueryPlan(op="count_books"))
    for n in range(5):
        cache.keep_draft(1, "m", f"p{n}", "d")
    assert (len(cache.plans), len(cache.drafts)) == (1, 2)


def test_a_size_of_zero_keeps_nothing(mine):
    cache = ModelCache(0)
    provider = model()
    for _ in range(2):
        ask(mine, cache, provider)
    assert calls(provider) == (2, 2) and (len(cache.plans), len(cache.drafts)) == (0, 0)


def test_the_size_comes_from_the_settings(monkeypatch):
    assert ModelCache.from_settings(Settings(_env_file=None)).plans.max_entries == 1000
    monkeypatch.setenv("L_SPACE_LLM_CACHE_SIZE", "7")
    cache = ModelCache.from_settings(Settings(_env_file=None))
    assert (cache.plans.max_entries, cache.drafts.max_entries) == (7, 7)
    with pytest.raises(ValueError):
        Settings(_env_file=None, llm_cache_size=-1)
