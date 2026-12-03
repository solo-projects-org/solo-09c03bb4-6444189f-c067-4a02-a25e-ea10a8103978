.PHONY: help install test run demo concurrency backfill-demo backfill-concurrency compose-config

PYTHON ?= python3
BASE_URL ?= http://127.0.0.1:8000

help:
	@echo "Targets:"
	@echo "  install              create venv and install runtime+test deps"
	@echo "  test                 run pytest suite"
	@echo "  run                  run uvicorn locally on :8000 (SKYWATCH_DB=data/dev.db)"
	@echo "  demo                 run stdlib trial against $(BASE_URL)"
	@echo "  concurrency          run 8s concurrency soak against $(BASE_URL)"
	@echo "  backfill-demo        run historical-backfill stdlib trial against $(BASE_URL)"
	@echo "  backfill-concurrency run 8s backfill concurrency soak against $(BASE_URL)"
	@echo "  compose-config       validate docker-compose.yml"

install:
	$(PYTHON) -m venv .venv
	. .venv/bin/activate && pip install -r requirements.txt pytest httpx

test:
	$(PYTHON) -m pytest -q

run:
	SKYWATCH_DB=data/dev.db $(PYTHON) -m uvicorn app.main:app --host 127.0.0.1 --port 8000

demo:
	$(PYTHON) examples/demo_stdlib.py $(BASE_URL)

concurrency:
	$(PYTHON) scripts/concurrency_check.py $(BASE_URL) 8

backfill-demo:
	$(PYTHON) examples/backfill_demo.py $(BASE_URL)

backfill-concurrency:
	$(PYTHON) scripts/backfill_concurrency_check.py $(BASE_URL) 8

compose-config:
	docker compose -f docker-compose.yml config
