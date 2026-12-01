FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app

COPY pyproject.toml README.md alembic.ini ./
COPY src ./src
RUN pip install --no-cache-dir .[dev]

COPY data/sample ./data/sample
COPY evals ./evals
COPY tests ./tests

EXPOSE 8000
# One worker only: the limits on the model, logins and imports are kept in the process's memory.
CMD ["uvicorn", "l_space.main:app", "--host", "0.0.0.0", "--port", "8000", "--workers", "1"]
