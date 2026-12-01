"""The one entry point for answering a question.

What surrounds the pipeline (rate limits, the model gate and the model-output cache) is put
together in ``AskService.run``, and a background worker could call the same function, so none of
that means rewriting the pipeline in ``answer.py``.
"""

from contextlib import ExitStack
from datetime import date

import httpx2

from l_space.ask.answer import Answer, answer_question
from l_space.ask.cache import ModelCache
from l_space.ask.gate import LlmGate
from l_space.ask.ratelimit import DailyQuota, TokenBucket
from l_space.library.store import UserLibrary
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
    """

    def __init__(
        self,
        provider: ModelProvider,
        router: ModelProvider | None = None,
        gate: LlmGate | None = None,
        cache: ModelCache | None = None,
        bucket: TokenBucket | None = None,
        quota: DailyQuota | None = None,
    ):
        self.provider = provider
        self.router = router
        self.gate = gate
        self.cache = cache
        self.bucket = bucket
        self.quota = quota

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
        """
        if library.count_books() == 0:
            raise EmptyLibrary("The library is empty")
        if self.bucket:
            self.bucket.take(user_id)
        charged: date | None = None  # the day whose quota this question was counted against
        # Whatever is entered on ``held`` is left when the block ends, however it ends.
        with ExitStack() as held:
            admitted = False

            def admit() -> None:
                """Called ahead of each model call; the first one lets the question in."""
                nonlocal admitted, charged
                if admitted:
                    return
                if self.quota:
                    self.quota.check(user_id)  # no waiting in line just to be refused
                if self.gate:
                    held.enter_context(self.gate.slot(user_id))
                if self.quota:
                    charged = self.quota.charge(user_id)
                admitted = True

            try:
                return answer_question(
                    question,
                    library,
                    self.provider,
                    self.router,
                    cache=self.cache,
                    before_model_call=admit,
                )
            except httpx2.HTTPError as exc:
                self._give_back(user_id, charged)
                kind = ModelTimedOut if isinstance(exc, httpx2.ReadTimeout) else ModelUnavailable
                raise kind(type(exc).__name__, exc) from exc

    def _give_back(self, user_id: int, charged: date | None) -> None:
        """Return what a question cost: the model failed it."""
        if self.bucket:
            self.bucket.give_back(user_id)
        if self.quota and charged:
            self.quota.refund(user_id, charged)
