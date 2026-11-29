"""Login, logout and "who am I"."""

from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.security import OAuth2PasswordRequestForm
from pydantic import BaseModel

from l_space.accounts import authenticate, set_password
from l_space.api.deps import (
    current_user,
    get_login_throttle,
    get_session_policy,
    get_store,
    oauth2_scheme,
)
from l_space.api.throttle import LoginThrottle, client_address
from l_space.core.security import PasswordPolicyError, verify_password
from l_space.core.settings import Settings, get_settings
from l_space.library.store import LibraryStore, SessionPolicy, User

router = APIRouter()


class TokenOut(BaseModel):
    access_token: str
    token_type: str = "bearer"
    expires_at: datetime


class MeOut(BaseModel):
    """The caller, without the internal id or anything about their password."""

    username: str
    is_admin: bool
    created_at: datetime


@router.post("/auth/token", response_model=TokenOut)
def login(
    request: Request,
    form: OAuth2PasswordRequestForm = Depends(),
    store: LibraryStore = Depends(get_store),
    policy: SessionPolicy = Depends(get_session_policy),
    throttle: LoginThrottle = Depends(get_login_throttle),
    settings: Settings = Depends(get_settings),
) -> TokenOut:
    """Exchange a username and password for a bearer token. Every login gets a new token.
    Too many recent failures for this username or from this address is a 429 (and the password
    is not even checked)."""
    attempt = throttle.begin(form.username, client_address(request, settings))
    if attempt.refused:
        raise HTTPException(
            status_code=429,
            detail="Too many failed logins. Try again later.",
            headers={"Retry-After": str(attempt.retry_after)},
        )
    user = authenticate(store, form.username, form.password)
    if user is not None:
        throttle.succeeded(attempt)
    if user is None:  # unknown user, wrong password, no password, disabled: one answer
        raise HTTPException(
            status_code=401,
            detail="Incorrect username or password",
            headers={"WWW-Authenticate": "Bearer"},
        )
    session = store.create_session(user.id, policy)
    return TokenOut(access_token=session.token, expires_at=session.expires_at)


@router.post("/auth/logout", status_code=204)
def logout(
    _user: User = Depends(current_user),
    token: str = Depends(oauth2_scheme),
    store: LibraryStore = Depends(get_store),
) -> Response:
    """End this login. The account's other logins stay valid."""
    store.revoke_session(token)
    return Response(status_code=204)


class PasswordChange(BaseModel):
    current_password: str
    new_password: str


@router.post("/me/password", status_code=204)
def change_password(
    body: PasswordChange,
    request: Request,
    user: User = Depends(current_user),
    token: str = Depends(oauth2_scheme),
    store: LibraryStore = Depends(get_store),
    throttle: LoginThrottle = Depends(get_login_throttle),
    settings: Settings = Depends(get_settings),
) -> Response:
    """Change the caller's password. Needs the current one (so a stolen token alone is not
    enough, and wrong guesses count against the same limits as logins). Every other login of
    this account is ended; this one stays."""
    attempt = throttle.begin(user.username, client_address(request, settings))
    if attempt.refused:
        raise HTTPException(
            status_code=429,
            detail="Too many failed attempts. Try again later.",
            headers={"Retry-After": str(attempt.retry_after)},
        )
    if not verify_password(store.password_hash_for(user.id), body.current_password):
        raise HTTPException(status_code=403, detail="The current password is incorrect")
    throttle.succeeded(attempt)
    try:
        set_password(store, user.id, body.new_password)
    except PasswordPolicyError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    store.revoke_all_sessions(user.id, except_token=token)
    return Response(status_code=204)


@router.get("/me", response_model=MeOut)
def me(user: User = Depends(current_user)) -> MeOut:
    return MeOut(username=user.username, is_admin=user.is_admin, created_at=user.created_at)
