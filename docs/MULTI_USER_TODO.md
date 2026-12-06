# Build log: the multi-user rework

> **This is the working plan and log, kept as it was written.** It shows how the project was
> built (decisions, phases, what went wrong and was fixed), not how to use it. The front doors
> are the [README](../README.md) and [ARCHITECTURE.md](ARCHITECTURE.md). Tense and some
> details are from the time of writing; where this file and the code disagree, the code is right.

**Summary.** l-space began as a single-user command-line tool. This plan turned it into a
multi-user service: several accounts, each with a private library, sharing one local language
model. It was done as one small pull request per step (#5 to #46), each with tests and a mutation
check (break the code on purpose and confirm a test fails). Phases:

| Phase | What |
| --- | --- |
| 0.5 | Data layer on SQLAlchemy Core and Alembic (D9) |
| 1 | Tenancy: every query scoped to one user, isolation and differential tests |
| 2 | Authentication, admin-created accounts, upload import |
| 3 | Gating the shared model: queue, model-output cache, rate limits, metrics |
| 4 | Account data (export, delete), pagination, settings, HTTP hygiene |
| 5 | Packaging: Postgres, CI on both databases, TLS proxy, split images, backups |
| 7 | Polish: smoke test of the real stack, security audit, documentation |

The checklist boxes in the old phases are not maintained after the work landed (Phases 2 and 3
say so); the security checklist (section 6) and the definition of done (section 10) are current.

**Branch policy (as written):** `main` stayed single-user while `multi-user` was the line of
development; feature branches (`mu/<phase>-<n>-...`) merged into it. The last single-user
version is the tag `single-user-poc`. At the end `multi-user` was merged into `main`.

Tick boxes as work lands. Record decisions in section 4 as they are made.

---

## 1. Goal and non-goals

**Goal.** Turn l-space from a single-user local tool into the backend of a multi-user web
application: several accounts, each with a private library, served by one self-hosted
deployment (Docker Compose) that shares one local language model.

**Non-goals for this experiment:**

- A frontend (only an API contract that one could be built against).
- OAuth / SSO, e-mail verification, password reset by e-mail.
- Sharing libraries between users, households, teams.
- Billing, hosted LLM providers, horizontal scaling (more than one app worker).
- The planned recommendations feature (but see the risks in section 9: it will need to be
  per-user too).

**Positioning.** The README's principles are "Local first, free only" and "Your data stays
yours". A multi-user deployment is still free and self-hosted, but "local" now means "the
server you run", and "yours" means "your account, isolated from other accounts". Reword the
README when (and if) this merges.

---

## 2. Audit: where the code is single-user today

| Area | Where | Problem |
|---|---|---|
| One global library | `library/store_sqlite.py` (`books` has no owner; `source_id UNIQUE`; `replace_all` runs `DELETE FROM books`) | Two users owning the same ASIN collide; one user's import wipes everyone's library. |
| No identity | `api/routes.py`, `main.py` | Every route is open. |
| Server-path import | `POST /library/import?path=...` in `api/routes.py` | Reads an arbitrary file path on the server. Fine for a local tool, an arbitrary file read once strangers can call it. |
| Store per request | `get_store` -> `LibraryStore.from_settings` -> new `SqliteLibraryStore` for every call | Opens a connection and runs `_ensure_schema` (including a possible full rebuild from `data`) inside a user's request. |
| Whole-library loads | routes call `all_books()`; `/ask` passes `books` to `answer_question`; `ask/executor.py` `execute(plan, books)` runs the pure functions in `library/queries.py`; `cli.py` does the same | Per request, per user, the whole library is read and parsed. PR #4's `filter_books`/`count_books` are not used by the app yet. |
| Synchronous model calls | `models/provider.py` `OllamaProvider.generate` (blocking `httpx2.post`, timeout from `Settings.ollama_timeout`, default 300 s); `ask` is a plain `def` route | Each `/ask` holds a worker thread for the whole call (two calls: router, then writer). Measured p50 about 18 s per question on CPU. A handful of simultaneous users exhausts the threadpool, and CPU Ollama effectively serves one generation at a time. |
| Settings | `core/settings.py` | No secret key, no database URL, no CORS / allowed hosts, no signup mode, no quotas. |
| CLI | `cli.py` | Operates on "the" library; `import` "replaces the current library". |
| Deployment | `compose.yaml`, `Dockerfile` | App + Ollama only, `./data` bind mount, Ollama's port 11434 published to the host; the image installs `.[dev]` and copies `tests/` and `evals/` into the runtime image. |
| Unpaginated listing | `GET /library/books` | Returns the entire library. |
| Raw rows stored verbatim | `Book.raw`, in `books.data` | "Originals preserved" means long publisher blurbs are stored per user; storage grows per account. |
| Import parser limits | `ingestion/loaders.py` sets `csv.field_size_limit(10**9)` at import time | Reasonable for a trusted local file, a memory-abuse vector for uploads. |

**Things that already help:** the `LibraryStore` ABC (a seam for new backends), the
`ModelProvider` protocol, FastAPI `Depends` seams, `Settings` from the environment,
deterministic query execution, the pure-Python `queries.py` as a differential-test oracle, and
`FakeProvider` for tests.

---

## 3. Target shape

```
client -> reverse proxy (TLS) -> FastAPI app (one worker)
                                   |-- auth dependency -> current user
                                   |-- UserLibrary (store scoped to that user) -> database
                                   `-- LLM cache, gate (queue, limits) -> Ollama
```

- **Scoped store.** `store.for_user(user_id)` returns an object whose every method is already
  restricted to that user, so a query cannot forget the filter. Admin and migration code uses
  the unscoped store explicitly.
- **LLM gate.** The one place that decides whether a question may run now, later, or not at
  all.
- **One app worker.** The in-process limiter is only global with a single worker. Ollama is the
  shared resource, so more app workers do not add capacity anyway.

---

## 4. Decisions to make

Mark each as decided and record the outcome.

- [x] **D1. Database.** *Decided:* support both SQLite and Postgres behind the store
  interface. Start with SQLite (WAL); add the Postgres implementation later (phase 5).
  Porting notes: `instr` -> `strpos`; `AUTOINCREMENT` -> identity column; `ORDER BY title`
  needs `COLLATE "C"` on Postgres to match SQLite's binary order (and the Python oracle). The
  casefolded columns stay computed in Python, so matching semantics do not change. `data` stays
  plain TEXT on both (nothing queries into it any more, and JSONB would not preserve the exact
  bytes that make rebuilds reproducible), so no JSONB is needed. With D9 the Postgres
  "implementation" is mostly the same SQLAlchemy-based store pointed at a Postgres engine, plus
  the dialect-specific pieces above.
- [x] **D2. Ownership key and data model.** *Decided:* `user_id` on `books` (one library per
  user), and every user owns their own copy of every book: no shared catalog. One user's bad
  data can never affect another's; per-user state (`my_rating`, `finished`, `minutes_left`)
  stays on the same row as the book; tenant isolation stays a single filter. Costs: duplicated
  `data` blobs (see D6) and possibly inconsistent spellings of the same book across users.
  *Forward compatibility:* `source_id` (the ASIN) is the join key if ownership-based
  recommendations are ever wanted. At that point add a plain index on `source_id` (the planned
  indexes lead with `user_id`) and, optionally, a derived and rebuildable consensus catalog
  that users can never edit. Privacy and abuse constraints on that are in section 9. Revisit
  `libraries` / `library_id` only if sharing libraries becomes a goal.
- [x] **D3. Authentication.** *Decided:* password + argon2; login returns a random opaque
  session token sent as `Authorization: Bearer ...`; the server stores only a hash of each
  token in a `sessions` table, so sessions can be revoked. Signup is admin-created or
  invite-code, never open, so strangers cannot spend your model time. No UI exists yet and
  Swagger UI is the first client; the bearer scheme gives it a working Authorize button and
  removes CSRF handling. Cookie transport on top of the same `sessions` table is deferred
  until a same-origin web UI wants HttpOnly cookies. Not chosen: JWT (hard to revoke), OAuth /
  SSO (external accounts, conflicts with self-hosted / offline use).
- [x] **D4. `/ask` execution model.** *Decided:* synchronous `POST /ask` behind a gate with a
  small bounded queue (429 with `Retry-After` when full). Not building the job + poll API now:
  inference on real hardware should be a fraction of today's CPU time, so the wait should be
  short, and building B first would be premature optimisation. Revisit with data (queue wait,
  429 rate, total latency; see phase 3). Streaming is not planned: the grounding check
  validates the finished draft, so token streaming would show unverified text.
- [x] **D5. Public identifiers.** *Decided (relies on D7's upsert import):* each book
  gets an opaque random `public_id`, generated when the row is first inserted, unique per user.
  Routes address books by `(user_id, public_id)`; another user's id returns 404, the same as
  an unknown id. The internal integer `id` is never exposed. `source_id` (the ASIN) is shown
  as an ordinary field in the response body, not used in URLs: it is a vendor identifier, so
  building URLs on it would assume every library comes from Audible, and it is user-supplied
  text. A `source` field can sit beside it if other import sources are ever added. Responses
  use a dedicated `BookOut` schema, not the domain `Book`. The id is only stable across
  re-imports if import updates existing rows (D7); with replace-all it would change on every
  import.
- [x] **D6. `Book.raw`.** *Decided:* keep `raw` inside the `data` blob, as today. Measured on
  a real export of about 300 books: `raw` is about 77% of the stored blob (roughly 4 KB per
  book, about 1.3 MB per library). A synthetic benchmark of that shape put parsing a whole
  library at about 3 ms with `raw` and about 1.5 ms without, so there is no speed problem, and
  moving `raw` to its own table would not reduce total storage. Nothing in the app reads
  `raw` (the loader fills it, `/library/books` excludes it, two tests assert on it), and D5's
  `BookOut` keeps it out of responses, so splitting it out later stays a contained migration.
  Revisit if database size or backups start to matter (roughly hundreds of users), or to
  retain less personal data per account. Likely moves, in order: compress the stored text,
  then split it into a `book_raw` table loaded on demand. Dropping it would lose the ability
  to re-derive fields after a parser fix without asking users to re-upload.
- [x] **D7. Import semantics.** *Decided:* upsert + delete-missing, replacing replace-all. In
  one transaction, per user, rows are matched by `source_id`: changed rows are updated in
  place (keeping `id` and `public_id`), identical rows are skipped, new rows are inserted, and
  books missing from the CSV are deleted. The import returns added / updated / unchanged /
  removed counts. Why: D5's `public_id` needs rows to survive re-imports; skipping unchanged
  rows keeps an import's counts meaningful and avoids needless writes; and stable rows leave
  room for per-book user state (the README's planned "correct the recommendations"). No
  soft-delete until there is per-book state to lose.
- [x] **D8. Connection strategy on SQLite.** *Decided:* a SQLAlchemy engine (D9) with a pool
  of one (`pool_size=1, max_overflow=0`), so database access is serialized. Rationale: SQLite
  here is for development and demos, each database call takes milliseconds, and the real
  bottleneck is the model, so serialization costs nothing measurable and removes the need for
  `BEGIN IMMEDIATE`, WAL and pool tuning. Rules: (1) connection scope is one store call or one
  transaction, never a whole request: a request holding the only connection across the
  `/ask` queue wait or the model call would block everything, including login and `/health`;
  (2) the connect hook sets `PRAGMA foreign_keys=ON` and a `busy_timeout`, because the CLI and
  `migrate` are separate processes on the same file; (3) keep the database on a named Docker
  volume and back it up with SQLite's online backup. Cost: serialization hides race
  conditions that would appear under Postgres's real concurrency, so rely on database
  constraints and atomic updates (not check-then-insert) and keep concurrency tests. Moving to
  a real pool later is configuration plus WAL and `BEGIN IMMEDIATE`; Postgres uses a normal
  pool anyway.
- [x] **D9. Query layer.** *Decided:* SQLAlchemy 2.0 **Core** (tables and query expressions,
  not ORM entities, not SQLModel) plus **Alembic** for migrations, introduced in phase 0.5,
  before the tenancy work. Rationale: the data layer is query-heavy and `Book` is already a
  Pydantic model, so entity mappings would only duplicate it; the first real migration (the
  tenancy change) should not be written in the hand-rolled `user_version` scheme and then
  redone; and the Postgres port shrinks to dialect-specific pieces. The `LibraryStore`
  interface stays, for the list-backed fake and tests.

---

## 5. Work plan

Each phase is meant to be one or a few reviewable PRs against `multi-user`.

### Phase 0: Preparation

- [x] Decide D1-D9 and record them (all recorded in section 4).
- [x] Test scaffolding: a fixture that creates two users, each with a distinct library
  (`two_users` in `tests/conftest.py`).
- [ ] README positioning note (superseded by Phase 7 step 4's README rewrite; see section 1), drafted on this branch only. Two README sections
  are still wrong for a multi-user deployment: **Design principles** ("Local first" and "Your
  data stays yours") and **Roadmap** (its Phase 1 to 3 are the single-user product roadmap and
  clash with this plan's phase numbers).

### Phase 0.5: Port the data layer to SQLAlchemy Core and Alembic (D9)

Done. The numbered steps below are authoritative; the checklist after them is the original
plan, kept for reference and ticked to match what landed.

A behaviour-preserving refactor with no new features. The existing differential store tests
and schema tests are the safety net. It lands before phase 1 so the tenancy SQL and its
migration are written once.

**Steps.** Each step is a PR against `multi-user`, from a branch named `mu/05-N-...` (git
cannot create `multi-user/...` branches while a branch called `multi-user` exists). Merge each
PR before starting one that depends on it. Every step keeps the whole suite green. The
checklist after this list is grouped by step.

1. [x] `mu/05-1-schema-as-code`: dependencies; the tables as `Table` objects; a schema parity
   test against the hand-written schema.
2. [x] `mu/05-2-engine`: `Settings.database_url`; engine factory with D8's pool of one and the
   connect hook; tests. Independent of step 1.
3. [x] `mu/05-3-store-on-core`: `SqlLibraryStore(engine)` for the write path, hydration and
   schema init (including the legacy rebuild, now transactional: the engine emits `BEGIN`
   itself so DDL can roll back); queries still run as SQL text; `get_engine(settings)` shares
   one engine per database URL; the hand-written `SCHEMA` and the step-1 parity test are gone
   (the store creates tables from `tables.py`; a test checks a database written by the
   previous release opens untouched); `SqliteLibraryStore` kept as an alias.
4. [x] `mu/05-4-query-expressions`: `build_where` returns a SQLAlchemy expression; a
   dialect-aware `contains()` (`instr` on SQLite, `strpos` on Postgres, never LIKE);
   `title_order()` (`COLLATE "C"` on Postgres); the store's queries are built with `select()`;
   compile tests for both dialects (Postgres is compiled here; it runs since Phase 5 step 1).
5. [x] `mu/05-5-alembic`: Alembic baseline `0001` (hand-written, inside the package so it
   ships in the wheel); `l-space migrate`; `Settings.auto_migrate` (default on) runs it at app
   and CLI start, and when off the app refuses to start on an out-of-date database; the whole
   migration is one transaction; `user_version` logic and `ensure_schema` removed; the store no
   longer touches the schema. **Deviation:** a pre-Alembic database (v2 or older) is not
   stamped but adopted by rebuilding from `data` into the baseline (ids and blobs unchanged),
   because the old hand-written schema has unnamed constraints that SQLite batch migrations
   cannot alter later. The `SqliteLibraryStore` alias is gone (tests use `tests/stores.py`).
6. [x] `mu/05-6-cleanup`: query-plan test (filters keep using their indexes), a store fixture
   parametrized over back ends (SQLite memory and file; Postgres joins in phase 5) used by the
   differential filter and plan tests, README section on the database and migrations.

Order: steps 1 and 2 in parallel (both add the same dependency lines, so they merge
cleanly), then 3, then 4 and 5 (independent of each other), then 6.

- [x] Add dependencies: `sqlalchemy>=2` and `alembic`. The Postgres driver (`psycopg`) came in
  phase 5; everything was written dialect-aware first.
- [x] **Schema as code.** Define `books`, `book_people`, `book_series`, `book_tags` once as
  SQLAlchemy `Table` objects on a shared `MetaData` (new module, for example
  `library/tables.py`): same columns, the `role` CHECK, `ON DELETE CASCADE` foreign keys and
  the indexes from the current schema. `data` is plain `Text`.
- [x] **Engine in one place (D8).** `Settings.database_url` (default
  `sqlite:///data/l-space.db`; keep `db_path` working for existing `.env` files and compose,
  then deprecate). SQLite uses a pool of one (`pool_size=1, max_overflow=0`, with a sensible
  `pool_timeout`), so access is serialized. Connection scope is one store call or one
  transaction, never a whole request. A connect hook sets `PRAGMA foreign_keys=ON` and
  `busy_timeout`; WAL and `BEGIN IMMEDIATE` wait until real concurrency is needed. Handle
  `:memory:` for tests (`StaticPool`).
- [x] **Port the store.** `SqliteLibraryStore` becomes a store built on an engine (for
  example `SqlLibraryStore`), using Core `insert` / `select` / `delete`. `index_rows()` stays
  the single place that derives columns and child rows. Keep the `SqliteLibraryStore` name
  as an alias until the tests and callers are updated.
- [x] **`build_where` returns a SQLAlchemy expression**, not `(sql, params)`: `exists()`
  subqueries over the child tables, comparison expressions on the numeric columns. Substring
  matching goes through one helper (`instr(...) > 0` on SQLite, `strpos(...) > 0` on
  Postgres, via a dialect-specific compile rule), always against the pre-casefolded columns
  and a needle normalised with `str.casefold().strip()`.
- [x] **Ordering helper.** One `title_order()` used everywhere `ORDER BY title` appears, so
  Postgres can apply `COLLATE "C"` later without touching callers. On SQLite it stays binary.
- [x] **Alembic.** `alembic.ini` and `migrations/` reading the URL from `Settings`;
  `render_as_batch=True` for SQLite. Baseline revision `0001` is the current v2 schema.
- [x] **`l-space migrate`** (upgrade to head). Detect existing databases: a v2 database
  (`PRAGMA user_version = 2`, no `alembic_version`) is stamped at `0001`; a pre-columns
  database (`user_version` 0) first goes through the existing rebuild-from-`data` upgrade,
  kept as a one-time step. The app no longer creates or rebuilds the schema in `__init__`.
  *(Done differently: every pre-Alembic database is rebuilt into the baseline; see step 5.)*
- [x] Test fixtures create the schema with `metadata.create_all` (fast), plus one test that
  Alembic's head matches the metadata (no drift) and one that exercises the real migration
  path on a v2 file database and on a legacy database.
- [x] Adapt `tests/test_store_schema.py`: the derived-columns invariant and the cascade and
  re-import tests stay; the legacy-rebuild and atomic-rebuild tests become migrate tests.
- [x] Parametrize the store fixture over database back ends (Postgres was added in phase 5).
- [x] **Acceptance:** the existing suite passes with only import and fixture changes; ruff is
  clean; `EXPLAIN QUERY PLAN` on SQLite still uses the same indexes for the same queries; no
  API behaviour change.
- Out of scope: async engine (decide in phase 3), the Postgres implementation, tenancy.
- Risks: SQLite `:memory:` and connection pooling quirks; Alembic autogenerate quirks on
  SQLite; keeping the substring helper's behaviour identical to the pure-Python oracle.

### Phase 1: Tenancy in the data layer (the core change)

Until Phase 2 adds login, the app runs as one default owner; a `current_user` stand-in
dependency returns it. Steps (branches `mu/1-N-...`, PRs with `multi-user` as base):

1. [x] `mu/1-1-pipeline-takes-store`: aggregate methods on the base store (`narrator_counts`,
   `author_counts`, `in_progress`, `series_gaps`) as the Python reference; `execute` and
   `answer_question` take a store instead of a `books` list; `/ask` and the CLI check
   `count_books()`; evals and tests adapted. No behaviour change.
2. [x] `mu/1-2-push-down-aggregates`: SQL `GROUP BY` for narrator and author counts, `finished
   = 0` for `in_progress`, `series_gaps` reading only the series rows (the gap logic is shared
   with `queries.py` as `gaps_from_entries`); differential tests against the pure functions;
   `QueryPlan.to_filter()` replaces the executor's field-by-field mapping (a test checks every
   `BookFilter` field exists on the plan). **Re-check in step 5:** the counts query scans
   `book_people` and looks up books by primary key, fine for one user but a scan of every
   user's rows once `user_id` exists; make it drive from the user's books and add a plan test.
3. [x] `mu/1-3-upsert-import`: D7. `import_books()` returns an `ImportResult` (added / updated /
   unchanged / removed); rows matched by `source_id`, changed rows rewritten in place (same `id`,
   derived columns and child rows re-derived), identical rows not touched, missing books
   deleted, all in one transaction; `replace_all` removed; the CLI prints the summary and
   `POST /library/import` returns the counts (and `total`). Unchanged means the stored blob is
   byte-identical to the new one. An empty import emptied the library, as
   replace-all did; fixed in Phase 2 step 6 (the guard).
4. [x] `mu/1-4-tenancy-schema`: Alembic `0002`: `users` (`username` as typed, unique
   casefolded `username_cf`, nullable `password_hash`, `created_at`, `is_admin`, `disabled`),
   `books.user_id` (FK, cascade) and `books.public_id`, and `UNIQUE(user_id, source_id)` /
   `UNIQUE(user_id, public_id)` replacing the global `UNIQUE(source_id)`. The migration creates
   the default owner (admin, no password; `l-space migrate --owner NAME` or
   `L_SPACE_DEFAULT_OWNER`, default `owner`), gives it every existing book, and generates the
   `public_id`s (`secrets.token_urlsafe(12)`). `migrate()` now runs SQLite with foreign keys off
   (dropping the old `books` table with them on cascade-deletes every child row; a test pins
   this) and checks `PRAGMA foreign_key_check` before committing; the autoincrement counter is
   preserved. Adoption of pre-Alembic databases now writes into the head schema with the current
   `insert_books`, so it no longer needs a frozen writer. Until step 5 the store finds the
   owner itself (`_owner_id`, the lowest user id) and its queries are not yet scoped. **Index
   changes moved to step 5** (a new revision `0003`): user-leading indexes only help queries
   that filter on `user_id`, so they land with the queries and their plan tests.
5. [x] `mu/1-5-scoped-store`: `LibraryStore` now holds accounts only (`create_user`,
   `get_user`, `find_user`, `default_owner`, `delete_user`, and `for_user(user_id)`, which
   raises `UnknownUser`); every book read and write is on `UserLibrary` / `SqlUserLibrary`,
   whose queries are all restricted to its user. Revision `0003` swaps the duration / rating
   indexes for user-leading ones and adds `(user_id, title)`. The counts query now starts from
   the user's books. The routes and CLI act as the default owner through a `get_library`
   dependency (step 6 replaces it with `current_user`). Tests: the two-user fixture; isolation
   tests (separate copies per ASIN, imports and deletes never touch another user, readers
   discovered from the interface must not leak, the store has no book methods); the shared
   store fixture now keeps another user's books in the same database, so any unscoped query
   fails the differential tests; plan tests read the statements the library really runs and
   require no table scan.
6. [x] `mu/1-6-scoped-routes-and-bookout`: a `current_user` dependency (the default owner
   until phase 2 swaps in token auth) feeds `get_library`, the only way a route reaches books;
   `BookOut` (explicit fields: `public_id`, `source_id`, no integer `id`, no `raw`; a test
   forces a decision whenever `Book` gains a field); `Book.public_id`, set by the store and
   left out of the stored blob (the bytes are unchanged, so existing databases need no
   rewrite); `UserLibrary.get_book(public_id)`; `GET /library/books/{public_id}`, where another
   user's id and an unknown one give the identical 404. Route-level isolation tests, including
   one that fails if a route does not depend on `get_library`.

Decisions (Phase 1):

- **Per-book route:** add `GET /library/books/{public_id}` (step 6) so D5's 404 rule is testable.
- **Default owner:** created automatically by the migration (`owner`, no password, so nobody can
  log in until Phase 2 provides a way to set one); a name flag on `l-space migrate` can
  override it. Confirmed by the author.
- **Migration `0002` is one-way.** Back up the database first (section 8); no downgrade.
- Row-level security stays in the Postgres phase. No library-version counter: it was meant for
  the Phase 3 cache, whose design (step 4) turned out not to need one.

- [x] **Schema.** `users` table (`id`, unique casefolded `username`, `password_hash`,
  `created_at`, `is_admin`, `disabled`). `books.user_id NOT NULL REFERENCES users(id) ON
  DELETE CASCADE`. Replace `UNIQUE(source_id)` with `UNIQUE(user_id, source_id)`, and add `books.public_id`
  (random, generated on first insert, `UNIQUE(user_id, public_id)`; see D5). Lead the
  indexes with `user_id`: `(user_id, title)` can also serve `ORDER BY title` without the temp
  sort, `(user_id, duration_minutes)`, `(user_id, my_rating)`. Child tables keep `book_id` and
  inherit ownership.
- [x] **Migration.** An Alembic revision (after phase 0.5's baseline). A single-user database
  upgrades by creating one default owner and assigning all existing books to it, with no data
  loss (see section 8).
- [x] **Scoped store API.** `LibraryStore.for_user(user_id)`; `replace_all` is replaced by an
  upsert import (next item); `all_books`, `filter_books`, `count_books` all scoped. There
  should be no store method that reads books without a scope.
- [x] **Upsert import (D7).** In one transaction, per user: match CSV rows to existing books
  by `source_id`; update changed rows in place (keeping `id` and `public_id`), skip rows whose
  stored `data` blob is identical, insert new rows with a fresh `public_id`, delete the user's
  books that are absent from the CSV (child rows cascade); an updated book's child rows are
  replaced. Duplicate ASINs within one CSV: the last row wins, as today. Return an
  `ImportResult` with added / updated / unchanged / removed counts. (No library version is
  kept: the Phase 3 cache is filed under what the model is sent.)
- [x] **Use the store, not lists.** `execute(plan, store)` and
  `answer_question(question, store, ...)` replace the `books: list[Book]` parameter (this
  also touches `evals/run.py`, `tests/test_ask_pipeline.py` and `tests/test_ask_executor.py`,
  which all pass a `books` list today). `/ask`'s empty-library
  check becomes `count_books()`, not `all_books()`.
- [x] **Push down the remaining operations**, each with a differential test against the
  pure-Python oracle: `narrator_counts` and `author_counts` as `GROUP BY` over `book_people`
  (ties ordered like `_ranked`: count descending, then name, binary order), `in_progress` as
  `finished = 0`. Keep `series_gaps` in Python (set logic over positions and omnibus ranges)
  but read only the series rows it needs. Preserve existing semantics: `series_gaps` does not
  exclude non-audiobook formats.
- [x] **API identifiers (D5).** A `BookOut` response schema: no integer `id`, no `raw`;
  `public_id` and `source_id` as plain fields. Book routes take `public_id` and go through the
  scoped store; another user's `public_id` returns 404.
- [x] **Isolation tests** (the most important tests in the project): two users with the same
  ASIN; one user's import does not touch the other's books or child rows; every route returns
  only the caller's data; deleting a user cascades to books and child rows; no scoped method
  can be called without a user.
- [ ] Defense in depth (Postgres phase): row-level security on `books` keyed on a session
  setting. Deliberately not done: isolation is enforced in `UserLibrary` and tested on both
  databases; RLS would need a per-request session setting through the pool of connections.
  Recorded as left out in `docs/ARCHITECTURE.md` (Phase 7 step 4).

### Phase 2: Authentication and import

Phase 1 left one default owner with no password and a `current_user` stand-in; this phase
replaces the stand-in with real login and makes import an upload. Steps (branches
`mu/2-N-...`, PRs with `multi-user` as base); each ends with the suite green and a mutation
check on its new tests:

1. [x] `mu/2-1-passwords`: `core/security.py` (argon2id through `argon2-cffi`; `verify_password`
   with no stored hash still does one full verification against a dummy hash; length policy
   12 to 1024; `needs_rehash`) and `accounts.py` (`set_password`, `authenticate`: an unknown
   user, wrong password, no password and a disabled account are all None and each costs one
   verification; a correct login on an out-of-date hash rehashes). The store takes only hashes
   (`set_password_hash`, `password_hash_for`); the hash is not a field of `User`. CLI
   `create-user NAME [--admin]` and `set-password NAME` prompt without echo, twice, and take no
   password argument. The migrated owner gets its first password with
   `l-space set-password owner`. No routes yet.
2. [x] `mu/2-2-sessions`: Alembic `0004` and a `sessions` table (`token_hash` unique, `user_id` FK
   with cascade, `created_at`, `expires_at`, `last_used_at`, `revoked_at`). Store methods:
   `create_session(user_id, policy)` returns the token once (only its SHA-256 is stored),
   `user_for_token` (unknown, expired, idle, revoked and disabled-user tokens are all None;
   `last_used_at` is rewritten at most once a minute, in SQL, so reads are not writes),
   `revoke_session`, `revoke_all_sessions(user_id, except_token=)`, `purge_sessions`.
   `SessionPolicy` (idle 7 days, lifetime 30 days, settings `L_SPACE_SESSION_IDLE_DAYS` and
   `L_SPACE_SESSION_LIFETIME_DAYS`); every method takes `now` so tests control the clock.
   Disabling an account stops its tokens working without revoking them (enabling it again
   revives them; step 5 makes the disable route revoke too). Nothing calls `purge_sessions` yet:
   step 3 runs it at startup.
3. [x] `mu/2-3-auth-routes`: `api/deps.py` (`get_store`, `get_session_policy`, `current_user`,
   `get_library`; `routes.py` re-exports them, so overrides keyed on them still work) and
   `api/auth.py`: `POST /auth/token` (form login; unknown user, wrong password, no password and
   a disabled account are one identical 401), `POST /auth/logout` (ends that login only),
   `GET /me` (`username`, `is_admin`, `created_at`; no id). `OAuth2PasswordBearer` with
   `auto_error=False`, so a missing header, a wrong scheme and a bad token are the same 401 with
   `WWW-Authenticate: Bearer`, and Swagger UI shows the padlock. Startup purges dead sessions.
   Settings `L_SPACE_DOCS_ENABLED` and `L_SPACE_SWAGGER_PERSIST_AUTHORIZATION`;
   `python-multipart` added. Tests: every route in the app outside the allowlist (`/health`,
   `/auth/token`, the docs routes) is a 401 without credentials, enumerated through the app's
   included routers; every other route shows the padlock in the OpenAPI schema; the isolation
   tests now log in through the real route, so the token decides whose library a request sees.
4. [x] `mu/2-4-login-throttling`: `api/throttle.py`. Sliding windows of failed attempts per
   submitted username (casefolded; counted whether or not the account exists, so a lock reveals
   nothing) and per client address: 5 and 20 in 15 minutes, settings
   `L_SPACE_LOGIN_MAX_FAILURES_PER_USER` / `_PER_ADDRESS` / `L_SPACE_LOGIN_WINDOW_SECONDS`. Over a
   limit `/auth/token` answers 429 with `Retry-After` before checking the password. An attempt
   is recorded when it starts and taken back on success, so concurrent guesses cannot exceed
   the limit; refused attempts are not recorded, so waiting always works. A success forgets the
   account's failures but not the address's other ones. Memory is bounded (`L_SPACE_LOGIN_MAX_TRACKED`).
   Client address: the connection, or the last `X-Forwarded-For` entry only with
   `L_SPACE_TRUST_X_FORWARDED_FOR=true`. Someone who keeps guessing a name keeps that account's logins
   refused until they stop (bounded by the address limit). Other known limits: see Deferred
   defects (D-1, D-5).
5. [x] `mu/2-5-account-management`: `require_admin` (403) as a dependency of the whole
   `/admin` router; `POST /admin/users` (username 1 to 64 characters after trimming; the password
   hash goes into the same insert as the account, so there is never an account with no password
   by accident; 409 for a taken name ignoring case; 422 for a weak password), `POST
   /admin/users/{username}/disable` and `/enable`. `set_disabled` on the store is one
   conditional UPDATE that refuses to disable the only enabled administrator (`LastAdmin`,
   a 409) and revokes the account's sessions in the same transaction, so enabling does not
   bring old tokens back. `POST /me/password` needs the current password, goes through the
   login throttle (a stolen token cannot guess it), ends the account's other sessions and keeps
   the current one. Tests include eight threads creating one username (exactly one 201) on a
   file database. Known: there is no list-users route yet, and admin password reset is left to
   the CLI's `set-password`. See Deferred defects (D-2).
6. [x] `mu/2-6-upload-import`: `POST /library/import` takes a multipart `file` and no path. The
   file is read and validated completely (`ingestion/service.py`, `read_ale_books`) before the
   store is touched, so every failure leaves the library as it was: not UTF-8 (BOM accepted),
   not an ALE export (needs `ASIN` and a title column), a field over 1 MB, over the row cap
   (`L_SPACE_MAX_UPLOAD_ROWS`, 20,000, counting invalid rows too), or no books (the empty-import
   guard; `--allow-empty` on the CLI) are all 400s with messages that never echo a path or the
   file. `BodyLimitMiddleware` counts the body as it arrives (a multipart upload is otherwise
   received in full before the route runs, and `Content-Length` can be missing or false) and
   answers 413 over `L_SPACE_MAX_UPLOAD_BYTES` (20 MB), for that route only. One import at a
   time per user (`UserLocks`, a second gets 409; another user is unaffected); in memory, so
   per process (D-5). The CLI keeps `import PATH` and gains
   `--user NAME` and `--allow-empty`. Deviation from the plan: the csv module's field-size
   limit is process-wide and cannot be passed to a reader, so it stays set once in the loader,
   but at 1 MB instead of 10**9. See Deferred defects (D-3, D-4, D-5).
Decisions (Phase 2), proposed; change any before the step that needs it:

- **Signup (D3 leaves it open):** admin-created accounts only, via `POST /admin/users` and the
  CLI. No unauthenticated write endpoint exists, so there is nothing to abuse or throttle
  there, and no invite table. Invite codes can be added later without changing sessions. This
  replaces the `POST /auth/register` line below.
- **Owner bootstrap:** `l-space set-password owner` after migrating, from the CLI only. Until
  then the owner cannot log in, and with no default caller any request is a 401.
- **Password policy:** at least 12 characters, at most 1024, any characters; no composition
  rules and no breached-password list for now.
- **Session lifetime:** 7 days idle, 30 days absolute, both settings. A new token per login.
- **Throttling storage:** in memory, behind a small interface, for one process (the SQLite
  deployment). It resets on restart and is wrong across several workers, which the Postgres
  phase should answer with a table. The alternative is a table now, at the cost of a write per
  failed attempt and another migration.
- **Empty-import guard:** an upload with zero valid books is a 400 and changes nothing; the
  CLI needs `--allow-empty`. A smarter "this would remove most of your library" check waits
  until someone needs it.
- **Upload limits:** 20 MB and 20,000 rows by default, both settings.
- **Test clients:** a `login` helper that makes real tokens; dependency overrides stay only
  in tests that are not about auth.
- **Disabled users:** every route answers 401, the same as a bad token.

Not in this phase: cookies, password reset by email, MFA, registration by invite.

Original checklist, **superseded** by the steps above (kept for reference; its boxes are not
maintained):

- [ ] `core/security.py`: argon2 password hashing, constant-time comparison, minimum password
  policy.
- [ ] Endpoints: `POST /auth/register` (see the Phase 2 decision: admin-created instead), `POST
  /auth/token` (form-encoded, FastAPI's `OAuth2PasswordRequestForm`, so Swagger UI's Authorize
  button works; returns a random opaque token), `POST /auth/logout` (revokes the session),
  `GET /me`. Store only a hash of each token in a `sessions` table (user, created, expires,
  last used, revoked). Issue a new token on every login; expire idle and old sessions. Login
  throttling per username and per client address. No CSRF handling is needed while auth is
  header-only.
- [ ] Swagger UI: declare `OAuth2PasswordBearer(tokenUrl="auth/token")` as the auth
  dependency so protected routes show a padlock and the Authorize button logs in. Add
  `python-multipart` (the form login needs it, and so does the CSV upload). Make `/docs`,
  `/redoc` and `/openapi.json` configurable so they can be turned off outside development;
  `persistAuthorization` only in development.
- [ ] A `current_user` dependency on every `/library/*` and `/ask` route. `/health` stays
  public.
- [ ] **Upload import.** `POST /library/import` takes a multipart file. Enforce a size cap
  while streaming (for example 20 MB), sanity-check type and encoding, parse from a temp file,
  take a per-user import lock, and never echo server paths in errors.
- [ ] Make the CSV field-size limit a loader parameter (or cap it for uploads) instead of
  setting `10**9` globally at import time; also cap row count.
- [ ] Remove the path-based import from the API. Keep a path-based import in the CLI as an
  admin tool.
- [ ] CLI: `create-user`, `import --user`, and the other commands take a user.
- [ ] Tests: every route in `app.routes` except an explicit public allowlist returns 401
  without credentials (enumerate the routes so a new route cannot be forgotten); wrong-user
  access; login throttling; session rotation.

- [ ] Concurrency tests (D8): concurrent registrations of the same username create exactly
  one account; concurrent imports for one user serialize correctly and for two users both
  succeed. Rely on unique constraints and atomic updates, not check-then-insert.

### Phase 3: Gate the model

**Security invariant:** the model has no tools, and a prompt contains only the caller's rows.
Re-check both before any admin route or tool-using writer is added.

Today `POST /ask` runs `answer_question` in a threadpool worker, and one question makes two
model calls (the router writes a plan, the writer drafts the answer) with a single 300 s
timeout. Nothing limits how many run at once, so on one model server they would queue invisibly
inside Ollama and every user would see the slowest wait. This phase puts the limits in the
application where they can be tested and measured. Steps (branches `mu/3-N-...`, PRs with
`multi-user` as base); each ends with the suite green and a mutation check:

1. [x] `mu/3-1-ask-service`: the one entry point. `ask/service.py`: `AskService(provider,
   router).run(user_id, library, question)` checks for an empty library (`EmptyLibrary`, a 409
   on the route), runs the pipeline, and turns a backend failure (`httpx2.HTTPError`) into
   `ModelUnavailable` carrying the error's name (a 503). Other exceptions pass through
   undisguised, and a writer outage alone still degrades to the rendered rows. The route
   (through a `get_ask_service` dependency, so the cache and gate can be added there) and the CLI
   both call it; the eval harness still calls `answer_question` directly because it measures
   the pipeline, not the service. `user_id` is unused until the cache, gate and limits need it.
   No behaviour change: the 603 existing tests pass untouched, which was the check.
2. [x] `mu/3-2-provider-timeouts`: `OllamaProvider` keeps one `httpx2.Client` (connections are
   reused; `close()` at shutdown) instead of a fresh `httpx2.post` per call, with separate
   timeouts: connect 5 s (`L_SPACE_OLLAMA_CONNECT_TIMEOUT`) and read 120 s, down from 300 s
   (`L_SPACE_OLLAMA_TIMEOUT`; Ollama sends nothing until the reply is complete, so this is
   how long the model may think). The app now builds the writer and router providers once
   (`app.state`), so the shared client really is shared; overriding `get_provider` in tests
   still covers the router. A read timeout is `ModelTimedOut`, answered 504; every other
   backend failure (refused, connect timeout, HTTP error) stays `ModelUnavailable`, a 503.
   `keep_alive` (30 minutes, `L_SPACE_OLLAMA_KEEP_ALIVE`, empty to leave it to the server)
   goes with every request, and `warm()` loads a model with an empty prompt. Startup warms
   the writer and, if different, the router in a daemon thread (`L_SPACE_WARM_MODEL`, off in
   the test suite): it never delays startup and a failure is a logged warning. Tests: payloads
   through `httpx2.MockTransport`; real sockets for the read timeout (a server that stays
   silent) and a refused connection; the app serving while the model call is still blocked,
   and starting with the model down. Not covered by a test: a real connect timeout (needs an
   unroutable address, which varies by network); the configured value is asserted instead.
3. [x] `mu/3-3-llm-gate`: `ask/gate.py`, `LlmGate`, held by `AskService`. One slot covers a
   whole `/ask` (router and writer together), so a question is not queued twice (since step 4
   the slot is taken at the first model call, not when the question arrives).
   `L_SPACE_LLM_PARALLELISM` slots (default 1), a FIFO wait queue at most
   `L_SPACE_LLM_QUEUE_DEPTH` deep (default 3; a freed slot passes straight to the head of the
   queue, so a newcomer cannot overtake), a `L_SPACE_LLM_MAX_WAIT_SECONDS` limit on waiting
   (default 60), and at most one question per user in the gate or queue. Refusals are 429 with
   `Retry-After` (queue full, waited too long, or "you already have a question running"). The
   estimate comes from the median of the last 20 runs that ended normally (a backend that fails
   at once must not make it look quick), and is the configured maximum wait until there is one.
   The empty-library check stays in front of the gate. Settings that would let questions take
   most of the request threads are refused (parallelism plus depth at most 32, added in this
   step). The app **refuses to start with more than one worker**: `WEB_CONCURRENCY` and
   `UVICORN_WORKERS` are checked before the database is touched, and the Dockerfile pins
   `--workers 1`. A `--workers` flag on the command line is not detected (D-8). The CLI is not
   gated. Tests: slots, queue and refusals; strict FIFO; the wait limit and its race with a
   slot arriving; fairness; release after any exit; and, on a file database with a short pool
   timeout, other routes and an import answering while one question is at the model and another
   waits (D8). Mutation-checked.
4. [x] `mu/3-4-answer-cache`: cache **model output only**, filed under what the model was
   given, so nothing is invalidated and every database query runs every time. (First built as a
   whole-answer cache keyed on a per-library version counter with a migration; replaced before
   merging, because that retired every answer on any change to any book and saved queries that
   cost milliseconds. The branch name predates the change.) `ask/cache.py`, `ModelCache`, two
   in-memory LRUs of `L_SPACE_LLM_CACHE_SIZE` entries each (default 1000, 0 turns both off):
   - **Plans**, keyed `(router model, normalized question)`. Normalizing ignores case, spacing
     and Unicode composition, not punctuation or wording. The router never sees a library, so
     plans are shared by all users. Only valid plans are kept (including `unsupported` ones),
     never a router error.
   - **Drafts**, keyed `(user_id, writer model, exact writer prompt)`. The prompt holds the
     question as typed and the rows returned, so a change to those rows misses and any other
     import does not. Only drafts that passed grounding are kept, and the check runs again on
     every reuse.
   The pipeline (`answer_question`) looks each up just before the call it would replace. The
   gate slot is taken at the first call actually needed and held to the end: a plan miss queues
   before routing; a plan hit with a draft miss runs the query, then queues for the writer (so
   that answer reflects the books as they were before the wait); a question needing no call
   never queues. A question already waiting makes its call even if the same one finished while
   it waited (it does not look again). Answers carry `plan_cached` and `draft_cached`; `timings_ms` is this request's
   own and excludes the wait. Entries do not expire by time. `ModelProvider` now has a `model`
   name. The CLI does not cache. Tests: each call skipped or made; user, model and row changes;
   every rejected output; the slot taken late, once, and returned after failures; no database
   connection held while queued for the writer; eviction order. Mutation-checked.
5. [x] `mu/3-5-rate-limits`: `ask/ratelimit.py`, both held by `AskService` and both a 429 with
   `Retry-After`; per user, the same for administrators.
   - **`TokenBucket`** (in memory): `L_SPACE_ASK_BURST` questions at once (default 5), then one
     more every `L_SPACE_ASK_REFILL_SECONDS` (12). Taken before anything but the empty-library
     check, so every question costs a token, cached or not; a refused take spends nothing.
   - **`DailyQuota`** (in the database): `L_SPACE_ASK_DAILY_QUOTA` (200) questions per UTC day
     that use the model, in the new table `ask_usage` (Alembic `0006`; one row per user and
     day used, removed with the account). `Retry-After` is the time to the next UTC midnight.
     It is looked at before the question joins the gate's queue, so nobody waits only to be
     refused, and charged once the gate has let it in, ahead of the first model call
     (`before_model_call`), with the test and the count as one step. A question needing no model
     call is not charged and still answered when the quota is used up.
   - **Charging:** a question the gate refuses costs a token (hammering a full queue is not
     free) but no quota, as does one the quota itself refuses. One that ends in a 503 or 504
     gets its token and its quota back, the quota on the day it was charged. A writer failure
     that still answers with the rows (200) is charged, as is a question that ends in a bug
     (500). An empty library (409) costs nothing. An account deleted while its question waits
     gets a 401.
   - `0006` revises `0004`: the number `0005` belonged to the dropped library version (step 4)
     and is not reused, so a database still at it is refused by name.
   - The CLI has no limits. Tests with injected clocks: refill, burst, rounding, rollover at UTC
     midnight, other time zones, survival across a restart, user isolation, racing takes and
     charges, every charging rule, and the upgrade from `0004`. Mutation-checked.
6. [x] `mu/3-6-observability`: `queue_wait` in `timings_ms`; one structured log line per
   question (user id, queue depth at entry, wait, total, outcome, plan cached, draft cached);
   in-memory counters (asked, plan hits, draft hits, answered with no model call, each 429
   reason, 503, 504) and a ring of the last 1000 latencies; admin-only
   `GET /admin/metrics` with the counters and p50/p95 of wait and total. This is the data the
   deferred job API (D4) decision needs.
   - **Log line:** `question {json}` at INFO on `l_space.ask.questions`, written by
     `AskService.run` for every question, whatever its end: `user_id`, `outcome`,
     `queue_depth`, `queue_wait_ms`, `total_ms`, `model_called`, `plan_cached`,
     `draft_cached`. Depth and wait are null for a question that never came to the gate.
     Nothing from the question or the library is in it.
   - **`queue_wait`:** in `timings_ms` of an answer that came through the gate (none from the
     CLI or a question needing no model call); the other entries still exclude it.
     `LlmGate.slot()` now yields the depth found on arrival, and the exceptions carry it.
   - **Counters (`ask/metrics.py`):** `asked` counts every question and the outcomes
     (`answered`, `empty_library`, `too_fast`, `quota_used`, `queue_full`, `waited_too_long`,
     `already_asking`, `model_unavailable`, `model_timeout`, `account_deleted`, `error`) add up
     to it. Wait percentiles cover questions that stood in the queue (so including those that
     waited too long, but not ones refused on arrival); total percentiles cover answered
     questions that used the model, so cached answers do not make the system look fast. Two
     rings of 1000, nearest-rank p50/p95. Per process, reset on restart.
   - Tests: each outcome logged and counted; which samples enter which ring; percentiles and
     ring size; the line holding no question or title; the real gate's depths; concurrent
     records; the admin-only route. Mutation-checked.
   - Not covered here: the "Logs contain no question text" security item; Phase 4 item 4
     closed it (database error parameters, access-log query strings).

Decisions (Phase 3), proposed; change any before the step that needs it:

- **Where the slot is held:** one slot per `/ask`, from its first model call to its end
  (across the router and writer calls), not one per model call. Questions finish in order of
  admission instead of interleaving, and nobody is queued twice. A question with a cached plan
  enters later, when it needs the writer; one with nothing to generate never enters.
- **Defaults sized to your machine:** 1 slot, queue depth 3, maximum wait 60 s. At the ~18 s a
  question takes on your CPU, a full queue is about a minute for the last in line, so that
  is the longest anyone waits before a 429; on faster hardware raise parallelism, not depth.
- **Which status for which refusal:** 429 for queue full, waited too long, a second question
  from the same user, and both rate limits; the detail text says which. 503 means the model
  backend refused the connection, 504 that it did not answer in time.
- **Sync routes stay.** The plan listed an async rewrite with `httpx2.AsyncClient`. With a
  bounded gate at most slots plus queue depth threads can be blocked on the model (4 by
  default) out of the threadpool's 40, so other routes are never starved. The async rewrite
  would touch the whole pipeline and the store for no measurable gain; revisit if the step 6 queue
  waits and timeouts show the model, not the threadpool, is the limit and a job API is wanted
  (D4).
- **Read timeout 120 s** (down from 300 s), connect timeout 5 s, with the warm-up call making
  a cold model load the exception rather than the rule.
- **Cache model output, not answers** (step 4), in memory, per process (1000 plans and 1000
  drafts, LRU), like the login throttle: it is derived data and losing it on restart costs only
  time. The prompts are not in the keys, because changing them means restarting. The Postgres
  phase can move it if several workers need to share it.
- **Plans are shared between users, drafts are not.** A plan reveals no library data, though a
  fast reply can hint that someone has asked those exact words; accepted for a self-hosted
  server.
- **Rejected output is not cached.** At temperature 0 a retry will probably repeat it (not
  tested against Ollama), but "only checked output is kept" is the simpler rule to trust.
- **Rate limits:** bucket 5 and one token per 12 s; 200 questions per UTC day; the same for
  every account, administrators included (an admin who needs more can raise the setting).
  A gate 429 charges the bucket but not the quota; 503 and 504 charge neither. A 200 that fell
  back to the plain rows because the writer failed is charged (step 5).
- **Cold-start `Retry-After`** is the configured maximum wait (60 s) until the gate has run-time
  samples, then an estimate from them.
- **One worker only:** the app refuses to start with more than one (step 3).
- **The CLI's `ask` is not gated:** it is one local process and nobody else to wait for.

Not in this phase: the 202 plus polling job API (deferred until step 6's numbers say so),
streaming (the grounding check needs the finished draft), and a gate shared across processes.

Original checklist, **superseded** by the steps above (kept for reference; its boxes are not
maintained):

- [ ] **`LlmGate`.** A semaphore sized from the model server's real parallelism (default 1)
  around `provider.generate`, a small bounded wait queue (2-3 deep), and a maximum wait.
  Overflow returns 429 with `Retry-After`. At most one in-flight `/ask` per user, so one user
  cannot fill the queue. A question that needs no model call never queues.
- [ ] **One entry point.** The route calls a single function (for example
  `ask_service.run(user, question)`) that brings together the cache, the gate and the
  pipeline.
  A job worker could later call the same function, so the job API (below) would not mean
  rewriting the pipeline.
- [ ] Stop tying up threadpool workers: async endpoint with `httpx2.AsyncClient`, or an
  explicit worker pool. Replace the single 300 s timeout with separate connect and read
  timeouts, and warm the model at startup so the long timeout is not needed for normal
  requests.
- [ ] **Rate limits.** In-memory token bucket per user, plus a daily quota stored in the
  database.
- [ ] **Model-output cache.** Replaced an earlier answer cache; see step 4 for the design.
- Deferred (D4): `POST /ask` returns 202 with a job id and `GET /ask/{id}` polls; jobs table;
  cancellation; restart recovery (jobs running at a restart are marked failed). Build only if
  the measurements below show a real problem. Pick the thresholds when there is data, for
  example a p95 queue wait or a 429 rate that users would notice.
- [ ] Tests with a `FakeProvider` that blocks: the gate admits N and rejects the rest;
  queue-wait timeout; fairness between users; quota enforcement. Also: while an `/ask` is held
  in the gate, other requests still reach the database (no connection is held across the
  queue wait or the model call; D8).
- [ ] Observability: add `queue_wait` to `timings_ms`; log queue depth; count 429
  rejections and record total request latency, so the decision about the job API is made from
  data.

### Phase 4: Application lifecycle and API hygiene

Already done in Phase 0.5: the engine is built once per process (`get_engine` is cached, so the
per-request `LibraryStore.from_settings` is a thin wrapper over the shared engine), and
migrations are out of the request path (`prepare_database` migrates at startup, or with
`L_SPACE_AUTO_MIGRATE=false` refuses to serve when the schema is out of date). Remaining:

- [x] **Account data first** (`mu/4-1-account-data`): `DELETE /me` and `GET /me/export`.
  - **`GET /me/export`:** `{account, books}` as a download: the account without its id or
    password hash, and every book as `BookOut` plus `raw`, the row as imported (the only place
    `raw` is exposed, and only to its owner).
  - **`DELETE /me`:** body `{"password"}`, 204. The password is required (a stolen token alone
    cannot delete) and wrong guesses go through the login throttle. One conditional `DELETE`
    removes the account and, by `ON DELETE CASCADE`, its books and their child rows, sessions
    and `ask_usage`; the last enabled administrator is refused with `LastAdmin` (409), as
    `set_disabled` does, so `LibraryStore.delete_user` now has that guard for every caller. A
    running import by the same user is a 409 (it holds the import lock). Afterwards the user's
    cached drafts and burst-bucket entry are dropped (`ModelCache.forget_user`,
    `TokenBucket.forget`); the shared plans hold nothing of any library and stay. A question
    already running for the deleted user can still put one draft in the cache after that; its
    key is the deleted id, which is never reused, so nothing can read it and it ages out.
  - Tests: every table checked for a row of the user; other accounts untouched; other logins
    of the account dead; the username reusable with a new id; wrong or missing password; the
    throttle; running import; last administrator at the API and store (a disabled one is not
    the last); cache and bucket. Mutation-checked.
- [x] Pagination on `GET /library/books` (`mu/4-2-books-pagination`): keyset on
  `(title, public_id)` with a maximum page size. The cursor must not carry the internal integer
  id, which is never exposed (D5); the per-user-unique `public_id` is the tiebreaker.
  - **Response:** `{books, next_cursor}` instead of a bare list (a breaking change on this
    branch; `main` has no such route). `limit` defaults to `L_SPACE_BOOKS_PAGE_DEFAULT` (50) and
    may be at most `L_SPACE_BOOKS_PAGE_MAX` (200); more is a 422, as is a limit below 1. One
    extra row is fetched to know whether a next page exists, so a page that is exactly full and
    last has `next_cursor` null.
  - **Cursor** (`api/paging.py`): URL-safe base64 of `[title, public_id]`, so it holds only what
    the caller was already shown; unsigned, because a made-up one can only choose a place in the
    caller's own list. Not valid, wrong shape or over 4096 characters: 400.
  - **Query:** `UserLibrary.books_page(after, limit)`; the base class has a reference
    implementation over `all_books()`, `SqlUserLibrary` overrides it with
    `WHERE title > ? OR (title = ? AND public_id > ?) ORDER BY title, public_id LIMIT n`, both
    columns in code-point order (`COLLATE "C"` on Postgres). The listing order gains the
    `public_id` tiebreaker. No new index: `idx_books_user_title` covers `(user_id, title)` and a
    user has at most `L_SPACE_MAX_UPLOAD_ROWS` books; add `(user_id, title, public_id)` if
    measurements ask for it (D6's stance).
  - Tests: cursor round trip and refusals; pages equal the whole library in order for many page
    sizes; SQL agrees with the reference; code-point order; equal titles; positions past the
    ends or at a removed book; only the caller's books; the cap; the API walk. Mutation-checked.
- [x] Settings (`mu/4-3-settings`): database URL, CORS origins, allowed hosts, signup mode,
  quotas. Secrets only from the environment. Update `.env.example`. No `secret_key` until
  something needs one (cookie sessions); bearer tokens are random and stored hashed.
  - **Already there from earlier phases:** `database_url` (and `db_path`, pool timeout,
    auto-migrate), the ask limits and quota, gate, cache, upload and page limits, session and
    login limits, `trust_x_forwarded_for`.
  - **New:** `L_SPACE_CORS_ORIGINS` and `L_SPACE_ALLOWED_HOSTS`, comma separated, empty by
    default (no cross-origin access; any host). They are wired in `create_app`: `CORSMiddleware`
    only when origins are listed (methods GET/POST/DELETE, headers Authorization and
    Content-Type, exposing `Retry-After` and `Content-Disposition`, no credentials, preflight
    cached 10 min) and `TrustedHostMiddleware` outermost, so a wrong `Host` is a 400 before
    authentication or the body limit. Origins must be `scheme://host[:port]` (no path, trailing
    slash or wildcard); hosts a name or `*.suffix` (no scheme, port or IPv6 literal); anything
    else stops startup with a message saying what to write.
  - `database_url` is now a `SecretStr`, so printing the settings does not show its password.
  - Numeric settings that make no sense (zero or negative timeouts, session lifetimes, upload
    and page sizes) are rejected at startup.
  - **No signup-mode setting:** the plan decided on admin-created accounts only (Phase 1), so a
    setting would have one value. Add it with the first other mode (invite codes).
  - **`.env.example`** lists every setting with its default, grouped by topic; tests check it
    names exactly the fields of `Settings`, that loading it changes nothing, and that the
    commented examples are valid.
  - Tests: parsing and refusal of each list, the secret, the numeric bounds, the example file,
    host matching (ports, wildcard, lookalikes, refused before auth), CORS (preflight, other
    origins, methods, headers, exposed headers, no credentials, a real 429, with hosts).
    Mutation-checked.
- [x] Security headers, trusted-proxy handling, request-id middleware, structured logs. Do not
  log question text or library contents. (The CORS allowlist was done with the settings.)
  (`mu/4-4-http-hygiene`)
  - **Security headers** (`api/hygiene.py`, pure ASGI): `nosniff`, `X-Frame-Options: DENY`,
    `Referrer-Policy: no-referrer`, `Cache-Control: no-store`, and `Content-Security-Policy:
    default-src 'none'; frame-ancestors 'none'`, on every response (outermost middleware, so a
    refused host or a 413 has them too). `/docs` and `/redoc` get no CSP (they load from a CDN
    and run inline script) but the rest. A header a route already set is kept. HSTS only with
    `L_SPACE_HSTS_SECONDS` > 0, because it is wrong over plain HTTP.
  - **Request id:** `X-Request-ID` taken from the request if it is 1 to 64 of `[A-Za-z0-9._-]`,
    else a new uuid hex; on every response (exposed to CORS); in a context variable that a log
    record factory copies onto every record, so any line written during the request has it.
  - **Trusted proxies:** `L_SPACE_TRUSTED_PROXY_HOPS` (default 1, so nothing changes for the
    one-proxy case). The client address is the entry that many places from the end of
    `X-Forwarded-For`; it must parse as an IP address (and is written in one canonical form),
    and a header with fewer entries than hops is not believed; otherwise the peer address is
    used. Before, the last entry was taken whatever it held, so a proxy that passed junk
    through made junk throttle keys.
  - **Structured logs** (`core/logs.py`): `L_SPACE_LOG_FORMAT=text|json`. Text gains the request
    id. JSON is one object per line (`time`, `level`, `logger`, `request_id`, `message`, the
    `fields` of the call, `exception`), applied to uvicorn's own loggers too so the output has
    one format. The per-question line passes its values as fields. `L_SPACE_LOG_LEVEL` is now
    validated.
  - **Library content out of the logs:** the query string is removed from `uvicorn.access`
    records (a page cursor is a title); every engine is made with `hide_parameters=True`, so a
    database error does not print the statement's values (titles, book JSON). Our own log
    calls were audited: the question line holds ids, counts and flags only, and the one
    `warning` that prints an exception is about the model server.
  - **Not done:** an unexpected exception from a library keeps its message in uvicorn's
    traceback; none of our code puts a question or a title in an exception message (checked in
    `ask/` and `api/`), but a library could. No `Content-Length`-less or slow-client limits
    (that is the proxy's job, Phase 5).
  - Tests: headers on every kind of response, docs exemption, HSTS, route headers kept; ids
    kept, replaced, on errors, in log records and reset afterwards; the JSON formatter and
    both formats end to end; configuring twice; the access filter; hidden parameters (and
    that the test fails without them); client address with many hops, junk, short headers and
    IPv6. Mutation-checked.

### Phase 5: Packaging and deployment

Steps, in this order (the first is the risky one and everything else is packaging):

1. [x] **The differential suite on Postgres, on its own.** Add the Postgres driver and the
   dialect pieces (`strpos` substring, upsert, `COLLATE "C"` ordering), verify the Alembic
   revisions run on Postgres, and run the existing store tests against both databases through
   the parametrized fixture, against a throwaway Postgres (a local container or a CI service),
   with no change to `compose.yaml` or the deployment. That is what the pure-Python oracle was
   built for. Include the last-administrator concurrency test (Deferred defects D-2).

   *Done* (`mu/5-1-postgres`). `psycopg[binary]` is an optional extra (`postgres`, also in
   `dev`). `L_SPACE_TEST_POSTGRES_URL` points the tests at a throwaway server: each store gets
   a fresh schema (`options=-csearch_path=...`; the same path key gives the same schema, which
   is how the restart tests reopen a database), all dropped at the end of the session. Without
   the variable the Postgres cases skip. The store fixture, the schema tests and the Alembic
   tests (fresh, idempotent, no drift against the metadata, upgrade from 0004, 0006 downgrade)
   run on SQLite and Postgres; the tests that replay the pre-ownership history stay SQLite-only
   (that rebuild is SQLite's). `L_SPACE_TEST_DATABASE=postgres` runs the whole suite on it:
   1,187 passed, 29 skipped (the SQLite-only cases), against 1,100 passed on SQLite alone.
   Non-SQLite engines now use `pool_timeout` and `pool_pre_ping`.

   Running the suite there found two real bugs, both now fixed and tested
   (`tests/test_store_concurrency.py`, with a sleep after the write so the race is not luck):
   - **D-2.** Two administrators disabling or deleting each other at once both passed the
     "last administrator" check (READ COMMITTED lets two single-statement guards pass). Fixed
     with `SELECT ... FOR UPDATE` on the enabled administrators, in id order, before the
     guarded statement. SQLite skips the lock: its writer is already exclusive, and a read
     before the write fails to upgrade there ("database is locked").
   - **First-question collision.** Two first questions of the day for one user both inserted a
     usage row; the loser's unique violation was reported as an unknown user. The count is now
     one `INSERT ... ON CONFLICT DO UPDATE ... WHERE used < limit RETURNING used`. `RETURNING`,
     not `rowcount`, because Postgres reports -1 for an INSERT.

   Mutation check (`$S/mutate12.py`, 16 mutants): 13 killed outright, `COLLATE "C"` is killed by
   the compile test (the test database's locale is C.UTF-8, so no run can tell the orders
   apart). Two survive and are accepted: the lock's `ORDER BY id` (it only prevents a deadlock
   between two lockers, which no deterministic test produces) and restricting the lock to
   administrators (locking more rows is slower, not wrong).

   Not covered: the server must be UTF-8 (a SQL_ASCII database returns bytes and fails inside
   SQLAlchemy at connect; a startup check is a candidate for step 2), and CI is step 3.
2. [x] Postgres service in `compose.yaml` and the app pointed at it (`L_SPACE_DATABASE_URL`).

   *Done* (`mu/5-2-compose-postgres`). **Deviation:** the service is in an opt-in overlay,
   `compose.postgres.yaml` (`make up-postgres`, or `-f compose.yaml -f compose.postgres.yaml`),
   not in `compose.yaml` itself. Compose interpolates a whole file, so a required
   `POSTGRES_PASSWORD` in the base file would break the SQLite default for everyone; the
   overlay keeps `make up` exactly as it was. The overlay adds a `postgres:16` service (major
   version pinned, UTF-8 forced, named volume `postgres-data`, `pg_isready` healthcheck, **no
   published port**), makes the app wait for it to be healthy, and sets `L_SPACE_DATABASE_URL`
   (the app migrates on start). The password is required (`${POSTGRES_PASSWORD:?...}`, no
   default) and must be letters and digits, because compose cannot URL-encode it into the URL.
   The runtime image already has the driver (it installs `.[dev]`; step 5 must keep the
   `postgres` extra when it splits the image). No data moves between SQLite and Postgres:
   re-import the CSV.

   Tests (`tests/test_deployment_files.py`): the base file is still SQLite; the overlay's URL
   parses through `Settings` to `postgresql+psycopg` at host `db` with the database service's
   own user, password and name; the app waits for health; the image is pinned, UTF-8, persistent
   and unpublished; the password has no default. Nine mutants of the overlay were all killed.

   Not covered: the stack was not started (no Docker daemon here), only `docker compose config`
   on both file sets and a live uvicorn run against Postgres 16 with the same URL shape
   (health, migrate). The UTF-8 startup check suggested in step 1 is not added: a SQL_ASCII
   database fails inside SQLAlchemy before any check of ours could run, and the overlay creates
   the database as UTF-8, so the README says so instead.
3. [x] CI: pytest and ruff on both databases.

   *Done* (`mu/5-3-ci`). `.github/workflows/ci.yml`, on pushes to `main` and `multi-user` and on
   every pull request, with a read-only token and actions pinned to a major version. Jobs:
   `lint` (`ruff check .`) and `test`, a matrix over `sqlite` and `postgres` with
   `fail-fast: false` so one database's failure does not hide the other's. The SQLite job runs
   plain `pytest` (the Postgres cases skip). The Postgres job has a `postgres:16` service
   (UTF-8, waits on `pg_isready`) and runs the **whole** suite with
   `L_SPACE_TEST_DATABASE=postgres`, which includes the Postgres-only concurrency tests. Python
   3.12, as in the Dockerfile; 3.11 (the declared minimum) is not in the matrix. `ruff format`
   is not checked: 42 files predate it and would be rewritten, which is a separate change.

   `tests/test_ci_workflow.py` (7 tests) parses the workflow so that it cannot silently stop
   covering a database: ruff is run, both databases are in the matrix, the Postgres step has the
   URL and the whole-suite switch and points at the service's own credentials, the SQLite step
   sees no Postgres variables, and the permissions and pins hold. Ten mutants: nine killed; the
   one survivor renames the test database consistently in the service and the URL, which is
   equivalent.

   Not covered: the workflow has not run on GitHub (it first runs on this PR), and it was only
   checked by parsing it and by running both of its commands locally (SQLite: 1,114 passed, 116 skipped;
   Postgres whole suite: 1,201 passed, 29 skipped). If the push needs the `workflow` token
   scope, that is a repository setting, not something the code can fix.
4. [x] Reverse proxy with TLS (for example Caddy), or a documented plain-HTTP dev mode;
   `L_SPACE_TRUST_X_FORWARDED_FOR` is turned on here and nowhere else.

   *Done* (`mu/5-4-proxy`). Both: plain `make up` is documented as the HTTP development mode,
   and an opt-in overlay `compose.proxy.yaml` (`make up-proxy`) adds Caddy 2 with
   `deploy/Caddyfile`. Caddy terminates TLS (Let's Encrypt for a real `L_SPACE_DOMAIN`, its own
   CA for `localhost`), keeps its certificates in a volume, and sets `X-Forwarded-For` to the one
   address it saw (`header_up`, a replacement, so a forged header from the client is gone). The
   overlay un-publishes the app's port (`ports: !reset []`), so Caddy is the only client, and
   only there sets `L_SPACE_TRUST_X_FORWARDED_FOR=true` with one hop; `L_SPACE_ALLOWED_HOSTS` is
   the domain; HSTS stays off until the owner sets `L_SPACE_HSTS_SECONDS`, because it cannot be
   undone for the length of the max-age. The proxy's response timeout is five minutes, above the
   gate's wait plus an answer. An overlay again (see step 2) so `make up` is unchanged; the three
   files combine.

   Tests (5 more in `tests/test_deployment_files.py`): the app is unpublished and trusts one
   forwarded hop, trust is set in no other compose file and `.env.example` keeps it false, Caddy
   is pinned and keeps its certificates, the Caddyfile replaces the header and proxies to
   `app:8000`, and the proxy timeout exceeds twice the gate wait. `docker compose config`
   accepts the overlay alone and combined with Postgres. A live uvicorn run with the overlay's
   settings: the allowed host is answered, another `Host` is a 400.

   Not covered: Caddy was not run (no Docker daemon, no Caddy binary here), so the Caddyfile
   syntax, certificate issuance and the HTTP-to-HTTPS redirect are untested; the app's own port
   is not published but its network is shared with Ollama and Postgres. Health checks of the
   proxy come with step 5.
5. [x] Split the Dockerfile into a dev/test image and a runtime image (the runtime image
   currently installs `.[dev]` and copies `tests/` and `evals/`); run as non-root; add a
   healthcheck; pin the Ollama image tag; one worker (Phase 3 step 3).

   *Done* (`mu/5-5-dockerfile`). One multi-stage `Dockerfile`: `base`, `dev` (`.[dev]`, tests,
   evals, sample) and `runtime`, last so compose builds it (`target: runtime`). Runtime: `.[postgres]`
   only, user `lspace` (uid 10001), `--workers 1`, a `HEALTHCHECK`, no tests, evals or sample.
   - **Healthcheck** is `python -m l_space.healthcheck` (new `healthcheck.py`; the slim image has
     no curl). It sends a `Host` the app accepts: with `L_SPACE_ALLOWED_HOSTS` set (the proxy
     overlay) a request to `127.0.0.1` is a 400, so the first allowed host is used (`*.x.y` becomes
     `health.x.y`). Caddy now waits for the app to be healthy.
   - **Dependencies pinned**: `constraints.txt` (41 exact versions, from a clean Python 3.12
     environment; `make lock` rewrites it), used by both images and by CI, so CI tests what
     ships. This is the follow-up to the OpenTelemetry break in PR #38; `opentelemetry-api<1.46`
     stays in `pyproject.toml` and a test checks the pin honours it. Upstream breaks now reach us
     only when someone regenerates the lock.
   - **Ollama** pinned to `0.40.16` (the version in use). `.dockerignore` keeps local databases
     and `.env` out of the build context.
   - **Deviation: the data folder is a named volume** (`l-space-data`), not the `./data` bind
     mount. A non-root user cannot write to a folder owned by the host user, and step 7 wanted a
     named volume anyway. Existing users copy their database across once (README has the
     command). The runtime image has no sample library, so `make demo` runs on the host and in
     Docker an import is piped in or uploaded.

   Tests (`tests/test_images.py`, `tests/test_healthcheck.py`): stage order and the compose
   target, no dev tools, tests or evals in runtime, non-root with a writable data folder, a
   healthcheck and one worker, every install uses the constraints, every dependency in
   `pyproject.toml` is pinned exactly and the otel pin honours the cap, Ollama pinned, named
   volume, `.dockerignore`; and the healthcheck's Host choice, exit codes and failure modes against
   a stand-in server. 21 mutants of these files; all killed except one equivalent (a
   non-2xx answer already raises in `urlopen`, so the explicit status test is redundant).

   Checked by hand because there is no Docker daemon here: a plain `pip install -c
   constraints.txt ".[postgres]"` into an empty environment (no pytest or ruff), run as the
   unprivileged `nobody` user from a directory without `src/`: the app migrated a fresh database
   in a directory only that user could write, the healthcheck exited 0 with the right `Host` and
   1 with the wrong one; the suite passes with the constraints installed on Python 3.12
   (1,119 passed). **Not covered:** the image itself was never built or run, so the Dockerfile's
   syntax, the `useradd`/`chown` layer, the volume's first-use ownership and the container
   healthcheck status are untested; run `make up` once. Compose still shares one network, and
   Ollama's port is still published (step 6).
6. [x] Do not publish Ollama's port 11434 to the host.

   *Done* (`mu/5-6-ollama-port`). `compose.yaml` no longer has `ports` on `ollama`; only the app
   reaches it, by name on the compose network. **Deviation (small):** host-side development
   (`make eval`, `l-space ask` outside Docker) did use that port, so an opt-in
   `compose.ollama-host.yaml` publishes it on `127.0.0.1` only (not reachable from other machines)
   with a comment not to use it on a server. Without it the host cannot reach the model; with the
   proxy or Postgres overlays nothing changes.

   Tests (4 more in `tests/test_images.py`, over every `compose*.yaml`): the base file publishes
   no Ollama port; the only Ollama mapping anywhere is `127.0.0.1:11434:11434`; no file
   publishes the database; the app is published by the base file alone and cleared by the proxy
   overlay. 6 mutants (a published port, all interfaces, `0.0.0.0`, a published db, a restored
   app port) killed. `docker compose config` shows no published Ollama port for the base file
   and the loopback binding for the overlay.

   Not covered: nothing was started (no Docker daemon), so "unreachable from the LAN" is read
   from the resolved config, not probed. Ollama still shares the compose network with the app
   (and Postgres): anything that gets code execution in the app can reach it.
7. [x] Backup instructions for the database volume: SQLite's online backup (`VACUUM INTO` or
   the backup API) rather than a plain file copy, on a named Docker volume, not a bind mount;
   `pg_dump` for Postgres.

   *Done* (`mu/5-7-backup`). README section "Backups": commands for both databases, in Docker
   and locally, each with a restore. **Addition:** `l-space backup NEW_FILE`
   (`library/backup.py`) for SQLite, because the slim runtime image has no `sqlite3` binary, and
   because the safety properties are worth testing rather than describing: `VACUUM INTO` through
   SQLite (a consistent snapshot, read lock only); never overwrites; written to `*.partial`,
   integrity-checked, `chmod 600` (it holds password and token hashes), then renamed, so a file
   at the final name is always a good backup; it does not migrate or create a database; on
   Postgres it refuses and points at `pg_dump`. It reports accounts, books and the schema
   revision copied. In Docker the snapshot is made in the container's `/tmp` and copied out with
   streamed out with `exec cat` (not `docker compose cp`, which fails with the Windows `docker.exe` from WSL), not written into the volume it protects.

   Tests (`tests/test_backup.py`, 12): a private, complete copy and its report; the copy opens
   as a database and re-imports; an uncommitted writer neither blocks nor leaks into the copy;
   no overwrite; missing folder, leftover partial, missing or in-memory source (nothing created);
   Postgres refused; a failed snapshot, a non-database and a failed integrity check leave nothing
   behind; and the result is a rebuilt snapshot, not a byte copy. 11 mutants of `backup.py`, all
   killed (one, "a plain file copy", needed the last test).

   Checked by hand on Postgres 16 (not in the suite): `pg_dump -Fc`, `pg_restore` into an empty
   database and `--clean --if-exists` over one that is already loaded; both ended with 12 books
   at revision 0006 and the app's CLI reading them. **Not covered:** the Docker command
   sequences (`compose exec`, `cp`, `run -v`) were not run, since there is no daemon here: file
   ownership of the copied-out backup and the `run -v` restore are as designed, not observed.
   No scheduling is provided and none is tested; the README leaves frequency to the operator.
   This completes Phase 5.

### Gate: local edits versus import (before any per-book edit API)

Today every column on a book comes from the CSV, so rewriting a changed row loses nothing.
D7's upsert rewrites the whole row (`data` and the derived columns) from the import. The moment
anything on a book can be edited locally (`my_rating`, `finished`, a note, a correction to a
recommendation), the next import would silently overwrite it. **No per-book edit route, and no
feature that writes to a book outside an import, until import is changed** so it never
overwrites locally edited columns: keep the user's values in their own storage (for example an
overlay table keyed by user, book and field, applied when reading) and have import write only
the imported columns. This also settles what "unchanged" means once overlays exist. Decide the
design when the first editable field is proposed; this item blocks that work.

### Phase 6: Frontend (out of scope here)

Notes for whoever builds it: the OpenAPI schema is the contract; auth is bearer-token
(D3; add cookie transport if a same-origin UI wants HttpOnly cookies); CORS (phase 4); expect `/ask` latency of many seconds and design for a pending state.

---

## Deferred defects

Known limits that were accepted on purpose, each with when it needs fixing. Nothing here is a
surprise; they are listed so they are not rediscovered.

- **D-1. The login throttle's lock is untested.** Python's GIL hides the race a missing lock in
  `api/throttle.py` would allow, so no test fails without it. Documented, not asserted. Fix if
  the throttle ever moves to a table or another process model.
- **D-2. Last-administrator race on Postgres.** *Fixed in Phase 5 step 1.* `set_disabled` and
  `delete_user` lock the enabled administrator rows (`FOR UPDATE`, id order) on Postgres before
  the guarded statement; `tests/test_store_concurrency.py` fails without the lock.
- **D-3. Upload CPU is unbounded inside the limits.** The 20 MB, 20,000-row and 1 MB-field
  limits protect disk and memory, not CPU: a file at the limits is still fully parsed in a
  worker thread. Fix only if the Phase 3 metrics show it matters (a parse timeout, or a
  smaller row cap).
- **D-4. The `Content-Length` early refusal is untested on its own.** `BodyLimitMiddleware`
  refuses a declared size over the limit before reading, but the byte counter gives the same
  response, so no test can tell them apart. The early refusal only saves reading the body.
- **D-5. In-memory state is per process.** The login throttle, the import lock, and (Phase 3)
  the gate, the model-output cache, the rate-limit buckets and the metrics live in one process's memory. With two workers each would enforce its own limits, so since Phase 3
  step 3 the app refuses to start with more than one worker (but see D-8); a shared store (a
  table or advisory locks) lifts that in the Postgres phase.
- **D-6. Empty libraries and the CLI.** `UserLibrary.import_books([])` still empties a
  library by design (the guard is in `ingestion/service.py`, above the store). Anything new
  that calls the store directly must go through the service.
- **D-7. An abandoned question still runs.** The routes are synchronous, so a client that
  disconnects is not noticed: its question keeps its place in the queue, then calls the model,
  and until it ends the same user is told they already have one running. A slot has no overall
  time limit either, only the read timeout per model call (two router attempts and the writer,
  so up to about three times `L_SPACE_OLLAMA_TIMEOUT`). Fix if step 6's numbers show slots
  wasted this way (disconnect detection needs an async route, or the job API).
- **D-8. `--workers` on the command line is not detected.** The one-worker check reads the
  environment; `uvicorn --workers 2` or `gunicorn -w 2` start two workers that cannot tell.
  The Dockerfile pins 1. A lock held by the running process (a file lock, or a database
  advisory lock in the Postgres phase) would close this.

---

## 6. Security checklist (cross-cutting)

- [x] Tenant isolation proven by tests, not by convention (phase 1).
- [x] No object is addressed by a guessable id without an ownership check (D5).
- [x] Auth required on every route except an explicit public allowlist, enforced by a test.
- [x] Upload limits: size, row count, field size, encoding; no server paths in errors.
- [x] Rate limits and quotas on login and on `/ask`.
- [x] Passwords: argon2, throttled login, hashed and revocable session tokens; CSRF
  protection only if cookie transport is added later.
- [x] CORS allowlist; secrets from the environment only; no secrets in the image. (Phase 7
  step 2: `tests/test_deployment_settings.py` and `tests/test_http_hygiene.py` for CORS, which
  defaults to none and rejects wildcards; `tests/test_data_hygiene.py` fails if the Dockerfile,
  a compose file or `.env.example` holds a literal secret.)
- [x] Logs contain no question text, titles or other library content. (Phase 4 item 4: the
  question line, the access log's query strings and database error parameters; the remaining
  gap is an unexpected library exception's own message in a traceback.)
- [x] Prompt injection: imported titles and blurbs reach the writer prompt. With correct
  scoping the blast radius is the user's own data, and the grounding check stays in place.
  Re-verified in Phase 7 step 2 by `tests/test_prompt_injection.py`, a hostile-title corpus
  that fails (mutation-checked) when the grounding check, the library scoping or the cache's
  user key is removed. Not covered: the planner prompt holds no library text today (asserted),
  so a future change that adds some needs its own corpus entry.
- [x] LLM cost control: queue bounds, quotas, model-output cache.
- [x] Account deletion removes all of a user's rows. (`tests/test_api_account.py` counts every
  table before and after; `tests/test_data_hygiene.py` fails when a new table lacks a cascade
  path to `users`.)
- [x] Ollama is not reachable from outside the compose network (Phase 5 step 6; the optional
  `compose.ollama-host.yaml` is loopback-only).

---

## 7. Testing strategy

- Keep the pure-Python `queries.py` as the oracle; every pushed-down operation gets a
  differential test (the pattern in `tests/test_store_filters.py`), parametrized over store
  implementations once there is more than one.
- Isolation tests (phase 1) and the route-enumeration auth test (phase 2).
- Concurrency tests for the gate with a blocking fake provider (phase 3).
- Migration tests: a v2 single-user database upgrades through the Alembic revisions with all
  books owned by the default user, ids and `data` blobs intact; Alembic's head matches the
  SQLAlchemy metadata (no drift).
- Evals: `evals/run.py` and `tests/test_evals.py` assume one library; give them a test user.

---

## 8. Migrating an existing single-user install

- Back up the database file first.
- `l-space migrate` upgrades the schema (revision `0002` adds `users` and book ownership),
  creates the owner account automatically (`owner`, or `--owner NAME` /
  `L_SPACE_DEFAULT_OWNER`; admin, no password until Phase 2), and assigns all existing books to
  it. No re-import is needed because `books.data` remains the source of truth and the derived
  columns are rebuilt from it.
- The migration is one-way (decided in Phase 1) and the README says to back up first.

---

## 9. Risks and open questions

- **The model is the capacity limit.** On CPU at about 18 s per question, a few active users
  already queue. Mitigations: gate, cache, smaller router model, honest 429s. No amount of
  code changes the hardware ceiling.
- **Positioning** versus "local first" (section 1).
- **SQLite write contention.** Imports serialize; with WAL and short imports this is likely
  fine for a small user base, and it is the main reason to move to Postgres.
- **User-supplied CSV is untrusted input.** Parser hardening is part of phase 2, not an
  afterthought.
- **Branch drift.** Merge `main` into `multi-user` often.
- **Recommendations (planned feature)** will need per-user signals and per-user caches.
  Using *other* users' libraries (ownership co-occurrence on ASIN, see D2) needs opt-in
  consent and minimum aggregation thresholds. It must also assume the ASIN is user-supplied:
  fake libraries could be submitted to skew results, so require minimum support before an
  ASIN counts.
- **Sharing libraries** would change D2; decide before building features that assume
  `user_id` is the only owner.

---

## 10. Definition of done for the experiment

- [x] Two accounts can register (under the chosen signup policy), import, and ask questions
  without ever seeing each other's data. (`tests/test_api_isolation.py`, the differential
  tests, and the prompt-injection cache cases.)
- [x] Every protected route requires authentication; enforced by a test.
- [x] `/ask` cannot be used to exhaust the server: bounded queue, per-user limits, honest
  errors. (`tests/test_llm_gate.py`, `tests/test_api_ask_gate.py`, `tests/test_api_ratelimit.py`.)
- [x] A single-user database migrates to multi-user without data loss.
- [x] The test suite, including isolation and differential tests, is green (SQLite and
  Postgres; CI runs both).
- [ ] README and deployment docs describe the multi-user mode. Deployment docs do; the README
  rewrite is Phase 7 step 4.

## Suggested order and rough size

1. Phase 0 decisions (small).
2. Phase 0.5 SQLAlchemy Core and Alembic port (medium; behaviour-preserving, guarded by the
   existing tests, and it makes later phases cheaper).
3. Phase 1 tenancy and scoped store (large; the foundation, and the part most reusable if the
   experiment is abandoned, since it also removes the whole-library loads).
4. Phase 2 auth and upload (medium).
5. Phase 3 model gate (medium; this is where the design risk is).
6. Phase 4 lifecycle and hygiene (medium).
7. Phase 5 Postgres and deployment (smaller now that the store is dialect-aware; optional for
   a first demo).
