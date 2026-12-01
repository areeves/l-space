"""The one entry point for answering a question.

Everything that surrounds the pipeline (the answer cache and the model gate now; rate limits
later) wraps ``AskService.run``, and a background worker could call the same function, so none of
that means rewriting the pipeline in ``answer.py``.
"""

from contextlib import nullcontext

import httpx2

from l_space.ask.answer import Answer, answer_question
from l_space.ask.cache import AnswerCache, CacheKey, normalize_question
from l_space.ask.gate import LlmGate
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

    With a ``gate``, only so many questions run at once and the rest wait or are refused.
    Without one (the CLI: one local process, nobody else waiting) every question runs at once.
    With a ``cache``, a question already answered from the same books by the same models is
    answered again without the model, and without a place in the gate.
    """

    def __init__(
        self,
        provider: ModelProvider,
        router: ModelProvider | None = None,
        gate: LlmGate | None = None,
        cache: AnswerCache | None = None,
    ):
        self.provider = provider
        self.router = router
        self.gate = gate
        self.cache = cache

    def run(self, user_id: int, library: UserLibrary, question: str) -> Answer:
        """Answer ``question`` from ``library``, which belongs to ``user_id``.

        Raises ``EmptyLibrary`` for a library with no books (without taking a place in the
        gate), ``GateRefused`` when the gate will not take the question, ``ModelTimedOut`` when
        the model took too long to answer, and ``ModelUnavailable`` when the backend fails
        otherwise. (A writer outage alone is not an error: the pipeline falls back to the plain
        rendered rows.)

        A cached answer comes back with ``cached`` set, the caller's own wording of the question
        and the timings of the run that produced it.

        This may block while the question waits its turn. No database connection is held then,
        or during the model calls: each library read opens and closes its own (D8).
        """
        if library.count_books() == 0:
            raise EmptyLibrary("The library is empty")
        if self.cache is not None:
            hit = self.cache.get(self._key(user_id, library, question))
            if hit is not None:
                return hit.model_copy(update={"question": question, "cached": True})
        with self.gate.slot(user_id) if self.gate else nullcontext():
            # Taken now, not before the wait: the library may have changed while queued.
            key = self._key(user_id, library, question) if self.cache is not None else None
            try:
                answer = answer_question(question, library, self.provider, self.router)
            except httpx2.ReadTimeout as exc:
                raise ModelTimedOut(type(exc).__name__, exc) from exc
            except httpx2.HTTPError as exc:
                raise ModelUnavailable(type(exc).__name__, exc) from exc
            # Not kept if an import landed during the run: the answer may mix old and new books.
            if key is not None and library.version() == key.library_version:
                self.cache.put(key, answer)
            return answer

    def _key(self, user_id: int, library: UserLibrary, question: str) -> CacheKey:
        return CacheKey(
            user_id,
            library.version(),
            normalize_question(question),
            self.provider.model,
            (self.router or self.provider).model,
        )
