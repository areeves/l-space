"""Headers on every response, and a request id on every request.

Both are plain ASGI middleware, so they see every response, including the ones made by other
middleware (a refused host, a 413) and by uncaught errors.
"""

import re
import uuid

from starlette.datastructures import MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from l_space.core.logs import request_id_var

REQUEST_ID_HEADER = "X-Request-ID"
# What a caller may supply as an id: short and plain, so it cannot break a log line or a header.
_ACCEPTED_ID = re.compile(r"[A-Za-z0-9._-]{1,64}")

# The interactive docs load their page, script and styles from a CDN and run inline script, which
# the strict policy below forbids. They carry no library data, so they get the other headers only.
_DOCS_PATHS = ("/docs", "/redoc")
_API_POLICY = "default-src 'none'; frame-ancestors 'none'"


def new_request_id() -> str:
    return uuid.uuid4().hex


class RequestIdMiddleware:
    """Use the caller's ``X-Request-ID`` if it is a plain token, else make one; make it available
    to the logs for the length of the request, and put it on the response."""

    def __init__(self, app: ASGIApp):
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        supplied = dict(scope["headers"]).get(REQUEST_ID_HEADER.lower().encode(), b"")
        text = supplied.decode("latin-1")
        request_id = text if _ACCEPTED_ID.fullmatch(text) else new_request_id()
        scope.setdefault("state", {})["request_id"] = request_id
        token = request_id_var.set(request_id)

        async def send_with_id(message: Message) -> None:
            if message["type"] == "http.response.start":
                MutableHeaders(scope=message)[REQUEST_ID_HEADER] = request_id
            await send(message)

        try:
            await self.app(scope, receive, send_with_id)
        finally:
            request_id_var.reset(token)


class SecurityHeadersMiddleware:
    """Headers that stop browsers from guessing, framing, caching or leaking what the API returns:
    ``nosniff``, ``X-Frame-Options: DENY``, ``Referrer-Policy: no-referrer``, ``Cache-Control:
    no-store`` (every response is about one user), a CSP that allows nothing (not on the docs
    pages), and, if ``hsts_seconds`` is set, ``Strict-Transport-Security``. A header a route
    already set is left alone."""

    def __init__(self, app: ASGIApp, hsts_seconds: int = 0):
        self.app = app
        self.fixed = {
            "X-Content-Type-Options": "nosniff",
            "X-Frame-Options": "DENY",
            "Referrer-Policy": "no-referrer",
            "Cache-Control": "no-store",
        }
        if hsts_seconds:
            self.fixed["Strict-Transport-Security"] = f"max-age={hsts_seconds}"

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        wanted = dict(self.fixed)
        if not scope.get("path", "").startswith(_DOCS_PATHS):
            wanted["Content-Security-Policy"] = _API_POLICY

        async def send_with_headers(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                for name, value in wanted.items():
                    if name not in headers:
                        headers[name] = value
            await send(message)

        await self.app(scope, receive, send_with_headers)
