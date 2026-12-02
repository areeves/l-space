import io
from dataclasses import asdict

from fastapi import APIRouter, Depends, HTTPException, Query, Request, UploadFile
from pydantic import BaseModel, Field

from l_space.api.deps import (  # noqa: F401  (current_user, get_library, get_store re-exported)
    current_user,
    get_ask_bucket,
    get_ask_metrics,
    get_daily_quota,
    get_import_locks,
    get_library,
    get_llm_gate,
    get_model_cache,
    get_store,
    not_authenticated,
)
from l_space.api.limits import UserLocks
from l_space.api.paging import BadCursor, decode_cursor, encode_cursor
from l_space.api.schemas import BookOut, BookPage, ImportOut
from l_space.ask.answer import Answer
from l_space.ask.cache import ModelCache
from l_space.ask.gate import GateRefused, LlmGate
from l_space.ask.metrics import AskMetrics
from l_space.ask.ratelimit import DailyQuota, RateLimited, TokenBucket
from l_space.ask.service import AskService, EmptyLibrary, ModelTimedOut, ModelUnavailable
from l_space.core.settings import Settings, get_settings
from l_space.ingestion.loaders import InvalidLibraryFile
from l_space.ingestion.service import import_ale_file
from l_space.library.filters import BookFilter
from l_space.library.store import UnknownUser, User, UserLibrary
from l_space.models.provider import ModelProvider

router = APIRouter()


def get_provider(request: Request) -> ModelProvider:
    """The writer model, one shared client for the whole app (built in ``create_app``)."""
    return request.app.state.writer


def get_router_provider(
    request: Request, provider: ModelProvider = Depends(get_provider)
) -> ModelProvider:
    """The router model: the writer itself (whatever ``get_provider`` gave) unless a separate
    router model is configured."""
    router = request.app.state.router
    return provider if router is request.app.state.writer else router


class AskRequest(BaseModel):
    question: str = Field(min_length=1, max_length=500)


@router.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok"}


@router.post("/library/import", response_model=ImportOut)
def import_library(
    file: UploadFile,
    user: User = Depends(current_user),
    library: UserLibrary = Depends(get_library),
    locks: UserLocks = Depends(get_import_locks),
    settings: Settings = Depends(get_settings),
) -> ImportOut:
    """Replace the caller's library with an uploaded ALE CSV export (adds, updates and removes
    books to match it). The file is checked completely before anything changes: a file that is
    not UTF-8 text, not an ALE export, too long or empty is a 400 and leaves the library as it
    was. Bodies over the size limit are a 413; a second import by the same user while one runs
    is a 409."""
    with locks.try_hold(user.id) as free:
        if not free:
            raise HTTPException(status_code=409, detail="An import is already running")
        text = io.TextIOWrapper(file.file, encoding="utf-8-sig", newline="")
        try:
            result = import_ale_file(library, text, max_rows=settings.max_upload_rows)
        except InvalidLibraryFile as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        finally:
            text.detach()  # the upload's own cleanup closes the file, not this wrapper
    return ImportOut(**asdict(result), total=result.total)


@router.get("/library/books", response_model=BookPage)
def list_books(
    cursor: str | None = None,
    limit: int | None = Query(None, ge=1),
    library: UserLibrary = Depends(get_library),
    settings: Settings = Depends(get_settings),
) -> BookPage:
    """The caller's books by title, a page at a time: ``limit`` of them (default and maximum
    are settings), after ``cursor`` if given (the ``next_cursor`` of the previous page). The
    pages follow each other without gaps or repeats unless the library is imported in between."""
    if limit is None:
        limit = min(settings.books_page_default, settings.books_page_max)
    if limit > settings.books_page_max:
        raise HTTPException(
            status_code=422, detail=f"limit may be at most {settings.books_page_max}"
        )
    try:
        after = decode_cursor(cursor) if cursor is not None else None
    except BadCursor as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    found = library.books_page(after, limit + 1)  # one more, to know whether there is a next page
    page = found[:limit]
    more = len(found) > limit
    return BookPage(
        books=[BookOut.from_book(b) for b in page],
        next_cursor=encode_cursor(page[-1].title, page[-1].public_id) if more else None,
    )


@router.get("/library/books/{public_id}", response_model=BookOut)
def get_book(public_id: str, library: UserLibrary = Depends(get_library)) -> BookOut:
    book = library.get_book(public_id)
    if book is None:  # unknown, or another user's: the same answer, so ids reveal nothing
        raise HTTPException(status_code=404, detail="No such book")
    return BookOut.from_book(book)


@router.get("/library/narrators")
def narrators(min_my_rating: float | None = None, library: UserLibrary = Depends(get_library)
):
    return library.narrator_counts(BookFilter(min_my_rating=min_my_rating))


@router.get("/library/series-gaps")
def series_gaps(library: UserLibrary = Depends(get_library)):
    return library.series_gaps()


def get_ask_service(
    provider: ModelProvider = Depends(get_provider),
    router_provider: ModelProvider = Depends(get_router_provider),
    gate: LlmGate = Depends(get_llm_gate),
    cache: ModelCache = Depends(get_model_cache),
    bucket: TokenBucket = Depends(get_ask_bucket),
    quota: DailyQuota = Depends(get_daily_quota),
    metrics: AskMetrics = Depends(get_ask_metrics),
) -> AskService:
    return AskService(provider, router_provider, gate, cache, bucket, quota, metrics)


@router.post("/ask", response_model=Answer)
def ask(
    body: AskRequest,
    library: UserLibrary = Depends(get_library),
    service: AskService = Depends(get_ask_service),
) -> Answer:
    """Ask a question about the caller's books. The books are read every time; the model's part
    is reused when it has been generated before (``plan_cached``, ``draft_cached``).

    The model serves only so many questions at once: further ones that need it wait their turn,
    and when the queue is full, the wait runs too long or the caller already has a question in
    progress the answer is a 429 with ``Retry-After``. So is asking faster than the per-user
    limit, or needing the model after the day's quota is used up; the detail says which."""
    try:
        return service.run(library.user_id, library, body.question)
    except (GateRefused, RateLimited) as exc:
        raise HTTPException(
            status_code=429, detail=exc.detail, headers={"Retry-After": str(exc.retry_after)}
        ) from exc
    except UnknownUser as exc:  # the account was deleted while its question was on the way
        raise not_authenticated() from exc
    except EmptyLibrary as exc:
        raise HTTPException(
            status_code=409, detail="The library is empty. Import a CSV first."
        ) from exc
    except ModelTimedOut as exc:
        raise HTTPException(
            status_code=504, detail=f"The language model took too long to answer ({exc.reason})."
        ) from exc
    except ModelUnavailable as exc:
        raise HTTPException(
            status_code=503, detail=f"Language model backend unavailable ({exc.reason})."
        ) from exc
