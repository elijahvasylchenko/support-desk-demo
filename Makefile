.PHONY: help up down logs db gen-seed seed eval eval-report test run trace approvals worker drain

PY := uv run python
# seed/eval run inside the app container (works right after `docker compose up`); LOCAL=1 uses uv instead
IN_APP := docker compose exec -T -e GIT_COMMIT=$(shell git rev-parse --short HEAD 2>/dev/null) app python
RUNNER := $(if $(LOCAL),$(PY),$(IN_APP))

help:
	@echo "make up        start db + dashboard (http://localhost:8000, sign in as admin / ADMIN_PASSWORD) + worker"
	@echo "make down      stop everything"
	@echo "make logs      follow app and worker logs"
	@echo "make db        start only PostgreSQL"
	@echo "make gen-seed  regenerate data/*.json (deterministic)"
	@echo "make seed      load data/*.json into the database (wipes agent runs)"
	@echo "make eval [ARGS='--limit 20' | ARGS=--resume]  run the eval, write reports/eval.md + eval.json"
	@echo "               (seed and eval run in the app container; add LOCAL=1 to run them with uv)"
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
	$(RUNNER) scripts/seed.py

eval:
	$(RUNNER) scripts/eval.py $(ARGS)

eval-report:
	$(RUNNER) scripts/eval.py --report-only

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
