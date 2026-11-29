"""Failed-login limits: the throttle itself, then through the login route."""

import threading

import pytest

from l_space.accounts import set_password
from l_space.api.deps import get_store
from l_space.api.throttle import LoginThrottle, client_address
from l_space.core.settings import Settings
from l_space.main import create_app
from stores import new_store

PASSWORD = "correct horse battery"


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


@pytest.fixture
def clock():
    return Clock()


def throttle(clock, **kw):
    return LoginThrottle(**{"per_user": 3, "per_address": 5, "window": 100, **kw}, clock=clock)


def fail(t, user="alice", address="1.1.1.1", times=1):
    return [t.begin(user, address) for _ in range(times)][-1]


# --- the throttle ---------------------------------------------------------------------------


def test_attempts_under_the_limit_are_let_through(clock):
    t = throttle(clock)
    assert not any(t.begin("alice", "a").refused for _ in range(3))


def test_the_next_attempt_is_refused_with_a_wait(clock):
    t = throttle(clock)
    fail(t, times=3)
    clock.advance(10)
    refused = t.begin("alice", "a")
    assert refused.refused and refused.retry_after == 90  # 100 seconds after the first failure


def test_the_wait_is_for_the_attempt_that_frees_a_slot(clock):
    t = throttle(clock, per_user=2)
    fail(t)  # at 1000
    clock.advance(30)
    fail(t)  # at 1030
    clock.advance(20)  # 1050
    assert t.begin("alice", "1.1.1.1").retry_after == 50  # the 1000 one expires at 1100


def test_waiting_out_the_window_lets_attempts_through_again(clock):
    t = throttle(clock)
    fail(t, times=3)
    assert t.begin("alice", "1.1.1.1").refused
    clock.advance(100)
    assert not t.begin("alice", "1.1.1.1").refused


def test_refused_attempts_do_not_extend_the_wait(clock):
    t = throttle(clock)
    fail(t, times=3)
    for _ in range(50):
        clock.advance(1)
        t.begin("alice", "1.1.1.1")
    assert t.begin("alice", "1.1.1.1").refused  # 50s in: still blocked
    clock.advance(50)  # 100s after the failures, however often it was retried
    assert not t.begin("alice", "1.1.1.1").refused


def test_retry_after_is_at_least_one_second(clock):
    t = throttle(clock)
    fail(t, times=3)
    clock.advance(99.9)
    assert t.begin("alice", "1.1.1.1").retry_after == 1


def test_one_username_does_not_limit_another(clock):
    t = throttle(clock)
    fail(t, "alice", "a", times=3)
    assert not t.begin("bob", "b").refused


def test_the_username_is_compared_ignoring_case_and_outer_spaces(clock):
    t = throttle(clock)
    fail(t, "Alice", "a", times=2)
    fail(t, "  ALICE ", "b")
    assert t.begin("alice", "c").refused


def test_an_address_is_limited_across_usernames(clock):
    t = throttle(clock)
    for i in range(5):
        assert not t.begin(f"user{i}", "9.9.9.9").refused
    assert t.begin("someone-new", "9.9.9.9").refused
    assert not t.begin("someone-new", "8.8.8.8").refused


def test_success_forgets_the_accounts_failures(clock):
    t = throttle(clock)
    fail(t, times=2)
    ok = t.begin("alice", "1.1.1.1")
    t.succeeded(ok)
    assert not any(t.begin("alice", "2.2.2.2").refused for _ in range(3))


def test_success_does_not_forget_the_addresses_other_failures(clock):
    t = throttle(clock, per_user=100)
    fail(t, "x1", "9.9.9.9", times=4)
    t.succeeded(t.begin("alice", "9.9.9.9"))  # its own attempt is taken back: 4 failures remain
    assert not t.begin("x2", "9.9.9.9").refused  # the fifth
    assert t.begin("x3", "9.9.9.9").refused  # the sixth attempt: over the limit of 5


def test_a_success_does_not_count_against_the_address(clock):
    t = throttle(clock, per_user=100)
    for i in range(50):
        t.succeeded(t.begin(f"user{i}", "9.9.9.9"))
    assert not t.begin("another", "9.9.9.9").refused


def test_memory_is_bounded(clock):
    t = throttle(clock, max_keys=100)
    for i in range(1000):
        t.begin(f"user{i}", f"10.0.{i // 250}.{i % 250}")
    assert len(t._users.keys) <= 100 and len(t._addresses.keys) <= 100


def test_expired_keys_are_dropped_when_seen_again(clock):
    t = throttle(clock)
    fail(t)
    clock.advance(100)
    t.begin("alice", "1.1.1.1")
    assert len(t._users.keys["alice"]) == 1


def test_very_long_usernames_do_not_make_very_long_keys(clock):
    t = throttle(clock)
    t.begin("a" * 100_000, "a")
    assert all(len(k) <= 256 for k in t._users.keys)


def test_concurrent_guesses_cannot_exceed_the_limit(clock):
    t = LoginThrottle(per_user=5, per_address=1000, window=100, clock=clock)
    results = []
    gate = threading.Barrier(40)

    def guess():
        gate.wait()
        results.append(t.begin("alice", "a").refused)

    threads = [threading.Thread(target=guess) for _ in range(40)]
    [th.start() for th in threads]
    [th.join() for th in threads]
    assert results.count(False) == 5


# --- the client address ---------------------------------------------------------------------


class FakeRequest:
    def __init__(self, host="10.0.0.1", forwarded=None):
        from types import SimpleNamespace

        self.client = SimpleNamespace(host=host) if host else None
        self.headers = {"x-forwarded-for": forwarded} if forwarded is not None else {}


def test_the_address_is_the_connection_unless_the_header_is_trusted():
    request = FakeRequest(forwarded="6.6.6.6")
    assert client_address(request, Settings(_env_file=None)) == "10.0.0.1"


def test_a_trusted_header_gives_the_last_entry_not_the_first():
    settings = Settings(_env_file=None, trust_x_forwarded_for=True)
    request = FakeRequest(forwarded="6.6.6.6, 7.7.7.7")  # the client wrote the first one
    assert client_address(request, settings) == "7.7.7.7"


def test_a_trusted_but_missing_or_empty_header_falls_back():
    settings = Settings(_env_file=None, trust_x_forwarded_for=True)
    assert client_address(FakeRequest(), settings) == "10.0.0.1"
    assert client_address(FakeRequest(forwarded=" "), settings) == "10.0.0.1"
    assert client_address(FakeRequest(host=None), settings) == "unknown"


# --- through the login route -----------------------------------------------------------------


@pytest.fixture
def store():
    s = new_store()
    set_password(s, s.create_user("alice").id, PASSWORD)
    set_password(s, s.create_user("bob").id, PASSWORD)
    return s


@pytest.fixture
def api(store, clock):
    from fastapi.testclient import TestClient

    app = create_app()
    app.dependency_overrides[get_store] = lambda: store
    app.state.login_throttle = LoginThrottle(per_user=3, per_address=8, window=100, clock=clock)
    return TestClient(app)


def login(client, username="alice", password=PASSWORD, **kw):
    return client.post("/auth/token", data={"username": username, "password": password}, **kw)


def bad(client, username="alice", times=1, **kw):
    for _ in range(times):
        assert login(client, username, "wrong password!!", **kw).status_code == 401


def test_too_many_failures_lock_the_account_even_for_the_right_password(api):
    bad(api, times=3)
    resp = login(api)
    assert resp.status_code == 429
    assert resp.headers["retry-after"] == "100"
    assert "alice" not in resp.text


def test_the_lock_lifts_when_the_window_passes(api, clock):
    bad(api, times=3)
    clock.advance(100)
    assert login(api).status_code == 200


def test_a_name_that_does_not_exist_is_locked_the_same_way(api):
    bad(api, "nobody", times=3)
    unknown = login(api, "nobody")
    bad(api, "alice", times=3)
    known = login(api, "alice")
    assert (unknown.status_code, unknown.headers["retry-after"], unknown.json()) == (
        known.status_code, known.headers["retry-after"], known.json(),
    )


def test_one_accounts_lock_does_not_touch_another(api):
    bad(api, "alice", times=3)
    assert login(api, "bob").status_code == 200


def test_a_good_login_resets_that_accounts_count(api):
    bad(api, times=2)
    assert login(api).status_code == 200
    bad(api, times=2)
    assert login(api).status_code == 200


def test_many_usernames_from_one_address_hit_the_address_limit(api):
    for i in range(8):
        bad(api, f"guess{i}")
    assert login(api, "bob").status_code == 429


def test_a_refused_login_does_not_check_the_password(api, monkeypatch):
    from l_space.api import auth

    bad(api, times=3)
    monkeypatch.setattr(auth, "authenticate", lambda *a: pytest.fail("password was checked"))
    assert login(api).status_code == 429


def test_the_forwarded_header_is_ignored_unless_trusted(api):
    for i in range(8):  # an attacker varies the header to look like many addresses
        bad(api, f"guess{i}", headers={"X-Forwarded-For": f"5.5.5.{i}"})
    assert login(api, "bob", headers={"X-Forwarded-For": "5.5.5.200"}).status_code == 429


def test_behind_a_trusted_proxy_each_client_has_its_own_limit(store, clock, monkeypatch):
    from fastapi.testclient import TestClient

    monkeypatch.setenv("L_SPACE_TRUST_X_FORWARDED_FOR", "true")
    app = create_app()
    app.dependency_overrides[get_store] = lambda: store
    app.state.login_throttle = LoginThrottle(per_user=100, per_address=3, window=100, clock=clock)
    api = TestClient(app)
    for i in range(3):
        bad(api, f"guess{i}", headers={"X-Forwarded-For": "1.2.3.4, 9.9.9.9"})
    assert login(api, "bob", headers={"X-Forwarded-For": "1.2.3.4, 9.9.9.9"}).status_code == 429
    assert login(api, "bob", headers={"X-Forwarded-For": "1.2.3.4, 8.8.8.8"}).status_code == 200


def test_only_the_login_route_is_throttled(api):
    bad(api, times=3)
    token = login(api, "bob").json()["access_token"]
    assert api.get("/me", headers={"Authorization": f"Bearer {token}"}).status_code == 200
    assert api.get("/health").status_code == 200


def test_the_app_builds_its_throttle_from_settings(monkeypatch):
    monkeypatch.setenv("L_SPACE_LOGIN_MAX_FAILURES_PER_USER", "2")
    monkeypatch.setenv("L_SPACE_LOGIN_WINDOW_SECONDS", "60")
    t = create_app().state.login_throttle
    assert (t._users.limit, t._users.window) == (2, 60)
