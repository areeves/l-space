import http.server
import json
import socket
import threading
import time

import httpx2
import pytest

from l_space.core.settings import Settings
from l_space.models.provider import OllamaProvider, from_settings, router_from_settings


def settings(**overrides) -> Settings:
    # _env_file=None so a developer's local .env can't change what these tests see
    return Settings(_env_file=None, ollama_model="llama3.2", **overrides)


def test_router_defaults_to_the_writer_provider():
    s = settings()
    writer = from_settings(s)
    assert router_from_settings(s, writer) is writer


def test_blank_or_identical_router_model_reuses_the_writer():
    writer = from_settings(settings())
    assert router_from_settings(settings(ollama_router_model=""), writer) is writer
    assert router_from_settings(settings(ollama_router_model="llama3.2"), writer) is writer


def test_a_different_router_model_gets_its_own_provider():
    s = settings(ollama_router_model="qwen2.5:7b")
    writer = from_settings(s)
    router = router_from_settings(s, writer)
    assert router is not writer
    assert (router.model, writer.model) == ("qwen2.5:7b", "llama3.2")
    assert router.base_url == writer.base_url


def mock_provider(handler, **kw) -> OllamaProvider:
    return OllamaProvider("http://ollama:11434/", "llama3.2", transport=httpx2.MockTransport(handler), **kw)


def test_request_payload():
    sent = {}

    def handler(request: httpx2.Request) -> httpx2.Response:
        sent.update(url=str(request.url), json=json.loads(request.content))
        return httpx2.Response(200, json={"response": "hello"})

    provider = mock_provider(handler)
    reply = provider.generate("hi", system="be brief", schema={"type": "object"}, max_tokens=50)

    assert reply == "hello"
    assert sent["url"] == "http://ollama:11434/api/generate"
    assert sent["json"] == {
        "model": "llama3.2",
        "prompt": "hi",
        "stream": False,
        "options": {"temperature": 0, "num_predict": 50},
        "system": "be brief",
        "format": {"type": "object"},
        "keep_alive": "30m",
    }


def test_optional_fields_are_omitted_when_unused():
    sent = {}

    def handler(request):
        sent.update(json=json.loads(request.content))
        return httpx2.Response(200, json={"response": ""})

    mock_provider(handler, keep_alive="").generate("hi")
    assert sent["json"] == {
        "model": "llama3.2", "prompt": "hi", "stream": False, "options": {"temperature": 0},
    }


def test_the_two_timeouts_are_set_separately():
    provider = OllamaProvider("http://x", "m", 77, connect_timeout=3)
    timeout = provider.client.timeout
    assert (timeout.connect, timeout.read) == (3, 77)
    assert timeout.write == 77 and timeout.pool == 77


def test_the_defaults_are_a_short_connect_and_a_moderate_read():
    s = settings()
    assert (s.ollama_connect_timeout, s.ollama_timeout) == (5.0, 120.0)
    timeout = from_settings(s).client.timeout
    assert (timeout.connect, timeout.read) == (5.0, 120.0)


def test_settings_reach_the_provider_and_the_router_provider():
    s = settings(
        ollama_timeout=40, ollama_connect_timeout=2, ollama_keep_alive="1h",
        ollama_router_model="qwen2.5:7b",
    )
    writer = from_settings(s)
    router = router_from_settings(s, writer)
    for provider in (writer, router):
        assert (provider.client.timeout.connect, provider.client.timeout.read) == (2, 40)
        assert provider.keep_alive == "1h"


def test_one_client_is_reused_for_every_request():
    provider = mock_provider(lambda request: httpx2.Response(200, json={"response": "x"}))
    client = provider.client
    provider.generate("a")
    provider.generate("b")
    assert provider.client is client and not client.is_closed
    provider.close()
    assert client.is_closed


def test_warming_loads_the_model_without_generating():
    sent = {}

    def handler(request):
        sent.update(json=json.loads(request.content))
        return httpx2.Response(200, json={"response": ""})

    mock_provider(handler).warm()
    assert sent["json"] == {
        "model": "llama3.2", "prompt": "", "stream": False, "keep_alive": "30m",
    }


# --- real sockets: each timeout fires at its own limit ---------------------------------------


class SlowHandler(http.server.BaseHTTPRequestHandler):
    delay = 2.0

    def do_POST(self):
        self.rfile.read(int(self.headers.get("content-length", 0)))
        time.sleep(self.delay)
        try:
            body = b'{"response": "late"}'
            self.send_response(200)
            self.send_header("content-length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        except OSError:  # the client gave up, which is the point
            pass

    def log_message(self, *args):
        pass


@pytest.fixture
def slow_server():
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), SlowHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()
    server.server_close()


def test_a_silent_server_hits_the_read_timeout_not_the_connect_one(slow_server):
    provider = OllamaProvider(slow_server, "m", 0.3, connect_timeout=30)
    started = time.monotonic()
    with pytest.raises(httpx2.ReadTimeout):
        provider.generate("hi")
    assert 0.25 < time.monotonic() - started < 1.5  # the 0.3 s read limit, not the 2 s delay


def test_a_server_that_answers_within_the_read_timeout_is_fine(slow_server):
    SlowHandler.delay = 0.1
    try:
        assert OllamaProvider(slow_server, "m", 2).generate("hi") == "late"
    finally:
        SlowHandler.delay = 2.0


def test_a_refused_connection_is_a_connect_error_straight_away():
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()  # nothing listens here now
    started = time.monotonic()
    with pytest.raises(httpx2.ConnectError):
        OllamaProvider(f"http://127.0.0.1:{port}", "m", 60).generate("hi")
    assert time.monotonic() - started < 2
