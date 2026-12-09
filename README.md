# l-space

Ask questions about your own audiobook library in plain English and get answers that are
**checked against your data**. l-space imports an Audible Library Extractor (ALE) browser-extension
export, answers with a local language model, and refuses to show any wording that mentions a
title, name or number your books do not contain. It runs on your machine with free tools only,
and serves several accounts from one deployment, each with a private library.

> Named after L-space, the Discworld idea that all libraries are connected through the
> books they hold. This is an unofficial fan project and is not affiliated with or endorsed
> by Terry Pratchett's estate or publishers.

https://github.com/user-attachments/assets/76742906-000e-4eef-ad27-e42ab735d049

*A short tour through Swagger UI: log in, an exact query, then a question in plain English
and its checked answer. Recorded by [scripts/demo/record.mjs](scripts/demo/record.mjs) against the
real local model; the question had been asked once beforehand, so the model's part came from the
cache and the answer appears at once.*

## What it does

```text
$ l-space ask "What has Joss Harlan narrated?" --show-plan
plan:    {"op": "list_books", "narrator": "Joss Harlan"}
rows:    3 books (found by plain SQL, not by the model)
answer:  Joss Harlan narrated A Lantern for the Drowned, Thornwood Accord and Thornwood Betrayal.
grounded: yes
```

*(Illustrative: the wording varies with the model. The plan and the rows are what the code
decides.)*

1. **Route.** A small model turns the question into a structured plan, one operation from a
   fixed set plus filters. Decoding is constrained to that schema.
2. **Execute.** Ordinary code runs the plan over your books, so counts and filters are exact.
3. **Phrase.** The model writes a short answer from the returned rows only.
4. **Check.** If the wording mentions anything that is not in the rows, the whole answer is
   discarded and replaced with a plain rendering of the rows. Questions the data cannot answer
   ("what happens in this book?") get an honest "I can't answer that".

The idea is to keep the language model away from the parts that need to be right. It
interprets and explains; it never counts.

It is also a small multi-user service: password login with revocable tokens, per-account
isolation, a rate-limited and queued shared model, Postgres or SQLite, and a hardened container
setup. It has no frontend; Swagger UI at `/docs` is the client.

## Quick start

Needs Python 3.12 or newer.

```bash
make install
make demo      # imports the synthetic sample library and runs two exact queries, no model needed
pytest         # the test suite; the model is replaced by a scripted fake
```

To ask questions you need a local [Ollama](https://ollama.com) model, most easily through Docker,
which runs the app and Ollama together with the data in a Docker volume:

```bash
make up            # the app on http://localhost:8000/docs, and Ollama
make pull-model    # one-time model download
docker compose exec -T app l-space import /dev/stdin < data/sample/library.csv   # or your own export
docker compose exec app l-space set-password owner   # prompts; the first account has no password yet
docker compose exec app l-space ask "Which narrators do I listen to the most?" --show-plan
```

Open <http://localhost:8000/docs>, press Authorize and log in as `owner` to use the API. Creating
more accounts, the routes and the settings are in [docs/REFERENCE.md](docs/REFERENCE.md); running
on Postgres, behind HTTPS, and backups are in [docs/DEPLOYMENT.md](docs/DEPLOYMENT.md).
`make smoke` builds the real stack and checks all of it end to end.

## How it fits together

```mermaid
flowchart LR
    client([client]) --> proxy[Caddy<br/>TLS, optional]
    proxy --> app
    subgraph app [FastAPI app]
        auth[bearer token<br/>to current user] --> lib[library scoped<br/>to that user]
        auth --> ask[ask pipeline]
        ask --> gate[model gate<br/>queue, limits, cache]
    end
    lib --> db[(SQLite or<br/>Postgres)]
    ask --> lib
    gate --> ollama[Ollama<br/>local model]
```

[docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) has the request path of a question, the design
decisions and their trade-offs, how tenant isolation is enforced and tested, and what was left
out.

## Scope

Finished and supported: import, exact queries, grounded natural-language answers, accounts,
isolation, the model gate, Postgres and SQLite, containers, backups.

**Deliberately not planned:** recommendations (they need many users' data, and Audible and Amazon
already have far more), a frontend, and published evaluation numbers. The reasoning is in
[ROADMAP.md](ROADMAP.md).

## Evals

`evals/` holds two fixed question sets, a tuning set and a held-out set that is never tuned
against, run against the synthetic sample library so anyone can reproduce them
(`make eval-validate` checks them without a model; `make eval` runs them). No scores are
published here, because the author's hardware is very old and the latencies and small-model
accuracies it produces would mislead. The harness is the deliverable; `evals/README.md` explains
how to run it on your own machine.

## How it was built

Designed and directed by its author; implemented with Claude (Anthropic's model) writing the
code, tests and documents under the author's review, as the commit trailers show. The author chose
what to build and what to leave out, decided the main design questions, merged every pull request
and ran the stack on their own machine. [docs/MULTI_USER_TODO.md](docs/MULTI_USER_TODO.md) is the
unedited build log, kept because it shows the process.

## Documentation

- [docs/REFERENCE.md](docs/REFERENCE.md): your own library, accounts, the API, how `/ask` works
  in detail, limits, metrics
- [docs/DEPLOYMENT.md](docs/DEPLOYMENT.md): Docker, Postgres, HTTPS, smoke test, backups
- [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md): design decisions and trade-offs
- [docs/MULTI_USER_TODO.md](docs/MULTI_USER_TODO.md): the build log
- [ROADMAP.md](ROADMAP.md): what finishing meant, and what is not being done
- [scripts/demo/README.md](scripts/demo/README.md): re-recording the demo video
