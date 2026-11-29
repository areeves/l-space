"""Importing an uploaded library file: validation, limits, locking, and the CLI."""

import io
import threading
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from l_space import cli
from l_space.accounts import set_password
from l_space.api.deps import get_store
from l_space.api.limits import UserLocks
from l_space.ingestion.loaders import MAX_FIELD_SIZE, InvalidLibraryFile, read_ale_books
from l_space.ingestion.service import EmptyImport, import_ale_file
from l_space.library.models import Book
from l_space.main import create_app
from stores import new_store

SAMPLE = Path(__file__).parent.parent / "data" / "sample" / "library.csv"
GOOD = SAMPLE.read_bytes()
HEADER = GOOD.splitlines()[0]
PASSWORD = "correct horse battery"


def text(data: bytes | str):
    raw = data.encode() if isinstance(data, str) else data
    return io.TextIOWrapper(io.BytesIO(raw), encoding="utf-8-sig", newline="")


def rows(n: int, *, bad_tail: bytes = b"") -> bytes:
    """A valid export with ``n`` books, plus whatever ``bad_tail`` appends."""
    cols = HEADER.decode().split(",")
    out = [HEADER]
    for i in range(n):
        row = {"ASIN": f"B{i:09d}", "Title": f"Book {i}"}
        out.append(",".join(row.get(c, "") for c in cols).encode())
    return b"\n".join(out) + b"\n" + bad_tail


# --- reading and validating ----------------------------------------------------------------


def test_the_sample_reads_and_a_bom_and_windows_line_endings_are_fine():
    assert len(read_ale_books(text(GOOD))) == 12
    assert len(read_ale_books(text(b"\xef\xbb\xbf" + GOOD.replace(b"\n", b"\r\n")))) == 12


@pytest.mark.parametrize(
    "data, fragment",
    [
        (b"caf\xe9 au lait,x\n1,2\n", "UTF-8"),
        (b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\xff\xfe", "UTF-8"),
        (b"PK\x03\x04\x14\x00\x06\x00 binary zip like an xlsx \xff\xfe", "UTF-8"),
        (b"just some prose, not a csv at all", "missing: ASIN, Title"),
        (b"Title,Authors\nA,B\n", "missing: ASIN"),
        (b"ASIN,Authors\nB1,B\n", "missing: Title"),
        (b"", "missing"),
    ],
)
def test_files_that_are_not_exports_are_refused(data, fragment):
    with pytest.raises(InvalidLibraryFile, match=fragment):
        read_ale_books(text(data))


def test_a_field_over_the_size_limit_is_refused():
    huge = b"ASIN,Title\nB1," + b"x" * (MAX_FIELD_SIZE + 10) + b"\n"
    with pytest.raises(InvalidLibraryFile, match="too large"):
        read_ale_books(text(huge))


def test_a_field_just_under_the_limit_is_accepted():
    big = b"ASIN,Title\nB1," + b"x" * (MAX_FIELD_SIZE - 10) + b"\n"
    assert len(read_ale_books(text(big))) == 1


def test_the_row_cap_counts_every_row_valid_or_not():
    assert len(read_ale_books(text(rows(5)), max_rows=5)) == 5
    with pytest.raises(InvalidLibraryFile, match="limit is 5"):
        read_ale_books(text(rows(6)), max_rows=5)
    with pytest.raises(InvalidLibraryFile, match="limit is 3"):
        read_ale_books(text(b"ASIN,Title\n" + b",\n" * 4), max_rows=3)  # all invalid rows


def test_the_error_never_contains_the_files_content():
    secret = b"SECRET-TOKEN-1234 /etc/passwd /home/claude/x"
    for data in (secret, b"ASIN,Title\n" + secret + b"\xff\n"):
        with pytest.raises(InvalidLibraryFile) as caught:
            read_ale_books(text(data))
        assert b"SECRET" not in str(caught.value).encode() and "/etc" not in str(caught.value)


# --- the import service --------------------------------------------------------------------


@pytest.fixture
def library():
    store = new_store()
    lib = store.for_user(store.default_owner().id)
    lib.import_books([Book(source_id="OLD", title="Old book")])
    return lib


def titles(lib):
    return sorted(b.title for b in lib.all_books())


def test_a_good_file_replaces_the_library(library):
    result = import_ale_file(library, text(GOOD))
    assert (result.added, result.removed, result.total) == (12, 1, 12)
    assert "Old book" not in titles(library)


@pytest.mark.parametrize("data", [HEADER + b"\n", HEADER + b"\n,\n,\n", b"ASIN,Title\n"])
def test_a_file_with_no_books_is_refused_and_changes_nothing(library, data):
    with pytest.raises(EmptyImport, match="no books"):
        import_ale_file(library, text(data))
    assert titles(library) == ["Old book"]


def test_an_empty_file_can_be_allowed_to_empty_the_library(library):
    result = import_ale_file(library, text(HEADER + b"\n"), allow_empty=True)
    assert result.removed == 1 and library.all_books() == []


def test_an_empty_file_with_no_header_is_still_not_an_export(library):
    with pytest.raises(InvalidLibraryFile):
        import_ale_file(library, text(b""), allow_empty=True)
    assert titles(library) == ["Old book"]


def test_a_failure_after_many_good_rows_still_changes_nothing(library):
    broken = rows(600, bad_tail=b"B999,caf\xe9\n")  # bad bytes only after hundreds of good rows
    with pytest.raises(InvalidLibraryFile):
        import_ale_file(library, text(broken))
    assert titles(library) == ["Old book"]


def test_exceeding_the_row_cap_changes_nothing(library):
    with pytest.raises(InvalidLibraryFile):
        import_ale_file(library, text(rows(10)), max_rows=9)
    assert titles(library) == ["Old book"]


# --- the route -----------------------------------------------------------------------------


def make_api(tmp_path, monkeypatch=None, **env):
    if monkeypatch:
        for key, value in env.items():
            monkeypatch.setenv(f"L_SPACE_{key.upper()}", str(value))
    store = new_store(tmp_path / "api.db")  # a file: threads need a real connection pool
    for name in ("alice", "bob"):
        user = store.create_user(name)
        set_password(store, user.id, PASSWORD)
        store.for_user(user.id).import_books([Book(source_id="OLD", title=f"{name}'s book")])
    app = create_app()
    app.dependency_overrides[get_store] = lambda: store
    return app, store


def login(app, name) -> TestClient:
    client = TestClient(app)
    token = client.post("/auth/token", data={"username": name, "password": PASSWORD}).json()
    client.headers["Authorization"] = f"Bearer {token['access_token']}"
    return client


def upload(client, data: bytes, name="library.csv", **kw):
    return client.post("/library/import", files={"file": (name, data)}, **kw)


@pytest.fixture
def api(tmp_path):
    app, store = make_api(tmp_path)
    return app, store, login(app, "alice"), store.for_user(store.find_user("alice").id)


def test_an_upload_replaces_the_callers_library(api):
    _, _, alice, lib = api
    resp = upload(alice, GOOD)
    assert resp.status_code == 200
    assert resp.json() == {"added": 12, "updated": 0, "unchanged": 0, "removed": 1, "total": 12}
    assert len(lib.all_books()) == 12


def test_the_content_type_the_client_claims_does_not_matter(api):
    _, _, alice, _ = api
    resp = alice.post("/library/import", files={"file": ("x.png", GOOD, "image/png")})
    assert resp.status_code == 200


def test_the_route_takes_no_server_path(api):
    _, _, alice, _ = api
    from fastapi.routing import APIRoute

    from l_space.api.routes import router

    route = next(r for r in router.routes if isinstance(r, APIRoute) and r.path == "/library/import")
    assert [p.name for p in route.dependant.query_params] == []
    resp = alice.post("/library/import", params={"path": "/etc/hostname"})
    assert resp.status_code == 422  # a file is required; the path is not looked at
    resp = upload(alice, GOOD, params={"path": "/etc/hostname"})
    assert resp.json()["total"] == 12


def test_no_file_is_a_422_and_changes_nothing(api):
    _, _, alice, lib = api
    assert alice.post("/library/import").status_code == 422
    assert alice.post("/library/import", data={"file": "not a file"}).status_code == 422
    assert len(lib.all_books()) == 1


@pytest.mark.parametrize(
    "data",
    [
        b"",
        b"caf\xe9,x\n",
        b"\x89PNG\r\n\x1a\n\x00\x00\xff",
        b"not,a,library\n1,2,3\n",
        HEADER + b"\n",
        rows(600, bad_tail=b"B999,caf\xe9\n"),
    ],
)
def test_bad_uploads_are_400_and_leave_the_library_alone(api, data):
    _, _, alice, lib = api
    before = lib.all_books()
    resp = upload(alice, data)
    assert resp.status_code == 400 and resp.json()["detail"]
    assert lib.all_books() == before


def test_a_400_message_shows_nothing_of_the_server_or_the_file(api):
    _, _, alice, _ = api
    resp = upload(alice, b"SECRET-1234", name="/etc/passwd")
    assert "SECRET" not in resp.text and "/etc" not in resp.text and "tmp" not in resp.text


def test_the_row_cap_is_a_setting(tmp_path, monkeypatch):
    app, store = make_api(tmp_path, monkeypatch, max_upload_rows=3)
    alice = login(app, "alice")
    assert upload(alice, rows(3)).status_code == 200
    resp = upload(alice, rows(4))
    assert resp.status_code == 400 and "limit is 3" in resp.json()["detail"]
    assert len(store.for_user(store.find_user("alice").id).all_books()) == 3


def test_an_oversized_upload_is_a_413_and_leaves_the_library_alone(tmp_path, monkeypatch):
    app, store = make_api(tmp_path, monkeypatch, max_upload_bytes=4096)
    alice = login(app, "alice")
    lib = store.for_user(store.find_user("alice").id)
    resp = upload(alice, rows(500))
    assert resp.status_code == 413 and "4 KB" in resp.json()["detail"]
    assert titles(lib) == ["alice's book"]
    assert upload(alice, rows(5)).status_code == 200  # under the limit still works


def test_the_size_limit_holds_without_a_content_length_header(tmp_path, monkeypatch):
    app, _ = make_api(tmp_path, monkeypatch, max_upload_bytes=4096)
    alice = login(app, "alice")
    boundary = "XBOUNDARY"
    body = (
        f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="a.csv"\r\n'
        "Content-Type: text/csv\r\n\r\n"
    ).encode() + rows(500) + f"\r\n--{boundary}--\r\n".encode()
    chunks = [body[i : i + 1000] for i in range(0, len(body), 1000)]
    resp = alice.post(
        "/library/import",
        content=iter(chunks),  # chunked: the server is never told the size
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
    )
    assert "content-length" not in resp.request.headers
    assert resp.status_code == 413


def test_the_size_limit_applies_to_the_import_route_only(tmp_path, monkeypatch):
    app, _ = make_api(tmp_path, monkeypatch, max_upload_bytes=1024)
    alice = login(app, "alice")
    resp = alice.post("/ask", json={"question": "x" * 1500})
    assert resp.status_code != 413
    assert alice.get("/library/books").status_code == 200


def test_the_import_lock_refuses_a_second_import_by_the_same_user(api):
    app, store, alice, lib = api
    alice_id = store.find_user("alice").id
    with app.state.import_locks.try_hold(alice_id) as held:
        assert held
        resp = upload(alice, GOOD)
        assert resp.status_code == 409
        assert titles(lib) == ["alice's book"]
        bob = login(app, "bob")  # another user is not blocked
        assert upload(bob, GOOD).status_code == 200
    assert upload(alice, GOOD).status_code == 200


def test_a_failed_import_releases_the_lock(api):
    _, _, alice, _ = api
    assert upload(alice, b"nonsense").status_code == 400
    assert upload(alice, GOOD).status_code == 200


def test_simultaneous_imports_by_one_user_never_corrupt_the_library(api):
    app, _, _, lib = api
    statuses = []
    clients = [login(app, "alice") for _ in range(4)]  # logged in first: hashing is slow, and
    gate = threading.Barrier(len(clients))  # a thread that dies early would hang the barrier

    def go(client):
        gate.wait()
        statuses.append(upload(client, GOOD).status_code)

    threads = [threading.Thread(target=go, args=(c,)) for c in clients]
    [t.start() for t in threads]
    [t.join(timeout=60) for t in threads]
    assert len(statuses) == 4 and set(statuses) <= {200, 409} and 200 in statuses
    assert len(lib.all_books()) == 12


def test_simultaneous_imports_by_two_users_both_succeed(api):
    app, store, _, _ = api
    statuses = {}
    clients = {n: login(app, n) for n in ("alice", "bob")}
    gate = threading.Barrier(2)

    def go(name):
        gate.wait()
        statuses[name] = upload(clients[name], GOOD).status_code

    threads = [threading.Thread(target=go, args=(n,)) for n in clients]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert statuses == {"alice": 200, "bob": 200}
    for name in ("alice", "bob"):
        assert len(store.for_user(store.find_user(name).id).all_books()) == 12


def test_an_unauthenticated_upload_is_refused_before_anything_is_read(api):
    app, _, _, _ = api
    assert upload(TestClient(app), GOOD).status_code == 401


# --- the lock itself -----------------------------------------------------------------------


def test_a_key_can_be_held_by_one_at_a_time():
    locks = UserLocks()
    with locks.try_hold(1) as first, locks.try_hold(1) as second, locks.try_hold(2) as other:
        assert (first, second, other) == (True, False, True)
    with locks.try_hold(1) as again:
        assert again


def test_an_exception_releases_the_key():
    locks = UserLocks()
    with pytest.raises(RuntimeError), locks.try_hold(1):
        raise RuntimeError
    with locks.try_hold(1) as again:
        assert again


# --- the CLI -------------------------------------------------------------------------------


@pytest.fixture
def run(tmp_path, monkeypatch, capsys):
    from l_space.core.settings import get_settings
    from l_space.library.store import LibraryStore

    monkeypatch.setenv("L_SPACE_DB_PATH", str(tmp_path / "cli.db"))

    def call(*argv):
        monkeypatch.setattr("sys.argv", ["l-space", *argv])
        cli.main()
        return capsys.readouterr().out

    call.store = lambda: LibraryStore.from_settings(get_settings())
    call("migrate")
    return call


def csv_file(tmp_path, data=GOOD, name="in.csv"):
    path = tmp_path / name
    path.write_bytes(data)
    return str(path)


def test_cli_import_goes_to_the_first_account_by_default(run, tmp_path):
    out = run("import", csv_file(tmp_path))
    assert "Imported into owner: 12 books: 12 added" in out
    store = run.store()
    assert len(store.for_user(store.default_owner().id).all_books()) == 12


def test_cli_import_can_target_another_account(run, tmp_path):
    store = run.store()
    store.create_user("alice")
    out = run("import", csv_file(tmp_path), "--user", "ALICE")
    assert "Imported into alice" in out
    assert len(store.for_user(store.find_user("alice").id).all_books()) == 12
    assert store.for_user(store.default_owner().id).all_books() == []


def test_cli_import_into_an_unknown_account_says_so(run, tmp_path):
    with pytest.raises(SystemExit, match="No such account: nobody"):
        run("import", csv_file(tmp_path), "--user", "nobody")


def test_cli_refuses_an_empty_file_unless_told_otherwise(run, tmp_path):
    run("import", csv_file(tmp_path))
    empty = csv_file(tmp_path, HEADER + b"\n", "empty.csv")
    with pytest.raises(SystemExit, match="--allow-empty"):
        run("import", empty)
    store = run.store()
    assert len(store.for_user(store.default_owner().id).all_books()) == 12
    assert "12 removed" in run("import", empty, "--allow-empty")
    assert store.for_user(store.default_owner().id).all_books() == []


def test_cli_refuses_a_file_that_is_not_an_export(run, tmp_path):
    with pytest.raises(SystemExit, match="Nothing was changed"):
        run("import", csv_file(tmp_path, b"caf\xe9"))


def test_cli_reports_an_unreadable_file_without_a_traceback(run, tmp_path):
    with pytest.raises(SystemExit, match="Could not read"):
        run("import", str(tmp_path / "missing.csv"))
