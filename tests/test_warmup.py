"""Warming the models at startup, and the providers the app shares."""

import http.server
import logging
import threading
import time
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from l_space.api.routes import get_provider, get_router_provider
from l_space.core.settings import Settings
from l_space.main import create_app, start_warmup


class Warmable:
    def __init__(self, model="m", error=None):
        self.model, self.error, self.warmed = model, error, 0

    def warm(self):
        self.warmed += 1
        if self.error:
            raise self.error


def settings(**kw):
    # the test environment turns warm-up off (conftest), so these ask for it explicitly
    return Settings(_env_file=None, **{"warm_model": True, **kw})


def test_warming_can_be_turned_off():
    assert start_warmup(settings(warm_model=False), Warmable(), Warmable()) is None


def test_each_distinct_model_is_warmed_once():
    writer, router = Warmable("w"), Warmable("r")
    start_warmup(settings(), writer, router).join(5)
    assert (writer.warmed, router.warmed) == (1, 1)
    same = Warmable()
    start_warmup(settings(), same, same).join(5)
    assert same.warmed == 1  # the router is the writer: loaded once


def test_a_failing_warm_up_is_logged_and_never_raises(caplog):
    broken, fine = Warmable("a", error=RuntimeError("model not pulled")), Warmable("b")
    with caplog.at_level(logging.WARNING):
        start_warmup(settings(), broken, fine).join(5)
    assert fine.warmed == 1  # the failure of one does not stop the other
    assert "model not pulled" in caplog.text and "a" in caplog.text
    assert "make pull-model" in caplog.text


# --- through the app -------------------------------------------------------------------------


class Hang(http.server.BaseHTTPRequestHandler):
    def do_POST(self):
        self.rfile.read(int(self.headers.get("content-length", 0)))
        time.sleep(3)

    def log_message(self, *args):
        pass


@pytest.fixture
def hanging_model():
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Hang)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()
    server.server_close()


def test_startup_does_not_wait_for_the_model(tmp_path, monkeypatch, hanging_model):
    monkeypatch.setenv("L_SPACE_DB_PATH", str(tmp_path / "t.db"))
    monkeypatch.setenv("L_SPACE_WARM_MODEL", "true")
    monkeypatch.setenv("L_SPACE_OLLAMA_URL", hanging_model)
    app = create_app()
    started = time.monotonic()
    with TestClient(app) as client:
        assert time.monotonic() - started < 2  # the model call blocks for 3 s
        assert app.state.warmup.is_alive()  # still loading, and the app already serves
        assert client.get("/health").status_code == 200


def test_the_app_starts_when_the_model_is_down(tmp_path, monkeypatch):
    monkeypatch.setenv("L_SPACE_DB_PATH", str(tmp_path / "t.db"))
    monkeypatch.setenv("L_SPACE_WARM_MODEL", "true")
    monkeypatch.setenv("L_SPACE_OLLAMA_URL", "http://127.0.0.1:9")  # nothing listens
    with TestClient(create_app()) as client:
        assert client.get("/health").status_code == 200


def test_requests_share_one_provider_and_its_client():
    app = create_app()
    request = SimpleNamespace(app=app)
    assert get_provider(request) is get_provider(request) is app.state.writer
    assert get_router_provider(request, get_provider(request)) is app.state.writer  # same model


def test_a_separate_router_model_has_its_own_shared_provider(monkeypatch):
    monkeypatch.setenv("L_SPACE_OLLAMA_ROUTER_MODEL", "qwen2.5:7b")
    app = create_app()
    request = SimpleNamespace(app=app)
    router = get_router_provider(request, get_provider(request))
    assert router is app.state.router and router is not app.state.writer


def test_shutdown_closes_the_clients(tmp_path, monkeypatch):
    monkeypatch.setenv("L_SPACE_DB_PATH", str(tmp_path / "t.db"))
    monkeypatch.setenv("L_SPACE_OLLAMA_ROUTER_MODEL", "qwen2.5:7b")
    app = create_app()
    with TestClient(app):
        assert not app.state.writer.client.is_closed
    assert app.state.writer.client.is_closed and app.state.router.client.is_closed
