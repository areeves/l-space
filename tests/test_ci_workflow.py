"""The CI workflow runs ruff and the suite on both databases, and cannot skip Postgres by accident."""

from pathlib import Path

import pytest

yaml = pytest.importorskip("yaml")

WORKFLOW = Path(__file__).parent.parent / ".github" / "workflows" / "ci.yml"


@pytest.fixture(scope="module")
def workflow() -> dict:
    return yaml.safe_load(WORKFLOW.read_text())


def steps_of(job: dict) -> list[dict]:
    return job["steps"]


def test_lint_runs_ruff(workflow):
    assert any(s.get("run") == "ruff check ." for s in steps_of(workflow["jobs"]["lint"]))


def test_the_suite_runs_on_both_databases(workflow):
    job = workflow["jobs"]["test"]
    assert set(job["strategy"]["matrix"]["database"]) == {"sqlite", "postgres"}
    by_condition = {s["if"]: s for s in steps_of(job) if "if" in s}
    assert by_condition["matrix.database == 'sqlite'"]["run"].startswith("pytest")
    assert by_condition["matrix.database == 'postgres'"]["run"].startswith("pytest")


def test_the_postgres_run_is_pointed_at_the_service_and_runs_everything(workflow):
    job = workflow["jobs"]["test"]
    step = next(s for s in steps_of(job) if s.get("if") == "matrix.database == 'postgres'")
    url = step["env"]["L_SPACE_TEST_POSTGRES_URL"]
    assert url.startswith("postgresql+psycopg://")
    assert step["env"]["L_SPACE_TEST_DATABASE"] == "postgres"
    service = job["services"]["postgres"]
    env = service["env"]
    assert f"{env['POSTGRES_USER']}:{env['POSTGRES_PASSWORD']}@127.0.0.1:5432/{env['POSTGRES_DB']}" in url
    assert "5432:5432" in service["ports"]
    assert "pg_isready" in service["options"]  # the job waits for the server
    assert "--encoding=UTF8" in env["POSTGRES_INITDB_ARGS"]


def test_the_sqlite_run_does_not_see_a_postgres_url(workflow):
    job = workflow["jobs"]["test"]
    step = next(s for s in steps_of(job) if s.get("if") == "matrix.database == 'sqlite'")
    assert "env" not in step and "env" not in job  # nothing leaks in, so Postgres cases skip


def test_one_failing_database_does_not_hide_the_other(workflow):
    assert workflow["jobs"]["test"]["strategy"]["fail-fast"] is False


def test_it_runs_on_pushes_to_the_long_lived_branches_and_on_pull_requests(workflow):
    on = workflow.get(True, workflow.get("on"))  # YAML reads a bare `on` as the boolean True
    assert set(on["push"]["branches"]) == {"main", "multi-user"}
    assert "pull_request" in on


def test_the_token_is_read_only_and_actions_are_pinned_to_a_major_version(workflow):
    assert workflow["permissions"] == {"contents": "read"}
    for job in workflow["jobs"].values():
        for step in steps_of(job):
            if "uses" in step:
                assert "@v" in step["uses"]
