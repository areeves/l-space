import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from l_space.core.settings import Settings
from l_space.healthcheck import check, host_header


def settings(*hosts: str) -> Settings:
    return Settings(_env_file=None, allowed_hosts=list(hosts))


@pytest.mark.parametrize(
    ("hosts", "expected"),
    [
        ([], "localhost"),
        (["books.example.com"], "books.example.com"),
        (["books.example.com", "other.example"], "books.example.com"),
        (["*.example.com"], "health.example.com"),
    ],
)
def test_the_host_sent_is_one_the_app_allows(hosts, expected):
    assert host_header(settings(*hosts)) == expected


class Server:
    """A stand-in app on a free port that answers ``status`` only to the Host it expects."""

    def __init__(self, status: int, host: str | None = None):
        seen = self.seen = []

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                seen.append((self.path, self.headers["Host"]))
                bad = host is not None and self.headers["Host"] != host
                self.send_response(400 if bad else status)
                self.end_headers()

            def log_message(self, *args):
                pass

        self.httpd = HTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.httpd.server_port
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


@pytest.fixture
def server():
    made = []

    def make(status=200, host=None):
        made.append(Server(status, host))
        return made[-1]

    yield make
    for s in made:
        s.close()


def test_a_healthy_app_passes_and_is_asked_for_health(server):
    s = server()
    assert check(settings(), port=s.port)
    assert s.seen == [("/health", "localhost")]


def test_the_check_passes_when_the_app_only_answers_its_own_domain(server):
    s = server(host="books.example.com")
    assert check(settings("books.example.com"), port=s.port)
    assert not check(settings(), port=s.port)  # the wrong Host is what a naive check would send


def test_an_unhealthy_answer_fails(server):
    assert not check(settings(), port=server(status=503).port)


def test_nothing_listening_fails():
    assert not check(settings(), port=1, timeout=1)


@pytest.mark.parametrize(("healthy", "code"), [(True, 0), (False, 1)])
def test_the_command_exits_zero_only_when_healthy(monkeypatch, healthy, code):
    from l_space import healthcheck

    monkeypatch.setattr(healthcheck, "check", lambda settings: healthy)
    with pytest.raises(SystemExit) as exit_:
        healthcheck.main()
    assert exit_.value.code == code
