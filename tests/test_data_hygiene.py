"""Guards for two checklist items that no feature test would notice rotting.

* Account deletion relies on ON DELETE CASCADE, so a new table that forgets its foreign key would
  quietly survive deletion. Every table must reach ``users`` through cascading keys.
* Secrets come from the environment only: none may be written into an image, a compose file or
  the example environment file.
"""

import re
from pathlib import Path

from l_space.library import tables

ROOT = Path(__file__).parent.parent


def _cascades_to(table, target: str) -> bool:
    return any(
        fk.column.table.name == target and fk.ondelete == "CASCADE" for fk in table.foreign_keys
    )


def test_every_table_is_removed_with_its_user():
    """users -> (sessions, ask_usage, books) directly; book children cascade from books."""
    for table in tables.metadata.sorted_tables:
        if table.name == "users":
            continue
        assert _cascades_to(table, "users") or _cascades_to(table, "books"), (
            f"{table.name} has no ON DELETE CASCADE path to users: account deletion would leave rows"
        )
    # and books itself must hang off users, or the book children would never be reached
    assert _cascades_to(tables.books, "users")


def test_the_dockerfile_bakes_in_no_secret():
    text = (ROOT / "Dockerfile").read_text()
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith(("ENV", "ARG")):
            assert not re.search(r"(?i)pass|secret|token|key|credential", stripped), stripped
        if stripped.startswith(("COPY", "ADD")):
            assert ".env" not in stripped.replace(".env.example", ""), stripped
    assert re.search(r"(?m)^\.env$", (ROOT / ".dockerignore").read_text())


def test_compose_files_hold_no_literal_secret():
    secret_key = re.compile(
        r"(?i)^\s*-?\s*[\w]*(password|secret|token|api_key)[\w]*\s*[:=]\s*(.+)$"
    )
    for path in sorted(ROOT.glob("compose*.y*ml")):
        for number, line in enumerate(path.read_text().splitlines(), 1):
            if line.lstrip().startswith("#"):
                continue
            found = secret_key.match(line)
            if found:
                value = found.group(2).strip().strip("\"'")
                assert value.startswith("${"), f"{path.name}:{number} has a literal secret: {line}"
            # a password inside a URL must also come from the environment
            for url in re.findall(r"\w+(?:\+\w+)?://[^\s:@/]+:([^@\s]+)@", line):
                assert url.startswith("${"), f"{path.name}:{number} has a password in a URL"


def test_the_example_environment_file_has_no_filled_secret():
    for number, line in enumerate((ROOT / ".env.example").read_text().splitlines(), 1):
        if line.lstrip().startswith("#") or "=" not in line:
            continue
        name, value = line.split("=", 1)
        if re.search(r"(?i)password|secret|token|key", name):
            assert value.strip() == "", f".env.example:{number} sets {name} to a value"
        assert not re.search(r"://[^\s:@/]+:[^@\s]+@", value), (
            f".env.example:{number} has a URL password"
        )
