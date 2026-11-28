UV ?= uv

.PHONY: install lint format typecheck test demo build check clean verify config-validate

install:
	$(UV) venv
	$(UV) pip install -e '.[dev]'

lint:
	$(UV) run ruff check .

format:
	$(UV) run ruff check --fix .

typecheck:
	$(UV) run mypy src

test:
	$(UV) run pytest -q

config-validate:
	$(UV) run model-cache config validate --config examples/config.yaml

demo:
	$(UV) run model-cache demo

build:
	$(UV) build

check: lint typecheck config-validate test

verify: lint typecheck config-validate test demo

clean:
	rm -rf build dist .pytest_cache .ruff_cache .mypy_cache .coverage htmlcov
	find . -type d -name __pycache__ -prune -exec rm -rf {} +
	find . -type f -name '*.py[co]' -delete
