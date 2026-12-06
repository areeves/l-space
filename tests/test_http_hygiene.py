"""Security headers, request ids, the log formats, the access log and the client address."""

import json
import logging
import re
import sys
from datetime import datetime
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError
from sqlalchemy import insert
from sqlalchemy.exc import IntegrityError

from fakes import FakeProvider
from l_space.accounts import set_password
from l_space.api.hygiene import REQUEST_ID_HEADER, RequestIdMiddleware, SecurityHeadersMiddleware
from l_space.api.routes import get_provider
from l_space.api.throttle import client_address
from l_space.core import logs
from l_space.core.logs import JsonFormatter, WithoutQueryString, configure_logging
from l_space.core.settings import Settings
from l_space.library import tables
from l_space.library.engine import create_db_engine
from l_space.library.models import Book
from l_space.library.store import LibraryStore
from l_space.main import create_app

PASSWORD = "correct horse battery"
SECURITY = {
    "x-content-type-options": "nosniff",
    "x-frame-options": "DENY",
    "referrer-policy": "no-referrer",
    "cache-control": "no-store",
}
CSP = "default-src 'none'; frame-ancestors 'none'"


@pytest.fixture
def served(tmp_path, monkeypatch):
    def serve(**env):
        monkeypatch.setenv("L_SPACE_DB_PATH", str(tmp_path / "t.db"))
        for name, value in env.items():
            monkeypatch.setenv(f"L_SPACE_{name}", value)
        app = create_app()
        app.dependency_overrides[get_provider] = lambda: FakeProvider(
            '{"op": "list_books"}', "You have books."
        )
        return app

    return serve


def login(client, name="reader"):
    store = LibraryStore.from_settings(Settings())
    user = store.create_user(name)
    set_password(store, user.id, PASSWORD)
    store.for_user(user.id).import_books([Book(source_id="1", title="Secretbook")])
    store.engine.dispose()
    token = client.post("/auth/token", data={"username": name, "password": PASSWORD}).json()[
        "access_token"
    ]
    return {"Authorization": f"Bearer {token}"}


# --- security headers ------------------------------------------------------------------------


def test_every_kind_of_response_has_the_headers(served):
    with TestClient(served(ALLOWED_HOSTS="testserver")) as client:
        headers = login(client)
        responses = {
            "ok": client.get("/health"),
            "api": client.get("/me", headers=headers),
            "unauthorised": client.get("/me"),
            "missing": client.get("/nope"),
            "invalid": client.post("/ask", headers=headers, json={}),
            "too large": client.post(
                "/library/import", headers=headers, files={"file": ("l.csv", "x" * 30_000_000)}
            ),
            "wrong host": client.get("/health", headers={"host": "evil.example"}),
            "export": client.get("/me/export", headers=headers),
        }
    assert responses["wrong host"].status_code == 400
    assert responses["too large"].status_code == 413
    for name, response in responses.items():
        for header, value in SECURITY.items():
            assert response.headers.get(header) == value, (name, header)
        assert response.headers.get("content-security-policy") == CSP, name


@pytest.mark.parametrize("path", ["/docs", "/redoc"])
def test_the_interactive_docs_keep_to_the_other_headers(served, path):
    with TestClient(served()) as client:
        response = client.get(path)
    assert response.status_code == 200
    assert "content-security-policy" not in response.headers
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.headers["x-frame-options"] == "DENY"


def test_the_schema_is_not_exempt(served):
    with TestClient(served()) as client:
        assert client.get("/openapi.json").headers["content-security-policy"] == CSP


def test_hsts_is_sent_only_when_asked_for(served):
    with TestClient(served()) as client:
        assert "strict-transport-security" not in client.get("/health").headers
    with TestClient(served(HSTS_SECONDS="31536000")) as client:
        assert client.get("/health").headers["strict-transport-security"] == "max-age=31536000"


def test_a_header_a_route_set_is_left_alone():
    async def app(scope, receive, send):
        await send({"type": "http.response.start", "status": 200,
                    "headers": [(b"cache-control", b"max-age=60")]})
        await send({"type": "http.response.body", "body": b""})

    from starlette.testclient import TestClient as Starlette

    response = Starlette(SecurityHeadersMiddleware(app)).get("/x")
    assert response.headers["cache-control"] == "max-age=60"
    assert response.headers["x-frame-options"] == "DENY"


def test_the_headers_do_not_change_what_cors_sends(served):
    with TestClient(served(CORS_ORIGINS="https://library.example")) as client:
        got = client.get("/health", headers={"Origin": "https://library.example"})
    assert got.headers["access-control-allow-origin"] == "https://library.example"
    assert REQUEST_ID_HEADER.casefold() in got.headers["access-control-expose-headers"].casefold()
    assert got.headers["x-frame-options"] == "DENY"


# --- request ids -----------------------------------------------------------------------------


def test_each_request_gets_its_own_id(served):
    with TestClient(served()) as client:
        ids = {client.get("/health").headers[REQUEST_ID_HEADER] for _ in range(5)}
    assert len(ids) == 5
    assert all(re.fullmatch(r"[0-9a-f]{32}", i) for i in ids)


@pytest.mark.parametrize("supplied", ["abc-123", "Trace.ID_7", "a" * 64, "0"])
def test_a_plain_id_from_the_caller_is_kept(served, supplied):
    with TestClient(served()) as client:
        got = client.get("/health", headers={REQUEST_ID_HEADER: supplied})
    assert got.headers[REQUEST_ID_HEADER] == supplied


@pytest.mark.parametrize("supplied", ["", "has space", "a" * 65, "semi;colon", "quo\"te", "é"])
def test_any_other_id_is_replaced(served, supplied):
    with TestClient(served()) as client:
        got = client.get("/health", headers={REQUEST_ID_HEADER: supplied.encode("latin-1")})
    assert re.fullmatch(r"[0-9a-f]{32}", got.headers[REQUEST_ID_HEADER])


def test_errors_and_refused_hosts_have_ids_too(served):
    with TestClient(served(ALLOWED_HOSTS="testserver")) as client:
        for response in (
            client.get("/me"),
            client.get("/nope"),
            client.get("/health", headers={"host": "evil.example"}),
        ):
            assert response.headers[REQUEST_ID_HEADER]
        mine = client.get("/health", headers={"host": "evil.example", REQUEST_ID_HEADER: "mine-1"})
        assert mine.headers[REQUEST_ID_HEADER] == "mine-1"


def test_the_logs_of_a_request_carry_its_id_and_it_ends_with_the_request(served, caplog):
    caplog.set_level(logging.INFO, logger="l_space.ask.questions")
    with TestClient(served()) as client:
        headers = login(client)
        response = client.post(
            "/ask", headers={**headers, REQUEST_ID_HEADER: "trace-42"}, json={"question": "How many?"}
        )
    assert response.status_code == 200
    (record,) = [r for r in caplog.records if r.name == "l_space.ask.questions"]
    assert record.request_id == "trace-42"
    assert logs.request_id_var.get() == "-"
    assert logging.getLogger("x").makeRecord("x", 20, "f", 1, "m", (), None).request_id == "-"


def test_the_id_middleware_leaves_other_scopes_alone():
    seen = []

    async def app(scope, receive, send):
        seen.append(scope["type"])

    import asyncio

    asyncio.run(RequestIdMiddleware(app)({"type": "lifespan"}, None, None))
    assert seen == ["lifespan"]


# --- log formats -----------------------------------------------------------------------------


def record(message="hello %s", args=("there",), exc_info=None, **extra):
    made = logging.LogRecord("l_space.x", logging.WARNING, __file__, 1, message, args, exc_info)
    made.request_id = "rid-1"
    made.__dict__.update(extra)
    return made


def test_a_json_line_is_one_object_with_the_usual_keys():
    line = JsonFormatter().format(record())
    assert "\n" not in line
    entry = json.loads(line)
    assert entry["message"] == "hello there"
    assert (entry["level"], entry["logger"], entry["request_id"]) == ("WARNING", "l_space.x", "rid-1")
    assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}\+00:00", entry["time"])
    assert "exception" not in entry


def test_fields_are_merged_but_cannot_replace_the_usual_keys():
    entry = json.loads(
        JsonFormatter().format(record(fields={"user_id": 7, "outcome": "answered", "level": "no"}))
    )
    assert (entry["user_id"], entry["outcome"], entry["level"]) == (7, "answered", "WARNING")


def test_odd_fields_never_break_a_line():
    assert "fields" not in json.loads(JsonFormatter().format(record(fields="not a dict")))
    entry = json.loads(JsonFormatter().format(record(fields={"when": object}, extra=1)))
    assert "when" in entry
    assert json.loads(JsonFormatter().format(record("日本 ♥ %s", ("é",))))["message"] == "日本 ♥ é"


def test_an_exception_goes_in_one_key():
    try:
        raise ValueError("boom")
    except ValueError:
        entry = json.loads(JsonFormatter().format(record(exc_info=sys.exc_info())))
    assert "ValueError: boom" in entry["exception"]


def test_the_question_line_has_its_values_as_fields_in_json(served, capsys):
    with TestClient(served(LOG_FORMAT="json")) as client:
        headers = login(client)
        client.post("/ask", headers={**headers, REQUEST_ID_HEADER: "trace-9"}, json={"question": "?"})
    lines = [json.loads(line) for line in capsys.readouterr().err.splitlines() if line.startswith("{")]
    (entry,) = [e for e in lines if e["logger"] == "l_space.ask.questions"]
    assert entry["request_id"] == "trace-9"
    assert entry["outcome"] == "answered" and entry["model_called"] is True
    assert entry["message"].startswith("question {")


def test_text_is_still_text_with_the_request_id(served, capsys):
    with TestClient(served()) as client:
        headers = login(client)
        client.post("/ask", headers={**headers, REQUEST_ID_HEADER: "trace-8"}, json={"question": "?"})
    err = capsys.readouterr().err
    line = next(line for line in err.splitlines() if "l_space.ask.questions" in line)
    assert "[trace-8]" in line and "INFO" in line and not line.startswith("{")


def test_configuring_twice_replaces_rather_than_adds():
    root = logging.getLogger()
    configure_logging("INFO", "text")
    configure_logging("WARNING", "json")
    ours = [h for h in root.handlers if h.get_name() == "l-space"]
    assert len(ours) == 1 and isinstance(ours[0].formatter, JsonFormatter)
    assert root.level == logging.WARNING
    configure_logging("INFO", "text")
    ours = [h for h in root.handlers if h.get_name() == "l-space"]
    assert len(ours) == 1 and not isinstance(ours[0].formatter, JsonFormatter)
    uvicorn = logging.getLogger("uvicorn.error")
    assert uvicorn.handlers != ours or uvicorn.propagate is False


def test_json_mode_takes_over_uvicorns_own_lines():
    try:
        configure_logging("INFO", "json")
        for name in ("uvicorn.error", "uvicorn.access"):
            logger = logging.getLogger(name)
            assert len(logger.handlers) == 1 and isinstance(logger.handlers[0].formatter, JsonFormatter)
    finally:
        for name in ("uvicorn.error", "uvicorn.access"):
            logging.getLogger(name).handlers = []
            logging.getLogger(name).propagate = True
        configure_logging("INFO", "text")


@pytest.mark.parametrize("level", ["info", "Warning", "DEBUG"])
def test_the_level_may_be_written_in_any_case(level):
    assert Settings(_env_file=None, log_level=level).log_level == level.upper()


@pytest.mark.parametrize("level", ["verbose", "", "10", "TRACE"])
def test_an_unknown_level_stops_the_app_from_starting(level):
    with pytest.raises(ValidationError, match="log_level"):
        Settings(_env_file=None, log_level=level)


@pytest.mark.parametrize("name, value", [
    ("log_format", "yaml"), ("trusted_proxy_hops", 0), ("trusted_proxy_hops", 11),
    ("hsts_seconds", -1),
])
def test_bad_values_are_refused(name, value):
    with pytest.raises(ValidationError):
        Settings(_env_file=None, **{name: value})


# --- the access log --------------------------------------------------------------------------


def access(path):
    return logging.LogRecord(
        "uvicorn.access", logging.INFO, __file__, 1, '%s - "%s %s HTTP/%s" %d',
        ("127.0.0.1:5", "GET", path, "1.1", 200), None,
    )


def test_the_query_string_is_cut_from_the_access_log():
    made = access("/library/books?cursor=U2VjcmV0Ym9vaw&limit=5")
    assert WithoutQueryString().filter(made) is True
    assert made.getMessage() == '127.0.0.1:5 - "GET /library/books HTTP/1.1" 200'
    assert "Secretbook" not in made.getMessage() and "U2Vj" not in made.getMessage()


def test_paths_without_queries_and_other_records_are_untouched():
    made = access("/me")
    WithoutQueryString().filter(made)
    assert made.args[2] == "/me"
    other = logging.LogRecord("x", logging.INFO, __file__, 1, "a %s", ("b?c",), None)
    WithoutQueryString().filter(other)
    assert other.getMessage() == "a b?c"
    odd = logging.LogRecord("x", logging.INFO, __file__, 1, "plain", None, None)
    assert WithoutQueryString().filter(odd) is True and odd.getMessage() == "plain"


def test_the_filter_is_installed_once_however_often_the_app_is_made(served):
    served()
    served()
    filters = logging.getLogger("uvicorn.access").filters
    assert len([f for f in filters if isinstance(f, WithoutQueryString)]) == 1


# --- database errors -------------------------------------------------------------------------


@pytest.mark.parametrize("memory", [True, False])
def test_an_error_from_the_database_does_not_hold_the_values(tmp_path, memory):
    url = "sqlite://" if memory else f"sqlite:///{tmp_path / 'e.db'}"
    engine = create_db_engine(url)
    tables.metadata.create_all(engine)
    row = {
        "username": "Secretname",
        "is_admin": False,
        "disabled": False,
        "created_at": datetime(2026, 1, 1),
    }
    with pytest.raises(IntegrityError) as caught, engine.begin() as conn:
        conn.execute(insert(tables.users).values(**row))
        conn.execute(insert(tables.users).values(**row))
    assert "Secretname" not in str(caught.value) and "Secretname" not in repr(caught.value)
    assert "[parameters" not in str(caught.value)
    engine.dispose()


def test_other_databases_get_the_same_protection(monkeypatch):
    seen = {}
    monkeypatch.setattr("l_space.library.engine.create_engine",
                        lambda url, **kwargs: seen.update(kwargs) or SimpleNamespace())
    create_db_engine("postgresql://u:p@h/d")
    assert seen["hide_parameters"] is True
    assert seen["pool_pre_ping"] is True  # a restarted server costs a retry, not a failed request
    assert seen["pool_timeout"] == 30.0


def test_the_pool_timeout_reaches_other_databases(monkeypatch):
    seen = {}
    monkeypatch.setattr("l_space.library.engine.create_engine",
                        lambda url, **kwargs: seen.update(kwargs) or SimpleNamespace())
    create_db_engine("postgresql://u:p@h/d", pool_timeout=7)
    assert seen["pool_timeout"] == 7


# --- the client address ----------------------------------------------------------------------


def request(forwarded=None, host="10.0.0.1"):
    headers = {} if forwarded is None else {"x-forwarded-for": forwarded}
    return SimpleNamespace(headers=headers, client=SimpleNamespace(host=host) if host else None)


def trusting(hops=1):
    return Settings(_env_file=None, trust_x_forwarded_for=True, trusted_proxy_hops=hops)


@pytest.mark.parametrize(
    "header, hops, expected",
    [
        ("1.2.3.4", 1, "1.2.3.4"),
        ("9.9.9.9, 1.2.3.4", 1, "1.2.3.4"),  # a client's own entries come before the proxy's
        ("6.6.6.6, 9.9.9.9, 1.2.3.4", 1, "1.2.3.4"),
        ("9.9.9.9, 1.2.3.4", 2, "9.9.9.9"),
        ("6.6.6.6,9.9.9.9,1.2.3.4", 3, "6.6.6.6"),
        ("1.2.3.4", 2, "10.0.0.1"),  # fewer entries than proxies: not believed
        ("", 1, "10.0.0.1"),
        (" ", 1, "10.0.0.1"),
        ("not-an-ip", 1, "10.0.0.1"),
        ("1.2.3.4, <script>", 1, "10.0.0.1"),
        ("1.2.3.4, ", 1, "10.0.0.1"),
        ("999.1.1.1", 1, "10.0.0.1"),
        ("2001:DB8::1", 1, "2001:db8::1"),  # written one way only
        ("x" * 5000, 1, "10.0.0.1"),
    ],
)
def test_the_address_is_the_entry_our_outermost_proxy_added(header, hops, expected):
    assert client_address(request(header), trusting(hops)) == expected


def test_the_header_is_ignored_unless_trusted():
    assert client_address(request("1.2.3.4"), Settings(_env_file=None)) == "10.0.0.1"


def test_no_header_and_no_peer():
    assert client_address(request(None), trusting()) == "10.0.0.1"
    assert client_address(request("junk", host=None), trusting()) == "unknown"


def test_the_id_is_gone_from_the_logs_once_the_request_is_over():
    import asyncio

    async def app(scope, receive, send):
        seen.append(logs.request_id_var.get())

    async def run():
        await RequestIdMiddleware(app)(
            {"type": "http", "headers": [(b"x-request-id", b"inside-1")]}, None, None
        )
        return logs.request_id_var.get()

    seen = []
    assert asyncio.run(run()) == "-" and seen == ["inside-1"]


def test_installing_the_record_factory_again_changes_nothing():
    logs.install_record_factory()
    first = logging.getLogRecordFactory()
    logs.install_record_factory()
    assert logging.getLogRecordFactory() is first


def test_json_keeps_other_scripts_readable_in_the_line_itself():
    line = JsonFormatter().format(record("日本 ♥ é", ()))
    assert "日本 ♥ é" in line
