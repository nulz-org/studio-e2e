STUDIO_DIR ?= ../studio
STUDIO_PYTHON ?= $(STUDIO_DIR)/tmp/qt-test-env/bin/python
QPA_PLATFORM ?= offscreen
ARTIFACTS_DIR ?= artifacts

.PHONY: sync lint format-check test-unit test-e2e test-all clean

sync:
	uv sync

lint:
	uv run ruff check .
	uv run ruff format --check .

format-check:
	uv run ruff format --check .

test-unit:
	uv run pytest -q tests --studio-dir "$(STUDIO_DIR)" --studio-python "$(STUDIO_PYTHON)"

test-e2e:
	uv run pytest -q suites \
		--studio-dir "$(STUDIO_DIR)" \
		--studio-python "$(STUDIO_PYTHON)" \
		--qpa-platform "$(QPA_PLATFORM)" \
		--artifacts-dir "$(ARTIFACTS_DIR)"

test-all: lint test-unit test-e2e

clean:
	rm -rf "$(ARTIFACTS_DIR)" .pytest_cache .ruff_cache
