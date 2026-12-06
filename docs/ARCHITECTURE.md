# Architecture

How l-space is put together and why. For what it does see the [README](../README.md); for
every setting and route see [REFERENCE.md](REFERENCE.md); for the step-by-step history see the
[build log](MULTI_USER_TODO.md), where decisions D1 to D9 are argued in full.

## The shape

```mermaid
flowchart LR
    client([client]) --> proxy[Caddy<br/>TLS, optional]
    proxy --> app
    subgraph app [FastAPI app, one worker]
        auth[bearer token<br/>to current user] --> lib[UserLibrary<br/>scoped to that user]
        auth --> ask[ask pipeline]
        ask --> gate[LLM gate<br/>queue, limits, cache]
    end
    lib --> db[(SQLite or Postgres)]
    ask --> lib
    gate --> ollama[Ollama<br/>local model]
```

Source layout:

```text
src/l_space/
  api/         FastAPI routes, auth dependency, login throttle, paging, HTTP hygiene
  ask/         plan schema, router, executor, writer, grounding check, model-output cache,
               gate, rate limits, metrics
  core/        settings, password hashing, logging
  ingestion/   ALE CSV loading and normalization
  library/     models, SQL store (SQLAlchemy Core), schema, queries oracle, backup
  migrations/  Alembic revisions
  models/      the only module that talks to a language model
```

## The request path of a question

`POST /ask` runs these steps in order; each is a place where something can be refused cheaply
before the expensive one (the model) is reached.

1. **Authenticate.** A bearer token is hashed and looked up in `sessions`; no valid session, no
   route. A test enumerates every route and fails if one other than the public few lacks the
   dependency.
2. **Burst limit.** A per-account token bucket (in memory).
3. **Plan.** The router model turns the question into a `QueryPlan`: one of a small set of
   operations plus filters. Decoding is constrained to that JSON schema, an invalid plan is
   retried once, and plans are cached by question (the router never sees a library).
4. **Execute.** Plain code runs the plan over *this user's* books. Counts, filters and series
   gaps are exact; the model does none of it.
5. **Gate.** If the writer is needed, the question takes a place in a bounded queue for the one
   shared model, or is refused with a 429 and `Retry-After`. A daily quota counts only
   questions that really used the model.
6. **Draft.** The writer model phrases the rows it was given (cached per account, per exact
   prompt).
7. **Ground.** The draft is checked against the rows and the question. Anything it names that is
   not there, a title, a name or a number, discards the whole draft in favour of a plain
   deterministic rendering of the rows. Only drafts that pass are cached.

If nothing matched, or the question is unsupported, no model-written text is used at all.

## Decisions

| | Decision | Why, and what it costs |
| --- | --- | --- |
| D1 | SQLite and Postgres behind one store | SQLite for development and demos, Postgres for a deployment. The same SQLAlchemy store runs on both, so there is one implementation to test twice, not two. |
| D2 | Every user owns their own copy of every book (`user_id` on `books`) | Isolation is one filter, and per-user state sits on the same row. Costs duplicated data, and one book may be spelled differently by two users. No shared catalog means no cross-user recommendations without more work. |
| D3 | Password (argon2) and opaque bearer tokens, stored hashed | Revocable, no CSRF, works with Swagger UI as the first client. Accounts are admin-created, never open signup, so strangers cannot spend model time. JWT and OAuth were rejected (hard to revoke; external accounts on a self-hosted tool). |
| D4 | `/ask` is synchronous behind a bounded queue | Simplest thing that is honest: wait briefly or get a 429. A job-and-poll API would be premature until the metrics show a problem. No streaming, because the grounding check needs the finished draft. |
| D5 | Opaque per-user `public_id` for books | Another account's id is the same 404 as an unknown one, and the vendor id (ASIN) is never used in a URL. |
| D6 | `raw` source row kept inside the stored blob | Measured, not guessed: parsing cost was negligible, and moving it would not save space. A contained migration if size ever matters. |
| D7 | Import is upsert plus delete-missing, per user, in one transaction | Ids survive re-imports and unchanged rows are not rewritten; counts (added, updated, unchanged, removed) are meaningful. |
| D8 | SQLite uses a pool of one | Serialised access costs nothing next to a model call and removes a class of locking problems. The price is that it hides races Postgres would show, so the code relies on constraints and atomic statements and keeps concurrency tests. |
| D9 | SQLAlchemy Core and Alembic, not an ORM | The data layer is query-heavy and `Book` is already a Pydantic model; entity mappings would duplicate it. |

## How tenancy is enforced, and tested

A request never holds the whole database: the auth dependency yields the user, and
`store.for_user(id)` returns a `UserLibrary` whose every method is already restricted to that
user, so a query cannot forget the filter. Code that must see everything (admin, migration) uses
the unscoped store explicitly. The checks, none of which is the filter itself:

- **Isolation tests** enumerate the routes and fail if any reaches books other than through the
  scoped library, and run the library, aggregate, import and ask routes as two accounts to assert
  neither sees the other's data.
- **Differential tests** compare each SQL query against a plain-Python reference
  (`library/queries.py`) on the same data, on both databases.
- **Cascade guard**: every table must reach `users` through cascading foreign keys, so account
  deletion cannot leave rows behind; a test fails when a new table forgets.
- **Prompt-injection corpus**: hostile titles are fed through the writer path with a fake model.
  No other account's rows reach a prompt, cached drafts never cross accounts, and a draft that
  obeys an injected instruction is replaced by the grounded fallback. The test fails when the
  grounding check, the scoping or the cache's user key is removed.
- The whole suite runs on SQLite and on a Postgres 16 service in CI.

**Mutation checking.** For most steps the change was verified by breaking the code on purpose
and confirming that the new test fails. A test that has never failed has not been shown to test
anything.

## What is deliberately limited

Each of these was accepted on purpose and is recorded with when it would need fixing (the
build log's "Deferred defects"):

- **One app worker.** The gate, caches, rate limits and import lock live in process memory;
  the app refuses to start with more than one worker (a `--workers` flag typed on the command
  line is not detected). The shared model is the bottleneck anyway.
- **An abandoned question still runs.** Routes are synchronous, so a client that disconnects
  keeps its place and its model call until it ends.
- **Upload parsing is bounded in size, not in CPU time.**
- **The login throttle's lock is documented, not tested** (the GIL hides the race).

## What was left out, and why

- **Recommendations.** They need many users' data, and there is nowhere for people to
  contribute it; Audible and Amazon already do it with far more. The project stops at answering
  questions about your own export, checked against it.
- **A frontend.** The API is the product; Swagger UI is the client.
- **Postgres row-level security.** Isolation is enforced and tested in the store on both
  databases. Row-level security would be a second layer but needs a per-request session setting
  through the connection pool, which is more machinery than the risk justifies here.
- **Published evaluation numbers.** The evals exist and run (`make eval`), but the author's only
  hardware is very old, so the latencies and the model scores would mislead. See the README.

## How it was built

The project was designed and directed by its author, and implemented with Claude (Anthropic's
model) writing the code, tests and documents under the author's review. The author chose what to
build and what to leave out, decided each of D1 to D9 after discussion, merged every pull
request, and ran the stack on their own machine (which found real problems that Claude's
emulation had missed; see the build log). Claude drafted the code and proposed the options. The
commit trailers on every commit say so.
