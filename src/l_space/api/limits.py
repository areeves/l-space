"""Request-size and concurrency limits that must act before a route's own code runs."""

import threading
from collections.abc import Iterator
from contextlib import contextmanager

from fastapi import HTTPException
from starlette.types import ASGIApp, Receive, Scope, Send


class BodyLimitMiddleware:
    """Refuse request bodies over a per-route size, counting the bytes as they arrive.

    A multipart upload is otherwise received in full (spooled to disk) before the route can look
    at it, and ``Content-Length`` can be absent or false, so the count is of what actually comes.
    ``limits`` maps (method, path) to a size in bytes; a body over it is a 413, and the rest of
    it is not read.
    """

    def __init__(self, app: ASGIApp, limits: dict[tuple[str, str], int]):
        self.app, self.limits = app, limits

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        limit = self.limits.get((scope.get("method", ""), scope.get("path", "")))
        if scope["type"] != "http" or limit is None:
            await self.app(scope, receive, send)
            return
        declared = dict(scope["headers"]).get(b"content-length", b"")
        if declared.isdigit() and int(declared) > limit:
            await self._refuse(scope, receive, send, limit)
            return
        received = 0

        async def counting_receive():
            nonlocal received
            message = await receive()
            if message["type"] == "http.request":
                received += len(message.get("body", b""))
                if received > limit:
                    raise HTTPException(status_code=413, detail=_too_large(limit))
            return message

        await self.app(scope, counting_receive, send)

    async def _refuse(self, scope: Scope, receive: Receive, send: Send, limit: int) -> None:
        from starlette.responses import JSONResponse

        await JSONResponse({"detail": _too_large(limit)}, status_code=413)(scope, receive, send)


def _too_large(limit: int) -> str:
    size = f"{limit / 2**20:g} MB" if limit >= 2**20 else f"{limit / 2**10:g} KB"
    return f"The upload is too large (the limit is {size})"


class UserLocks:
    """At most one holder per key at a time, without waiting: a second try is refused.

    In memory, so it serializes work within this process only. With several workers each has its
    own; Postgres should use an advisory lock (Postgres phase).
    """

    def __init__(self):
        self._guard = threading.Lock()
        self._held: set[int] = set()

    @contextmanager
    def try_hold(self, key: int) -> Iterator[bool]:
        with self._guard:
            free = key not in self._held
            if free:
                self._held.add(key)
        try:
            yield free
        finally:
            if free:
                with self._guard:
                    self._held.discard(key)
