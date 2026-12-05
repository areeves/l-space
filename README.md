# l-space

A local-first audiobook library explorer and recommendation assistant. Use AI with your personal book library.

> Named after L-space, the Discworld idea that all libraries are connected through the
> books they hold. This is an unofficial fan project and is not affiliated with or endorsed
> by Terry Pratchett's estate or publishers.

## Status

Working today: import of the Audible Library Extractor (ALE) CSV export, normalization,
SQL storage (SQLite today), exact library queries, a FastAPI service, and **natural-language questions**
answered by a local Ollama model (phase 2, below). Recommendations are next.

## Design principles

- **Local first, free only.** Runs on your machine; the language model is served locally by
  [Ollama](https://ollama.com). No paid services or API keys.
- **Don't make an LLM do exact database work.** Counts, filters and series status are plain
  code over SQL (`library/store_sql.py`, with `library/queries.py` as the reference). The model is reserved for fuzzy natural-language
  interpretation and for explaining results.
- **Answers must be grounded.** The model's wording is checked against the rows that were
  actually returned; if it mentions a title, name or number that isn't in them, it is
  discarded and replaced with plain text. Questions the data can't answer get an honest
  "I can't answer that" instead of a guess.
- **Inspectable recommendations (planned).** Recommendations will show the signals behind
  them (shared narrator, series, length, your rating) and let you correct them.
- **Originals preserved.** Every imported row is stored verbatim next to the cleaned fields.
- **Your data stays yours.** Real libraries go in `data/private/` (git-ignored). The repo
  ships only a small synthetic sample.

## Quick start

```bash
# Local Python
make install
make demo            # imports data/sample/library.csv and runs two exact queries
pytest

# The store tests also run on Postgres when you point them at a throwaway server
# (each store gets its own schema, dropped afterwards; use a database you can lose):
L_SPACE_TEST_POSTGRES_URL=postgresql+psycopg://postgres@127.0.0.1:5432/lspace_test pytest
# ...and L_SPACE_TEST_DATABASE=postgres runs the whole suite on it, not just the store tests.
# Without the URL the Postgres cases are skipped. `pip install '.[postgres]'` adds the driver.
# CI (.github/workflows/ci.yml) does exactly this: ruff, then the suite on SQLite and the whole
# suite on a Postgres 16 service, as separate jobs.

# API (http://localhost:8000/docs)
uvicorn l_space.main:app --reload

# Docker (app + Ollama, SQLite in the l-space-data volume)
make up
make pull-model      # one-time model download

# Docker on Postgres: an opt-in overlay adds a Postgres 16 service and points the app at it
export POSTGRES_PASSWORD=$(openssl rand -hex 24)   # letters and digits: it goes into a URL
make up-postgres
```

`compose.postgres.yaml` keeps the database off the host's network (no published port; only the
app reaches it), stores it in the named volume `postgres-data`, makes the app wait for the
database's healthcheck, and sets `L_SPACE_DATABASE_URL` for the app. The schema is migrated on
start, as on SQLite. The database must be UTF-8 (the service is created that way; a SQL_ASCII
database fails at connect). Moving an existing SQLite library across is not automatic: import
the CSV again into the new database. Switching back to plain `make up` uses SQLite again; the
two databases are separate.

**The images.** `docker compose` builds the `runtime` image: the app and the Postgres driver,
run as a non-root user (`lspace`, uid 10001) with one worker, a healthcheck on `/health`, and no
tests, evals, sample data or dev tools. `docker build --target dev -t l-space-dev .` builds the
other one, with all of those, for `docker run --rm l-space-dev pytest`. Both install the exact
dependency versions in `constraints.txt` (CI does too), so a rebuild is the same software;
`make lock` rewrites the file (Python 3.12, a clean environment) when `pyproject.toml`
changes, and pulling in newer versions is a deliberate commit. Ollama is pinned to the version
in `compose.yaml`.

**Moving to the volume.** Because the app is no longer root, SQLite now lives in the named
volume `l-space-data` instead of the `./data` folder (a folder owned by you is not writable by
it). To keep an existing library, copy it across once, before the first `make up`:

```bash
docker compose run --rm --no-deps -T app sh -c 'cat > /app/data/l-space.db' < data/l-space.db
```

(The file goes in on standard input rather than as a mounted folder, so it also works where Docker
runs on another side of a boundary from your shell, such as the Windows `docker.exe` from WSL.)

**HTTPS.** `make up` serves plain HTTP on port 8000: the development mode, for your own machine.
For anything reachable by others, `make up-proxy` (`compose.proxy.yaml`) puts Caddy in front:

```bash
L_SPACE_DOMAIN=books.example.com make up-proxy     # DNS must point here; ports 80 and 443 open
```

Caddy gets and renews a Let's Encrypt certificate itself and redirects HTTP to HTTPS (without
`L_SPACE_DOMAIN` it serves `https://localhost` with a certificate from its own CA, which browsers
warn about). The app's port is no longer published, so Caddy is the only way in; that is what
makes it safe for the overlay to set `L_SPACE_TRUST_X_FORWARDED_FOR=true` (it is on nowhere
else), because Caddy replaces the header with the one address it saw. The app only answers to
`L_SPACE_DOMAIN` (`L_SPACE_ALLOWED_HOSTS`). Once HTTPS works, also set `L_SPACE_HSTS_SECONDS`
(for example `31536000`; browsers then refuse plain HTTP for that long). Combine with Postgres by
listing both overlays: `docker compose -f compose.yaml -f compose.postgres.yaml -f
compose.proxy.yaml up --build`. The proxy waits up to five minutes for a model answer, longer
than the app's own gate.

### Your own library

l-space reads the CSV export of the
Audible Library Extractor browser extension (ALE). That is ALE's own
schema, not Goodreads'; the file only contains a "Search In Goodreads" link column.

```bash
l-space import data/private/my-library.csv
l-space series-gaps
```

Importing is an upsert: books are matched by their Audible ID, so re-importing a fresh export
updates changed books in place, leaves identical ones untouched, adds new ones and removes books
that are no longer in the file. The command prints how many of each.

The file is read and checked completely before anything changes, so a bad file never leaves a
half-imported library. A file that is not UTF-8 text, is not an ALE export (no `ASIN` and title
columns) or has a field over 1 MB is refused. So is a file with no books, because that would
empty your library and is far more likely a wrong or truncated file; `--allow-empty` overrides
it on purpose. `--user NAME` imports into another account (the default is the first one).

Things the importer deals with, all covered by tests: lengths like `16h 54m `, progress as
`Finished` or `10h 48m left`, books in several series at once, unnumbered umbrella series
(`The Cosmere (book )`), decimal and omnibus positions (`book 22.5`, `book 1-7`), role
suffixes in credits (`Jane Doe - translator`), podcasts mixed in with books, and rows with no
store metadata. Ratings in the export are mostly Audible's community average; `My Rating` is
usually sparse, so recommendations can't lean on it alone.

### Accounts and login

```bash
l-space set-password owner          # the migrated owner has no password until you set one
l-space create-user alice [--admin] # asks for a password (12 or more characters)
```

Passwords are prompted for, never passed as arguments, and stored as argon2id hashes. Every
route except `/health`, `/auth/token` and the docs needs a bearer token:

```bash
curl -d username=alice -d password=... http://localhost:8000/auth/token   # form-encoded
curl -H "Authorization: Bearer <access_token>" http://localhost:8000/library/books
```

In Swagger UI (`/docs`) the Authorize button does the same. A token lasts 30 days, or 7 days
without use (`L_SPACE_SESSION_LIFETIME_DAYS`, `L_SPACE_SESSION_IDLE_DAYS`); the server keeps
only a hash of it. `POST /auth/logout` ends one login. Failed logins are limited: 5 per
username and 20 per client address in 15 minutes, after which `/auth/token` answers 429 with a
`Retry-After` (even for the right password). The counts live in the process's memory
(`L_SPACE_LOGIN_MAX_FAILURES_PER_USER`, `..._PER_ADDRESS`, `L_SPACE_LOGIN_WINDOW_SECONDS`).
Behind a reverse proxy that sets `X-Forwarded-For`, set `L_SPACE_TRUST_X_FORWARDED_FOR=true` so
the limit sees real client addresses (with more than one proxy in front, say how many in
`L_SPACE_TRUSTED_PROXY_HOPS`; the address is taken that many entries from the end, and a value
that is not an IP address, or a header shorter than the chain, is not believed); otherwise
leave it off. Set `L_SPACE_DOCS_ENABLED=false` to
turn off `/docs`, `/redoc` and `/openapi.json` outside development, and
`L_SPACE_SWAGGER_PERSIST_AUTHORIZATION=true` to have Swagger UI remember your token.

**Who may reach the API.** By default any host name and no other website may call it. For a
deployment, set `L_SPACE_ALLOWED_HOSTS` (comma separated, `*.example.com` allowed): a request
with any other `Host` header is a 400 before anything else looks at it. To let a web page served
from another origin call the API, list it in `L_SPACE_CORS_ORIGINS` (`https://app.example`,
`http://localhost:5173`; no path, trailing slash or `*`). Only `GET`, `POST` and `DELETE` with the
`Authorization` and `Content-Type` headers are allowed, scripts can read `Retry-After` and
`Content-Disposition`, and credentials are never allowed because logins use a header token, not
a cookie. Bad values stop the server from starting. A database URL with a password
(`L_SPACE_DATABASE_URL`) is never shown when settings are printed. `.env.example` lists every
setting with its default, and a test keeps it in step with the code.

**Headers, ids and logs.** Every response, including errors and refused hosts, carries
`X-Content-Type-Options: nosniff`, `X-Frame-Options: DENY`, `Referrer-Policy: no-referrer`,
`Cache-Control: no-store` (a route may set its own) and a Content-Security-Policy that allows
nothing (not on `/docs` and `/redoc`, which need a CDN and inline script). Set
`L_SPACE_HSTS_SECONDS` to add `Strict-Transport-Security`, once the site is served over HTTPS.
Every response also has an `X-Request-ID`: yours if you send a short plain one (letters, digits,
`.`, `_`, `-`, up to 64), otherwise a new one; log lines written while handling the request
carry it. `L_SPACE_LOG_FORMAT=json` writes one JSON object per line (time, level, logger,
request id, message, and for the per-question line its fields), for log collectors, uvicorn's own
lines included. The logs hold no question text, titles or other library content: the access log
has no query strings (a page cursor is a title), and database errors do not show statement
parameters.

Administrators (the migrated owner is one) manage accounts over the API; there is no open signup:

```bash
curl -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -d '{"username": "alice", "password": "a long passphrase", "is_admin": false}' \
  http://localhost:8000/admin/users
curl -X POST -H "Authorization: Bearer $TOKEN" http://localhost:8000/admin/users/alice/disable
```

Disabling an account ends all its sessions at once and keeps its books; enabling it allows a new
login, and the old tokens stay dead. The only enabled administrator cannot be disabled.
`POST /me/password` changes your own password (it needs the current one, counts wrong guesses
against the login limits, and ends your other logins).

`GET /me/export` downloads everything held about you as JSON: the account (never the password
hash) and every book with the source row exactly as imported. `DELETE /me` with
`{"password": "..."}` permanently deletes your account, books, logins and question counts, and
forgets your cached drafts; it counts wrong passwords against the login limits and cannot be
undone. The only enabled administrator cannot delete themselves, and nobody can while their own
import is running (both 409).

### The API

Every route acts on the caller's own library. Books are addressed by an opaque `public_id`,
never by a database id or an Audible ID:

| Route | |
| --- | --- |
| `POST /auth/token`, `POST /auth/logout`, `GET /me`, `POST /me/password` | log in (form), log out, who am I, change my password |
| `GET /me/export`, `DELETE /me` | download all my data; delete my account (needs my password) |
| `POST /admin/users`, `POST /admin/users/{username}/disable`, `.../enable`, `GET /admin/metrics` | administrators only |
| `GET /library/books?limit=&cursor=` | one page of the caller's books by title: `{books, next_cursor}` (`BookOut`: no database `id`, no `raw` row; `GET /me/export` has the raw rows) |
| `GET /library/books/{public_id}` | one book; another account's id and an unknown id give the same 404 |
| `POST /library/import` | upload an ALE CSV (multipart field `file`); upsert import; returns added / updated / unchanged / removed / total |
| `GET /library/narrators`, `GET /library/series-gaps` | aggregates over the caller's books |
| `POST /ask` | a natural-language question, answered from the caller's books |

The import route takes an uploaded file and never a path on the server. A body over 20 MB
(`L_SPACE_MAX_UPLOAD_BYTES`, counted as it arrives) is a 413, a file over 20,000 rows
(`L_SPACE_MAX_UPLOAD_ROWS`) or one that is not a usable export is a 400 that leaves your library
as it was (the message never echoes a path or file contents), and a second import by the same
user while one runs is a 409. In Swagger UI the import route shows a file picker.

**Paging.** `GET /library/books` returns `{"books": [...], "next_cursor": "..."}`: 50 books by
default (`L_SPACE_BOOKS_PAGE_DEFAULT`), at most 200 per request (`L_SPACE_BOOKS_PAGE_MAX`; asking
for more is a 422). Pass `next_cursor` back as `cursor` for the next page; it is null on the last.
Books are ordered by title (code-point order), then by their public id, and the cursor is that
position, so pages neither skip nor repeat books unless you re-import in between, and a page
costs the same however far in it is. A cursor is opaque: one the API did not issue is a 400.

### Checking a deployment

`make smoke` (`scripts/smoke.sh`) builds the real stack under its own compose project (so it
never touches your volumes), waits for the healthcheck, creates an account in the container,
and then uses it from the outside with curl: login, import, paging, the security headers, a
clean 503 from `/ask` with no model, a non-root container, Ollama's port closed, a restart,
and a backup and restore round trip; then it tears everything down and exits non-zero if any
check failed. `make smoke MODE=postgres` and `MODE=proxy` run the same checks through the
Postgres and Caddy overlays; `WITH_MODEL=1 make smoke` also pulls the model and asks a real
question (slow). Port 8000 must be free (stop your own stack first).

### Backups

The database holds every account, password hash and library, so back it up and **practise a
restore**. Do not copy a SQLite file while the app runs (the copy can be torn mid-write), and
do not back up by copying the volume's directory. The backup is a file with password and session
hashes in it: keep it private (`chmod 600`) and off shared storage.

**SQLite.** `l-space backup NEW_FILE` writes a consistent snapshot through SQLite (`VACUUM
INTO`), safe while the app runs (it takes only a read lock, so an import in progress is not
included until it commits). It never overwrites a file, writes under a temporary name, checks the
copy with SQLite's integrity check, makes it readable by its owner only, and only then gives it
its final name; it neither migrates nor creates anything. Locally:

```bash
l-space backup backups/l-space-$(date +%F).db
```

In Docker the database is in the `l-space-data` volume, so snapshot inside the container (not
into the volume, which is the thing being protected) and stream the file out:

```bash
docker compose exec -T app l-space backup /tmp/backup.db
docker compose exec -T app cat /tmp/backup.db > "l-space-$(date +%F).db"
docker compose exec -T app rm /tmp/backup.db
```

(`docker compose cp` works on a plain Linux or macOS install, but fails with the Windows
`docker.exe` run from WSL, which reads `/tmp/...` as `C:\tmp\...`; streaming works everywhere.)

To restore: stop the app, put the file in place as the app's user, start it. The app checks the
schema on start (migrating an older backup forward):

```bash
docker compose stop app
docker compose run --rm --no-deps -T app sh -c 'cat > /app/data/l-space.db' < l-space-2026-12-04.db
docker compose start app
```

**Postgres.** `l-space backup` refuses and points here; use `pg_dump` in the database
container (add `export COMPOSE_PATH_SEPARATOR=: COMPOSE_FILE=compose.yaml:compose.postgres.yaml` first, so compose sees
the `db` service):

```bash
docker compose exec -T db pg_dump -U l_space -Fc l_space > "l-space-$(date +%F).dump"
```

To restore, stop the app, load the dump over the database (`--clean --if-exists` drops what is
there first), start the app:

```bash
docker compose stop app
docker compose exec -T db pg_restore -U l_space --no-owner --clean --if-exists -d l_space \
    < l-space-2026-12-04.dump
docker compose start app
```

Nothing else needs a backup: the model volume is re-downloadable (`make pull-model`) and the
caches and rate-limit counters live in memory. How often is up to you; a cron job running the
commands above is enough. A backup you have never restored is a hope, not a backup.

## Asking questions

Needs the Ollama model (`make up` and `make pull-model`, or a local Ollama on port 11434).
In Docker, Ollama's port is **not published**: only the app, on the compose network, can reach
it (Ollama has no authentication). To run `make eval` or `l-space ask` from the host against the
containerised model, add the loopback overlay, which publishes it on `127.0.0.1` only:

```bash
docker compose -f compose.yaml -f compose.ollama-host.yaml up
```

```bash
l-space ask "Which narrators do I listen to the most?"
l-space ask "Which books run longer than 15 hours?" --show-plan
curl -s localhost:8000/ask -H 'content-type: application/json' \
  -d '{"question": "Do I have gaps in any of my series?"}'
```

Inside Docker, run the same commands with `docker compose exec app l-space ...`. The database
lives in the `l-space-data` volume, not on the host, and the container's copy of the app has no
sample library or eval files; import a CSV by piping it in
(`docker compose exec -T app l-space import /dev/stdin < library.csv`) or through the API.

How a question is answered:

1. **Route.** The model turns the question into a `QueryPlan` (`ask/plan.py`): one operation
   (`list_books`, `count_books`, `narrator_counts`, `author_counts`, `series_gaps`,
   `in_progress`, or `unsupported`) plus optional filters (author, narrator, series, category,
   length, your rating) and a sort. Ollama constrains decoding to that JSON schema, and an
   invalid plan is retried once before the question is declined. A plan that picks a real
   operation but also explains why it can't answer is treated as `unsupported`.
2. **Execute.** Plain code runs the plan over the library, so counts and filters are exact.
3. **Phrase.** The model writes a short answer from the returned rows only. If nothing
   matched, or the question was unsupported, no model-written text is used at all.
4. **Check.** `ask/grounding.py` rejects wording that mentions a name, title, or number that
   isn't in the rows (or the question) and falls back to deterministic text. The check is a
   conservative heuristic, not a proof.

Routing is a short call where a mistake ruins the answer, while writing is the slow one, so
they can use different models: set `L_SPACE_OLLAMA_ROUTER_MODEL` (for example `qwen2.5:7b`)
to route with a larger model and keep a small one writing. Both stay loaded in Ollama.
In the evals a 3B router (`llama3.2`) misrouted about one answerable question in five, while a
7B router (`qwen2.5:7b`) got every answerable question right on both question sets, for
roughly 4 s more per question and about 5 GB more RAM (details in `evals/README.md`).
`make pull-model` pulls the router model too when that variable is set.

The server loads the models in the background at startup (`L_SPACE_WARM_MODEL`) and asks Ollama
to keep them loaded for 30 minutes (`L_SPACE_OLLAMA_KEEP_ALIVE`), so the first question is not
the slow one. Waiting for the connection is limited to 5 s (`L_SPACE_OLLAMA_CONNECT_TIMEOUT`)
and the model may stay silent for 120 s (`L_SPACE_OLLAMA_TIMEOUT`). A refused connection is
a 503 and a model that takes too long is a 504 on `POST /ask`.

The model is shared by every account, so a question on `POST /ask` that needs it passes through
a gate. One question uses the model at a time (`L_SPACE_LLM_PARALLELISM`) and up to 3 more wait
their turn, first come, first served (`L_SPACE_LLM_QUEUE_DEPTH`), each for at most 60 s
(`L_SPACE_LLM_MAX_WAIT_SECONDS`). A 429 from the gate means the queue is full, the wait ran too
long, or you already have a question in progress; its detail says which, and `Retry-After`
estimates when to try again from recent run times. Raise the parallelism only as far as Ollama
really runs requests side by side (`OLLAMA_NUM_PARALLEL`). Parallelism plus queue depth may be
at most 32, because each of those questions occupies one of the server's 40 request threads.
`l-space ask` is not gated.

Model output is reused instead of generated again. The database queries are not cached:
they run on every question, so a change to your books shows without anything being cleared.

- **Plans** (step 1) are filed by router model and question, ignoring letter case and spacing. The
  router never sees a library, so a question one account has asked is already routed for all.
  A faster reply can therefore hint that someone has asked those words before.
- **Drafts** (step 3) are filed by account, writer model and the exact text sent to the writer:
  your wording and the rows returned. An import that changes those rows means a new draft; one
  that does not (an identical file, or a change to columns the answer doesn't use) keeps it.
  Different capitalization or spacing reuses the plan but writes a new draft.

Only valid plans and drafts that passed the grounding check are kept, so anything else is tried
again next time. `plan_cached` and `draft_cached` in the response say what was reused. A question
that needs no model call never waits at the gate. The server keeps the 1000 most recently used
plans and as many drafts (`L_SPACE_LLM_CACHE_SIZE`, 0 for none) until a restart. `l-space ask`
does not cache.

Each account also has two limits of its own on `POST /ask`, the same for administrators:

| Limit | Default | Counts | Settings |
| --- | --- | --- | --- |
| Burst | 5 at once, then one more every 12 s | every question, cached or not | `L_SPACE_ASK_BURST`, `L_SPACE_ASK_REFILL_SECONDS` |
| Daily quota | 200 per UTC day | only questions that use the model | `L_SPACE_ASK_DAILY_QUOTA` |

Setting `L_SPACE_ASK_BURST` or `L_SPACE_ASK_DAILY_QUOTA` to 0 turns that limit off. Over
either one the answer is a 429 whose detail says which, with `Retry-After` (for the quota,
the time to the next midnight UTC); cached answers still come once the quota is used up. A
question the gate refuses counts against the burst limit but not the quota, and one that fails
because the model is unreachable or too slow (503, 504) counts against neither. If only the
writing step fails, you still get the rows, and the question counts. An empty library (409)
costs nothing. The quota's count is stored in the database, so it survives a restart; the burst
limit starts fresh. `l-space ask` has no limits.

**Watching it.** Every question through the API writes one log line, `question {json}`, at INFO
level on the `l_space.ask.questions` logger: the user id, the outcome, how many were waiting
when it reached the gate, how long it waited there, its total time, and whether it called the
model or reused a cached plan or draft. It holds no question text, titles or other library
content. An answer that went through the gate also has `queue_wait` (milliseconds) in
`timings_ms`; the other timings still leave the wait out. `GET /admin/metrics` (administrators
only) returns counters since the process started: questions asked, each outcome (answered,
empty library, too fast, quota used, queue full, waited too long, already asking, model
unavailable, model timeout, account deleted, error; they add up to `asked`), plan and draft
hits, answers needing no model call, and p50/p95 of the queue wait (questions that came to the
gate and were not refused on arrival) and of the total time (answered questions that used the
model), over the last 1000 of each. Percentiles are nearest rank. The counters live in memory
and start again with the server.

The gate, the model cache, the burst and login limits and the import lock live in the server's
memory, so the app runs as **one worker**: it refuses to start when `WEB_CONCURRENCY` or
`UVICORN_WORKERS` asks for more.
It cannot see a `--workers` flag typed on the command line, so don't pass one above 1.

`--show-plan` prints the plan, whether the draft passed the check, and timings. Recommendation
and "what happens in this book" questions are deliberately `unsupported` for now.

## Evaluation

`evals/` holds two fixed question sets, run against the synthetic sample library so anyone can
reproduce them:

- `questions.jsonl`: 20 questions (15 answerable, 5 not) used while tuning the prompt.
- `heldout.jsonl`: 16 differently-worded questions (12 answerable, 4 not) that are **never
  used for tuning**. Quote this score; the tuning set is optimistic by construction.

```bash
make eval-validate   # no model needed: checks both datasets
make eval            # tuning set through the configured Ollama model
python evals/run.py --questions evals/heldout.jsonl          # held-out set
python evals/run.py --model qwen2.5:7b --out evals/results.json   # one model for both stages
python evals/run.py --router-model qwen2.5:7b                     # bigger router, small writer
```

It reports plan match, result match (does the model's plan return the same books as the
expected one, even if phrased differently), abstention on unanswerable questions, false
abstentions, how often the model's wording passed the grounding check, how often fallback text
was used, and p50/p95 latency with a route/write split. See `evals/README.md` for the results
log.

## Layout

```text
src/l_space/
  api/         FastAPI routes
  ask/         question answering: plan schema, router, executor, grounding check
  core/        settings
  ingestion/   ALE CSV loading and normalization
  library/     models, SQL store (SQLAlchemy Core), schema, migrations runner, queries
  migrations/  Alembic revisions for the database schema
  models/      the only module that talks to a language model
tests/         unit tests; the model is replaced by a scripted fake
evals/         fixed questions and scoring, kept outside the app code
data/sample/   synthetic demo library in the ALE schema
```

Folders such as `recommend/` or `workflows/` will be added when those features are real.

## Roadmap

1. Phase 1: import, normalize, exact queries, API (done)
2. Phase 2: natural-language questions routed to exact queries, grounded answers, evals (done)
3. Phase 3: semantic search over tags and blurbs with local embeddings, then explainable
   recommendations with correctable preferences and hand-judged evals
