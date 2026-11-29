"""Login, logout and "who am I"."""

from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException, Response
from fastapi.security import OAuth2PasswordRequestForm
from pydantic import BaseModel

from l_space.accounts import authenticate
from l_space.api.deps import current_user, get_session_policy, get_store, oauth2_scheme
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
    form: OAuth2PasswordRequestForm = Depends(),
    store: LibraryStore = Depends(get_store),
    policy: SessionPolicy = Depends(get_session_policy),
) -> TokenOut:
    """Exchange a username and password for a bearer token. Every login gets a new token."""
    user = authenticate(store, form.username, form.password)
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


@router.get("/me", response_model=MeOut)
def me(user: User = Depends(current_user)) -> MeOut:
    return MeOut(username=user.username, is_admin=user.is_admin, created_at=user.created_at)
