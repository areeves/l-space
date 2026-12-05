#!/usr/bin/env bash
# Smoke test of the real Docker stack: build, start, use it from the outside, restart it, back it
# up and restore it, then tear it all down. It is a checklist you can run, not a test suite.
#
#   scripts/smoke.sh              # base stack (SQLite)
#   scripts/smoke.sh postgres     # with compose.postgres.yaml
#   scripts/smoke.sh proxy        # with compose.proxy.yaml (Caddy, https://localhost)
#   WITH_MODEL=1 scripts/smoke.sh # also pulls the model and asks a real question (slow)
#
# It runs under its own compose project (lspace-smoke), so its volumes are not yours and
# `down -v` at the end cannot touch your library. Needs docker compose, curl and python3 on the
# host, and ports 8000 (80 and 443 for proxy) free.

set -u
cd "$(dirname "${BASH_SOURCE[0]}")/.." || exit 2

PROJECT=lspace-smoke
MODE=${1:-base}
USERNAME=smoke
PASSWORD="smoke-pass-$RANDOM$RANDOM"
WORK=$(mktemp -d)
PASS=0
FAIL=0
BASE=http://localhost:8000
CURL=(curl -s -m 20)

# The compose files are passed with -f, not COMPOSE_FILE: that variable is split on ":" on Linux
# but on ";" for the Windows docker.exe (Cygwin, WSL), where the ":" form is an invalid path.
FILES=(-f compose.yaml)

dc() { docker compose -p "$PROJECT" "${FILES[@]}" "$@"; }

say() { printf '\n== %s\n' "$*"; }
ok() { PASS=$((PASS + 1)); printf '  ok    %s\n' "$*"; }
bad() { FAIL=$((FAIL + 1)); printf '  FAIL  %s\n' "$*"; }

# check "what is expected" "actual" "expected": equal strings pass.
expect() {
    if [[ "$2" == "$3" ]]; then ok "$1"; else bad "$1 (got '$2', wanted '$3')"; fi
}

# json 'python expression on d' < json: print a field of the JSON on stdin.
json() { python3 -c "import json,sys; d=json.load(sys.stdin); print($1)" 2>/dev/null; }

status() { "${CURL[@]}" -o /dev/null -w '%{http_code}' "$@"; }

wait_healthy() {
    local _
    for _ in $(seq 1 60); do
        [[ "$("${CURL[@]}" -o /dev/null -w '%{http_code}' "$BASE/health")" == 200 ]] && return 0
        sleep 2
    done
    return 1
}

login() {
    "${CURL[@]}" -X POST "$BASE/auth/token" -d "username=$USERNAME" -d "password=$PASSWORD" |
        json "d['access_token']"
}

# The checks that need only an address and a token, so they can also be run against a server
# that is not in Docker (see the bottom of this file).
api_checks() {
    local token narrators first again page
    token=$(login)
    [[ -n "$token" ]] && ok "log in and get a token" || { bad "log in"; return; }
    local auth=(-H "Authorization: Bearer $token")

    expect "/health is open" "$(status "$BASE/health")" 200
    expect "a library route without a token is refused" "$(status "$BASE/library/books")" 401
    expect "/me with the token" "$(status "${auth[@]}" "$BASE/me")" 200
    expect "a wrong password is refused" \
        "$(status -X POST "$BASE/auth/token" -d "username=$USERNAME" -d "password=wrong-wrong-wrong")" 401

    "${CURL[@]}" -D - -o /dev/null "$BASE/health" | tr -d '\r' | grep -qi '^x-content-type-options: nosniff' &&
        ok "security headers are present" || bad "security headers are missing"

    first=$("${CURL[@]}" "${auth[@]}" -F "file=@data/sample/library.csv" "$BASE/library/import")
    expect "first import adds the 12 sample books" "$(json "d['added']" <<<"$first")" 12
    again=$("${CURL[@]}" "${auth[@]}" -F "file=@data/sample/library.csv" "$BASE/library/import")
    expect "importing again changes nothing" "$(json "d['unchanged']" <<<"$again")" 12

    page=$("${CURL[@]}" "${auth[@]}" "$BASE/library/books?limit=5")
    expect "a page of books has 5 and a next cursor" \
        "$(json "len(d['books']), d['next_cursor'] is not None" <<<"$page")" "5 True"
    narrators=$("${CURL[@]}" "${auth[@]}" "$BASE/library/narrators" | json "len(d)")
    [[ "$narrators" -gt 0 ]] && ok "narrators are computed" || bad "narrators came back empty"

    expect "the admin metrics route answers an administrator" \
        "$(status "${auth[@]}" "$BASE/admin/metrics")" 200
    expect "an export of my data works" "$(status "${auth[@]}" "$BASE/me/export")" 200
}

ask_check() {
    local token body code
    token=$(login)
    body=$(post_question "$token")
    code=${body##*$'\n'}
    if [[ "${WITH_MODEL:-}" == 1 ]]; then
        expect "/ask answers with a real model" "$code" 200
        [[ -n "$(json "d['text']" <<<"${body%$'\n'*}")" ]] && ok "the answer has text" || bad "empty answer"
    else
        expect "/ask without a model is a clean 503, not a crash" "$code" 503
    fi
}

post_question() {
    "${CURL[@]}" -m 600 -w '\n%{http_code}' -X POST "$BASE/ask" \
        -H "Authorization: Bearer $1" -H 'Content-Type: application/json' \
        -d '{"question": "Which narrators do I have the most books from?"}'
}

create_account() {
    dc exec -T -e SMOKE_USER="$USERNAME" -e SMOKE_PW="$PASSWORD" app python - <<'PY'
import os
from l_space.core.security import hash_password
from l_space.core.settings import get_settings
from l_space.library.store import LibraryStore

store = LibraryStore.from_settings(get_settings())
store.create_user(os.environ["SMOKE_USER"], is_admin=True, password_hash=hash_password(os.environ["SMOKE_PW"]))
print("created", os.environ["SMOKE_USER"])
PY
}

book_total() {
    local token
    token=$(login)
    "${CURL[@]}" -H "Authorization: Bearer $token" "$BASE/me/export" | json "len(d['books'])"
}

docker_checks() {
    say "the container"
    expect "the app runs as a non-root user (uid 10001)" "$(dc exec -T app id -u | tr -d '\r')" 10001
    expect "the container reports healthy" \
        "$(docker inspect --format '{{.State.Health.Status}}' "$(dc ps -q app)")" healthy
    if (echo >/dev/tcp/127.0.0.1/11434) 2>/dev/null; then
        printf '  skip  Ollama port check: something on this machine already listens on 11434\n'
    else
        ok "Ollama's port 11434 is not published to the host"
    fi
    if [[ "$MODE" == postgres ]]; then
        expect "the database port is not published" "$( (echo >/dev/tcp/127.0.0.1/5432) 2>/dev/null && echo open || echo closed)" closed
    fi
}

restart_check() {
    say "restart: data survives in the volume"
    dc restart app >/dev/null 2>&1
    wait_healthy && ok "healthy again after a restart" || { bad "not healthy after a restart"; return; }
    expect "the books are still there" "$(book_total)" 12
}

# Empty the smoke account's library (a header-only import), so a restore has something to undo:
# without this, "the books are there after the restore" would also pass if nothing was restored.
empty_library() {
    head -1 data/sample/library.csv |
        dc exec -T app l-space import /dev/stdin --allow-empty --user "$USERNAME" >/dev/null 2>&1
}

# Files cross the container boundary on stdin and stdout, never as host paths: with the Windows
# docker.exe run from WSL, a host path such as /tmp/x is read as C:\tmp\x and `cp` and `-v` fail.
backup_restore_check() {
    say "backup and restore"
    local out
    if [[ "$MODE" == postgres ]]; then
        dc exec -T db pg_dump -U l_space -Fc l_space >"$WORK/backup.dump" && [[ -s "$WORK/backup.dump" ]] &&
            ok "pg_dump wrote a dump" || { bad "pg_dump"; return; }
        empty_library
        expect "the library was emptied after the dump" "$(book_total)" 0
        dc stop app >/dev/null 2>&1
        dc exec -T db pg_restore -U l_space --no-owner --clean --if-exists -d l_space <"$WORK/backup.dump" >/dev/null 2>&1 &&
            ok "pg_restore over the live database worked" || bad "pg_restore"
        dc start app >/dev/null 2>&1
    else
        # The database also holds the default owner every migrated database has, so the account
        # count is not asserted: the books are what matter.
        out=$(dc exec -T app l-space backup /tmp/smoke-backup.db 2>&1)
        [[ "$out" == *"and 12 book(s), schema revision 0006"* ]] &&
            ok "l-space backup reported 12 books at schema revision 0006" || { bad "l-space backup said: $out"; return; }
        dc exec -T app cat /tmp/smoke-backup.db >"$WORK/backup.db" && [[ -s "$WORK/backup.db" ]] &&
            ok "the backup was streamed out of the container" || { bad "streaming the backup out"; return; }
        dc exec -T app rm /tmp/smoke-backup.db
        expect "the copy holds 12 books" \
            "$(python3 -c "import sqlite3,sys; print(sqlite3.connect(sys.argv[1]).execute('select count(*) from books').fetchone()[0])" "$WORK/backup.db")" 12
        empty_library
        expect "the library was emptied after the backup" "$(book_total)" 0
        dc stop app >/dev/null 2>&1
        out=$(dc run --rm --no-deps -T app sh -c 'cat > /app/data/l-space.db' <"$WORK/backup.db" 2>&1) &&
            ok "the restore command ran as the app's user" || bad "restore command said: $out"
        dc start app >/dev/null 2>&1
    fi
    wait_healthy && ok "healthy after the restore" || { bad "not healthy after the restore"; return; }
    expect "the books are back after the restore" "$(book_total)" 12
}

cleanup() {
    if ((FAIL > 0)); then
        say "last log lines from the app"
        dc logs --tail 40 app 2>&1 | sed 's/^/  | /'
    fi
    say "tearing down (project $PROJECT, its volumes included)"
    dc down -v --remove-orphans >/dev/null 2>&1
    rm -rf "$WORK"
    printf '\n%d passed, %d failed\n' "$PASS" "$FAIL"
    ((FAIL == 0))
}

main() {
    case "$MODE" in
        base) ;;
        postgres)
            FILES=(-f compose.yaml -f compose.postgres.yaml)
            export POSTGRES_PASSWORD="smoke$RANDOM$RANDOM"
            ;;
        proxy)
            FILES=(-f compose.yaml -f compose.proxy.yaml)
            BASE=https://localhost
            CURL=(curl -s -k -m 20)
            ;;
        *) echo "usage: $0 [base|postgres|proxy]" >&2; exit 2 ;;
    esac
    command -v docker >/dev/null && command -v curl >/dev/null && command -v python3 >/dev/null ||
        { echo "needs docker, curl and python3" >&2; exit 2; }
    if (echo >/dev/tcp/127.0.0.1/8000) 2>/dev/null && [[ "$MODE" != proxy ]]; then
        echo "port 8000 is in use (is your own stack running? stop it first)" >&2
        exit 2
    fi

    trap 'cleanup; exit $?' EXIT
    dc down -v --remove-orphans >/dev/null 2>&1 # leftovers of an earlier, interrupted run

    say "build and start ($MODE)"
    # --wait returns when every service with a healthcheck is healthy: it tests the image's own.
    if [[ "$MODE" == proxy ]]; then
        dc up -d --build --wait app caddy
    else
        dc up -d --build --wait app
    fi || { bad "the stack did not become healthy"; return 1; }
    ok "the stack built and became healthy"
    wait_healthy || { bad "$BASE/health does not answer"; return 1; }

    say "an account"
    create_account && ok "created an administrator inside the container" || { bad "create account"; return 1; }

    say "the API from the outside ($BASE)"
    api_checks

    if [[ "$MODE" == proxy ]]; then
        # What Caddy answers for a name it does not serve is its own business; what matters is
        # that the app's answer is not what comes back.
        [[ "$("${CURL[@]}" -H 'Host: evil.example' "$BASE/health")" != *'"status"'* ]] &&
            ok "another Host header does not reach the app" || bad "another Host header reached the app"
    fi

    docker_checks

    say "asking a question"
    if [[ "${WITH_MODEL:-}" == 1 ]]; then
        dc up -d ollama >/dev/null 2>&1
        dc exec -T ollama ollama pull "${L_SPACE_OLLAMA_MODEL:-llama3.2}" >/dev/null 2>&1 || bad "pulling the model"
    fi
    ask_check

    restart_check
    backup_restore_check
}

# `source scripts/smoke.sh` loads the functions without running anything, so the API checks can
# be pointed at any running server: BASE=http://localhost:8000 USERNAME=... PASSWORD=... api_checks
if [[ "${BASH_SOURCE[0]}" == "$0" ]]; then
    main
fi
