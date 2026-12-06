"""Paging ``GET /library/books``: cursors, the keyset query, and the pages through the API."""

import base64
import json
import random

import pytest
from fastapi.testclient import TestClient

from l_space.accounts import set_password
from l_space.api.paging import MAX_CURSOR_LENGTH, BadCursor, decode_cursor, encode_cursor
from l_space.core.settings import get_settings
from l_space.library.models import Book
from l_space.library.store import LibraryStore, UserLibrary
from l_space.main import create_app
from stores import new_store

PASSWORD = "correct horse battery"
TITLES = ["Dune", "dune", "Émile", "Zebra", "apple", "Apple", "Dune", "日本", "a'b\"c", "Dune", ""]


def books(n, seed=1):
    rng = random.Random(seed)
    return [Book(source_id=f"S{i}", title=rng.choice(TITLES)) for i in range(n)]


def walk(fetch, limit):
    """Every page in turn through ``fetch(after, limit)``, until one comes back short."""
    pages, after = [], None
    while True:
        page = fetch(after, limit)
        pages.append(page)
        if len(page) < limit:
            return pages
        after = (page[-1].title, page[-1].public_id)


# --- cursors ---------------------------------------------------------------------------------


@pytest.mark.parametrize("title", ["Dune", "", "日本 ♥", 'say "hi"', "a/b+c=d", "x" * 500, "\x00"])
def test_a_cursor_round_trips(title):
    cursor = encode_cursor(title, "id123")
    assert decode_cursor(cursor) == (title, "id123")
    assert cursor.isascii() and not set(cursor) & set("+/= ")


def test_a_cursor_holds_only_the_sort_key():
    assert json.loads(base64.urlsafe_b64decode(encode_cursor("T", "p") + "==")) == ["T", "p"]


def b64(value):
    raw = value if isinstance(value, bytes) else json.dumps(value).encode()
    return base64.urlsafe_b64encode(raw).decode()


@pytest.mark.parametrize(
    "cursor",
    [
        "",
        "!!!",
        "not a cursor",
        b64(b"\xff\xfe"),  # not UTF-8
        b64(b"nope"),  # not JSON
        b64(["only one"]),
        b64(["a", "b", "c"]),
        b64([1, "b"]),
        b64(["a", None]),
        b64({"title": "a", "public_id": "b"}),
        b64("a string"),
        b64(7),
        "A" * (MAX_CURSOR_LENGTH + 1),
        encode_cursor("x" * MAX_CURSOR_LENGTH, "p"),  # well formed, but longer than any issued
    ],
)
def test_a_cursor_that_was_not_issued_is_refused(cursor):
    with pytest.raises(BadCursor):
        decode_cursor(cursor)


# --- the store -------------------------------------------------------------------------------


@pytest.fixture
def library():
    store = new_store()
    lib = store.for_user(store.create_user("reader").id)
    yield lib
    store.engine.dispose()


@pytest.mark.parametrize("limit", [1, 2, 3, 7, 40, 41, 100])
def test_the_pages_are_the_whole_library_in_title_then_id_order(library, limit):
    library.import_books(books(40))
    pages = walk(library.books_page, limit)
    flat = [b for page in pages for b in page]
    assert [(b.title, b.public_id) for b in flat] == sorted((b.title, b.public_id) for b in flat)
    assert sorted(b.public_id for b in flat) == sorted(b.public_id for b in library.all_books())
    assert len({b.public_id for b in flat}) == 40
    assert all(len(page) == limit for page in pages[:-1])


@pytest.mark.parametrize("limit", [1, 3, 5])
def test_the_query_agrees_with_the_reference_implementation(library, limit):
    library.import_books(books(25, seed=4))
    reference = lambda after, n: UserLibrary.books_page(library, after, n)
    assert [[b.public_id for b in page] for page in walk(library.books_page, limit)] == [
        [b.public_id for b in page] for page in walk(reference, limit)
    ]


def test_code_point_order_not_case_or_locale_order(library):
    library.import_books([Book(source_id=t, title=t) for t in ("apple", "Zebra", "Émile", "Apple")])
    assert [b.title for b in library.books_page(None, 10)] == ["Apple", "Zebra", "apple", "Émile"]


def test_equal_titles_continue_by_id_without_gaps_or_repeats(library):
    library.import_books([Book(source_id=f"S{i}", title="Same") for i in range(9)])
    ids = [b.public_id for page in walk(library.books_page, 2) for b in page]
    assert ids == sorted(ids) and len(set(ids)) == 9


def test_positions_off_the_ends_and_in_the_gaps(library):
    library.import_books(books(5))
    assert library.books_page(("\U0010ffff", "z"), 10) == []
    assert len(library.books_page(("", ""), 10)) == 5
    first = library.books_page(None, 1)[0]
    gone_after = (first.title, first.public_id)
    library.import_books([])  # the book the cursor points at no longer exists
    assert library.books_page(gone_after, 10) == []
    assert library.books_page(None, 10) == []


def test_a_page_holds_only_the_callers_books():
    store = new_store()
    try:
        a, b = (store.for_user(store.create_user(n).id) for n in ("a", "b"))
        a.import_books([Book(source_id="1", title="Mine")])
        b.import_books([Book(source_id="1", title="Theirs")])
        assert [x.title for x in a.books_page(None, 10)] == ["Mine"]
        assert [x.title for x in b.books_page(("", ""), 10)] == ["Theirs"]
    finally:
        store.engine.dispose()


# --- through the API -------------------------------------------------------------------------


@pytest.fixture
def api(tmp_path, monkeypatch):
    monkeypatch.setenv("L_SPACE_DB_PATH", str(tmp_path / "t.db"))
    monkeypatch.setenv("L_SPACE_BOOKS_PAGE_DEFAULT", "5")
    monkeypatch.setenv("L_SPACE_BOOKS_PAGE_MAX", "8")
    app = create_app()
    with TestClient(app) as anonymous:
        store = LibraryStore.from_settings(get_settings())
        clients, ids = {}, {}
        for name, count in (("alice", 20), ("bob", 3), ("empty", 0)):
            user = store.create_user(name)
            ids[name] = user.id
            set_password(store, user.id, PASSWORD)
            store.for_user(user.id).import_books(books(count, seed=len(name)))
            token = anonymous.post(
                "/auth/token", data={"username": name, "password": PASSWORD}
            ).json()["access_token"]
            clients[name] = TestClient(app, headers={"Authorization": f"Bearer {token}"})
        yield clients, anonymous
    store.engine.dispose()


def get(client, **params):
    response = client.get("/library/books", params=params)
    assert response.status_code == 200, response.text
    return response.json()


def test_the_default_page_size_comes_from_settings(api):
    clients, _ = api
    page = get(clients["alice"])
    assert set(page) == {"books", "next_cursor"}
    assert len(page["books"]) == 5 and page["next_cursor"]


def test_following_the_cursors_visits_every_book_once_in_order(api):
    clients, _ = api
    seen, cursor, pages = [], None, 0
    while True:
        page = get(clients["alice"], limit=3, **({"cursor": cursor} if cursor else {}))
        seen += page["books"]
        pages += 1
        cursor = page["next_cursor"]
        if cursor is None:
            break
    assert pages == 7 and len(seen) == 20
    assert len({b["public_id"] for b in seen}) == 20
    assert [(b["title"], b["public_id"]) for b in seen] == sorted(
        (b["title"], b["public_id"]) for b in seen
    )


@pytest.mark.parametrize("count, limit, pages", [(3, 3, 1), (3, 2, 2), (3, 8, 1)])
def test_the_last_page_has_no_cursor_even_when_it_is_exactly_full(api, count, limit, pages):
    clients, _ = api
    got, cursor = 0, None
    for n in range(1, 10):
        page = get(clients["bob"], limit=limit, **({"cursor": cursor} if cursor else {}))
        got += len(page["books"])
        cursor = page["next_cursor"]
        if cursor is None:
            assert n == pages
            break
    assert got == count


def test_an_empty_library_is_an_empty_page(api):
    clients, _ = api
    assert get(clients["empty"]) == {"books": [], "next_cursor": None}


def test_the_cursor_names_a_title_and_a_public_id_and_nothing_internal(api):
    clients, _ = api
    page = get(clients["alice"], limit=2)
    last = page["books"][-1]
    assert decode_cursor(page["next_cursor"]) == (last["title"], last["public_id"])
    assert "id" not in last and "user_id" not in last


def test_the_page_size_is_capped(api):
    clients, _ = api
    assert len(get(clients["alice"], limit=8)["books"]) == 8
    over = clients["alice"].get("/library/books", params={"limit": 9})
    assert over.status_code == 422 and "at most 8" in over.json()["detail"]


@pytest.mark.parametrize("limit", ["0", "-1", "many", "1.5"])
def test_a_bad_limit_is_refused(api, limit):
    clients, _ = api
    assert clients["alice"].get("/library/books", params={"limit": limit}).status_code == 422


@pytest.mark.parametrize("cursor", ["", "garbage!", b64(["a"]), b64([1, 2])])
def test_a_bad_cursor_is_a_400_not_a_500(api, cursor):
    clients, _ = api
    response = clients["alice"].get("/library/books", params={"cursor": cursor})
    assert response.status_code == 400


def test_a_cursor_from_another_account_only_ever_shows_the_callers_books(api):
    clients, _ = api
    theirs = get(clients["alice"], limit=2)["next_cursor"]
    mine = get(clients["bob"], cursor=theirs, limit=8)["books"]
    assert len(mine) <= 3
    alice_ids = {b["public_id"] for b in get(clients["alice"], limit=8)["books"]}
    assert not alice_ids & {b["public_id"] for b in mine}


def test_a_cursor_survives_its_book_being_removed(api):
    clients, _ = api
    cursor = get(clients["bob"], limit=1)["next_cursor"]
    clients["bob"].post("/library/import", files={"file": ("l.csv", "ASIN,Title\nZ1,Only\n")})
    assert [b["title"] for b in get(clients["bob"], cursor=cursor)["books"]] in (["Only"], [])


def test_listing_needs_a_login(api):
    _, anonymous = api
    assert anonymous.get("/library/books", params={"limit": 1}).status_code == 401


def test_a_default_above_the_maximum_gives_the_maximum(tmp_path, monkeypatch):
    monkeypatch.setenv("L_SPACE_DB_PATH", str(tmp_path / "t.db"))
    monkeypatch.setenv("L_SPACE_BOOKS_PAGE_DEFAULT", "50")
    monkeypatch.setenv("L_SPACE_BOOKS_PAGE_MAX", "4")
    with TestClient(create_app()) as anonymous:
        store = LibraryStore.from_settings(get_settings())
        user = store.create_user("carol")
        set_password(store, user.id, PASSWORD)
        store.for_user(user.id).import_books(books(10))
        token = anonymous.post(
            "/auth/token", data={"username": "carol", "password": PASSWORD}
        ).json()["access_token"]
        headers = {"Authorization": f"Bearer {token}"}
        page = anonymous.get("/library/books", headers=headers).json()
        store.engine.dispose()
    assert len(page["books"]) == 4 and page["next_cursor"]
