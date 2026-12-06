from datetime import datetime
from pathlib import Path

from fastapi.testclient import TestClient

from l_space.api.routes import current_user, get_library
from l_space.library import queries
from l_space.library.store import User
from l_space.main import create_app


def client_for(store) -> TestClient:
    app = create_app()
    app.dependency_overrides[get_library] = lambda: store
    app.dependency_overrides[current_user] = lambda: User(
        id=1, username="tester", is_admin=False, disabled=False, created_at=datetime(2026, 1, 1)
    )
    return TestClient(app)


def test_narrators_route_applies_the_rating_filter(library, books):
    client = client_for(library)
    everyone = client.get("/library/narrators").json()
    rated = client.get("/library/narrators", params={"min_my_rating": 5}).json()
    assert [tuple(r) for r in everyone] == queries.narrator_counts(books)
    assert [tuple(r) for r in rated] == queries.narrator_counts(books, 5)
    assert rated != everyone


def test_series_gaps_route(library, books):
    assert client_for(library).get("/library/series-gaps").json() == queries.series_gaps(books)


def test_import_route_reports_what_changed(books, tmp_path):
    from stores import new_library

    store = new_library()
    client = client_for(store)
    sample = Path(__file__).parent.parent / "data" / "sample" / "library.csv"

    def upload():
        return client.post("/library/import", files={"file": ("library.csv", sample.read_bytes())})

    first = upload().json()
    assert first == {"added": len(books), "updated": 0, "unchanged": 0, "removed": 0, "total": len(books)}
    again = upload().json()
    assert again == {"added": 0, "updated": 0, "unchanged": len(books), "removed": 0, "total": len(books)}


def test_cli_import_prints_a_summary(tmp_path, monkeypatch, capsys):
    from l_space import cli

    sample = Path(__file__).parent.parent / "data" / "sample" / "library.csv"
    monkeypatch.setenv("L_SPACE_DB_PATH", str(tmp_path / "cli.db"))
    for _ in range(2):
        monkeypatch.setattr("sys.argv", ["l-space", "import", str(sample)])
        cli.main()
    lines = capsys.readouterr().out.splitlines()
    assert "12 added, 0 updated, 0 unchanged, 0 removed" in lines[0]
    assert "0 added, 0 updated, 12 unchanged, 0 removed" in lines[1]
