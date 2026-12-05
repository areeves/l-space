# Two images from one file. `docker compose` builds the last stage, `runtime`: the app and
# nothing else. `docker build --target dev .` adds the tests, the evals, the sample library and
# the dev tools (pytest, ruff) for running them in a container.
#
# Every dependency is installed at the exact version in constraints.txt (`make lock` rewrites
# it), so a rebuild next month is the same software.

FROM python:3.12-slim AS base

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1
WORKDIR /app

COPY constraints.txt pyproject.toml README.md alembic.ini ./
COPY src ./src


FROM base AS dev

RUN pip install -c constraints.txt ".[dev]"

COPY data/sample ./data/sample
COPY evals ./evals
COPY tests ./tests

EXPOSE 8000
CMD ["uvicorn", "l_space.main:app", "--host", "0.0.0.0", "--port", "8000", "--workers", "1"]


FROM base AS runtime

# The Postgres driver is included so the same image runs on either database.
RUN pip install -c constraints.txt ".[postgres]" \
    && useradd --system --uid 10001 --no-create-home --shell /usr/sbin/nologin lspace \
    && mkdir -p /app/data \
    && chown lspace /app/data

# Not root. /app/data is the one place the app writes (SQLite); mount a volume there.
USER lspace

EXPOSE 8000

# The app answers /health only to a Host it allows, so the check sends one (see healthcheck.py).
HEALTHCHECK --interval=30s --timeout=5s --start-period=30s --retries=3 \
    CMD ["python", "-m", "l_space.healthcheck"]

# One worker only: the limits on the model, logins and imports are kept in the process's memory.
CMD ["uvicorn", "l_space.main:app", "--host", "0.0.0.0", "--port", "8000", "--workers", "1"]
