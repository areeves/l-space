"""Login, logout, /me, and the rule that every other route needs a token."""

from datetime import timedelta

import pytest
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient

from l_space.accounts import set_password
from l_space.api.deps import get_session_policy, get_store
from l_space.library import tables
from l_space.library.store import SessionPolicy
from l_space.main import create_app
from stores import new_store

PASSWORD = "correct horse battery"
PUBLIC = {"/health", "/auth/token", "/docs", "/redoc", "/openapi.json", "/docs/oauth2-redirect"}


@pytest.fixture
def store():
    s = new_store()
    set_password(s, s.create_user("alice").id, PASSWORD)
    s.create_user("nopassword")
    return s


def make_client(store, policy=None) -> TestClient:
    app = create_app()
    app.dependency_overrides[get_store] = lambda: store
    if policy is not None:
        app.dependency_overrides[get_session_policy] = lambda: policy
    return TestClient(app)


@pytest.fixture
def client(store):
    return make_client(store)


def login(client, username="alice", password=PASSWORD):
    return client.post("/auth/token", data={"username": username, "password": password})


def bearer(token):
    return {"Authorization": f"Bearer {token}"}


# --- login -----------------------------------------------------------------------------------


def test_login_returns_a_bearer_token_that_opens_me(client):
    body = login(client).json()
    assert body["token_type"] == "bearer" and len(body["access_token"]) >= 43 and body["expires_at"]
    me = client.get("/me", headers=bearer(body["access_token"]))
    assert me.status_code == 200 and me.json()["username"] == "alice"


def test_me_shows_no_id_and_nothing_about_the_password(client):
    token = login(client).json()["access_token"]
    assert set(client.get("/me", headers=bearer(token)).json()) == {
        "username", "is_admin", "created_at",
    }


def test_every_login_gets_a_new_token_and_both_work(client):
    first, second = (login(client).json()["access_token"] for _ in range(2))
    assert first != second
    assert all(client.get("/me", headers=bearer(t)).status_code == 200 for t in (first, second))


def test_the_username_ignores_case(client):
    assert login(client, "ALICE").status_code == 200


def failure(client, **kw):
    resp = login(client, **kw)
    return resp.status_code, resp.json(), resp.headers.get("www-authenticate")


def test_every_kind_of_failed_login_is_the_same_401(store, client):
    from sqlalchemy import update

    set_password(store, store.create_user("carol").id, PASSWORD)
    with store.engine.begin() as conn:
        conn.execute(update(tables.users).where(tables.users.c.username == "carol").values(disabled=True))
    results = {
        failure(client, password="wrong password!!")[0:3] == failure(client, username=name)[0:3]
        for name in ("nobody", "nopassword", "carol")
        for _ in [0]
    }
    assert results == {True}
    status, body, header = failure(client, username="nobody")
    assert status == 401 and header == "Bearer" and "nobody" not in str(body)


def test_login_needs_form_encoding_not_json(client):
    assert client.post("/auth/token", json={"username": "alice", "password": PASSWORD}).status_code == 422


# --- using a token ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "headers",
    [{}, {"Authorization": "Bearer"}, {"Authorization": "Bearer nonsense"},
     {"Authorization": "Basic YWxpY2U6cHc="}, {"Authorization": "nonsense"}],
)
def test_a_missing_or_bad_token_is_one_and_the_same_401(client, headers):
    resp = client.get("/me", headers=headers)
    reference = client.get("/me")
    assert resp.status_code == 401
    assert resp.json() == reference.json()
    assert resp.headers["www-authenticate"] == "Bearer"


def test_a_token_in_the_query_string_is_not_accepted(client):
    token = login(client).json()["access_token"]
    assert client.get("/me", params={"access_token": token, "token": token}).status_code == 401


def test_an_expired_token_is_a_401(store):
    client = make_client(store, SessionPolicy(lifetime=timedelta(0)))
    token = login(client).json()["access_token"]
    assert client.get("/me", headers=bearer(token)).status_code == 401


def test_a_disabled_account_loses_access_at_once(store, client):
    from sqlalchemy import update

    token = login(client).json()["access_token"]
    with store.engine.begin() as conn:
        conn.execute(update(tables.users).values(disabled=True))
    assert client.get("/me", headers=bearer(token)).status_code == 401


# --- logout ----------------------------------------------------------------------------------


def test_logout_ends_that_login_only(client):
    first, second = (login(client).json()["access_token"] for _ in range(2))
    assert client.post("/auth/logout", headers=bearer(first)).status_code == 204
    assert client.get("/me", headers=bearer(first)).status_code == 401
    assert client.get("/me", headers=bearer(second)).status_code == 200


def test_logout_needs_a_token(client):
    assert client.post("/auth/logout").status_code == 401


def test_logging_out_twice_is_a_401(client):
    token = login(client).json()["access_token"]
    client.post("/auth/logout", headers=bearer(token))
    assert client.post("/auth/logout", headers=bearer(token)).status_code == 401


# --- every route -----------------------------------------------------------------------------


def all_routes(app):
    """Every route of the app. Included routers are wrapped, so look inside the wrapper."""
    for route in app.routes:
        inner = getattr(route, "original_router", None)
        yield from (inner.routes if inner is not None else [route])


def concrete(path: str) -> str:
    return path.replace("{public_id}", "x")


def test_every_route_outside_the_allowlist_is_a_401_without_credentials(client):
    # Enumerates the app, so a route added later and left open fails here.
    routes = [r for r in all_routes(client.app) if r.path not in PUBLIC]
    assert {r.path for r in routes} >= {"/me", "/library/books", "/ask", "/auth/logout"}
    for route in routes:
        for method in route.methods - {"HEAD", "OPTIONS"}:
            resp = client.request(method, concrete(route.path))
            assert resp.status_code == 401, f"{method} {route.path} answered {resp.status_code}"


def test_the_allowlist_names_only_real_public_routes(client):
    paths = {r.path for r in all_routes(client.app)}
    assert PUBLIC <= paths
    assert client.get("/health").status_code == 200


def test_every_protected_route_carries_the_swagger_padlock(client):
    spec = client.get("/openapi.json").json()
    scheme = next(iter(spec["components"]["securitySchemes"].values()))
    assert scheme["flows"]["password"]["tokenUrl"] == "auth/token"
    for path, ops in spec["paths"].items():
        for op in ops.values():
            assert ("security" in op) == (path not in {"/health", "/auth/token"}), path


# --- configuration ---------------------------------------------------------------------------


def test_the_docs_can_be_turned_off(monkeypatch):
    monkeypatch.setenv("L_SPACE_DOCS_ENABLED", "false")
    client = TestClient(create_app())
    assert [client.get(p).status_code for p in ("/docs", "/redoc", "/openapi.json")] == [404] * 3
    assert client.get("/health").status_code == 200


def test_swagger_does_not_persist_the_token_unless_asked(monkeypatch):
    assert "persistAuthorization" not in TestClient(create_app()).get("/docs").text
    monkeypatch.setenv("L_SPACE_SWAGGER_PERSIST_AUTHORIZATION", "true")
    assert "persistAuthorization" in TestClient(create_app()).get("/docs").text


def test_starting_the_app_purges_dead_sessions(tmp_path, monkeypatch):
    from datetime import UTC, datetime

    from l_space.core.settings import get_settings
    from l_space.library.engine import get_engine
    from l_space.library.migrate import migrate
    from l_space.library.store import LibraryStore

    monkeypatch.setenv("L_SPACE_DB_PATH", str(tmp_path / "t.db"))
    settings = get_settings()
    migrate(get_engine(settings))
    store = LibraryStore.from_settings(settings)
    owner = store.default_owner()
    long_ago = datetime(2020, 1, 1, tzinfo=UTC)
    store.create_session(owner.id, SessionPolicy(), now=long_ago)
    live = store.create_session(owner.id, SessionPolicy()).token
    with TestClient(create_app()):
        pass
    assert store.user_for_token(live, SessionPolicy()) is not None
    with store.engine.connect() as conn:
        assert conn.exec_driver_sql("SELECT count(*) FROM sessions").scalar() == 1
    get_engine(settings).dispose()


def test_the_login_route_is_the_only_unauthenticated_post(client):
    open_posts = [
        r.path for r in all_routes(client.app)
        if isinstance(r, APIRoute) and "POST" in r.methods and r.path != "/auth/token"
        and client.post(concrete(r.path)).status_code != 401
    ]
    assert open_posts == []
