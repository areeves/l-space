"""Dependencies shared by every router: the store, the session policy and who is calling."""

from fastapi import Depends, HTTPException, Request
from fastapi.security import OAuth2PasswordBearer

from l_space.api.limits import UserLocks
from l_space.api.throttle import LoginThrottle
from l_space.ask.cache import ModelCache
from l_space.ask.gate import LlmGate
from l_space.ask.metrics import AskMetrics
from l_space.ask.ratelimit import DailyQuota, TokenBucket
from l_space.core.settings import Settings, get_settings
from l_space.library.store import LibraryStore, SessionPolicy, User, UserLibrary

# ``auto_error=False`` so a missing header and a bad token are rejected by the same code below
# and look identical. ``tokenUrl`` also makes Swagger UI show an Authorize button.
oauth2_scheme = OAuth2PasswordBearer(tokenUrl="auth/token", auto_error=False)


def get_store(settings: Settings = Depends(get_settings)) -> LibraryStore:
    return LibraryStore.from_settings(settings)


def get_session_policy(settings: Settings = Depends(get_settings)) -> SessionPolicy:
    return SessionPolicy.from_settings(settings)


def get_login_throttle(request: Request) -> LoginThrottle:
    return request.app.state.login_throttle


def get_import_locks(request: Request) -> UserLocks:
    return request.app.state.import_locks


def get_llm_gate(request: Request) -> LlmGate:
    """The one gate in front of the model, shared by the whole app (built in ``create_app``)."""
    return request.app.state.llm_gate


def get_model_cache(request: Request) -> ModelCache:
    """The app's cache of model output, shared by all requests (built in ``create_app``)."""
    return request.app.state.model_cache


def get_ask_bucket(request: Request) -> TokenBucket:
    """The app's per-user limit on how fast questions may come (built in ``create_app``)."""
    return request.app.state.ask_bucket


def get_daily_quota(
    store: LibraryStore = Depends(get_store), settings: Settings = Depends(get_settings)
) -> DailyQuota:
    return DailyQuota(store, settings.ask_daily_quota)


def get_ask_metrics(request: Request) -> AskMetrics:
    """The app's counts of how questions went (built in ``create_app``)."""
    return request.app.state.ask_metrics


def not_authenticated() -> HTTPException:
    return HTTPException(
        status_code=401, detail="Not authenticated", headers={"WWW-Authenticate": "Bearer"}
    )


def current_user(
    token: str | None = Depends(oauth2_scheme),
    store: LibraryStore = Depends(get_store),
    policy: SessionPolicy = Depends(get_session_policy),
) -> User:
    """Who is making the request, from the bearer token. A missing, malformed, unknown, expired,
    idle or revoked token, and a disabled account, are all the same 401."""
    user = store.user_for_token(token, policy) if token else None
    if user is None:
        raise not_authenticated()
    return user


def require_admin(user: User = Depends(current_user)) -> User:
    """The caller, who must be an administrator (403 otherwise)."""
    if not user.is_admin:
        raise HTTPException(status_code=403, detail="Administrators only")
    return user


def get_library(
    user: User = Depends(current_user), store: LibraryStore = Depends(get_store)
) -> UserLibrary:
    """The caller's own library: the only way a route reaches books."""
    return store.for_user(user.id)
