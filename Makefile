# Canonical checks: CI runs exactly these targets.
.PHONY: setup check lint typecheck test e2e schema run image

setup:            ## install the locked dev environment into .venv
	uv sync --frozen

check: lint typecheck test

lint:
	uv run --frozen ruff check src tests
	uv run --frozen ruff format --check src tests
	node --check src/yofun/static/app.js

typecheck:
	uv run --frozen mypy

test:             ## unit + HTTP tests; fails if nothing was collected
	uv run --frozen pytest -q

e2e:              ## real image + real OwnTone + fifo speaker (needs docker)
	./scripts/e2e.sh

schema:           ## refresh the tracked schema snapshot after adding a migration
	uv run --frozen python -c "from yofun.db import Database; d = Database(':memory:'); d.migrate(); open('src/yofun/migrations/schema.sql', 'w').write(d.schema_sql())"

run:              ## local dev server on http://127.0.0.1:8080 (browser output, you are admin)
	YOFUN_DATA_DIR=./data YOFUN_AUTH_MODE=dev YOFUN_DEV_EMAIL=dev@localhost.test uv run --frozen python -m yofun

image:
	docker build -t yofun:dev .
