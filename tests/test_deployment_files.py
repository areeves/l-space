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


# --- the TLS proxy overlay -------------------------------------------------------------------


class ComposeLoader(yaml.SafeLoader):
    """safe_load plus compose's `!reset` tag, read as a marker."""


class Reset:
    pass


ComposeLoader.add_constructor("!reset", lambda loader, node: Reset())


def load_compose(name: str) -> dict:
    return yaml.load((ROOT / name).read_text(), Loader=ComposeLoader)


def test_the_proxy_overlay_unpublishes_the_app_and_trusts_the_forwarded_address():
    app = load_compose("compose.proxy.yaml")["services"]["app"]
    assert isinstance(app["ports"], Reset)  # the only way in is through the proxy
    assert app["environment"]["L_SPACE_TRUST_X_FORWARDED_FOR"] == "true"
    assert app["environment"]["L_SPACE_TRUSTED_PROXY_HOPS"] == "1"
    assert app["environment"]["L_SPACE_HSTS_SECONDS"].endswith(":-0}")  # off until HTTPS works
    assert "L_SPACE_DOMAIN" in app["environment"]["L_SPACE_ALLOWED_HOSTS"]


def test_x_forwarded_for_is_trusted_nowhere_else():
    for name in ["compose.yaml", "compose.postgres.yaml"]:
        for service in load_compose(name)["services"].values():
            assert "L_SPACE_TRUST_X_FORWARDED_FOR" not in service.get("environment", {})
    assert "L_SPACE_TRUST_X_FORWARDED_FOR=false" in (ROOT / ".env.example").read_text()


def test_caddy_is_pinned_publishes_80_and_443_and_keeps_its_certificates():
    caddy = load_compose("compose.proxy.yaml")["services"]["caddy"]
    assert caddy["image"] == "caddy:2"
    assert {"80:80", "443:443"} <= set(caddy["ports"])
    assert any(v.startswith("caddy-data:/data") for v in caddy["volumes"])  # not re-issued
    assert any(v.endswith("/etc/caddy/Caddyfile:ro") for v in caddy["volumes"])
    assert caddy["depends_on"]["app"]["condition"] == "service_healthy"


def test_the_caddyfile_sends_one_trusted_address_to_the_app():
    text = (ROOT / "deploy" / "Caddyfile").read_text()
    assert "reverse_proxy app:8000" in text
    assert "header_up X-Forwarded-For {remote_host}" in text  # replaced, not appended to
    assert "{$L_SPACE_DOMAIN:localhost}" in text


def test_the_proxy_waits_longer_than_the_apps_gate():
    text = (ROOT / "deploy" / "Caddyfile").read_text()
    seconds = 60 * int(re.search(r"response_header_timeout (\d+)m", text).group(1))
    assert seconds > Settings(_env_file=None).llm_max_wait_seconds * 2  # wait plus the answer
