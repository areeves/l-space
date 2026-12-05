.PHONY: smoke lock install test lint migrate migration up up-postgres up-proxy down pull-model demo eval eval-validate

# Rewrite constraints.txt: the exact versions the Docker images install. Run on Python 3.12
# (the image's), in a clean virtual environment, after changing dependencies in pyproject.toml.
# Build and use the real Docker stack from the outside, then tear it down (own compose project;
# see scripts/smoke.sh for the variants: `make smoke MODE=postgres`, `MODE=proxy`, WITH_MODEL=1)
smoke:
	scripts/smoke.sh $(MODE)

lock:
	rm -rf .lock-env && python3.12 -m venv .lock-env
	.lock-env/bin/pip install -e ".[dev]"
	(head -2 constraints.txt; .lock-env/bin/pip freeze --exclude-editable | sort -f) > constraints.new
	mv constraints.new constraints.txt && rm -rf .lock-env

install:
	pip install -e ".[dev]"

test:
	pytest

lint:
	ruff check .

# Create or upgrade the database schema (the app and CLI also do this on start)
migrate:
	l-space migrate

# Write a new migration from the changes in library/tables.py: make migration m="add users"
migration:
	alembic revision --autogenerate -m "$(m)"

up:
	docker compose up --build

# The app on Postgres (needs POSTGRES_PASSWORD, letters and digits only; see compose.postgres.yaml)
up-postgres:
	docker compose -f compose.yaml -f compose.postgres.yaml up --build

# The app behind Caddy with TLS on ports 80 and 443 (set L_SPACE_DOMAIN; see compose.proxy.yaml)
up-proxy:
	docker compose -f compose.yaml -f compose.proxy.yaml up --build

down:
	docker compose down

pull-model:
	docker compose exec ollama ollama pull $${L_SPACE_OLLAMA_MODEL:-llama3.2}
	@if [ -n "$$L_SPACE_OLLAMA_ROUTER_MODEL" ]; then \
		docker compose exec ollama ollama pull $$L_SPACE_OLLAMA_ROUTER_MODEL; \
	fi

# Import the synthetic sample library and show a couple of exact queries
demo:
	l-space import data/sample/library.csv
	l-space series-gaps
	l-space narrators

# Check the eval dataset against the sample library (no model needed)
eval-validate:
	python evals/run.py --validate

# Run every eval question through the configured Ollama model
eval:
	python evals/run.py
