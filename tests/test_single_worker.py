"""The app's limits are per process, so it refuses to run as one of several workers."""

import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from l_space.main import create_app, require_single_worker

VARIABLES = ["WEB_CONCURRENCY", "UVICORN_WORKERS"]


@pytest.mark.parametrize("name", VARIABLES)
@pytest.mark.parametrize("value", ["2", "8", " 3 "])
def test_more_than_one_worker_is_refused(name, value):
    with pytest.raises(RuntimeError, match=f"one worker only, but {name} is {value.strip()}"):
        require_single_worker({name: value})


@pytest.mark.parametrize("name", VARIABLES)
@pytest.mark.parametrize("value", ["1", " 1 ", "0", ""])
def test_one_worker_or_no_setting_is_fine(name, value):
    require_single_worker({name: value})
    require_single_worker({})


@pytest.mark.parametrize("name", VARIABLES)
@pytest.mark.parametrize("value", ["two", "1.5"])
def test_a_value_that_is_not_a_number_is_refused_by_name(name, value):
    with pytest.raises(RuntimeError, match=f"{name} must be a whole number"):
        require_single_worker({name: value})


def test_one_good_variable_does_not_excuse_the_other():
    with pytest.raises(RuntimeError, match="UVICORN_WORKERS"):
        require_single_worker({"WEB_CONCURRENCY": "1", "UVICORN_WORKERS": "4"})


@pytest.mark.parametrize("name", VARIABLES)
def test_the_app_refuses_to_start_and_leaves_the_database_alone(tmp_path, monkeypatch, name):
    db = tmp_path / "t.db"
    monkeypatch.setenv("L_SPACE_DB_PATH", str(db))
    monkeypatch.setenv(name, "2")
    with pytest.raises(RuntimeError, match="one worker only"), TestClient(create_app()):
        pytest.fail("the app started")
    assert not db.exists()


def test_every_docker_image_runs_exactly_one_worker():
    dockerfile = (Path(__file__).parent.parent / "Dockerfile").read_text()
    lines = [line for line in dockerfile.splitlines() if line.startswith("CMD ")]
    assert len(lines) == 2  # the dev and the runtime image
    for line in lines:
        command = json.loads(line.removeprefix("CMD "))
        assert command[command.index("--workers") + 1] == "1"
