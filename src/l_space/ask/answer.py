"""The full question-answering pipeline: route -> execute -> phrase -> ground-check."""

import json
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import httpx2
from pydantic import BaseModel, Field

from l_space.ask.cache import ModelCache
from l_space.ask.executor import Result, execute, render
from l_space.ask.grounding import ungrounded_terms
from l_space.ask.plan import QueryPlan
from l_space.ask.router import route
from l_space.library.store import UserLibrary
from l_space.models.provider import ModelProvider

WRITER_SYSTEM = """\
You answer a question about a personal audiobook library using ONLY the JSON data provided.
Be concise: one to three sentences, or a short list. Do not mention any title, name, or number
that is not in the data. If "shown" is smaller than "total_matching", say the list is partial.
"""

_WRITER_MAX_TOKENS = 300  # answers are one to three sentences or a short list

CAPABILITIES = (
    "I can list or count books (by author, narrator, series, category, length or your "
    "rating), rank narrators or authors, find gaps in numbered series, and show books "
    "you're partway through."
)


class Answer(BaseModel):
    question: str
    text: str
    plan: QueryPlan
    total: int = 0
    rows: list[dict[str, Any]] = Field(default_factory=list)
    abstained: bool = False
    # Did the model's draft pass the grounding check? None when no draft was written.
    grounded: bool | None = None
    # True when the model's wording was replaced by deterministic text.
    used_fallback: bool = False
    ungrounded_terms: list[str] = Field(default_factory=list)
    router_error: str | None = None
    # True when that model output was reused from an earlier question instead of generated.
    plan_cached: bool = False
    draft_cached: bool = False
    timings_ms: dict[str, float] = Field(default_factory=dict)


@dataclass
class Reuse:
    """Which model output came from the cache. Filled in as the pipeline goes, so it is known
    even for a question that then ends in an exception."""

    plan: bool = False
    draft: bool = False


def _evidence(question: str, result: Result) -> str:
    data = {"total_matching": result.total, "shown": len(result.rows), "rows": result.rows}
    return f"{question}\n{json.dumps(data, ensure_ascii=False)}"


def _writer_prompt(question: str, result: Result) -> str:
    data = {"total_matching": result.total, "shown": len(result.rows), "rows": result.rows}
    return f"Question: {question}\n\nData:\n{json.dumps(data, ensure_ascii=False)}\n\nAnswer:"


def _no_wait() -> None:
    pass


def answer_question(
    question: str,
    library: UserLibrary,
    provider: ModelProvider,
    router: ModelProvider | None = None,
    *,
    cache: ModelCache | None = None,
    before_model_call: Callable[[], None] = _no_wait,
    reuse: Reuse | None = None,
) -> Answer:
    """``provider`` writes the answer; ``router`` (default: the same model) writes the plan.

    With a ``cache``, a model call whose output is already known is skipped (see ``cache.py``);
    the library is read every time. ``before_model_call`` runs ahead of each call that is not
    skipped, and may block or raise; the time it takes is not counted in ``timings_ms``. ``reuse``
    is filled in with what the cache supplied.
    """
    router = router or provider
    reuse = reuse or Reuse()
    timings: dict[str, float] = {}

    started = time.perf_counter()
    plan = cache.plan(router.model, question) if cache else None
    reuse.plan, router_error = plan is not None, None
    if plan is None:
        before_model_call()
        started = time.perf_counter()
        plan, router_error = route(question, router)
        if cache and router_error is None:
            cache.keep_plan(router.model, question, plan)
    timings["route"] = (time.perf_counter() - started) * 1000

    def done(text: str, result: Result | None = None, **extra: Any) -> Answer:
        return Answer(
            question=question,
            text=text,
            plan=plan,
            total=result.total if result else 0,
            rows=result.rows if result else [],
            router_error=router_error,
            plan_cached=reuse.plan,
            draft_cached=reuse.draft,
            timings_ms={k: round(v, 1) for k, v in timings.items()},
            **extra,
        )

    if plan.op == "unsupported":
        parts = ["I can't answer that from your library data.", plan.reason, CAPABILITIES]
        return done(" ".join(p for p in parts if p), abstained=True)

    result = execute(plan, library)
    if result.total == 0:
        return done(render(result), result)

    prompt = _writer_prompt(question, result)
    started = time.perf_counter()
    draft = cache.draft(library.user_id, provider.model, prompt) if cache else None
    reuse.draft = draft is not None
    if draft is None:
        before_model_call()
        started = time.perf_counter()
        try:
            draft = provider.generate(
                prompt, system=WRITER_SYSTEM, max_tokens=_WRITER_MAX_TOKENS
            ).strip()
        except httpx2.HTTPError:
            draft = ""
    timings["write"] = (time.perf_counter() - started) * 1000

    if not draft:
        return done(render(result), result, used_fallback=True)

    # A cached draft is checked again: the check is cheap, and no wording goes out unchecked.
    flagged = ungrounded_terms(draft, _evidence(question, result), len(result.rows))
    if flagged:
        return done(
            render(result), result, grounded=False, used_fallback=True, ungrounded_terms=flagged
        )
    if cache and not reuse.draft:
        cache.keep_draft(library.user_id, provider.model, prompt, draft)
    return done(draft, result, grounded=True)
