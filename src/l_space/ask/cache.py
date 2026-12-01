"""Answers already worked out, so asking again costs no model time.

An answer is kept under everything that could change it: whose library, which version of it,
the question, and the writer and router models. Nothing is ever invalidated by hand: an import
that changes a library raises its version, so the old entries are simply never asked for again
and age out. A user's id is part of the key, and ids are never reused, so one account cannot be
given another's answer.

The cache lives in this process's memory (the app runs one worker). Answers are derived data:
losing them on a restart only costs time.
"""

import threading
import unicodedata
from collections import OrderedDict
from typing import NamedTuple

from l_space.ask.answer import Answer
from l_space.core.settings import Settings


class CacheKey(NamedTuple):
    user_id: int
    library_version: int
    question: str  # normalized
    writer_model: str
    router_model: str


def normalize_question(question: str) -> str:
    """The form under which two spellings of a question count as the same one: letter case,
    surrounding and repeated whitespace and Unicode composition are ignored. Punctuation and
    wording are not."""
    return " ".join(unicodedata.normalize("NFC", question).casefold().split())


def cacheable(answer: Answer) -> bool:
    """Whether asking again could not be expected to do better. Grounded answers, abstentions
    and empty results qualify. A router that produced no valid plan does not, nor does any
    fallback text: the writer failed, said nothing or wrote something ungrounded."""
    return answer.router_error is None and not answer.used_fallback


class AnswerCache:
    """The ``max_entries`` most recently used answers; 0 keeps none."""

    def __init__(self, max_entries: int = 1000):
        self.max_entries = max_entries
        self._lock = threading.Lock()
        self._entries: OrderedDict[CacheKey, Answer] = OrderedDict()

    @classmethod
    def from_settings(cls, settings: Settings) -> "AnswerCache":
        return cls(settings.answer_cache_size)

    def __len__(self) -> int:
        with self._lock:
            return len(self._entries)

    def get(self, key: CacheKey) -> Answer | None:
        """A copy of the stored answer, so the caller cannot change what is kept."""
        with self._lock:
            answer = self._entries.get(key)
            if answer is None:
                return None
            self._entries.move_to_end(key)
        return answer.model_copy(deep=True)

    def put(self, key: CacheKey, answer: Answer) -> None:
        """Keep ``answer`` if it is worth keeping (see ``cacheable``)."""
        if not cacheable(answer) or self.max_entries <= 0:
            return
        kept = answer.model_copy(deep=True)
        with self._lock:
            self._entries[key] = kept
            self._entries.move_to_end(key)
            while len(self._entries) > self.max_entries:
                self._entries.popitem(last=False)
