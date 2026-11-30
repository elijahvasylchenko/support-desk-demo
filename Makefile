.PHONY: help db gen-seed seed test run trace approvals

PY := uv run python

help:
	@echo "make db        start PostgreSQL (docker compose)"
	@echo "make gen-seed  regenerate data/*.json (deterministic)"
	@echo "make seed      load data/*.json into the database"
	@echo "make test      run tests (uses a separate <db>_test database)"
	@echo "make run T=T-0016 [REDTEAM=1]  process one ticket with the agents and print the trace"
	@echo "make approvals list pending approvals"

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
