"""The Postgres compose overlay: wired to the app, database unreachable from the host."""

import re
from pathlib import Path

import pytest

from l_space.core.settings import Settings

yaml = pytest.importorskip("yaml")

ROOT = Path(__file__).parent.parent


def load(name: str, password: str = "s3cret0123") -> dict:
    text = (ROOT / name).read_text()
    text = re.sub(r"\$\{POSTGRES_PASSWORD[^}]*\}", password, text)
    return yaml.safe_load(text)


def test_the_base_file_stays_on_sqlite():
    environment = load("compose.yaml")["services"]["app"]["environment"]
    assert "L_SPACE_DATABASE_URL" not in environment
    assert "db" not in load("compose.yaml")["services"]


def test_the_overlay_points_the_app_at_the_database_service():
    overlay = load("compose.postgres.yaml")
    url = overlay["services"]["app"]["environment"]["L_SPACE_DATABASE_URL"]
    settings = Settings(_env_file=None, database_url=url)
    parsed = settings.sqlalchemy_url()
    assert parsed.drivername == "postgresql+psycopg"  # the driver the image installs
    assert (parsed.host, parsed.port, parsed.database) == ("db", 5432, "l_space")
    db = overlay["services"]["db"]["environment"]
    assert (parsed.username, parsed.password) == (db["POSTGRES_USER"], db["POSTGRES_PASSWORD"])
    assert parsed.database == db["POSTGRES_DB"]


def test_the_app_waits_for_a_healthy_database():
    overlay = load("compose.postgres.yaml")
    assert overlay["services"]["app"]["depends_on"]["db"]["condition"] == "service_healthy"
    assert overlay["services"]["db"]["healthcheck"]["test"][1].startswith("pg_isready")


def test_the_database_is_pinned_persistent_utf8_and_not_published():
    overlay = load("compose.postgres.yaml")
    db = overlay["services"]["db"]
    assert re.fullmatch(r"postgres:\d+(\.\d+)?", db["image"])  # not :latest
    assert "ports" not in db
    assert "--encoding=UTF8" in db["environment"]["POSTGRES_INITDB_ARGS"]
    assert any(v.startswith("postgres-data:") for v in db["volumes"])
    assert "postgres-data" in overlay["volumes"]


def test_the_password_is_required_not_defaulted():
    text = (ROOT / "compose.postgres.yaml").read_text()
    assert text.count("${POSTGRES_PASSWORD:?") == 2  # the app's URL and the database's own
    assert "POSTGRES_PASSWORD:-" not in text
