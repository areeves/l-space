"""Settings that decide who may reach the API (CORS origins, allowed hosts), the secret database
URL, the checks on numeric settings, and that ``.env.example`` keeps up with ``Settings``."""

from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from l_space.accounts import set_password
from l_space.core.settings import Settings
from l_space.library.store import LibraryStore
from l_space.main import create_app

ROOT = Path(__file__).resolve().parent.parent
PASSWORD = "correct horse battery"


def settings(**values):
    return Settings(_env_file=None, **values)


# --- parsing ---------------------------------------------------------------------------------


def test_both_lists_are_empty_by_default():
    assert settings().cors_origins == [] and settings().allowed_hosts == []


@pytest.mark.parametrize(
    "text, expected",
    [
        ("https://a.example", ["https://a.example"]),
        ("https://a.example,http://localhost:5173", ["https://a.example", "http://localhost:5173"]),
        (" https://a.example , http://b.example:8080 ,", ["https://a.example", "http://b.example:8080"]),
        ("", []),
        (" , ", []),
    ],
)
def test_origins_are_comma_separated(text, expected):
    assert settings(cors_origins=text).cors_origins == expected


def test_a_list_given_in_code_is_taken_as_it_is():
    assert settings(cors_origins=["https://a.example"]).cors_origins == ["https://a.example"]


def test_the_lists_come_from_the_environment(monkeypatch):
    monkeypatch.setenv("L_SPACE_CORS_ORIGINS", "https://a.example,https://b.example")
    monkeypatch.setenv("L_SPACE_ALLOWED_HOSTS", "a.example, *.b.example")
    loaded = Settings(_env_file=None)
    assert loaded.cors_origins == ["https://a.example", "https://b.example"]
    assert loaded.allowed_hosts == ["a.example", "*.b.example"]


@pytest.mark.parametrize(
    "origin",
    [
        "*",
        "a.example",  # no scheme
        "ftp://a.example",
        "https://a.example/",  # a trailing slash never matches what a browser sends
        "https://a.example/app",
        "https://*.example.com",
        "https://a.example?x=1",
        "https://user@a.example",
        "https://",
        "https://a.example:",
        "https://a.example:abc",
        "https://a.example:123456",
        "https://a.example:80/x",
        "https://a b.example",
        '["https://a.example"]',  # JSON is not the format
    ],
)
def test_a_bad_origin_stops_the_app_from_starting(origin):
    with pytest.raises(ValidationError, match="not an origin"):
        settings(cors_origins=origin)


@pytest.mark.parametrize(
    "host",
    ["*", "https://a.example", "a.example:8000", "a.example/", "[::1]", "a b", "*.", "a.*.example"],
)
def test_a_bad_host_stops_the_app_from_starting(host):
    with pytest.raises(ValidationError, match="not a host name"):
        settings(allowed_hosts=host)


@pytest.mark.parametrize("host", ["localhost", "127.0.0.1", "a.example", "*.a.example", "Host-1"])
def test_usable_hosts_are_accepted(host):
    assert settings(allowed_hosts=host).allowed_hosts == [host]


# --- the secret ------------------------------------------------------------------------------


def test_the_database_password_is_not_shown_when_settings_are_printed():
    loaded = settings(database_url="postgresql://app:hunter2@db.example/l_space")
    for text in (repr(loaded), str(loaded), loaded.model_dump_json()):
        assert "hunter2" not in text
    assert loaded.sqlalchemy_url().password == "hunter2"
    assert loaded.sqlalchemy_url().host == "db.example"


def test_without_a_database_url_the_path_is_used():
    assert settings(db_path=Path("x/y.db")).sqlalchemy_url().database == "x/y.db"


# --- numbers that make no sense --------------------------------------------------------------


@pytest.mark.parametrize(
    "name",
    [
        "db_pool_timeout", "session_idle_days", "session_lifetime_days", "login_window_seconds",
        "ollama_connect_timeout", "ollama_timeout",
    ],
)
@pytest.mark.parametrize("value", [0, -1])
def test_durations_must_be_positive(name, value):
    with pytest.raises(ValidationError):
        settings(**{name: value})


@pytest.mark.parametrize(
    "name", ["login_max_tracked", "max_upload_bytes", "max_upload_rows", "books_page_default",
             "books_page_max"],
)
@pytest.mark.parametrize("value", [0, -5])
def test_sizes_must_be_at_least_one(name, value):
    with pytest.raises(ValidationError):
        settings(**{name: value})


# --- .env.example ----------------------------------------------------------------------------


def example_lines():
    lines = (ROOT / ".env.example").read_text().splitlines()
    return [line for line in lines if line.startswith("L_SPACE_")], [
        line.removeprefix("# ") for line in lines if line.startswith("# L_SPACE_")
    ]


def test_every_setting_is_in_the_example():
    active, commented = example_lines()
    named = {line.split("=")[0].removeprefix("L_SPACE_").lower() for line in active + commented}
    assert named == set(Settings.model_fields)


def test_each_setting_is_listed_once_as_a_value_and_at_most_once_as_an_example():
    active, commented = example_lines()
    names = [line.split("=")[0] for line in active]
    assert len(names) == len(set(names))
    assert len({line.split("=")[0] for line in commented}) == len(commented)


def test_the_values_shown_are_the_defaults():
    """The file says "every setting is listed with its default": loading it must change nothing."""
    from_file = Settings(_env_file=ROOT / ".env.example")
    default = settings()
    # Settings with no default value are written out only as commented examples.
    assert from_file.model_dump() == default.model_dump()


def test_the_commented_examples_are_valid_values():
    _, commented = example_lines()
    values = {line.split("=")[0].removeprefix("L_SPACE_").lower(): line.split("=", 1)[1]
              for line in commented}
    Settings(_env_file=None, **values)


# --- allowed hosts ---------------------------------------------------------------------------


@pytest.fixture
def served(tmp_path, monkeypatch):
    def serve(**env):
        monkeypatch.setenv("L_SPACE_DB_PATH", str(tmp_path / "t.db"))
        for name, value in env.items():
            monkeypatch.setenv(f"L_SPACE_{name}", value)
        return TestClient(create_app())

    return serve


def test_any_host_is_served_when_none_are_listed(served):
    with served() as client:
        assert client.get("/health", headers={"host": "anything.example"}).status_code == 200


def test_only_listed_hosts_are_served(served):
    with served(ALLOWED_HOSTS="l-space.example,*.corp.example") as client:
        ok = lambda host: client.get("/health", headers={"host": host}).status_code
        assert ok("l-space.example") == 200
        assert ok("l-space.example:8000") == 200  # the port is not part of the name
        assert ok("a.corp.example") == 200
        assert ok("evil.example") == 400
        assert ok("l-space.example.evil.example") == 400
        assert ok("corp.example") == 400  # *.x does not include x itself
        assert ok("localhost") == 400


def test_a_refused_host_is_refused_before_anything_else(served):
    with served(ALLOWED_HOSTS="l-space.example") as client:
        for method, path in (("GET", "/me"), ("POST", "/library/import"), ("GET", "/nope")):
            response = client.request(method, path, headers={"host": "evil.example"})
            assert response.status_code == 400, (method, path)  # not 401, 404 or 413


# --- CORS ------------------------------------------------------------------------------------

ORIGIN = "https://library.example"


def preflight(client, origin=ORIGIN, method="POST", headers="authorization,content-type"):
    return client.options(
        "/ask",
        headers={
            "Origin": origin,
            "Access-Control-Request-Method": method,
            "Access-Control-Request-Headers": headers,
        },
    )


def test_no_cross_origin_access_unless_origins_are_listed(served):
    with served() as client:
        answer = preflight(client)
        assert answer.status_code == 405  # no CORS handling at all: the route has no OPTIONS
        assert "access-control-allow-origin" not in answer.headers
        got = client.get("/health", headers={"Origin": ORIGIN})
        assert "access-control-allow-origin" not in got.headers


def test_a_listed_origin_may_preflight_and_call(served):
    with served(CORS_ORIGINS=f"{ORIGIN},http://localhost:5173") as client:
        for origin in (ORIGIN, "http://localhost:5173"):
            answer = preflight(client, origin)
            assert answer.status_code == 200
            assert answer.headers["access-control-allow-origin"] == origin
            allowed = answer.headers["access-control-allow-headers"].casefold()
            assert "authorization" in allowed and "content-type" in allowed
            assert answer.headers["access-control-max-age"] == "600"
        got = client.get("/health", headers={"Origin": ORIGIN})
        assert got.headers["access-control-allow-origin"] == ORIGIN


def test_credentials_are_never_allowed_across_origins(served):
    with served(CORS_ORIGINS=ORIGIN) as client:
        assert "access-control-allow-credentials" not in preflight(client).headers
        assert "access-control-allow-credentials" not in client.get(
            "/health", headers={"Origin": ORIGIN}
        ).headers


@pytest.mark.parametrize(
    "origin", ["https://evil.example", "http://library.example", "https://library.example:8443"]
)
def test_any_other_origin_is_refused(served, origin):
    with served(CORS_ORIGINS="https://library.example") as client:
        answer = preflight(client, origin)
        assert answer.status_code == 400
        assert "access-control-allow-origin" not in answer.headers
        got = client.get("/health", headers={"Origin": origin})
        assert "access-control-allow-origin" not in got.headers


def test_only_the_methods_and_headers_the_api_uses_are_allowed(served):
    with served(CORS_ORIGINS=ORIGIN) as client:
        assert preflight(client, method="PUT").status_code == 400
        assert preflight(client, method="PATCH").status_code == 400
        assert preflight(client, headers="x-custom").status_code == 400
        for method in ("GET", "POST", "DELETE"):
            assert preflight(client, method=method).status_code == 200


def test_a_script_can_read_the_retry_time_and_the_download_name(served):
    with served(CORS_ORIGINS=ORIGIN) as client:
        got = client.get("/health", headers={"Origin": ORIGIN})
        exposed = got.headers["access-control-expose-headers"].casefold()
        assert "retry-after" in exposed and "content-disposition" in exposed


def test_cors_and_hosts_work_together(served):
    with served(CORS_ORIGINS=ORIGIN, ALLOWED_HOSTS="api.example") as client:
        good = client.get("/health", headers={"host": "api.example", "Origin": ORIGIN})
        assert good.status_code == 200 and good.headers["access-control-allow-origin"] == ORIGIN
        bad = client.get("/health", headers={"host": "evil.example", "Origin": ORIGIN})
        assert bad.status_code == 400 and "access-control-allow-origin" not in bad.headers


def test_a_real_429_carries_the_exposed_header(served, tmp_path):
    with served(CORS_ORIGINS=ORIGIN, LOGIN_MAX_FAILURES_PER_USER="1") as client:
        store = LibraryStore.from_settings(Settings())
        set_password(store, store.create_user("zed").id, PASSWORD)
        store.engine.dispose()
        headers = {"Origin": ORIGIN}
        client.post("/auth/token", data={"username": "zed", "password": "wrong"}, headers=headers)
        limited = client.post(
            "/auth/token", data={"username": "zed", "password": "wrong"}, headers=headers
        )
        assert limited.status_code == 429 and limited.headers["retry-after"]
        assert limited.headers["access-control-allow-origin"] == ORIGIN
