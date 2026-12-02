"""Model output already paid for, so the same call is not made twice.

Only the two model calls are remembered. The database queries between them run every time, so
there is nothing to invalidate: each entry is filed under what the model was given.

- A **plan** depends on the router model and the question alone (the router never sees a
  library), so one user's routing serves everyone who asks the same thing.
- A **draft** depends on the writer model and the exact writer prompt, which holds the question
  and the rows returned. If an import changes those rows, the prompt is different and the old
  draft is not found. Drafts are made from a user's books, so each is also filed under that user.

Only output that passed its check is kept: a valid plan, or a draft that passed the grounding
check. The prompts and the plan schema are not part of the keys, because the cache lives in this
process's memory (the app runs one worker) and a change to the code needs a restart.
"""

import threading
import unicodedata
from collections import OrderedDict
from collections.abc import Callable, Hashable
from typing import Generic, TypeVar

from l_space.ask.plan import QueryPlan
from l_space.core.settings import Settings


def normalize_question(question: str) -> str:
    """The form under which two spellings of a question share a plan: letter case, surrounding
    and repeated whitespace and Unicode composition are ignored. Punctuation and wording are
    not."""
    return " ".join(unicodedata.normalize("NFC", question).casefold().split())


T = TypeVar("T")


class _Recent(Generic[T]):
    """The ``max_entries`` most recently used values; 0 keeps none."""

    def __init__(self, max_entries: int):
        self.max_entries = max_entries
        self._lock = threading.Lock()
        self._entries: OrderedDict[Hashable, T] = OrderedDict()

    def __len__(self) -> int:
        with self._lock:
            return len(self._entries)

    def get(self, key: Hashable) -> T | None:
        with self._lock:
            value = self._entries.get(key)
            if value is not None:
                self._entries.move_to_end(key)
            return value

    def put(self, key: Hashable, value: T) -> None:
        with self._lock:
            self._entries[key] = value
            self._entries.move_to_end(key)
            while len(self._entries) > self.max_entries:
                self._entries.popitem(last=False)

    def discard_where(self, matches: Callable[[Hashable], bool]) -> int:
        """Remove every entry whose key satisfies ``matches``; returns how many."""
        with self._lock:
            doomed = [key for key in self._entries if matches(key)]
            for key in doomed:
                del self._entries[key]
            return len(doomed)


class ModelCache:
    """Plans and drafts, each holding up to ``max_entries``. The caller decides what has passed
    its check and may be kept."""

    def __init__(self, max_entries: int = 1000):
        self.plans: _Recent[QueryPlan] = _Recent(max_entries)
        self.drafts: _Recent[str] = _Recent(max_entries)

    @classmethod
    def from_settings(cls, settings: Settings) -> "ModelCache":
        return cls(settings.llm_cache_size)

    def plan(self, router_model: str, question: str) -> QueryPlan | None:
        plan = self.plans.get((router_model, normalize_question(question)))
        # A copy, so a caller cannot change what is kept.
        return None if plan is None else plan.model_copy()

    def keep_plan(self, router_model: str, question: str, plan: QueryPlan) -> None:
        self.plans.put((router_model, normalize_question(question)), plan.model_copy())

    def draft(self, user_id: int, writer_model: str, prompt: str) -> str | None:
        return self.drafts.get((user_id, writer_model, prompt))

    def keep_draft(self, user_id: int, writer_model: str, prompt: str, draft: str) -> None:
        self.drafts.put((user_id, writer_model, prompt), draft)

    def forget_user(self, user_id: int) -> int:
        """Drop every draft kept for ``user_id`` (they hold text about that user's books).
        Plans are shared and hold nothing of any library. Returns how many drafts went."""
        return self.drafts.discard_where(lambda key: key[0] == user_id)
