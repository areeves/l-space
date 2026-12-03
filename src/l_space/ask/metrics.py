"""What happened to each question: one log line, and counters an administrator can read.

This is the data for deciding whether ``/ask`` needs a job API (D4): how long people wait for
the model, how long answers take, and how often they are turned away.

Neither the log line nor the counters hold anything from a question or a library. The counters
are per process and start again with it.
"""

import json
import logging
import math
import threading
from collections import Counter, deque
from collections.abc import Callable
from dataclasses import asdict, dataclass
from datetime import UTC, datetime

from pydantic import BaseModel

log = logging.getLogger("l_space.ask.questions")

# Every way a question can end. The ones refused at once never spend time waiting.
OUTCOMES = (
    "answered",
    "empty_library",  # 409
    "too_fast",  # 429, the burst limit
    "quota_used",  # 429, the daily quota
    "queue_full",  # 429
    "waited_too_long",  # 429
    "already_asking",  # 429
    "model_unavailable",  # 503
    "model_timeout",  # 504
    "account_deleted",  # 401
    "error",  # anything else: a 500
)
_REFUSED_AT_ONCE = ("queue_full", "already_asking")

SAMPLES = 1000  # how many recent times the percentiles are taken over


@dataclass
class QuestionReport:
    """How one question went."""

    user_id: int
    outcome: str = "error"
    # Questions already waiting when this one came to the gate, and how long it then spent
    # there. Both None if it never came to a gate.
    queue_depth: int | None = None
    queue_wait_ms: float | None = None
    total_ms: float = 0.0
    model_called: bool = False
    plan_cached: bool = False
    draft_cached: bool = False


def log_question(report: QuestionReport) -> None:
    """One line: the word ``question`` and the report as JSON. The JSON log format also gets the
    report's values as fields of its own."""
    fields = asdict(report)
    log.info("question %s", json.dumps(fields), extra={"fields": fields})


class Percentiles(BaseModel):
    samples: int
    p50: float | None  # None without samples
    p95: float | None


class MetricsSnapshot(BaseModel):
    since: datetime  # when the counting started (the process, in practice)
    asked: int
    outcomes: dict[str, int]  # every name in OUTCOMES; they add up to ``asked``
    plan_hits: int  # questions that reused a plan, however they ended
    draft_hits: int
    answered_without_model: int
    # Over the last questions that came to the gate and were not refused on arrival.
    queue_wait_ms: Percentiles
    # Over the last answered questions that used the model.
    total_ms: Percentiles


def _percentiles(values: list[float]) -> Percentiles:
    """Nearest rank: the smallest sample that at least that share of them do not exceed."""
    ordered = sorted(values)

    def at(percent: int) -> float | None:
        return ordered[math.ceil(percent * len(ordered) / 100) - 1] if ordered else None

    return Percentiles(samples=len(ordered), p50=at(50), p95=at(95))


class AskMetrics:
    """Counters, and the most recent ``samples`` waits and total times. Thread-safe."""

    def __init__(
        self, samples: int = SAMPLES, *, clock: Callable[[], datetime] = lambda: datetime.now(UTC)
    ):
        self._lock = threading.Lock()
        self._since = clock()
        self._outcomes: Counter[str] = Counter()
        self._plan_hits = self._draft_hits = self._without_model = 0
        self._waits: deque[float] = deque(maxlen=samples)
        self._totals: deque[float] = deque(maxlen=samples)

    def record(self, report: QuestionReport) -> None:
        with self._lock:
            self._outcomes[report.outcome] += 1
            self._plan_hits += report.plan_cached
            self._draft_hits += report.draft_cached
            if report.queue_wait_ms is not None and report.outcome not in _REFUSED_AT_ONCE:
                self._waits.append(report.queue_wait_ms)
            if report.outcome == "answered":
                if report.model_called:
                    self._totals.append(report.total_ms)
                else:
                    self._without_model += 1

    def snapshot(self) -> MetricsSnapshot:
        with self._lock:
            return MetricsSnapshot(
                since=self._since,
                asked=self._outcomes.total(),
                outcomes={name: self._outcomes[name] for name in OUTCOMES},
                plan_hits=self._plan_hits,
                draft_hits=self._draft_hits,
                answered_without_model=self._without_model,
                queue_wait_ms=_percentiles(list(self._waits)),
                total_ms=_percentiles(list(self._totals)),
            )
