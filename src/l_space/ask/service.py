"""The one entry point for answering a question.

What surrounds the pipeline (rate limits, the model gate, the model-output cache and the report
of how each question went) is put together in ``AskService.run``, and a background worker could
call the same function, so none of that means rewriting the pipeline in ``answer.py``.
"""

import time
from collections.abc import Callable
from contextlib import ExitStack
from datetime import date

import httpx2

from l_space.ask.answer import Answer, Reuse, answer_question
from l_space.ask.cache import ModelCache
from l_space.ask.gate import AlreadyAsking, GateRefused, LlmGate, QueueFull, WaitedTooLong
from l_space.ask.metrics import AskMetrics, QuestionReport, log_question
from l_space.ask.ratelimit import AskingTooFast, DailyQuota, DailyQuotaUsed, TokenBucket
from l_space.library.store import UnknownUser, UserLibrary
from l_space.models.provider import ModelProvider


class EmptyLibrary(ValueError):
    """The caller's library has no books, so there is nothing to ask about."""


class ModelUnavailable(RuntimeError):
    """The language model backend could not be reached or did not answer.

    ``reason`` is the name of the underlying error (safe to show); the cause is chained.
    """

    def __init__(self, reason: str, cause: Exception | None = None):
        super().__init__(reason)
        self.reason = reason
        self.__cause__ = cause


class ModelTimedOut(ModelUnavailable):
    """The model accepted the request but did not answer within the read timeout."""


# The report's name for each way of failing; the first that matches counts, anything else is
# "error".
_OUTCOMES: tuple[tuple[type[Exception], str], ...] = (
    (EmptyLibrary, "empty_library"),
    (AskingTooFast, "too_fast"),
    (DailyQuotaUsed, "quota_used"),
    (QueueFull, "queue_full"),
    (WaitedTooLong, "waited_too_long"),
    (AlreadyAsking, "already_asking"),
    (ModelTimedOut, "model_timeout"),  # before its base class
    (ModelUnavailable, "model_unavailable"),
    (UnknownUser, "account_deleted"),
)


def _outcome(error: BaseException) -> str:
    return next((name for kind, name in _OUTCOMES if isinstance(error, kind)), "error")


class AskService:
    """Answers questions about one user's library with a writer and (optionally) a router model.

    With a ``gate``, only so many questions use the model at once and the rest wait or are
    refused. Without one (the CLI: one local process, nobody else waiting) none ever waits.
    With a ``cache``, model output already generated is reused, and a question that needs no
    model call takes no place in the gate.

    A ``bucket`` limits how fast one user may ask, and a ``quota`` how many questions a day may
    use the model; the CLI has neither. Every question costs a bucket token. The quota is charged
    only when the model is needed, once the gate has let the question in, so one answered from the
    cache or refused by the gate costs none. A question the model backend fails (503, 504) gets
    both back.

    Every question is logged as one line when it ends, however it ends, and counted in
    ``metrics`` if there is one.
    """

    def __init__(
        self,
        provider: ModelProvider,
        router: ModelProvider | None = None,
        gate: LlmGate | None = None,
        cache: ModelCache | None = None,
        bucket: TokenBucket | None = None,
        quota: DailyQuota | None = None,
        metrics: AskMetrics | None = None,
        *,
        clock: Callable[[], float] = time.perf_counter,
    ):
        self.provider = provider
        self.router = router
        self.gate = gate
        self.cache = cache
        self.bucket = bucket
        self.quota = quota
        self.metrics = metrics
        self._clock = clock

    def run(self, user_id: int, library: UserLibrary, question: str) -> Answer:
        """Answer ``question`` from ``library``, which belongs to ``user_id``.

        Raises ``EmptyLibrary`` for a library with no books (which costs nothing),
        ``RateLimited`` when the user is over a limit, ``GateRefused`` when the gate will not
        take the question, ``ModelTimedOut`` when the model took too long to answer, and
        ``ModelUnavailable`` when the backend fails otherwise. (A writer outage alone is not an
        error: the pipeline falls back to the plain rendered rows.)

        The question takes one slot in the gate just before its first model call and keeps it
        to the end, so it queues at most once, possibly after the library has been read (when
        only the writer is needed). This may block while it waits. No database connection is
        held then, or during the model calls: each library read and each quota count opens and
        closes its own (D8).

        An answer that came through the gate has ``queue_wait`` in its ``timings_ms``.
        """
        report = QuestionReport(user_id)
        reuse = Reuse()
        started = self._clock()
        try:
            answer = self._answer(user_id, library, question, report, reuse)
            report.outcome = "answered"
            return answer
        except BaseException as exc:
            report.outcome = _outcome(exc)
            raise
        finally:
            report.total_ms = self._since(started)
            report.plan_cached, report.draft_cached = reuse.plan, reuse.draft
            log_question(report)
            if self.metrics:
                self.metrics.record(report)

    def _since(self, started: float) -> float:
        """Milliseconds from ``started`` to now."""
        return round((self._clock() - started) * 1000, 1)

    def _answer(
        self,
        user_id: int,
        library: UserLibrary,
        question: str,
        report: QuestionReport,
        reuse: Reuse,
    ) -> Answer:
        if library.count_books() == 0:
            raise EmptyLibrary("The library is empty")
        if self.bucket:
            self.bucket.take(user_id)
        charged: date | None = None  # the day whose quota this question was counted against
        # Whatever is entered on ``held`` is left when the block ends, however it ends.
        with ExitStack() as held:

            def admit() -> None:
                """Called ahead of each model call; the first one lets the question in."""
                nonlocal charged
                if report.model_called:
                    return
                if self.quota:
                    self.quota.check(user_id)  # no waiting in line just to be refused
                if self.gate:
                    self._enter_gate(user_id, held, report)
                if self.quota:
                    charged = self.quota.charge(user_id)
                report.model_called = True

            try:
                answer = answer_question(
                    question,
                    library,
                    self.provider,
                    self.router,
                    cache=self.cache,
                    before_model_call=admit,
                    reuse=reuse,
                )
            except httpx2.HTTPError as exc:
                self._give_back(user_id, charged)
                kind = ModelTimedOut if isinstance(exc, httpx2.ReadTimeout) else ModelUnavailable
                raise kind(type(exc).__name__, exc) from exc
            if report.queue_wait_ms is not None:
                answer.timings_ms["queue_wait"] = report.queue_wait_ms
            return answer

    def _enter_gate(self, user_id: int, held: ExitStack, report: QuestionReport) -> None:
        """Take a slot, held until ``held`` closes, and note the wait for it."""
        arrived = self._clock()
        try:
            report.queue_depth = held.enter_context(self.gate.slot(user_id))
        except GateRefused as exc:
            report.queue_depth = exc.queue_depth
            raise
        finally:
            report.queue_wait_ms = self._since(arrived)

    def _give_back(self, user_id: int, charged: date | None) -> None:
        """Return what a question cost: the model failed it."""
        if self.bucket:
            self.bucket.give_back(user_id)
        if self.quota and charged:
            self.quota.refund(user_id, charged)
