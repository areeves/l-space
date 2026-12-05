"""The Dockerfile's two images, the pinned dependencies and what compose does with them."""

import re
import tomllib
from pathlib import Path

import pytest

yaml = pytest.importorskip("yaml")

from test_deployment_files import Reset, load_compose

ROOT = Path(__file__).parent.parent


def stages() -> dict[str, str]:
    """Dockerfile text of each build stage, by name, in file order."""
    text = (ROOT / "Dockerfile").read_text()
    found = re.split(r"^FROM .* AS (\w+)$", text, flags=re.MULTILINE)
    return dict(zip(found[1::2], found[2::2], strict=True))


def names(requirements: list[str]) -> set[str]:
    return {re.split(r"[\[<>=!~; ]", r, maxsplit=1)[0].lower().replace("_", "-") for r in requirements}


def test_there_are_a_dev_and_a_runtime_stage_and_runtime_is_the_one_compose_builds():
    assert list(stages())[-1] == "runtime"  # the default target is the last stage
    assert {"base", "dev", "runtime"} <= set(stages())
    app = yaml.safe_load((ROOT / "compose.yaml").read_text())["services"]["app"]
    assert app["build"]["target"] == "runtime"


def test_the_runtime_image_has_no_dev_tools_tests_or_evals():
    runtime = stages()["runtime"]
    assert "[dev]" not in runtime
    assert not re.search(r"^COPY .*(tests|evals|data)", runtime, flags=re.MULTILINE)
    assert "[postgres]" in runtime
    dev = stages()["dev"]
    assert "[dev]" in dev
    for folder in ["tests", "evals", "data/sample"]:
        assert f"COPY {folder} " in dev


def test_the_runtime_image_runs_as_a_non_root_user_with_one_worker_and_a_healthcheck():
    runtime = stages()["runtime"]
    user = re.search(r"^USER (\S+)$", runtime, flags=re.MULTILINE).group(1)
    assert user not in {"root", "0"}
    assert "useradd" in runtime and "chown" in runtime  # the user can write the data folder
    assert re.search(r"^HEALTHCHECK .*\\\n\s+CMD \[.*l_space\.healthcheck", runtime, flags=re.MULTILINE)
    assert '"--workers", "1"' in runtime


def test_every_install_uses_the_pinned_versions():
    for name in ["dev", "runtime"]:
        assert "pip install -c constraints.txt" in stages()[name]
    assert "COPY constraints.txt" in stages()["base"]


def test_constraints_pin_every_dependency_exactly():
    pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]
    wanted = names(pyproject["dependencies"])
    for extra in pyproject["optional-dependencies"].values():
        wanted |= names(extra)
    lines = [
        line
        for line in (ROOT / "constraints.txt").read_text().splitlines()
        if line and not line.startswith("#")
    ]
    assert all(re.fullmatch(r"[A-Za-z0-9_.-]+==[0-9][^=<>~ ]*", line) for line in lines)
    pinned = {line.split("==")[0].lower().replace("_", "-") for line in lines}
    assert wanted <= pinned
    assert "opentelemetry-api" in pinned  # capped in pyproject, so the pin must satisfy that
    otel = next(line for line in lines if line.startswith("opentelemetry-api=="))
    major, minor = map(int, otel.split("==")[1].split(".")[:2])
    assert (major, minor) < (1, 46)


def test_ollama_is_pinned_to_a_version_not_latest():
    ollama = yaml.safe_load((ROOT / "compose.yaml").read_text())["services"]["ollama"]
    assert re.fullmatch(r"ollama/ollama:\d+\.\d+\.\d+", ollama["image"])


def test_the_apps_data_is_a_named_volume_the_non_root_user_can_use():
    compose = yaml.safe_load((ROOT / "compose.yaml").read_text())
    volume = next(v for v in compose["services"]["app"]["volumes"] if v.endswith(":/app/data"))
    assert not volume.startswith(".")  # a bind mount would be owned by the host user
    assert volume.split(":")[0] in compose["volumes"]


def test_the_build_context_keeps_databases_out_but_the_sample_in():
    lines = (ROOT / ".dockerignore").read_text().splitlines()
    assert "data/*" in lines and "!data/sample" in lines
    assert ".env" in lines and ".git" in lines


# --- what is reachable from the host ---------------------------------------------------------

COMPOSE_FILES = sorted(p.name for p in ROOT.glob("compose*.yaml"))


def published(name: str, service: str) -> list[str]:
    ports = load_compose(name).get("services", {}).get(service, {}).get("ports", [])
    return [] if isinstance(ports, Reset) else [str(p) for p in ports]


def test_ollama_is_not_published_by_the_base_file():
    assert published("compose.yaml", "ollama") == []


def test_the_only_ollama_port_anywhere_is_on_the_hosts_loopback():
    mappings = [(f, p) for f in COMPOSE_FILES for p in published(f, "ollama")]
    assert mappings == [("compose.ollama-host.yaml", "127.0.0.1:11434:11434")]


def test_the_database_is_published_nowhere():
    assert [(f, p) for f in COMPOSE_FILES for p in published(f, "db")] == []


def test_the_app_is_published_by_the_base_file_and_unpublished_behind_the_proxy():
    assert published("compose.yaml", "app") == ["8000:8000"]
    assert isinstance(load_compose("compose.proxy.yaml")["services"]["app"]["ports"], Reset)
