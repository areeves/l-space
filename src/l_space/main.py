import logging
import os
import threading
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.trustedhost import TrustedHostMiddleware

from l_space import __version__
from l_space.api.admin import router as admin_router
from l_space.api.auth import router as auth_router
from l_space.api.hygiene import REQUEST_ID_HEADER, RequestIdMiddleware, SecurityHeadersMiddleware
from l_space.api.limits import BodyLimitMiddleware, UserLocks
from l_space.api.routes import router
from l_space.api.throttle import LoginThrottle
from l_space.ask.cache import ModelCache
from l_space.ask.gate import LlmGate
from l_space.ask.metrics import AskMetrics
from l_space.ask.ratelimit import TokenBucket
from l_space.core.logs import configure_logging
from l_space.core.settings import get_settings
from l_space.library.migrate import prepare_database
from l_space.library.store import LibraryStore, SessionPolicy
from l_space.models.provider import from_settings, router_from_settings

log = logging.getLogger(__name__)


# Where a worker count can come from in the environment: WEB_CONCURRENCY is read by uvicorn and
# gunicorn, UVICORN_WORKERS stands in for uvicorn's --workers option.
WORKER_COUNT_VARIABLES = ("WEB_CONCURRENCY", "UVICORN_WORKERS")


def require_single_worker(environ: Mapping[str, str]) -> None:
    """Refuse to run as one of several workers.

    The model gate, the rate limit's buckets, the login throttle and the import lock live in one
    process's memory, so each extra worker would enforce limits of its own (and keep its own
    model cache and metrics). A ``--workers`` flag typed on the command line is not visible
    from inside the app and is not caught here.
    """
    for name in WORKER_COUNT_VARIABLES:
        value = environ.get(name, "").strip()
        if not value:
            continue
        try:
            workers = int(value)
        except ValueError:
            raise RuntimeError(f"{name} must be a whole number, not {value!r}") from None
        if workers > 1:
            raise RuntimeError(
                f"l-space runs with one worker only, but {name} is {workers}. Its limits on the "
                f"model, logins and imports are per process. Unset {name} or set it to 1."
            )


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    require_single_worker(os.environ)  # before anything touches the database
    settings = get_settings()
    prepare_database(settings)
    # Housekeeping: sessions that can never work again are only clutter.
    LibraryStore.from_settings(settings).purge_sessions(SessionPolicy.from_settings(settings))
    app.state.warmup = start_warmup(settings, app.state.writer, app.state.router)
    yield
    for provider in {id(p): p for p in (app.state.writer, app.state.router)}.values():
        close = getattr(provider, "close", None)
        if close:
            close()


def start_warmup(settings, writer, router) -> threading.Thread | None:
    """Load the models in a background thread, so startup never waits for them and a model that
    is down or missing is logged, not fatal. Returns the thread (None when turned off)."""
    if not settings.warm_model:
        return None

    def warm() -> None:
        for provider in {id(p): p for p in (writer, router)}.values():
            try:
                provider.warm()
                log.info("Warmed model %s", provider.model)
            except Exception as exc:  # noqa: BLE001 - any failure is only worth a warning
                log.warning(
                    "Could not warm model %s (%s: %s). If it is not downloaded yet, run `make pull-model`.",
                    provider.model,
                    type(exc).__name__,
                    exc,
                )

    thread = threading.Thread(target=warm, name="model-warmup", daemon=True)
    thread.start()
    return thread


def create_app() -> FastAPI:
    settings = get_settings()
    configure_logging(settings.log_level, settings.log_format)
    docs = settings.docs_enabled
    app = FastAPI(
        title="l-space",
        version=__version__,
        lifespan=lifespan,
        docs_url="/docs" if docs else None,
        redoc_url="/redoc" if docs else None,
        openapi_url="/openapi.json" if docs else None,
        swagger_ui_parameters=(
            {"persistAuthorization": True} if settings.swagger_persist_authorization else None
        ),
    )
    app.state.writer = from_settings(settings)
    app.state.router = router_from_settings(settings, app.state.writer)
    app.state.login_throttle = LoginThrottle.from_settings(settings)
    app.state.import_locks = UserLocks()
    app.state.llm_gate = LlmGate.from_settings(settings)
    app.state.model_cache = ModelCache.from_settings(settings)
    app.state.ask_bucket = TokenBucket.from_settings(settings)
    app.state.ask_metrics = AskMetrics()
    app.add_middleware(
        BodyLimitMiddleware, limits={("POST", "/library/import"): settings.max_upload_bytes}
    )
    if settings.cors_origins:
        app.add_middleware(
            CORSMiddleware,
            allow_origins=settings.cors_origins,
            allow_methods=["GET", "POST", "DELETE"],
            allow_headers=["Authorization", "Content-Type"],
            # A browser script sees only these response headers unless they are listed: the
            # retry time of a 429, and the name of the export download.
            expose_headers=["Retry-After", "Content-Disposition", REQUEST_ID_HEADER],
            allow_credentials=False,  # bearer tokens in a header; there are no cookies
            max_age=600,
        )
    if settings.allowed_hosts:
        # Added last, so it is outermost: a request for another host is refused before anything
        # else (CORS, the body limit, authentication) looks at it.
        app.add_middleware(TrustedHostMiddleware, allowed_hosts=settings.allowed_hosts)
    # Outermost of all, so that every response has the headers and an id, a refused host included.
    app.add_middleware(SecurityHeadersMiddleware, hsts_seconds=settings.hsts_seconds)
    app.add_middleware(RequestIdMiddleware)
    app.include_router(auth_router)
    app.include_router(admin_router)
    app.include_router(router)
    return app


app = create_app()
