"""Central configuration. Nothing else in the codebase should hard-code paths or model names."""

import re
from pathlib import Path
from typing import Annotated, Literal

from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict
from sqlalchemy import URL, make_url

# Each question in the gate or its queue occupies one of the server's 40 request threads. This
# cap on slots plus queue depth leaves some for every other route.
MAX_QUESTIONS_IN_GATE = 32

# scheme://host[:port], with nothing after it: what a browser sends as ``Origin``.
_ORIGIN = re.compile(r"https?://[^/\s:@?#*]+(:\d{1,5})?")
# A host name or IPv4 address, or *.suffix. Starlette cuts a port off at the first colon, so a
# host never contains one (and IPv6 literals cannot be listed).
_HOST = re.compile(r"(\*\.)?[^/\s:@?#*]+")


def _comma_separated(value: object) -> object:
    """``a, b`` -> ``["a", "b"]``; a list passes through; empty items are dropped."""
    if isinstance(value, str):
        return [item.strip() for item in value.split(",") if item.strip()]
    return value


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="L_SPACE_", env_file=".env", extra="ignore")

    db_path: Path = Path("data/l-space.db")
    # A full SQLAlchemy database URL. When set it wins over `db_path`; otherwise the URL is built
    # from `db_path` (SQLite).
    # It may hold a password, so it is a secret: not shown when the settings are printed.
    database_url: SecretStr | None = None
    # Seconds a request may wait for the database connection. SQLite runs behind a pool of one
    # (docs/MULTI_USER_TODO.md, D8), so this bounds how long one slow call can stall the others.
    db_pool_timeout: float = Field(30.0, gt=0)
    # Bring the database schema up to date when the app or CLI starts. Turn off where migrations
    # are run as a separate deploy step (`l-space migrate`); the app then refuses to start on
    # an out-of-date database instead of failing on the first query.
    auto_migrate: bool = True
    # Name of the account that takes over an existing library when the database first gets users.
    # Only used by that one migration; changing it later has no effect.
    default_owner: str = "owner"
    # Login sessions end after this many days without use, or this many days after login.
    session_idle_days: float = Field(7.0, gt=0)
    session_lifetime_days: float = Field(30.0, gt=0)
    # Failed-login limits, counted over a sliding window (seconds): per submitted username (whether
    # or not it exists) and per client address. Over a limit, logins are refused with a 429
    # without even checking the password. Kept in this process's memory.
    login_max_failures_per_user: int = 5
    login_max_failures_per_address: int = 20
    login_window_seconds: float = Field(900.0, gt=0)
    login_max_tracked: int = Field(10_000, ge=1)  # most usernames and addresses remembered
    # Take the client address from the last entry of X-Forwarded-For. Only turn this on behind a
    # reverse proxy that sets it: otherwise anyone can write any address there.
    trust_x_forwarded_for: bool = False
    # How many reverse proxies sit in front, when the above is on: the client address is the
    # entry that many places from the end of X-Forwarded-For (each proxy appends the address it
    # received the request from). One for a single load balancer; two for a CDN in front of it.
    trusted_proxy_hops: int = Field(1, ge=1, le=10)
    # Send Strict-Transport-Security with this max-age (seconds). 0: do not send it. Only turn it
    # on when the site is served over HTTPS (at the proxy), because browsers then refuse plain HTTP.
    hsts_seconds: int = Field(0, ge=0)
    # Browser origins that may call the API from another site, as scheme://host[:port], comma
    # separated (no path, no trailing slash, no "*"). Empty: no cross-origin access at all, which
    # is right for the CLI, Swagger UI (same origin) and a UI served by this app. Logins use a
    # bearer token in a header, never a cookie, so no credentials are allowed across origins.
    cors_origins: Annotated[list[str], NoDecode] = []
    # Host names the app answers to (the Host header), comma separated, "*.example.com" allowed;
    # any other Host is a 400. Empty: any host, which is only right for local use. Set it when
    # the app is reachable by name, so a request cannot be steered by a Host it chose.
    allowed_hosts: Annotated[list[str], NoDecode] = []
    # Limits on an uploaded library file (POST /library/import). The CLI has none.
    max_upload_bytes: int = Field(20 * 1024 * 1024, ge=1)
    max_upload_rows: int = Field(20_000, ge=1)
    # GET /library/books: books per page when ``limit`` is not given, and the most it may ask for.
    books_page_default: int = Field(50, ge=1)
    books_page_max: int = Field(200, ge=1)
    # /docs, /redoc and /openapi.json. Turn off outside development: they describe every route.
    docs_enabled: bool = True
    # Swagger UI keeps the pasted token across page reloads. Convenient in development, but it
    # stores the token in the browser, so it is off unless asked for.
    swagger_persist_authorization: bool = False
    ollama_url: str = "http://localhost:11434"
    ollama_model: str = "llama3.2"
    # Optional larger model for routing only. Routing is a short, accuracy-critical call, while
    # writing is the slow one, so a bigger router costs far less than a bigger writer.
    ollama_router_model: str | None = None
    # How long to wait for the connection, and for the model to answer once connected (the
    # longest silence allowed, in seconds). A cold model load can take a while on CPU, which is
    # what the startup warm-up is for, so the read timeout can stay moderate.
    ollama_connect_timeout: float = Field(5.0, gt=0)
    ollama_timeout: float = Field(120.0, gt=0)
    # How long Ollama keeps a model in memory after a request (its own default is 5 minutes).
    # Empty means: leave it to the server.
    ollama_keep_alive: str = "30m"
    # Load the models in the background at startup so the first question is not the slow one.
    warm_model: bool = True
    # The gate in front of the model (POST /ask). A question that needs the model holds one slot
    # from its first model call to the end; up to `llm_queue_depth` more wait their turn, each
    # for at most `llm_max_wait_seconds`, and the rest are refused with a 429. Raise the slots
    # only as far as the model server really runs requests side by side. Slots plus queue depth
    # may be at most MAX_QUESTIONS_IN_GATE.
    llm_parallelism: int = Field(1, ge=1)
    llm_queue_depth: int = Field(3, ge=0)
    llm_max_wait_seconds: float = Field(60.0, ge=0, le=3600)
    # How much model output to remember: this many query plans and this many written drafts (per
    # process, least recently used dropped first), so the same call is not made twice. 0: none.
    llm_cache_size: int = Field(1000, ge=0)
    # Limits per user on POST /ask. A user may ask `ask_burst` questions at once, then one more
    # every `ask_refill_seconds` (kept in this process's memory); and `ask_daily_quota` questions
    # that use the model per UTC day (counted in the database). 0 turns either limit off.
    ask_burst: int = Field(5, ge=0)
    ask_refill_seconds: float = Field(12.0, gt=0, le=86400)
    ask_daily_quota: int = Field(200, ge=0)
    log_level: str = "INFO"
    # "json": one JSON object per line (time, level, logger, request_id, message, ...), for log
    # collectors. "text": the readable form.
    log_format: Literal["text", "json"] = "text"

    @field_validator("log_level")
    @classmethod
    def _known_level(cls, level: str) -> str:
        level = level.upper()
        if level not in ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"):
            raise ValueError("log_level must be DEBUG, INFO, WARNING, ERROR or CRITICAL")
        return level

    @field_validator("cors_origins", "allowed_hosts", mode="before")
    @classmethod
    def _split(cls, value: object) -> object:
        return _comma_separated(value)

    @field_validator("cors_origins")
    @classmethod
    def _origins_are_origins(cls, origins: list[str]) -> list[str]:
        for origin in origins:
            if not _ORIGIN.fullmatch(origin):
                raise ValueError(
                    f"{origin!r} is not an origin: write scheme://host or scheme://host:port, "
                    "with no path or trailing slash and no wildcard"
                )
        return origins

    @field_validator("allowed_hosts")
    @classmethod
    def _hosts_are_hosts(cls, hosts: list[str]) -> list[str]:
        for host in hosts:
            if not _HOST.fullmatch(host):
                raise ValueError(
                    f"{host!r} is not a host name: write example.com or *.example.com, with no "
                    "scheme, port or path (leave the list empty to allow any host)"
                )
        return hosts

    @model_validator(mode="after")
    def _leave_threads_for_other_routes(self) -> "Settings":
        total = self.llm_parallelism + self.llm_queue_depth
        if total > MAX_QUESTIONS_IN_GATE:
            raise ValueError(
                f"llm_parallelism + llm_queue_depth is {total}; the most allowed is "
                f"{MAX_QUESTIONS_IN_GATE}, so that questions cannot take every request thread"
            )
        return self

    def sqlalchemy_url(self) -> URL:
        """The database URL: ``database_url`` if set, otherwise SQLite at ``db_path``."""
        if self.database_url:
            return make_url(self.database_url.get_secret_value())
        return URL.create("sqlite", database=str(self.db_path))


def get_settings() -> Settings:
    return Settings()
