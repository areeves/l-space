"""POST /ask with the cache, through the real app, login and upload routes."""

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


class Model(FakeProvider):
    """Counts books; can be told to hold the next question until released."""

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


def upload(client, text=CSV):
    response = client.post("/library/import", files={"file": ("library.csv", text)})
    assert response.status_code == 200, response.text


@pytest.fixture
def serve(tmp_path, monkeypatch):
    """Start an app and return (app, model, clients) for two users with the same library."""
    monkeypatch.setenv("L_SPACE_DB_PATH", str(tmp_path / "t.db"))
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
        for name in ("alice", "bob"):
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


def test_the_second_asking_is_cached_and_costs_no_model_call(serve):
    _, model, clients = serve()
    first, second = answer(clients["alice"]), answer(clients["alice"])
    assert (first["cached"], second["cached"]) == (False, True)
    assert second["text"] == first["text"] == "You have 2 books."
    assert second["timings_ms"] == first["timings_ms"]
    assert len(model.plan_calls) == len(model.write_calls) == 1


def test_users_with_identical_libraries_get_their_own_answers(serve):
    _, model, clients = serve()
    assert not answer(clients["alice"])["cached"]
    assert not answer(clients["bob"])["cached"]
    assert len(model.plan_calls) == 2


def test_uploads_retire_answers_only_when_they_change_something(serve):
    _, _, clients = serve()
    alice, bob = clients["alice"], clients["bob"]
    answer(alice)
    answer(bob)
    upload(alice)  # the same file again
    assert answer(alice)["cached"]
    upload(alice, CSV + "A3,Third\n")
    fresh = answer(alice)
    assert (fresh["cached"], fresh["text"]) == (False, "You have 3 books.")
    assert answer(bob)["cached"]  # someone else's import is no concern of bob's


def test_a_cached_answer_comes_at_once_while_the_gate_is_full(serve):
    app, model, clients = serve(L_SPACE_LLM_QUEUE_DEPTH="0")
    alice, bob = clients["alice"], clients["bob"]
    answer(alice)
    answer(bob)
    model.release.clear()
    busy = threading.Thread(
        target=lambda: alice.post("/ask", json={"question": "Something new?"}), daemon=True
    )
    busy.start()
    deadline = time.monotonic() + 5
    while app.state.llm_gate.running != 1:
        assert time.monotonic() < deadline
        time.sleep(0.005)
    assert answer(alice)["cached"]  # even with a question of her own in progress
    assert answer(bob)["cached"]
    assert bob.post("/ask", json={"question": "Not seen before?"}).status_code == 429
    model.release.set()
    busy.join(10)
    assert not busy.is_alive()


def test_the_cache_can_be_turned_off(serve):
    _, model, clients = serve(L_SPACE_ANSWER_CACHE_SIZE="0")
    assert [answer(clients["alice"])["cached"] for _ in range(2)] == [False, False]
    assert len(model.plan_calls) == 2


def test_each_app_has_one_cache_of_its_own(serve):
    app, _, clients = serve()
    answer(clients["alice"])
    assert len(app.state.answer_cache) == 1
    assert len(create_app().state.answer_cache) == 0
