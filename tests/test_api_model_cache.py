"""POST /ask with the model-output cache, through the real app, login and upload routes, on a
file database with the real pool of one."""

import json
import threading
import time

import pytest
from fastapi.testclient import TestClient

from fakes import FakeProvider
from l_space.accounts import set_password
from l_space.api.routes import get_provider
from l_space.core.settings import get_settings
from l_space.library.store import LibraryStore
from l_space.main import create_app

PASSWORD = "correct horse battery"
QUESTION = {"question": "How many books do I have?"}
CSV = "ASIN,Title\nA1,First\nA2,Second\n"
LONGER = CSV + "A3,Third\n"


class Model(FakeProvider):
    """Counts books; can be told to hold the next call until released."""

    def __init__(self):
        super().__init__('{"op": "count_books"}', "")
        self.release = threading.Event()
        self.release.set()

    def generate(self, prompt, system=None, schema=None, max_tokens=None):
        assert self.release.wait(10)
        if schema is None:  # a grounded sentence for whatever the count is
            data = json.loads(prompt.split("Data:\n")[1].split("\n\nAnswer:")[0])
            self.text = f"You have {data['total_matching']} books."
        return super().generate(prompt, system, schema, max_tokens)

    def calls(self):
        return len(self.plan_calls), len(self.write_calls)


def upload(client, text=CSV):
    response = client.post("/library/import", files={"file": ("library.csv", text)})
    assert response.status_code == 200, response.text


def wait_until(condition, timeout=5.0):
    deadline = time.monotonic() + timeout
    while not condition():
        assert time.monotonic() < deadline, "timed out"
        time.sleep(0.005)


@pytest.fixture
def serve(tmp_path, monkeypatch):
    """Start an app and return (app, model, clients) for two users with the same library."""
    monkeypatch.setenv("L_SPACE_DB_PATH", str(tmp_path / "t.db"))
    # Short, so that a connection held across a wait for the gate fails the test.
    monkeypatch.setenv("L_SPACE_DB_POOL_TIMEOUT", "1")
    started = []

    def start(**environment):
        for name, value in environment.items():
            monkeypatch.setenv(name, value)
        model = Model()
        app = create_app()
        app.dependency_overrides[get_provider] = lambda: model
        anonymous = TestClient(app)
        anonymous.__enter__()
        started.append((anonymous, model))
        store = LibraryStore.from_settings(get_settings())
        clients = {}
        for name in ("alice", "bob", "carol"):
            user = store.create_user(name)
            set_password(store, user.id, PASSWORD)
            token = anonymous.post(
                "/auth/token", data={"username": name, "password": PASSWORD}
            ).json()["access_token"]
            clients[name] = TestClient(app, headers={"Authorization": f"Bearer {token}"})
            upload(clients[name])
        return app, model, clients

    yield start
    for client, model in started:
        model.release.set()
        client.__exit__(None, None, None)
    LibraryStore.from_settings(get_settings()).engine.dispose()


def answer(client, question=QUESTION):
    response = client.post("/ask", json=question)
    assert response.status_code == 200, response.text
    return response.json()


def reused(body):
    return body["plan_cached"], body["draft_cached"]


class Asking:
    """A question in flight on its own thread."""

    def __init__(self, client, question=QUESTION):
        self.response = None
        self.thread = threading.Thread(target=self._run, args=(client, question), daemon=True)
        self.thread.start()

    def _run(self, client, question):
        self.response = client.post("/ask", json=question)

    def result(self):
        self.thread.join(10)
        assert not self.thread.is_alive()
        assert self.response.status_code == 200, self.response.text
        return self.response.json()


def test_the_second_asking_costs_no_model_call(serve):
    _, model, clients = serve()
    first, second = answer(clients["alice"]), answer(clients["alice"])
    assert reused(first) == (False, False) and reused(second) == (True, True)
    assert second["text"] == first["text"] == "You have 2 books."
    assert model.calls() == (1, 1)


def test_users_share_the_plan_and_write_their_own_drafts(serve):
    _, model, clients = serve()
    answer(clients["alice"])
    assert reused(answer(clients["bob"])) == (True, False)
    assert model.calls() == (1, 2)


def test_only_an_upload_that_changes_the_result_calls_the_writer_again(serve):
    _, model, clients = serve()
    alice, bob = clients["alice"], clients["bob"]
    answer(alice)
    answer(bob)
    upload(alice)  # the same file again
    assert reused(answer(alice)) == (True, True)
    upload(alice, LONGER)
    fresh = answer(alice)
    assert (reused(fresh), fresh["text"]) == ((True, False), "You have 3 books.")
    assert reused(answer(bob)) == (True, True)  # someone else's import is no concern of bob's
    assert model.calls() == (1, 3)


def test_cached_questions_come_at_once_while_the_gate_is_full(serve):
    app, model, clients = serve(L_SPACE_LLM_QUEUE_DEPTH="0")
    alice, bob = clients["alice"], clients["bob"]
    answer(alice)
    answer(bob)
    model.release.clear()
    busy = Asking(alice, {"question": "Something new?"})
    wait_until(lambda: app.state.llm_gate.running == 1)
    assert reused(answer(alice)) == (True, True)  # even with a question of hers in progress
    assert reused(answer(bob)) == (True, True)
    assert bob.post("/ask", json={"question": "Not seen before?"}).status_code == 429
    upload(bob, LONGER)  # now bob's question needs the writer, though its plan is known
    refused = bob.post("/ask", json=QUESTION)
    assert refused.status_code == 429 and int(refused.headers["retry-after"]) >= 1
    model.release.set()
    busy.result()


def test_a_question_waiting_to_write_holds_no_database_connection(serve):
    app, model, clients = serve()
    alice, bob, carol = (clients[name] for name in ("alice", "bob", "carol"))
    answer(bob)  # leaves the plan behind
    upload(bob, LONGER)
    model.release.clear()
    first = Asking(alice, {"question": "Something new?"})
    wait_until(lambda: app.state.llm_gate.running == 1)
    second = Asking(bob)  # plan cached: reads the library, then queues for the writer
    wait_until(lambda: app.state.llm_gate.waiting == 1)
    assert len(carol.get("/library/books").json()) == 2
    upload(carol, LONGER)
    upload(bob)  # even bob's own books can change while he waits
    model.release.set()
    first.result()
    body = second.result()
    assert reused(body) == (True, False)
    assert body["total"] == 3  # the books as they were when he asked
    after = answer(bob)  # two books again: the draft from the very first asking applies
    assert (reused(after), after["total"]) == ((True, True), 2)
    assert (app.state.llm_gate.running, app.state.llm_gate.waiting) == (0, 0)


def test_the_cache_can_be_turned_off(serve):
    _, model, clients = serve(L_SPACE_LLM_CACHE_SIZE="0")
    assert [reused(answer(clients["alice"])) for _ in range(2)] == [(False, False)] * 2
    assert model.calls() == (2, 2)


def test_each_app_has_one_cache_of_its_own(serve):
    app, _, clients = serve()
    answer(clients["alice"])
    assert (len(app.state.model_cache.plans), len(app.state.model_cache.drafts)) == (1, 1)
    assert len(create_app().state.model_cache.plans) == 0
