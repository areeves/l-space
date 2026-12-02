"""Account management: admin routes, disabling, and changing your own password."""

import threading

import pytest
from fastapi.testclient import TestClient

from l_space.accounts import authenticate, set_password
from l_space.api.admin import router as admin_router
from l_space.api.deps import get_store, require_admin
from l_space.api.throttle import LoginThrottle
from l_space.core.security import hash_password
from l_space.library.store import LastAdmin, SessionPolicy, UnknownUser
from l_space.main import create_app
from stores import new_store

PASSWORD = "correct horse battery"
NEW = "a brand new passphrase"


@pytest.fixture
def store():
    s = new_store()  # "owner" is an administrator
    s.create_user("owner2", is_admin=True, password_hash=hash_password(PASSWORD))
    s.create_user("carol", password_hash=hash_password(PASSWORD))
    set_password(s, s.find_user("owner").id, PASSWORD)
    return s


@pytest.fixture
def app(store):
    app = create_app()
    app.dependency_overrides[get_store] = lambda: store
    app.state.login_throttle = LoginThrottle(per_user=3, per_address=1000, window=100)
    return app


def client_for(app, username, password=PASSWORD) -> TestClient:
    client = TestClient(app)
    resp = client.post("/auth/token", data={"username": username, "password": password})
    assert resp.status_code == 200, resp.text
    client.headers["Authorization"] = f"Bearer {resp.json()['access_token']}"
    return client


@pytest.fixture
def admin(app):
    return client_for(app, "owner")


def new_account(admin, name="dave", **extra):
    return admin.post("/admin/users", json={"username": name, "password": PASSWORD, **extra})


# --- who may use /admin ---------------------------------------------------------------------


def test_every_admin_route_requires_the_admin_dependency():
    from fastapi.routing import APIRoute

    routes = [r for r in admin_router.routes if isinstance(r, APIRoute)]
    assert len(routes) >= 3
    for route in routes:
        deps = {d.call for d in route.dependant.dependencies}
        assert require_admin in deps or any(
            require_admin in {x.call for x in d.dependencies} for d in route.dependant.dependencies
        ), route.path
    assert any(d.dependency is require_admin for d in admin_router.dependencies)


def test_a_non_admin_gets_403_on_every_admin_route(app):
    carol = client_for(app, "carol")
    for route in admin_router.routes:
        for method in route.methods:
            path = route.path.replace("{username}", "owner")
            resp = carol.request(method, path, json={"username": "x", "password": PASSWORD})
            assert resp.status_code == 403, (method, path)
    assert carol.get("/me").json()["is_admin"] is False


def test_no_token_is_401_not_403(app):
    assert TestClient(app).post("/admin/users", json={}).status_code == 401


# --- creating accounts ----------------------------------------------------------------------


def test_an_admin_creates_an_account_that_can_log_in(admin, app, store):
    resp = new_account(admin)
    assert resp.status_code == 201
    assert resp.json().keys() == {"username", "is_admin", "disabled", "created_at"}
    assert resp.json()["is_admin"] is False and resp.json()["disabled"] is False
    assert client_for(app, "dave").get("/me").json()["username"] == "dave"
    assert store.password_hash_for(store.find_user("dave").id) != PASSWORD


def test_the_new_accounts_library_starts_empty_and_is_its_own(admin, app):
    new_account(admin)
    assert client_for(app, "dave").get("/library/books").json()["books"] == []


def test_an_account_can_be_made_an_administrator(admin, app):
    new_account(admin, "erin", is_admin=True)
    assert new_account(client_for(app, "erin"), "frank").status_code == 201


def test_a_taken_username_is_a_conflict_ignoring_case(admin):
    assert new_account(admin, "dave").status_code == 201
    assert new_account(admin, "DAVE").status_code == 409
    assert new_account(admin, "  Dave ").status_code == 409


@pytest.mark.parametrize("name", ["", "   ", "x" * 65])
def test_bad_usernames_are_422(admin, name):
    assert new_account(admin, name).status_code == 422


def test_a_weak_password_is_422_and_creates_nothing(admin, store):
    resp = admin.post("/admin/users", json={"username": "gina", "password": "short"})
    assert resp.status_code == 422 and "at least" in resp.json()["detail"]
    assert store.find_user("gina") is None


def test_concurrent_creation_of_one_username_makes_exactly_one_account(tmp_path):
    # A file database, like a real deployment: an in-memory one shares a single connection
    # between threads, which SQLite cannot run transactions on concurrently.
    store = new_store(tmp_path / "race.db")
    set_password(store, store.default_owner().id, PASSWORD)
    app = create_app()
    app.dependency_overrides[get_store] = lambda: store
    admin = client_for(app, "owner")
    statuses = []
    gate = threading.Barrier(8)

    def create():
        gate.wait()
        statuses.append(new_account(admin, "racer").status_code)

    threads = [threading.Thread(target=create) for _ in range(8)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert sorted(statuses) == [201] + [409] * 7
    with store.engine.connect() as conn:
        count = conn.exec_driver_sql("SELECT count(*) FROM users WHERE username_cf = 'racer'")
        assert count.scalar() == 1


# --- disabling ------------------------------------------------------------------------------


def test_disabling_ends_the_accounts_sessions_and_logins_at_once(admin, app):
    carol = client_for(app, "carol")
    resp = admin.post("/admin/users/carol/disable")
    assert resp.status_code == 200 and resp.json()["disabled"] is True
    assert carol.get("/me").status_code == 401
    assert TestClient(app).post(
        "/auth/token", data={"username": "carol", "password": PASSWORD}
    ).status_code == 401


def test_enabling_allows_a_new_login_but_old_tokens_stay_dead(admin, app):
    carol = client_for(app, "carol")
    admin.post("/admin/users/carol/disable")
    assert admin.post("/admin/users/carol/enable").json()["disabled"] is False
    assert carol.get("/me").status_code == 401
    assert client_for(app, "carol").get("/me").status_code == 200


def test_disabling_one_account_leaves_the_others(admin, app):
    other = client_for(app, "owner2")
    admin.post("/admin/users/carol/disable")
    assert other.get("/me").status_code == 200


def test_the_username_in_the_path_ignores_case_and_unknown_is_404(admin):
    assert admin.post("/admin/users/CAROL/disable").status_code == 200
    assert admin.post("/admin/users/nobody/disable").status_code == 404
    assert admin.post("/admin/users/nobody/enable").status_code == 404


def test_disabling_and_enabling_are_repeatable(admin):
    assert admin.post("/admin/users/carol/disable").status_code == 200
    assert admin.post("/admin/users/carol/disable").status_code == 200
    assert admin.post("/admin/users/carol/enable").status_code == 200
    assert admin.post("/admin/users/carol/enable").status_code == 200


def test_the_books_of_a_disabled_account_are_kept(admin, app, store):
    from l_space.library.models import Book

    store.for_user(store.find_user("carol").id).import_books([Book(source_id="A", title="T")])
    admin.post("/admin/users/carol/disable")
    admin.post("/admin/users/carol/enable")
    assert len(client_for(app, "carol").get("/library/books").json()["books"]) == 1


# --- the last administrator -----------------------------------------------------------------


def test_the_only_administrator_cannot_disable_themselves(app, store):
    store.set_disabled(store.find_user("owner2").id, True)
    owner = client_for(app, "owner")
    resp = owner.post("/admin/users/owner/disable")
    assert resp.status_code == 409
    assert owner.get("/me").status_code == 200 and not store.find_user("owner").disabled


def test_one_of_two_administrators_may_disable_the_other_or_themselves(app, store):
    owner = client_for(app, "owner")
    assert owner.post("/admin/users/owner2/disable").status_code == 200
    assert owner.post("/admin/users/owner/disable").status_code == 409  # now the last one
    assert owner.post("/admin/users/owner2/enable").status_code == 200
    assert owner.post("/admin/users/owner/disable").status_code == 200  # owner2 can take over


def test_a_disabled_administrator_does_not_count_as_available(store):
    store.set_disabled(store.find_user("owner2").id, True)
    with pytest.raises(LastAdmin):
        store.set_disabled(store.find_user("owner").id, True)


def test_disabling_an_ordinary_account_never_needs_another_admin(store):
    store.set_disabled(store.find_user("owner2").id, True)
    store.set_disabled(store.find_user("carol").id, True)


def test_the_store_refuses_unknown_accounts(store):
    with pytest.raises(UnknownUser):
        store.set_disabled(999, True)


def test_a_refused_disable_revokes_nothing(app, store):
    store.set_disabled(store.find_user("owner2").id, True)
    owner = client_for(app, "owner")
    owner.post("/admin/users/owner/disable")
    assert owner.get("/me").status_code == 200


def test_set_disabled_revokes_in_the_same_step(store):
    policy = SessionPolicy()
    carol = store.find_user("carol")
    token = store.create_session(carol.id, policy).token
    store.set_disabled(carol.id, True)
    store.set_disabled(carol.id, False)
    assert store.user_for_token(token, policy) is None


# --- changing your own password -------------------------------------------------------------


def change(client, current=PASSWORD, new=NEW):
    return client.post("/me/password", json={"current_password": current, "new_password": new})


def test_changing_the_password_replaces_it(app, store):
    carol = client_for(app, "carol")
    assert change(carol).status_code == 204
    assert authenticate(store, "carol", PASSWORD) is None
    assert authenticate(store, "carol", NEW) is not None


def test_changing_the_password_ends_the_other_logins_but_not_this_one(app):
    here, elsewhere = client_for(app, "carol"), client_for(app, "carol")
    change(here)
    assert here.get("/me").status_code == 200
    assert elsewhere.get("/me").status_code == 401


def test_another_accounts_sessions_are_untouched(app):
    carol, owner = client_for(app, "carol"), client_for(app, "owner")
    change(carol)
    assert owner.get("/me").status_code == 200


def test_a_wrong_current_password_is_403_and_changes_nothing(app, store):
    carol = client_for(app, "carol")
    assert change(carol, current="not my password!").status_code == 403
    assert authenticate(store, "carol", PASSWORD) is not None


def test_a_weak_new_password_is_422_and_changes_nothing(app, store):
    carol = client_for(app, "carol")
    assert change(carol, new="short").status_code == 422
    assert authenticate(store, "carol", PASSWORD) is not None
    assert client_for(app, "carol").get("/me").status_code == 200  # nothing was revoked


def test_a_stolen_token_cannot_guess_the_current_password_forever(app):
    carol = client_for(app, "carol")
    for _ in range(3):
        assert change(carol, current="wrong password!!").status_code == 403
    resp = change(carol)  # even the right one
    assert resp.status_code == 429 and int(resp.headers["retry-after"]) > 0


def test_a_correct_change_resets_the_count(app):
    carol = client_for(app, "carol")
    for _ in range(2):
        change(carol, current="wrong password!!")
    assert change(carol, new="first new passphrase").status_code == 204
    for _ in range(2):
        change(carol, current="wrong password!!", new="x" * 20)
    assert change(carol, current="first new passphrase", new=NEW).status_code == 204


def test_changing_a_password_needs_a_login(app):
    assert change(TestClient(app)).status_code == 401
