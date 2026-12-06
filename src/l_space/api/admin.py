"""For administrators only: accounts, and how questions are going."""

from datetime import datetime
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, StringConstraints

from l_space.api.deps import get_ask_metrics, get_store, require_admin
from l_space.ask.metrics import AskMetrics, MetricsSnapshot
from l_space.core.security import PasswordPolicyError, hash_password
from l_space.library.store import LastAdmin, LibraryStore, User, UsernameTaken

router = APIRouter(prefix="/admin", dependencies=[Depends(require_admin)])

Username = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=64)]


class NewUser(BaseModel):
    username: Username
    password: str
    is_admin: bool = False


class UserOut(BaseModel):
    """An account as an administrator sees it: never the id or anything about its password."""

    username: str
    is_admin: bool
    disabled: bool
    created_at: datetime

    @classmethod
    def from_user(cls, user: User) -> "UserOut":
        return cls(
            username=user.username,
            is_admin=user.is_admin,
            disabled=user.disabled,
            created_at=user.created_at,
        )


@router.post("/users", response_model=UserOut, status_code=201)
def create_user(body: NewUser, store: LibraryStore = Depends(get_store)) -> UserOut:
    """Create an account with an initial password (the person can change it at ``/me/password``)."""
    try:
        password_hash = hash_password(body.password)
    except PasswordPolicyError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    try:
        user = store.create_user(body.username, is_admin=body.is_admin, password_hash=password_hash)
    except UsernameTaken as exc:
        raise HTTPException(status_code=409, detail="That username is taken") from exc
    return UserOut.from_user(user)


def _set_disabled(username: str, disabled: bool, store: LibraryStore) -> UserOut:
    user = store.find_user(username)
    if user is None:
        raise HTTPException(status_code=404, detail="No such account")
    try:
        return UserOut.from_user(store.set_disabled(user.id, disabled))
    except LastAdmin as exc:
        raise HTTPException(
            status_code=409, detail="That is the only enabled administrator"
        ) from exc


@router.post("/users/{username}/disable", response_model=UserOut)
def disable_user(username: str, store: LibraryStore = Depends(get_store)) -> UserOut:
    """Stop an account logging in and end all its sessions at once. Its books stay."""
    return _set_disabled(username, True, store)


@router.post("/users/{username}/enable", response_model=UserOut)
def enable_user(username: str, store: LibraryStore = Depends(get_store)) -> UserOut:
    """Let an account log in again. Sessions ended by disabling stay ended."""
    return _set_disabled(username, False, store)


@router.get("/metrics", response_model=MetricsSnapshot)
def metrics(ask: AskMetrics = Depends(get_ask_metrics)) -> MetricsSnapshot:
    """How the questions on ``POST /ask`` have gone since the server started: counts by outcome
    and cache use, and the median and 95th percentile of recent queue waits and answer times, in
    milliseconds."""
    return ask.snapshot()
