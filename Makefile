STUDIO_DIR ?= ../studio
STUDIO_PYTHON ?= $(STUDIO_DIR)/tmp/qt-test-env/bin/python
QPA_PLATFORM ?= offscreen
ARTIFACTS_DIR ?= artifacts
VISUAL_MODE ?= auto
VISUAL_GOLDENS_DIR ?= visual/goldens
VISUAL_REPORT_DIR ?= $(ARTIFACTS_DIR)/visual-report
DOCKER_VISUAL_IMAGE ?= nulz-studio-e2e-visual:local
DOCKER_PLATFORM ?= linux/amd64

.PHONY: sync lint format-check test-unit test-e2e test-visual docker-visual-build docker-visual-test docker-visual-update-goldens test-all clean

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

test-visual:
	uv run pytest -q suites/test_visual_regression.py \
		--studio-dir "$(STUDIO_DIR)" \
		--studio-python "$(STUDIO_PYTHON)" \
		--qpa-platform "$(QPA_PLATFORM)" \
		--artifacts-dir "$(ARTIFACTS_DIR)" \
		--visual-mode "$(VISUAL_MODE)" \
		--visual-goldens-dir "$(VISUAL_GOLDENS_DIR)" \
		--visual-report-dir "$(VISUAL_REPORT_DIR)"

docker-visual-build:
	docker build --platform "$(DOCKER_PLATFORM)" -f Dockerfile.e2e-visual -t "$(DOCKER_VISUAL_IMAGE)" .

docker-visual-test:
	docker run --rm \
		--platform "$(DOCKER_PLATFORM)" \
		--user "$$(id -u):$$(id -g)" \
		-e HOME=/tmp \
		-v "$(abspath $(STUDIO_DIR)):/workspace/studio:ro" \
		-v "$(CURDIR):/workspace/studio-e2e" \
		"$(DOCKER_VISUAL_IMAGE)" --mode compare

docker-visual-update-goldens:
	docker run --rm \
		--platform "$(DOCKER_PLATFORM)" \
		--user "$$(id -u):$$(id -g)" \
		-e HOME=/tmp \
		-v "$(abspath $(STUDIO_DIR)):/workspace/studio:ro" \
		-v "$(CURDIR):/workspace/studio-e2e" \
		"$(DOCKER_VISUAL_IMAGE)" --mode update

test-all: lint test-unit test-e2e

clean:
	rm -rf "$(ARTIFACTS_DIR)" .pytest_cache .ruff_cache
