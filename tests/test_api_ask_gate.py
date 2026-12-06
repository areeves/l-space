"""POST /ask behind the gate, on a file database with the real pool of one."""

import threading
import time
from contextlib import contextmanager

import httpx2
import pytest
from fastapi.testclient import TestClient

from fakes import FakeProvider
from l_space.accounts import set_password
from l_space.api.deps import get_llm_gate
from l_space.api.routes import get_provider
from l_space.ask.service import AskService, EmptyLibrary
from l_space.core.settings import get_settings
from l_space.library.models import Book
from l_space.library.store import LibraryStore
from l_space.main import create_app

PLAN = '{"op": "count_books"}'
QUESTION = {"question": "How many books do I have?"}
PASSWORD = "correct horse battery"
USERS = ("alice", "bob", "carol")


class Blocking(FakeProvider):
    """A model that holds every question at its first call until the test lets it go."""

    def __init__(self):
        super().__init__(PLAN, "You have 1 book.")
        self.release = threading.Event()
        self.entered = 0
        self.error = None
        self._count = threading.Lock()

    def generate(self, prompt, system=None, schema=None, max_tokens=None):
        if schema is not None:
            with self._count:
                self.entered += 1
        assert self.release.wait(10), "the test never released the model"
        if self.error:
            raise self.error
        return super().generate(prompt, system, schema, max_tokens)


def wait_until(condition, timeout=5.0):
    deadline = time.monotonic() + timeout
    while not condition():
        assert time.monotonic() < deadline, "timed out"
        time.sleep(0.005)


@pytest.fixture
def api(tmp_path, monkeypatch):
    """A running app with one slot and one queue place, and logged-in clients."""
    monkeypatch.setenv("L_SPACE_DB_PATH", str(tmp_path / "t.db"))
    # Short, so that a connection held across the wait or the model call fails the test.
    monkeypatch.setenv("L_SPACE_DB_POOL_TIMEOUT", "1")
    monkeypatch.setenv("L_SPACE_LLM_QUEUE_DEPTH", "1")
    # These tests repeat questions to exercise the gate; test_api_model_cache.py covers the cache.
    monkeypatch.setenv("L_SPACE_LLM_CACHE_SIZE", "0")
    model = Blocking()
    app = create_app()
    app.dependency_overrides[get_provider] = lambda: model
    with TestClient(app) as anonymous:
        store = LibraryStore.from_settings(get_settings())
        clients = {}
        for name in USERS:
            user = store.create_user(name)
            set_password(store, user.id, PASSWORD)
            store.for_user(user.id).import_books([Book(source_id=name, title=f"{name}'s book")])
            token = anonymous.post(
                "/auth/token", data={"username": name, "password": PASSWORD}
            ).json()["access_token"]
            clients[name] = TestClient(app, headers={"Authorization": f"Bearer {token}"})
        yield app, model, clients, anonymous
        model.release.set()
    store.engine.dispose()


class Asking:
    """A question in flight on its own thread."""

    def __init__(self, client):
        self.response = None
        self.thread = threading.Thread(target=self._run, args=(client,), daemon=True)
        self.thread.start()

    def _run(self, client):
        self.response = client.post("/ask", json=QUESTION)

    def result(self):
        self.thread.join(10)
        assert not self.thread.is_alive()
        return self.response


@contextmanager
def full_gate(app, model, clients):
    """alice's question is at the model and bob's is waiting."""
    gate = app.state.llm_gate
    first = Asking(clients["alice"])
    wait_until(lambda: model.entered == 1)
    second = Asking(clients["bob"])
    wait_until(lambda: gate.waiting == 1)
    try:
        yield first, second
    finally:
        model.release.set()
        first.result()
        second.result()


def assert_refused(response, words):
    assert response.status_code == 429, response.text
    assert words in response.json()["detail"]
    assert int(response.headers["retry-after"]) >= 1


def test_a_full_gate_answers_429_and_the_admitted_questions_finish(api):
    app, model, clients, _ = api
    with full_gate(app, model, clients) as (first, second):
        assert_refused(clients["carol"].post("/ask", json=QUESTION), "already waiting")
        assert model.entered == 1  # neither the queued nor the refused one reached the model
    assert first.result().status_code == second.result().status_code == 200
    assert model.entered == 2
    assert clients["carol"].post("/ask", json=QUESTION).status_code == 200


def test_a_second_question_from_the_same_user_is_a_429(api):
    app, model, clients, _ = api
    with full_gate(app, model, clients):
        for name in ("alice", "bob"):  # one running, one queued
            assert_refused(clients[name].post("/ask", json=QUESTION), "already have a question")


def test_waiting_too_long_is_a_429(api):
    app, model, clients, _ = api
    app.state.llm_gate.max_wait = 0.1
    first = Asking(clients["alice"])
    wait_until(lambda: model.entered == 1)
    assert_refused(clients["bob"].post("/ask", json=QUESTION), "waited too long")
    model.release.set()
    assert first.result().status_code == 200


def test_everything_else_still_answers_while_questions_are_held_in_the_gate(api):
    app, model, clients, anonymous = api
    with full_gate(app, model, clients):
        # One request at the model and one queued: neither may be holding the only connection.
        assert anonymous.get("/health").status_code == 200
        login = anonymous.post("/auth/token", data={"username": "carol", "password": PASSWORD})
        assert login.status_code == 200
        for name in USERS:  # reads, including by the two who are waiting for answers
            assert clients[name].get("/me").status_code == 200
            assert len(clients[name].get("/library/books").json()["books"]) == 1
        upload = clients["carol"].post(  # and a write
            "/library/import", files={"file": ("l.csv", "ASIN,Title\nX1,New book\n")}
        )
        assert upload.status_code == 200, upload.text
        assert app.state.llm_gate.running == app.state.llm_gate.waiting == 1


@pytest.mark.parametrize(
    "error, status",
    [(httpx2.ConnectError("down"), 503), (httpx2.ReadTimeout("slow"), 504), (None, 200)],
)
def test_the_slot_is_free_again_however_the_question_ends(api, error, status):
    app, model, clients, _ = api
    model.release.set()
    model.error = error
    for _ in range(3):  # one user, one slot: a leak would turn the next one into a 429
        assert clients["alice"].post("/ask", json=QUESTION).status_code == status
    assert app.state.llm_gate.running == app.state.llm_gate.waiting == 0


def test_a_bug_in_the_pipeline_releases_the_slot(api):
    app, model, clients, _ = api
    model.release.set()
    model.error = RuntimeError("a bug")
    with pytest.raises(RuntimeError, match="a bug"):
        clients["alice"].post("/ask", json=QUESTION)
    assert app.state.llm_gate.running == 0


def test_an_empty_library_is_a_409_even_when_the_gate_is_full(api):
    app, model, clients, _ = api
    store = LibraryStore.from_settings(get_settings())
    carol = store.find_user("carol")
    store.for_user(carol.id).import_books([])
    with full_gate(app, model, clients):
        assert clients["carol"].post("/ask", json=QUESTION).status_code == 409


def test_the_service_checks_for_an_empty_library_before_the_gate(empty_library):
    class Untouchable:
        def slot(self, user_id):
            raise AssertionError("an empty library must not take a place in the gate")

    with pytest.raises(EmptyLibrary):
        AskService(FakeProvider(PLAN), gate=Untouchable()).run(1, empty_library, "q")


def test_every_request_shares_one_gate_built_from_the_settings(monkeypatch):
    monkeypatch.setenv("L_SPACE_LLM_PARALLELISM", "2")
    app = create_app()

    class FakeRequest:
        pass

    request = FakeRequest()
    request.app = app
    assert get_llm_gate(request) is get_llm_gate(request) is app.state.llm_gate
    assert app.state.llm_gate.parallelism == 2
    assert create_app().state.llm_gate is not app.state.llm_gate  # nothing global
