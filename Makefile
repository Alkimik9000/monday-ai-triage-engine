.PHONY: setup lint typecheck test eval demo demo-vip demo-merge demo-trap run

UV ?= uv

setup:
	$(UV) sync --python 3.12

lint:
	$(UV) run ruff check src tests scripts
	$(UV) run ruff format --check src tests scripts

typecheck:
	$(UV) run mypy --strict src tests scripts

test:
	$(UV) run pytest -m "not monday_live" -v

eval:
	$(UV) run python scripts/run_evals.py --llm-mode deterministic

demo:
	$(UV) run python scripts/replay.py --scenario all

demo-vip:
	$(UV) run python scripts/replay.py --scenario vip

demo-merge:
	$(UV) run python scripts/replay.py --scenario merge

demo-trap:
	$(UV) run python scripts/replay.py --scenario trap

run:
	$(UV) run uvicorn triage_engine.main:app --host 127.0.0.1 --port 8000 --reload
