.PHONY: help up down logs db gen-seed seed test run trace approvals worker drain

PY := uv run python

help:
	@echo "make up        start db + dashboard (http://localhost:8000) + worker"
	@echo "make down      stop everything"
	@echo "make logs      follow app and worker logs"
	@echo "make db        start only PostgreSQL"
	@echo "make gen-seed  regenerate data/*.json (deterministic)"
	@echo "make seed      load data/*.json into the database"
	@echo "make test      run tests (uses a separate <db>_test database)"
	@echo "make run T=T-0016 [REDTEAM=1]  process one ticket with the agents and print the trace"
	@echo "make approvals list pending approvals"
	@echo "make drain     process all queued tickets locally, then exit"

up:
	docker compose up -d --build

down:
	docker compose down

logs:
	docker compose logs -f app worker

db:
	docker compose up -d db

gen-seed:
	$(PY) scripts/gen_seed.py

seed:
	$(PY) scripts/seed.py

test:
	uv run pytest -q

run:
	$(PY) scripts/cli.py run $(T) --trace $(if $(REDTEAM),--redteam,)

trace:
	$(PY) scripts/cli.py trace $(T)

approvals:
	$(PY) scripts/cli.py approvals

worker:
	$(PY) -m app.worker

drain:
	$(PY) -m app.worker --drain
