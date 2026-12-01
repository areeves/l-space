"""The answer cache: what counts as the same question, what is worth keeping, and what
makes an old answer stop applying."""

from contextlib import contextmanager

import httpx2
import pytest
from sqlalchemy.exc import IntegrityError

from fakes import FakeProvider
from l_space.ask.answer import Answer
from l_space.ask.cache import AnswerCache, CacheKey, normalize_question
from l_space.ask.plan import QueryPlan
from l_space.ask.service import AskService, ModelTimedOut, ModelUnavailable
from l_space.core.settings import Settings
from l_space.library.engine import create_db_engine
from l_space.library.models import Book
from l_space.library.store import UnknownUser
from l_space.library.store_sql import SqlLibraryStore
from stores import new_store

COUNT = '{"op": "count_books"}'
QUESTION = "How many books do I have?"


def book(n, **kw):
    return Book(source_id=f"B{n}", title=kw.pop("title", f"Book {n}"), **kw)


@pytest.fixture
def mine():
    """A library of two books that the test may change."""
    store = new_store()
    library = store.for_user(store.default_owner().id)
    library.import_books([book(1), book(2)])
    yield library
    store.engine.dispose()


def model(plan=COUNT, text="You have 2 books.", name="fake"):
    return FakeProvider(plan, text, model=name)


class MustNotBeCalled:
    def __init__(self, name="fake"):
        self.model = name

    def generate(self, *args, **kwargs):
        pytest.fail("the model was called for an answer that should have been cached")


def ask(library, cache, provider, question=QUESTION, router=None, gate=None):
    return AskService(provider, router, gate, cache).run(library.user_id, library, question)


def is_hit(library, cache, question=QUESTION, **models):
    """Whether this question is answered from the cache. A miss does not add to it."""
    before = set(cache._entries)
    provider = model(name=models.get("writer", "fake"))
    router = model(name=models["router"]) if "router" in models else None
    hit = ask(library, cache, provider, question, router).cached
    for added in set(cache._entries) - before:
        del cache._entries[added]
    return hit


# --- a hit -----------------------------------------------------------------------------------


def test_a_repeated_question_is_answered_without_the_model(mine):
    cache = AnswerCache()
    first = ask(mine, cache, model())
    again = ask(mine, cache, MustNotBeCalled())
    assert (first.cached, again.cached) == (False, True)
    assert again.model_dump(exclude={"cached"}) == first.model_dump(exclude={"cached"})
    assert again.timings_ms == first.timings_ms and set(again.timings_ms) == {"route", "write"}


@pytest.mark.parametrize(
    "variant",
    ["how many books do i have?", "  HOW many\tbooks \n do I have?  ", QUESTION],
)
def test_case_and_spacing_do_not_make_a_new_question(mine, variant):
    cache = AnswerCache()
    ask(mine, cache, model())
    again = ask(mine, cache, MustNotBeCalled(), variant)
    assert again.cached and again.question == variant  # the caller's own wording comes back


@pytest.mark.parametrize(
    "other", ["How many books do I have", "How many book do I have?", "Howmany books do I have?"]
)
def test_punctuation_and_words_do_make_a_new_question(mine, other):
    cache = AnswerCache()
    ask(mine, cache, model())
    assert not is_hit(mine, cache, other)


def test_composed_and_decomposed_letters_are_the_same_question():
    assert normalize_question("Renée") == normalize_question("Renée")
    assert normalize_question("x²") != normalize_question("x2")  # not compatibility folding


def test_a_hit_needs_no_place_in_the_gate(mine):
    class Closed:
        def slot(self, user_id):
            raise AssertionError("a cached answer must not queue")

    cache = AnswerCache()
    ask(mine, cache, model())
    assert ask(mine, cache, MustNotBeCalled(), gate=Closed()).cached


def test_callers_cannot_change_what_is_kept(mine):
    cache = AnswerCache()
    plan = '{"op": "list_books"}'
    first = ask(mine, cache, model(plan, "Book 1 and Book 2."))
    expected = first.model_dump()["rows"]
    first.rows.clear()
    hit = ask(mine, cache, MustNotBeCalled())
    assert hit.rows == expected
    hit.rows[0]["title"] = "changed"
    assert ask(mine, cache, MustNotBeCalled()).rows == expected


def test_without_a_cache_every_question_reaches_the_model(mine):
    provider = model()
    for _ in range(2):
        assert not AskService(provider).run(mine.user_id, mine, QUESTION).cached
    assert len(provider.plan_calls) == 2


# --- what is kept ----------------------------------------------------------------------------


@pytest.mark.parametrize(
    "plan, text, check",
    [
        pytest.param(COUNT, "You have 2 books.", lambda a: a.grounded, id="grounded"),
        pytest.param(
            '{"op": "unsupported", "reason": "No plots."}', "", lambda a: a.abstained,
            id="abstained",
        ),
        pytest.param(
            '{"op": "count_books", "reason": "Not recorded."}', "", lambda a: a.abstained,
            id="contradictory-plan",
        ),
        pytest.param(
            '{"op": "count_books", "author": "Nobody"}', "", lambda a: a.total == 0,
            id="zero-results",
        ),
    ],
)
def test_answers_worth_keeping_are_kept(mine, plan, text, check):
    cache = AnswerCache()
    first = ask(mine, cache, model(plan, text))
    assert check(first) and not first.used_fallback
    assert ask(mine, cache, MustNotBeCalled()).cached


class WriterDown(FakeProvider):
    def generate(self, prompt, system=None, schema=None, max_tokens=None):
        if schema is None:
            raise httpx2.ConnectError("down")
        return super().generate(prompt, system, schema, max_tokens)


@pytest.mark.parametrize(
    "provider, check",
    [
        pytest.param(model("nonsense"), lambda a: a.router_error, id="router-error"),
        pytest.param(WriterDown(COUNT), lambda a: a.used_fallback, id="writer-failed"),
        pytest.param(model(text="   "), lambda a: a.used_fallback, id="writer-empty"),
        pytest.param(
            model(text="You have 97 books."), lambda a: a.grounded is False, id="ungrounded"
        ),
    ],
)
def test_answers_a_retry_might_improve_are_not_kept(mine, provider, check):
    cache = AnswerCache()
    first = ask(mine, cache, provider)
    assert check(first)
    assert len(cache) == 0
    better = ask(mine, cache, model())
    assert better.grounded and not better.cached


@pytest.mark.parametrize(
    "error, raised",
    [(httpx2.ConnectError("down"), ModelUnavailable), (httpx2.ReadTimeout("slow"), ModelTimedOut)],
)
def test_an_outage_leaves_nothing_behind(mine, error, raised):
    class Failing:
        model = "fake"

        def generate(self, *args, **kwargs):
            raise error

    cache = AnswerCache()
    with pytest.raises(raised):
        ask(mine, cache, Failing())
    assert len(cache) == 0


# --- when an old answer stops applying -------------------------------------------------------


def test_two_users_asking_the_same_words_never_share_an_answer(two_users):
    _, alice, bob = two_users
    cache = AnswerCache()
    assert alice.version() == bob.version()  # only the user id tells their keys apart
    alices = ask(alice, cache, model(text="You have 4 books."))
    bobs = ask(bob, cache, model('{"op": "list_books", "author": "Bob Author"}', "Only Bob."))
    assert not bobs.cached
    assert ask(alice, cache, MustNotBeCalled()).rows == alices.rows
    assert ask(bob, cache, MustNotBeCalled()).rows == bobs.rows != alices.rows


def test_a_deleted_accounts_id_is_not_given_to_the_next_one():
    # The cache is keyed on the id and may still hold the old account's answers.
    store = new_store()
    old = store.create_user("old")
    store.delete_user(old.id)
    assert store.create_user("new").id > old.id


@pytest.mark.parametrize(
    "before, after",
    [
        pytest.param({}, {"writer": "other"}, id="writer-and-router-together"),
        pytest.param({"router": "r1"}, {"writer": "other", "router": "r1"}, id="writer-alone"),
        pytest.param({"router": "r1"}, {"router": "r2"}, id="router"),
        pytest.param({}, {"router": "r1"}, id="router-added"),
        pytest.param({"router": "r1"}, {"writer": "r1", "router": "fake"}, id="swapped"),
    ],
)
def test_other_models_do_not_reuse_an_answer(mine, before, after):
    cache = AnswerCache()
    router = model(name=before["router"]) if "router" in before else None
    ask(mine, cache, model(), router=router)
    assert is_hit(mine, cache, **before)
    assert not is_hit(mine, cache, **after)


def test_a_router_that_is_the_writer_is_the_same_setup_as_no_router(mine):
    cache = AnswerCache()
    ask(mine, cache, model())
    assert is_hit(mine, cache, router="fake")


@pytest.mark.parametrize(
    "books",
    [
        pytest.param([book(1), book(2), book(3)], id="added"),
        pytest.param([book(1), book(2, title="Renamed")], id="updated"),
        pytest.param([book(1)], id="removed"),
    ],
)
def test_an_import_that_changes_the_library_retires_its_answers(mine, books):
    cache = AnswerCache()
    ask(mine, cache, model())
    version = mine.version()
    mine.import_books(books)
    assert mine.version() == version + 1  # once per import, however much changed
    assert not is_hit(mine, cache)


def test_an_import_that_changes_nothing_keeps_the_answers(mine):
    cache = AnswerCache()
    ask(mine, cache, model())
    version = mine.version()
    result = mine.import_books([book(2), book(1)])
    assert result.unchanged == 2 and mine.version() == version
    assert is_hit(mine, cache)


def test_versions_start_at_zero_and_belong_to_one_user():
    store = new_store()
    a, b = (store.for_user(store.create_user(name).id) for name in ("a", "b"))
    assert (a.version(), b.version()) == (0, 0)
    a.import_books([])  # nothing to nothing
    assert a.version() == 0
    a.import_books([book(1)])
    a.import_books([book(1), book(2)])
    a.import_books([])
    assert (a.version(), b.version()) == (3, 0)


def test_the_version_and_the_books_change_together_or_not_at_all(mine):
    with mine.engine.begin() as conn:
        conn.exec_driver_sql(
            "CREATE TRIGGER no_bump BEFORE UPDATE OF library_version ON users "
            "BEGIN SELECT RAISE(ABORT, 'no'); END"
        )
    version = mine.version()
    with pytest.raises(IntegrityError):
        mine.import_books([book(3)])
    assert mine.version() == version
    assert [b.title for b in mine.all_books()] == ["Book 1", "Book 2"]


def test_the_version_of_a_deleted_account_is_an_error():
    store = new_store()
    library = store.for_user(store.create_user("gone").id)
    store.delete_user(library.user_id)
    with pytest.raises(UnknownUser):
        library.version()


def test_an_import_by_another_process_is_noticed(tmp_path):
    path = tmp_path / "t.db"
    store = new_store(path)
    served = store.for_user(store.default_owner().id)
    served.import_books([book(1), book(2)])
    cache = AnswerCache()
    ask(served, cache, model())

    other_engine = create_db_engine(f"sqlite:///{path}")  # as the CLI would
    SqlLibraryStore(other_engine).for_user(served.user_id).import_books([book(1)])

    assert not is_hit(served, cache)
    other_engine.dispose()
    store.engine.dispose()


def test_an_answer_overtaken_by_an_import_is_not_kept(mine):
    class ImportsWhileWriting(FakeProvider):
        def generate(self, prompt, system=None, schema=None, max_tokens=None):
            if schema is None:
                mine.import_books([book(1), book(2), book(3)])
            return super().generate(prompt, system, schema, max_tokens)

    cache = AnswerCache()
    answer = ask(mine, cache, ImportsWhileWriting(COUNT, "You have 2 books."))
    assert answer.grounded and len(cache) == 0  # still returned, just not remembered


def test_an_import_while_waiting_for_a_slot_does_not_stop_the_answer_being_kept(mine):
    class ImportsWhileQueued:
        @contextmanager
        def slot(self, user_id):
            mine.import_books([book(1), book(2), book(3)])
            yield

    cache = AnswerCache()
    ask(mine, cache, model(text="You have 3 books."), gate=ImportsWhileQueued())
    hit = ask(mine, cache, MustNotBeCalled())
    assert hit.cached and hit.total == 3


# --- the cache itself ------------------------------------------------------------------------


def key(n):
    return CacheKey(1, 1, f"q{n}", "w", "r")


def answer(n, **kw):
    return Answer(question=f"q{n}", text=f"a{n}", plan=QueryPlan(op="count_books"), **kw)


def kept(cache, ns):
    return [n for n in ns if key(n) in cache._entries]


def test_the_least_recently_used_answer_is_dropped_first():
    cache = AnswerCache(3)
    for n in (1, 2, 3):
        cache.put(key(n), answer(n))
    assert cache.get(key(1)).text == "a1"  # reading counts as use
    cache.put(key(4), answer(4))
    assert kept(cache, range(1, 5)) == [1, 3, 4]
    cache.put(key(3), answer(3))  # so does writing again
    cache.put(key(5), answer(5))
    assert kept(cache, range(1, 6)) == [3, 4, 5] and len(cache) == 3


@pytest.mark.parametrize("flags", [{"used_fallback": True}, {"router_error": "bad plan"}])
def test_the_cache_refuses_what_should_not_be_kept(flags):
    cache = AnswerCache()
    cache.put(key(1), answer(1, **flags))
    assert cache.get(key(1)) is None


def test_a_size_of_zero_keeps_nothing():
    cache = AnswerCache(0)
    cache.put(key(1), answer(1))
    assert len(cache) == 0 and cache.get(key(1)) is None


def test_the_size_comes_from_the_settings(monkeypatch):
    assert AnswerCache.from_settings(Settings(_env_file=None)).max_entries == 1000
    monkeypatch.setenv("L_SPACE_ANSWER_CACHE_SIZE", "7")
    assert AnswerCache.from_settings(Settings(_env_file=None)).max_entries == 7
    with pytest.raises(ValueError):
        Settings(_env_file=None, answer_cache_size=-1)
