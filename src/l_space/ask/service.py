"""The one entry point for answering a question.

Everything that surrounds the pipeline (the cache, the model gate, rate limits) will wrap
``AskService.run``, and a background worker could call the same function, so none of that means
rewriting the pipeline in ``answer.py``.
"""

import httpx2

from l_space.ask.answer import Answer, answer_question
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


class AskService:
    """Answers questions about one user's library with a writer and (optionally) a router model."""

    def __init__(self, provider: ModelProvider, router: ModelProvider | None = None):
        self.provider = provider
        self.router = router

    def run(self, user_id: int, library: UserLibrary, question: str) -> Answer:
        """Answer ``question`` from ``library``, which belongs to ``user_id``.

        Raises ``EmptyLibrary`` for a library with no books and ``ModelUnavailable`` when the
        model backend fails outright. (A writer outage alone is not an error: the pipeline falls
        back to the plain rendered rows.) ``user_id`` is not used yet; it is the key the cache,
        the gate and the rate limits will need.
        """
        if library.count_books() == 0:
            raise EmptyLibrary("The library is empty")
        try:
            return answer_question(question, library, self.provider, self.router)
        except httpx2.HTTPError as exc:
            raise ModelUnavailable(type(exc).__name__, exc) from exc
