"""Limits on failed logins, held in memory.

Two sliding windows count failed attempts: one per submitted username and one per client
address. The username is whatever was typed, whether or not an account has that name, so a
lockout reveals nothing about which accounts exist. Over a limit, a login is refused before its
password is even checked, which also keeps a flood from costing password hashes.

An attempt is recorded when it starts and taken back if it succeeds, so concurrent guesses
cannot slip past the limit together. Refused attempts are not recorded, so waiting is always
enough. The cost of limiting per username is that someone who keeps guessing a name can keep
that account's logins refused; the limit on addresses bounds how much of that one source can do.

State is per process and lost on restart. With several workers each has its own counts (the
Postgres phase should keep them in a table).
"""

import ipaddress
import math
import threading
import time
from collections import OrderedDict, deque
from collections.abc import Callable
from dataclasses import dataclass

from fastapi import Request

from l_space.core.settings import Settings

MAX_KEY_LENGTH = 256


@dataclass(frozen=True)
class Attempt:
    """One login attempt that was let through. ``retry_after`` is set (and nothing was
    recorded) when it was refused instead."""

    retry_after: int | None = None
    _user_key: str = ""
    _address_key: str = ""
    _at: float = 0.0

    @property
    def refused(self) -> bool:
        return self.retry_after is not None


class _Window:
    """Timestamps of recent failures per key, oldest key first, at most ``max_keys`` keys."""

    def __init__(self, limit: int, window: float, max_keys: int):
        self.limit, self.window, self.max_keys = limit, window, max_keys
        self.keys: OrderedDict[str, deque[float]] = OrderedDict()

    def _recent(self, key: str, now: float) -> deque[float]:
        times = self.keys.get(key)
        if times is None:
            return deque()
        while times and times[0] <= now - self.window:
            times.popleft()
        if not times:
            del self.keys[key]
        return times

    def wait(self, key: str, now: float) -> float:
        """Seconds until one more attempt is allowed (0 if it is allowed now)."""
        times = self._recent(key, now)
        if len(times) < self.limit:
            return 0.0
        # Refused attempts are not recorded, so there are exactly ``limit`` entries: the oldest
        # one must expire before another attempt is allowed.
        return times[0] + self.window - now

    def add(self, key: str, now: float) -> None:
        times = self._recent(key, now)
        if not times:
            self.keys[key] = times
            while len(self.keys) > self.max_keys:
                self.keys.popitem(last=False)  # forget the longest-quiet key
        self.keys.move_to_end(key)
        times.append(now)

    def remove(self, key: str, at: float) -> None:
        times = self.keys.get(key)
        if times and at in times:
            times.remove(at)
            if not times:
                del self.keys[key]

    def clear(self, key: str) -> None:
        self.keys.pop(key, None)


class LoginThrottle:
    def __init__(
        self,
        *,
        per_user: int = 5,
        per_address: int = 20,
        window: float = 900.0,
        max_keys: int = 10_000,
        clock: Callable[[], float] = time.monotonic,
    ):
        self._users = _Window(per_user, window, max_keys)
        self._addresses = _Window(per_address, window, max_keys)
        self._clock = clock
        self._lock = threading.Lock()

    @classmethod
    def from_settings(cls, settings: Settings) -> "LoginThrottle":
        return cls(
            per_user=settings.login_max_failures_per_user,
            per_address=settings.login_max_failures_per_address,
            window=settings.login_window_seconds,
            max_keys=settings.login_max_tracked,
        )

    def begin(self, username: str, address: str) -> Attempt:
        """Ask to try a login. Call ``succeeded`` if it works; otherwise the attempt stands as
        a failure."""
        user_key = username.strip().casefold()[:MAX_KEY_LENGTH]
        address_key = address[:MAX_KEY_LENGTH]
        with self._lock:
            now = self._clock()
            wait = max(self._users.wait(user_key, now), self._addresses.wait(address_key, now))
            if wait > 0:
                return Attempt(retry_after=math.ceil(wait))  # wait > 0, so at least 1
            self._users.add(user_key, now)
            self._addresses.add(address_key, now)
            return Attempt(_user_key=user_key, _address_key=address_key, _at=now)

    def succeeded(self, attempt: Attempt) -> None:
        """The login worked: the account's failures are forgotten, and this attempt no longer
        counts against the address (its other failures still do)."""
        with self._lock:
            self._users.clear(attempt._user_key)
            self._addresses.remove(attempt._address_key, attempt._at)


def client_address(request: Request, settings: Settings) -> str:
    """Who is connecting. Behind ``trusted_proxy_hops`` reverse proxies it is the entry that many
    places from the end of X-Forwarded-For (what the outermost proxy of ours saw), but only when
    told to trust the header: otherwise it is ignored, since a client can write anything in it.
    An entry that is not an IP address, or a header with fewer entries than there are proxies,
    is not believed either; the address of the connection is used."""
    if settings.trust_x_forwarded_for:
        entries = [e.strip() for e in request.headers.get("x-forwarded-for", "").split(",")]
        hops = settings.trusted_proxy_hops
        if len(entries) >= hops:
            try:
                return str(ipaddress.ip_address(entries[-hops]))
            except ValueError:
                pass
    return request.client.host if request.client else "unknown"
