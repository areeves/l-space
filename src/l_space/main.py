import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI

from l_space import __version__
from l_space.api.admin import router as admin_router
from l_space.api.auth import router as auth_router
from l_space.api.limits import BodyLimitMiddleware, UserLocks
from l_space.api.routes import router
from l_space.api.throttle import LoginThrottle
from l_space.core.settings import get_settings
from l_space.library.migrate import prepare_database
from l_space.library.store import LibraryStore, SessionPolicy


@asynccontextmanager
async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
    settings = get_settings()
    prepare_database(settings)
    # Housekeeping: sessions that can never work again are only clutter.
    LibraryStore.from_settings(settings).purge_sessions(SessionPolicy.from_settings(settings))
    yield


def create_app() -> FastAPI:
    settings = get_settings()
    logging.basicConfig(level=settings.log_level)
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
    app.state.login_throttle = LoginThrottle.from_settings(settings)
    app.state.import_locks = UserLocks()
    app.add_middleware(
        BodyLimitMiddleware, limits={("POST", "/library/import"): settings.max_upload_bytes}
    )
    app.include_router(auth_router)
    app.include_router(admin_router)
    app.include_router(router)
    return app


app = create_app()
