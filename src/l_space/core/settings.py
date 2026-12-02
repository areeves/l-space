"""Central configuration. Nothing else in the codebase should hard-code paths or model names."""

from pathlib import Path

from pydantic import Field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy import URL, make_url

# Each question in the gate or its queue occupies one of the server's 40 request threads. This
# cap on slots plus queue depth leaves some for every other route.
MAX_QUESTIONS_IN_GATE = 32


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="L_SPACE_", env_file=".env", extra="ignore")

    db_path: Path = Path("data/l-space.db")
    # A full SQLAlchemy database URL. When set it wins over `db_path`; otherwise the URL is built
    # from `db_path` (SQLite).
    database_url: str | None = None
    # Seconds a request may wait for the database connection. SQLite runs behind a pool of one
    # (MULTI_USER_TODO.md, D8), so this bounds how long one slow call can stall the others.
    db_pool_timeout: float = 30.0
    # Bring the database schema up to date when the app or CLI starts. Turn off where migrations
    # are run as a separate deploy step (`l-space migrate`); the app then refuses to start on
    # an out-of-date database instead of failing on the first query.
    auto_migrate: bool = True
    # Name of the account that takes over an existing library when the database first gets users.
    # Only used by that one migration; changing it later has no effect.
    default_owner: str = "owner"
    # Login sessions end after this many days without use, or this many days after login.
    session_idle_days: float = 7.0
    session_lifetime_days: float = 30.0
    # Failed-login limits, counted over a sliding window (seconds): per submitted username (whether
    # or not it exists) and per client address. Over a limit, logins are refused with a 429
    # without even checking the password. Kept in this process's memory.
    login_max_failures_per_user: int = 5
    login_max_failures_per_address: int = 20
    login_window_seconds: float = 900.0
    login_max_tracked: int = 10_000  # most usernames and addresses remembered at once
    # Take the client address from the last entry of X-Forwarded-For. Only turn this on behind a
    # reverse proxy that sets it: otherwise anyone can write any address there.
    trust_x_forwarded_for: bool = False
    # Limits on an uploaded library file (POST /library/import). The CLI has none.
    max_upload_bytes: int = 20 * 1024 * 1024
    max_upload_rows: int = 20_000
    # GET /library/books: books per page when ``limit`` is not given, and the most it may ask for.
    books_page_default: int = 50
    books_page_max: int = 200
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
    ollama_connect_timeout: float = 5.0
    ollama_timeout: float = 120.0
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
            return make_url(self.database_url)
        return URL.create("sqlite", database=str(self.db_path))


def get_settings() -> Settings:
    return Settings()
