# Roadmap: finishing l-space

`docs/MULTI_USER_TODO.md` records how the multi-user rework (Phases 0.5 to 5) was built. This file
is what comes after: a short, deliberate finish, and what is *not* being done and why.

## Where the project stands

l-space answers natural-language questions about your own Audible library, grounded in your
books, with the query plan checked and an eval set behind it. Underneath it has accounts,
tenant isolation, a gated and cached model, Postgres and SQLite, CI on both, a hardened
container setup, and backups. The multi-user rework is complete (Phase 5, PRs #28 to #42).

## The decision: stop at polish

The next features on the old roadmap were semantic search and recommendations. They are
**not planned**, on purpose:

- A recommender is only as good as its data. One person's few hundred titles supports
  content-based hints at best; "people like you" needs many users' interactions, and there is no
  public place for them to contribute.
- The same recommendations already exist elsewhere (Audible, Amazon, reviewers), with far more
  data than a self-hosted tool will ever have.
- What l-space does that those do not, asking questions of *your own* export and getting answers
  that are checked against it, is already built.

Other ideas considered and parked: a frontend, local edits to books (blocked by the
import-overlay gate in `docs/MULTI_USER_TODO.md`), publishing a hosted demo, streaming answers, a
synthetic-data generator, and a model-comparison eval. Any of them can be reopened if the
project gains users or data; none is needed to call this finished.

**Eval numbers are not published.** The evals exist and run (`make eval`), but the author's
hardware is very old, so latency and possibly accuracy figures would misrepresent what other
machines see. They will be published only from a machine that can be named and described.

## Phase 7: polish and close

Steps in order. Each ends with acceptance checks; a step is done when they hold.

### 1. A reproducible smoke test of the real Docker stack

Why first: every Docker-related claim so far (images, healthcheck, Caddy, volume ownership,
backups, Ollama unpublished) was checked by parsing and emulation, never by running the stack.

A bash script, `scripts/smoke.sh`, kept in the repo only if it proves worth it (the author's
call; it is small either way). Shape:

- Runs under its own compose project (`docker compose -p lspace-smoke ...`) so its `down -v`
  can never touch the real volumes.
- `up -d --build --wait app` (uses the image's healthcheck, so a bad check fails here), `trap`
  tears everything down even on failure.
- Creates an account non-interactively (a one-line Python call to the account helpers via
  `exec -T`; `create-user` prompts through a TTY by design).
- Through curl from the host: `/health`; log in; `/me`; upload `data/sample/library.csv` to
  `/library/import` (expect 12 added, then 12 unchanged); `/library/books` and `/narrators`;
  the security headers are present; another `Host` is refused only when allowed hosts are set.
- `/ask`: with no model pulled, expects the documented "model unavailable" answer (that is a
  test of the gate); with `WITH_MODEL=1` it pulls the model and expects a grounded answer.
- Checks Ollama's port is not reachable from the host, and the app runs as a non-root user.
- Backup and restore round trip: `l-space backup` in the container, `cp` out, restore, the
  book count is unchanged.
- Variants through `-f` overlay files: the Postgres overlay; the proxy overlay (`curl -k` to
  `https://localhost`, which also checks the forwarded-address setting).

Acceptance: one command runs it end to end on the author's machine, and each variant passes;
whatever it finds is fixed in step 3.

**Status:** run by the author on the base stack (Docker Desktop with the Windows `docker.exe`
driven from WSL). Findings so far, all fixed: the script expected "1 account" in the backup
report (it is 2: the default owner exists too); `HEAD /health` is a 405 (headers are now checked
with GET); and **`docker compose cp` and `run -v` take host paths, which `docker.exe` reads as
Windows paths, so both failed**. Files now cross the container boundary on stdin and stdout
(`exec cat`, `run -T ... 'cat > ...' < file`), and the README's backup, restore and
move-to-volume commands were changed to match. The same run also showed the restore check
passing without a restore (the data was never changed), so the script now empties the library
after the backup and asserts 0 before the restore and 12 after. `MODE=postgres` then failed at once: `COMPOSE_FILE` is split on `:` on Linux but on `;` for the Windows `docker.exe` (Cygwin), so the script now passes `-f` flags, and the README sets `COMPOSE_PATH_SEPARATOR=:` explicitly. **Result:** the base, Postgres and proxy variants and `WITH_MODEL=1` (pull the model, ask a
real question) all pass on the author's machine. **Step 1 is done.**

### 2. Close the open security-checklist items (done)

Done: `tests/test_prompt_injection.py`, `tests/test_data_hygiene.py`; section 6 and 10 items ticked
with evidence, the two still open carry notes (README rewrite, row-level security left out).

- Audit the unticked items in `docs/MULTI_USER_TODO.md` section 6 (CORS allowlist and secrets from
  the environment only; account deletion removes every row of the user; prompt injection) and
  tick each one only with a test or a cited code path.
- **Prompt-injection corpus**: a test set of hostile book titles and blurbs (instructions,
  fake JSON, fake system text) run through the draft, grounding and plan paths with a fake
  model; assert that nothing from another account can enter a prompt and that ungrounded
  output is not kept.

Acceptance: no unticked item remains without an explicit note on why; the corpus test fails
when the grounding check or the scoping is removed (mutation-checked).

### 3. Fix what steps 1 and 2 find (done)

Small PRs, one per finding. Steps 1 and 2 found one thing worth a PR: the startup warning when the
model is not downloaded now says to run `make pull-model`. Everything else they found was fixed
inside step 1's own PRs, and the security audit found no defects.

### 4. README and write-up (done)

Done: README rewritten and the reference moved to `docs/REFERENCE.md` and `docs/DEPLOYMENT.md`,
`docs/ARCHITECTURE.md` written, the build log moved to `docs/`. The demo video, recorded by the
author with `scripts/demo/record.mjs` (#50) against the real model, is at the top of the README.

- **README** rewritten for two readers: a hiring manager skimming for five minutes and an
  engineer reading the code. Order: what it is and what it does (a short pitch, a sample
  question and answer, how a question is checked), quick start, an architecture diagram
  (Mermaid, so it renders on GitHub), then reference. The "recommendations are next" status
  and roadmap lines are replaced with the scope statement above.
- **`docs/ARCHITECTURE.md`**: the main design decisions (D1 to D9) and the trade-offs behind
  them, the request path of a question, how tenancy is enforced and tested, what the deferred
  defects are, and what was deliberately left out.
- **Move the build log** to `docs/` (keeping its name, with a short summary above it): it shows
  the process, but it is not a front door.
- **State plainly how it was built**: the project was designed and directed by its author and
  implemented with Claude (Anthropic's model) writing the code and docs under review, as the
  commit trailers show; what the author decided and what was delegated, in a few sentences, in
  the README and `docs/ARCHITECTURE.md`.
- A recording of the Swagger UI, made by the author since it needs the real model. Done as a
  scripted video (`scripts/demo/`), so it can be re-recorded after any change to the API.
- A note in the README that the evals exist and why numbers are not published.

Acceptance: a reader who has never seen the repo can run the demo from the README alone;
every command in the README is run once; links resolve; no document says a feature is
"next" that is not planned.

### 5. Merge to `main` and tag (done)

Done: `multi-user` merged into `main` with a merge commit (#49) and tagged `v1.0.0`.

1. Tag the current `main` as `single-user-poc` (the last single-user version, easy to find). Done.
2. Merge `multi-user` into `main` with a **merge commit** (not squash) so the history and the PR
   references survive.
3. Tag the result `v1.0.0` (optional, cheap, gives a release anchor).
4. Update what mentions the branches: CI now triggers on pushes to `main` only (pull requests
   run it too), and the build log's header says the merge happened. The `multi-user` branch is
   deleted after the merge; the history stays in `main`.

Acceptance: `main` builds, CI is green on both databases, the README quick start works from a
fresh clone of `main`.

## Not doing

Recommendations, collaborative filtering, a frontend, per-book edits, a hosted demo, and
published eval numbers (see above). The deferred defects D-3 to D-8 in the old plan stay
accepted limits.
