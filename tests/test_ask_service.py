"""The single entry point for questions, and the route's use of it."""

import httpx2
import pytest
from fastapi.testclient import TestClient

from fakes import FakeProvider
from l_space.accounts import set_password
from l_space.api.deps import get_store
from l_space.api.routes import get_ask_service
from l_space.ask.answer import answer_question
from l_space.ask.service import AskService, EmptyLibrary, ModelTimedOut, ModelUnavailable
from l_space.library.models import Book
from l_space.main import create_app
from stores import new_store

PLAN = '{"op": "count_books", "author": "Maren Oakley"}'
QUESTION = "How many by Maren Oakley?"


def provider():
    return FakeProvider(PLAN, "You own 4 books by Maren Oakley.")


def test_the_service_gives_the_same_answer_as_the_pipeline(library):
    direct = answer_question(QUESTION, library, provider())
    served = AskService(provider()).run(library.user_id, library, QUESTION)
    assert served.model_dump(exclude={"timings_ms"}) == direct.model_dump(exclude={"timings_ms"})


def test_a_separate_router_model_is_used_for_the_plan(library):
    router, writer = FakeProvider(PLAN), FakeProvider("{}", "You own 4 books by Maren Oakley.")
    AskService(writer, router).run(library.user_id, library, QUESTION)
    assert router.plan_calls and not writer.plan_calls


def test_an_empty_library_is_refused_before_any_model_call(empty_library):
    fake = provider()
    with pytest.raises(EmptyLibrary):
        AskService(fake).run(empty_library.user_id, empty_library, QUESTION)
    assert fake.plan_calls == [] and fake.write_calls == []


class Down:
    def generate(self, prompt, system=None, schema=None, max_tokens=None):
        raise httpx2.ConnectError("refused")


def test_a_model_outage_becomes_model_unavailable_naming_the_error(library):
    with pytest.raises(ModelUnavailable) as caught:
        AskService(Down()).run(library.user_id, library, QUESTION)
    assert caught.value.reason == "ConnectError"
    assert isinstance(caught.value.__cause__, httpx2.ConnectError)


class Raises:
    def __init__(self, error):
        self.error = error

    def generate(self, prompt, system=None, schema=None, max_tokens=None):
        raise self.error


def test_only_a_read_timeout_means_the_model_was_too_slow(library):
    with pytest.raises(ModelTimedOut):
        AskService(Raises(httpx2.ReadTimeout("slow"))).run(library.user_id, library, QUESTION)
    for error in (
        httpx2.ConnectTimeout("no route"),  # never reached the model: unreachable, not slow
        httpx2.WriteTimeout("stuck"),
        httpx2.PoolTimeout("busy"),
        httpx2.ConnectError("refused"),
    ):
        with pytest.raises(ModelUnavailable) as caught:
            AskService(Raises(error)).run(library.user_id, library, QUESTION)
        assert not isinstance(caught.value, ModelTimedOut), type(error).__name__


def test_a_writer_outage_alone_is_not_an_error(library):
    class WriterDown(FakeProvider):
        def generate(self, prompt, system=None, schema=None, max_tokens=None):
            if schema is None:
                raise httpx2.ConnectError("down")
            return super().generate(prompt, system, schema, max_tokens)

    answer = AskService(WriterDown(PLAN)).run(library.user_id, library, QUESTION)
    assert answer.used_fallback and answer.text == "4 books match."


def test_other_errors_are_not_disguised_as_an_outage(library):
    class Broken:
        def generate(self, prompt, system=None, schema=None, max_tokens=None):
            raise RuntimeError("a bug")

    with pytest.raises(RuntimeError, match="a bug"):
        AskService(Broken()).run(library.user_id, library, QUESTION)


# --- the route goes through the service, as the caller ---------------------------------------


class Recorder:
    """Stands in for AskService and records who asked what."""

    def __init__(self, error=None):
        self.calls, self.error = [], error

    def run(self, user_id, library, question):
        self.calls.append((user_id, library.user_id, question))
        if self.error:
            raise self.error
        return answer_question(question, library, provider())


@pytest.fixture
def api():
    store = new_store()
    for name in ("alice", "bob"):
        user = store.create_user(name)
        set_password(store, user.id, "correct horse battery")
        store.for_user(user.id).import_books([Book(source_id=name, title=f"{name}'s book")])
    app = create_app()
    app.dependency_overrides[get_store] = lambda: store
    return app, store


def login(app, name):
    client = TestClient(app)
    token = client.post(
        "/auth/token", data={"username": name, "password": "correct horse battery"}
    ).json()["access_token"]
    client.headers["Authorization"] = f"Bearer {token}"
    return client


def test_the_route_asks_the_service_on_behalf_of_the_caller_and_their_library(api):
    app, store = api
    recorder = Recorder()
    app.dependency_overrides[get_ask_service] = lambda: recorder
    login(app, "bob").post("/ask", json={"question": QUESTION})
    login(app, "alice").post("/ask", json={"question": "other"})
    bob, alice = store.find_user("bob").id, store.find_user("alice").id
    assert recorder.calls == [(bob, bob, QUESTION), (alice, alice, "other")]


@pytest.mark.parametrize(
    "error, status",
    [
        (EmptyLibrary("x"), 409),
        (ModelUnavailable("ConnectError"), 503),
        (ModelTimedOut("ReadTimeout"), 504),
    ],
)
def test_the_route_maps_the_services_errors(api, error, status):
    app, _ = api
    app.dependency_overrides[get_ask_service] = lambda: Recorder(error)
    resp = login(app, "alice").post("/ask", json={"question": QUESTION})
    assert resp.status_code == status
    if status == 503:
        assert resp.json()["detail"] == "Language model backend unavailable (ConnectError)."
    if status == 504:
        assert resp.json()["detail"] == "The language model took too long to answer (ReadTimeout)."
