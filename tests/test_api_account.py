"""``GET /me/export`` and ``DELETE /me``: the caller's own data, out and gone."""

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select

from fakes import FakeProvider
from l_space.accounts import set_password
from l_space.api.routes import get_provider
from l_space.ask.cache import ModelCache
from l_space.ask.ratelimit import TokenBucket
from l_space.core.settings import get_settings
from l_space.library import tables
from l_space.library.engine import get_engine
from l_space.library.models import Book
from l_space.library.store import LastAdmin, LibraryStore, UnknownUser
from l_space.main import create_app

PASSWORD = "correct horse battery"
QUESTION = "Which books do I have?"


def book(source_id, title, **fields):
    return Book(source_id=source_id, title=title, raw={"ASIN": source_id, "Extra": "kept"}, **fields)


class Env:
    def __init__(self, app, anonymous, store):
        self.app, self.anonymous, self.store = app, anonymous, store
        self.clients, self.ids = {}, {}

    def add(self, name, *, admin=False, books=()):
        user = self.store.create_user(name, is_admin=admin)
        set_password(self.store, user.id, PASSWORD)
        self.store.for_user(user.id).import_books(list(books))
        self.ids[name] = user.id
        self.clients[name] = self.login(name)

    def login(self, name):
        token = self.anonymous.post(
            "/auth/token", data={"username": name, "password": PASSWORD}
        ).json()["access_token"]
        return TestClient(self.app, headers={"Authorization": f"Bearer {token}"})

    def delete(self, name, password=PASSWORD):
        return self.clients[name].request("DELETE", "/me", json={"password": password})

    def rows(self, name):
        """Rows of every table that belong to ``name``, by table."""
        uid, found = self.ids[name], {}
        with get_engine(get_settings()).connect() as conn:
            for table in tables.metadata.sorted_tables:
                if "user_id" in table.c:
                    count = select(func.count()).where(table.c.user_id == uid)
                elif "book_id" in table.c:
                    mine = select(tables.books.c.id).where(tables.books.c.user_id == uid)
                    count = select(func.count()).where(table.c.book_id.in_(mine))
                else:
                    count = select(func.count()).where(table.c.id == uid)
                found[table.name] = conn.execute(count.select_from(table)).scalar_one()
        return found


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("L_SPACE_DB_PATH", str(tmp_path / "t.db"))
    app = create_app()
    app.dependency_overrides[get_provider] = lambda: FakeProvider(
        '{"op": "list_books"}', "You have books."
    )
    with TestClient(app) as anonymous:
        store = LibraryStore.from_settings(get_settings())
        env = Env(app, anonymous, store)
        env.add("boss", admin=True, books=[book("B0", "Boss Book")])
        # The migration's default owner is an enabled administrator too; boss is the only one
        # who can log in, so make boss the only enabled one.
        env.store.set_disabled(env.store.find_user("owner").id, True)
        env.add(
            "alice",
            books=[
                book("A1", "Alpha", authors=["Ann"], narrators=["Nia"], tags=["fantasy"]),
                book("A2", "Beta", my_rating=4.5, finished=True),
            ],
        )
        env.add("bob", books=[book("C1", "Gamma")])
        yield env
    store.engine.dispose()


# --- export ----------------------------------------------------------------------------------


def test_the_export_has_the_account_and_every_book_as_imported(env):
    response = env.clients["alice"].get("/me/export")
    assert response.status_code == 200
    assert "attachment" in response.headers["content-disposition"]
    body = response.json()
    assert set(body) == {"account", "books"}
    assert set(body["account"]) == {"username", "is_admin", "created_at"}
    assert body["account"]["username"] == "alice" and body["account"]["is_admin"] is False
    assert env.clients["boss"].get("/me/export").json()["account"]["is_admin"] is True
    assert {b["title"] for b in body["books"]} == {"Alpha", "Beta"}
    alpha = next(b for b in body["books"] if b["title"] == "Alpha")
    assert alpha["raw"] == {"ASIN": "A1", "Extra": "kept"}
    assert (alpha["authors"], alpha["narrators"], alpha["tags"]) == (["Ann"], ["Nia"], ["fantasy"])
    assert alpha["public_id"] and alpha["source_id"] == "A1"


def test_the_export_has_no_ids_or_secrets_and_nobody_elses_books(env):
    text = env.clients["alice"].get("/me/export").text
    assert PASSWORD not in text and "argon2" not in text and "password" not in text.casefold()
    assert "Gamma" not in text and "Boss Book" not in text and "bob" not in text
    for book_ in env.clients["alice"].get("/me/export").json()["books"]:
        assert "id" not in book_ and "user_id" not in book_


def test_an_empty_library_exports_no_books(env):
    env.store.for_user(env.ids["bob"]).import_books([])
    assert env.clients["bob"].get("/me/export").json()["books"] == []


def test_the_export_needs_a_login(env):
    assert env.anonymous.get("/me/export").status_code == 401


# --- deletion --------------------------------------------------------------------------------


def test_deleting_removes_every_row_of_the_account_and_ends_its_logins(env):
    second_login = env.login("alice")
    env.clients["alice"].post("/ask", json={"question": QUESTION})  # a quota row
    before = env.rows("alice")
    assert all(count > 0 for name, count in before.items() if name != "book_series")

    assert env.delete("alice").status_code == 204

    assert set(env.rows("alice").values()) == {0}
    assert env.clients["alice"].get("/me").status_code == 401
    assert second_login.get("/me").status_code == 401
    login = env.anonymous.post("/auth/token", data={"username": "alice", "password": PASSWORD})
    assert login.status_code == 401
    assert env.store.find_user("alice") is None


def test_other_accounts_are_untouched(env):
    before = {name: env.rows(name) for name in ("boss", "bob")}
    env.delete("alice")
    assert {name: env.rows(name) for name in ("boss", "bob")} == before
    assert [b["title"] for b in env.clients["bob"].get("/library/books").json()["books"]] == ["Gamma"]
    assert env.clients["bob"].post("/ask", json={"question": QUESTION}).status_code == 200


def test_a_deleted_username_can_be_used_again_by_a_new_account(env):
    env.delete("alice")
    env.add("alice", books=[book("N1", "Fresh")])
    assert [b["title"] for b in env.clients["alice"].get("/library/books").json()["books"]] == ["Fresh"]
    assert env.ids["alice"] not in (1, 2, 3)  # a new id: nothing of the old account is reached


def test_the_wrong_password_deletes_nothing(env):
    before = env.rows("alice")
    response = env.delete("alice", "not the password")
    assert response.status_code == 403
    assert env.rows("alice") == before
    assert env.clients["alice"].get("/me").status_code == 200


def test_a_token_alone_cannot_delete(env):
    response = env.clients["alice"].request("DELETE", "/me")
    assert response.status_code == 422
    assert env.delete("alice", "").status_code == 403
    assert env.clients["alice"].get("/me").status_code == 200


def test_deleting_needs_a_login(env):
    response = env.anonymous.request("DELETE", "/me", json={"password": PASSWORD})
    assert response.status_code == 401


def test_guessing_the_password_to_delete_is_limited_like_logging_in(env):
    codes = {env.delete("alice", f"guess {i}").status_code for i in range(12)}
    assert codes == {403, 429}
    assert env.rows("alice")["users"] == 1


def test_a_running_import_blocks_deletion(env):
    with env.app.state.import_locks.try_hold(env.ids["alice"]) as free:
        assert free
        response = env.delete("alice")
    assert response.status_code == 409
    assert env.rows("alice")["users"] == 1
    assert env.delete("alice").status_code == 204


def test_the_only_administrator_cannot_delete_themselves(env):
    response = env.delete("boss")
    assert response.status_code == 409
    assert "only administrator" in response.json()["detail"]
    assert env.rows("boss")["users"] == 1
    assert env.clients["boss"].get("/me").status_code == 200


def test_an_administrator_can_delete_themselves_once_another_exists(env):
    env.add("second", admin=True)
    assert env.delete("boss").status_code == 204
    assert env.delete("second").status_code == 409  # now the only one


def test_deleting_forgets_the_drafts_and_the_burst_count(env):
    cache: ModelCache = env.app.state.model_cache
    bucket: TokenBucket = env.app.state.ask_bucket
    env.clients["alice"].post("/ask", json={"question": QUESTION})
    env.clients["bob"].post("/ask", json={"question": QUESTION})
    assert {key[0] for key in cache.drafts._entries} == {env.ids["alice"], env.ids["bob"]}
    assert set(bucket._full_at) >= {env.ids["alice"], env.ids["bob"]}
    plans = len(cache.plans)

    env.delete("alice")

    assert {key[0] for key in cache.drafts._entries} == {env.ids["bob"]}
    assert env.ids["alice"] not in bucket._full_at and env.ids["bob"] in bucket._full_at
    assert len(cache.plans) == plans  # shared, and about no library


# --- the store and the cache -----------------------------------------------------------------


def test_the_store_refuses_to_delete_the_last_enabled_administrator(env):
    with pytest.raises(LastAdmin):
        env.store.delete_user(env.ids["boss"])
    assert env.store.get_user(env.ids["boss"]) is not None
    with pytest.raises(UnknownUser):
        env.store.delete_user(9999)


def test_a_disabled_administrator_is_not_the_last_one(env):
    env.add("second", admin=True)
    env.store.set_disabled(env.ids["second"], True)
    with pytest.raises(LastAdmin):
        env.store.delete_user(env.ids["boss"])  # the only enabled one
    env.store.delete_user(env.ids["second"])  # a disabled one may always go
    assert env.store.find_user("second") is None


def test_an_administrator_with_nobody_enabled_left_may_still_be_deleted_if_disabled(env):
    env.add("second", admin=True)
    env.store.set_disabled(env.ids["second"], True)
    with get_engine(get_settings()).begin() as conn:  # no way in through the API: disabled boss too
        conn.execute(tables.users.update().values(disabled=True))
    env.store.delete_user(env.ids["second"])
    assert env.store.find_user("second") is None


def test_an_account_that_vanishes_during_the_request_is_still_a_204(env, monkeypatch):
    def gone(self, user_id):
        raise UnknownUser(user_id)

    monkeypatch.setattr(type(env.store), "delete_user", gone)
    assert env.delete("alice").status_code == 204


def test_forgetting_a_user_drops_only_their_drafts():
    cache = ModelCache(max_entries=10)
    cache.keep_draft(1, "w", "p1", "d")
    cache.keep_draft(1, "w", "p2", "d")
    cache.keep_draft(2, "w", "p1", "d")
    assert cache.forget_user(1) == 2
    assert cache.draft(1, "w", "p1") is None and cache.draft(2, "w", "p1") == "d"
    assert cache.forget_user(1) == 0


def test_a_bucket_forgets_a_user():
    bucket = TokenBucket(2, 10, clock=lambda: 0.0)
    bucket.take(1)
    bucket.take(1)
    bucket.forget(1)
    bucket.forget(99)
    bucket.take(1)  # a full bucket again
