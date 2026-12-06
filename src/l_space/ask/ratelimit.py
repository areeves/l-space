"""How often, and how much, one user may ask.

Two limits, both per user and both answered with a retry time:

- **A token bucket** against bursts: up to ``capacity`` questions at once, then one more every
  ``refill_seconds``. Every question costs a token, however it is answered. In memory, so a
  restart refills it.
- **A daily quota** against sheer volume: so many questions that use the model per UTC day,
  counted in the database so a restart does not reset it.

``AskService`` decides when each is charged and when a charge is returned.
"""

import math
import threading
import time
from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta
from datetime import time as clock_time

from l_space.core.settings import Settings
from l_space.library.store import LibraryStore

# Seconds. Adding up intervals in floating point can overshoot by far less than this.
_ROUNDING = 1e-6


class RateLimited(RuntimeError):
    """The user has asked too much. ``detail`` says which limit (safe to show);
    ``retry_after`` is a whole number of seconds, at least 1, until it allows another."""

    detail = "Too many questions. Try again later."

    def __init__(self, retry_after: int):
        super().__init__(self.detail)
        self.retry_after = retry_after


class AskingTooFast(RateLimited):
    detail = "You are asking questions too quickly. Try again shortly."


class DailyQuotaUsed(RateLimited):
    detail = "You have reached today's limit of questions. It resets at midnight UTC."


class TokenBucket:
    """``capacity`` tokens per user, one returning every ``refill_seconds``; 0 capacity means
    no limit.

    Each user's bucket is stored as one number, the time at which it will be full again: taking
    a token pushes that time ``refill_seconds`` further off, and it can be at most ``capacity``
    tokens' worth ahead of now. There is one entry per account that has asked.
    """

    def __init__(
        self,
        capacity: int = 5,
        refill_seconds: float = 12.0,
        *,
        clock: Callable[[], float] = time.monotonic,
    ):
        self.capacity, self.refill_seconds = capacity, refill_seconds
        self._clock = clock
        self._lock = threading.Lock()
        self._full_at: dict[int, float] = {}

    @classmethod
    def from_settings(cls, settings: Settings) -> "TokenBucket":
        return cls(settings.ask_burst, settings.ask_refill_seconds)

    def take(self, user_id: int) -> None:
        """Spend one token, or raise ``AskingTooFast`` (which spends nothing)."""
        if not self.capacity:
            return
        with self._lock:
            now = self._clock()
            full_at = max(self._full_at.get(user_id, now), now)
            # How long until a whole token is there: until only capacity - 1 are missing.
            wait = full_at - now - (self.capacity - 1) * self.refill_seconds
            if wait > _ROUNDING:
                raise AskingTooFast(math.ceil(wait - _ROUNDING))
            self._full_at[user_id] = full_at + self.refill_seconds

    def forget(self, user_id: int) -> None:
        """Drop what is remembered of a user (their account is gone)."""
        with self._lock:
            self._full_at.pop(user_id, None)

    def give_back(self, user_id: int) -> None:
        """Return a token taken earlier. A bucket never holds more than ``capacity``."""
        with self._lock:
            if user_id in self._full_at:
                # Earlier than now simply means full.
                self._full_at[user_id] -= self.refill_seconds


def _utcnow() -> datetime:
    return datetime.now(UTC)


class DailyQuota:
    """At most ``limit`` questions per user per UTC day, counted in ``store``; 0 means no limit
    (and nothing is counted). ``clock`` must return an aware datetime."""

    def __init__(
        self, store: LibraryStore, limit: int = 200, *, clock: Callable[[], datetime] = _utcnow
    ):
        self.store, self.limit = store, limit
        self._clock = clock

    def check(self, user_id: int) -> None:
        """Raise ``DailyQuotaUsed`` if nothing is left today. Charges nothing."""
        if not self.limit:
            return
        now = self._now()
        if self.store.questions_used(user_id, now.date()) >= self.limit:
            raise DailyQuotaUsed(_until_midnight(now))

    def charge(self, user_id: int) -> date | None:
        """Count one question against today, or raise ``DailyQuotaUsed``. The test and the count
        are one step, so concurrent questions cannot both take the last one. Returns the day
        charged, to pass to ``refund`` (None without a limit)."""
        if not self.limit:
            return None
        now = self._now()
        if not self.store.charge_question(user_id, now.date(), self.limit):
            raise DailyQuotaUsed(_until_midnight(now))
        return now.date()

    def refund(self, user_id: int, day: date) -> None:
        """Return a question charged on ``day``."""
        self.store.refund_question(user_id, day)

    def _now(self) -> datetime:
        return self._clock().astimezone(UTC)


def _until_midnight(now: datetime) -> int:
    """Whole seconds from ``now`` (UTC) to the start of the next day, at least 1."""
    midnight = datetime.combine(now.date() + timedelta(days=1), clock_time(), tzinfo=UTC)
    return max(1, math.ceil((midnight - now).total_seconds()))
