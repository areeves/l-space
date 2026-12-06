"""POST /ask with the per-user limits, through the real app and login, on a file database with
the real pool of one."""

import threading
import time
from contextlib import contextmanager
from datetime import UTC, datetime

import httpx2
import pytest
from fastapi import Depends
from fastapi.testclient import TestClient

from fakes import FakeProvider
from l_space.accounts import set_password
from l_space.api.deps import get_daily_quota, get_llm_gate, get_store
from l_space.api.routes import get_provider
from l_space.ask.ratelimit import DailyQuota
from l_space.core.settings import get_settings
from l_space.library.models import Book
from l_space.library.store import LibraryStore
from l_space.main import create_app

PASSWORD = "correct horse battery"
LATE = datetime(2026, 3, 1, 23, 0, tzinfo=UTC)  # an hour before the quota resets


class Model(FakeProvider):
    def __init__(self):
        super().__init__('{"op": "count_books"}', "You have 1 book.")
        self.release = threading.Event()
        self.release.set()
        self.error = None

    def generate(self, prompt, system=None, schema=None, max_tokens=None):
        assert self.release.wait(10)
        if self.error:
            raise self.error
        return super().generate(prompt, system, schema, max_tokens)


def at_late_hour(store=Depends(get_store)):
    return DailyQuota(store, get_settings().ask_daily_quota, clock=lambda: LATE)


@pytest.fixture
def serve(tmp_path, monkeypatch):
    """Start an app; returns (app, model, clients). A second call is a restart on the same
    database."""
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
        app.dependency_overrides[get_daily_quota] = at_late_hour
        anonymous = TestClient(app)
        anonymous.__enter__()
        started.append((anonymous, model))
        store = LibraryStore.from_settings(get_settings())
        clients = {}
        for name in ("alice", "bob", "carol"):
            if store.find_user(name) is None:
                user = store.create_user(name, is_admin=name == "carol")
                set_password(store, user.id, PASSWORD)
                store.for_user(user.id).import_books([Book(source_id=name, title="A book")])
            token = anonymous.post(
                "/auth/token", data={"username": name, "password": PASSWORD}
            ).json()["access_token"]
            clients[name] = TestClient(app, headers={"Authorization": f"Bearer {token}"})
        return app, model, clients

    yield start
    for client, model in started:
        model.release.set()
        client.__exit__(None, None, None)
    LibraryStore.from_settings(get_settings()).engine.dispose()


def ask(client, question="How many books do I have?"):
    return client.post("/ask", json={"question": question})


def statuses(client, count, prefix="Question"):
    return [ask(client, f"{prefix} {n}?").status_code for n in range(count)]


def used(name):
    store = LibraryStore.from_settings(get_settings())
    return store.questions_used(store.find_user(name).id, LATE.date())


def assert_refused(response, words):
    assert response.status_code == 429, response.text
    assert words in response.json()["detail"]
    return int(response.headers["retry-after"])


def test_by_default_five_at_once_then_a_wait(serve):
    _, _, clients = serve()
    assert statuses(clients["alice"], 5) == [200] * 5
    wait = assert_refused(ask(clients["alice"]), "too quickly")
    assert 1 <= wait <= 12
    assert ask(clients["bob"]).status_code == 200


@pytest.mark.parametrize("name", ["alice", "carol"])  # carol is an administrator
def test_the_daily_quota_applies_to_every_account(serve, name):
    _, _, clients = serve(L_SPACE_ASK_DAILY_QUOTA="2")
    assert statuses(clients[name], 2) == [200, 200]
    assert assert_refused(ask(clients[name], "One more?"), "today's limit") == 3600
    assert used(name) == 2
    assert ask(clients["bob"]).status_code == 200
    assert ask(clients[name], "Question 0?").status_code == 200  # cached: no model, no quota


def test_the_quota_survives_a_restart_and_the_bucket_does_not(serve):
    _, _, clients = serve(L_SPACE_ASK_DAILY_QUOTA="2", L_SPACE_ASK_BURST="2")
    assert statuses(clients["alice"], 3) == [200, 200, 429]
    assert "too quickly" in ask(clients["alice"]).json()["detail"]
    _, model, clients = serve()
    assert_refused(ask(clients["alice"]), "today's limit")
    assert model.plan_calls == []


def test_limits_of_zero_are_no_limits(serve):
    _, _, clients = serve(L_SPACE_ASK_BURST="0", L_SPACE_ASK_DAILY_QUOTA="0")
    assert statuses(clients["alice"], 8) == [200] * 8
    assert used("alice") == 0


@pytest.mark.parametrize(
    "error, status", [(httpx2.ConnectError("down"), 503), (httpx2.ReadTimeout("slow"), 504)]
)
def test_a_model_outage_uses_up_neither_limit(serve, error, status):
    _, model, clients = serve(L_SPACE_ASK_DAILY_QUOTA="1", L_SPACE_ASK_BURST="1")
    model.error = error
    assert statuses(clients["alice"], 4) == [status] * 4
    assert used("alice") == 0
    model.error = None
    assert ask(clients["alice"]).status_code == 200
    assert used("alice") == 1


def test_a_full_gate_costs_a_token_but_no_quota(serve):
    app, model, clients = serve(L_SPACE_LLM_QUEUE_DEPTH="0", L_SPACE_ASK_BURST="2")
    model.release.clear()
    busy = threading.Thread(target=ask, args=(clients["alice"],), daemon=True)
    busy.start()
    deadline = time.monotonic() + 5
    while app.state.llm_gate.running != 1:
        assert time.monotonic() < deadline
        time.sleep(0.005)
    for _ in range(2):
        assert_refused(ask(clients["bob"]), "already waiting")
    assert_refused(ask(clients["bob"]), "too quickly")
    assert used("bob") == 0
    # The running question is counted, and holds no database connection meanwhile.
    assert used("alice") == 1
    assert clients["bob"].get("/library/books").status_code == 200
    model.release.set()
    busy.join(10)
    assert not busy.is_alive()


def test_an_account_deleted_while_its_question_waited_is_a_401(serve):
    app, model, clients = serve()

    class DeletesTheAsker:
        @contextmanager
        def slot(self, user_id):
            LibraryStore.from_settings(get_settings()).delete_user(user_id)
            yield

    app.dependency_overrides[get_llm_gate] = DeletesTheAsker
    response = ask(clients["alice"])
    assert response.status_code == 401
    assert response.headers["www-authenticate"] == "Bearer"
    assert model.plan_calls == []


def test_the_real_quota_dependency_uses_the_setting_and_today(serve):
    app, _, clients = serve(L_SPACE_ASK_DAILY_QUOTA="1")
    del app.dependency_overrides[get_daily_quota]
    assert ask(clients["alice"]).status_code == 200
    wait = assert_refused(ask(clients["alice"], "Another?"), "today's limit")
    assert 1 <= wait <= 86400
    store = LibraryStore.from_settings(get_settings())
    alice = store.find_user("alice").id
    assert store.questions_used(alice, datetime.now(UTC).date()) == 1


def test_each_app_has_one_bucket_of_its_own(serve):
    app, _, clients = serve(L_SPACE_ASK_BURST="1")
    assert statuses(clients["alice"], 2) == [200, 429]
    assert create_app().state.ask_bucket is not app.state.ask_bucket
