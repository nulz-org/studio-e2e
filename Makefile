SHELL := /bin/bash
UV ?= uv
UV_RUN ?= $(UV) run --frozen
STUDIO_DIR ?= ../studio
STUDIO_QT_ENV ?= $(STUDIO_DIR)/tmp/qt-test-env
STUDIO_PYTHON ?=
STUDIO_PYTHON_ARGS := $(if $(strip $(STUDIO_PYTHON)),--studio-python "$(STUDIO_PYTHON)",)
VQ_DIR ?= ../vq
PLUGIN_ZIP ?=
PLUGIN_PATH ?=
PLUGIN_ZIP_ARGS := $(if $(strip $(PLUGIN_ZIP)),--plugin-zip "$(PLUGIN_ZIP)",)
PLUGIN_PATH_ARGS := $(if $(strip $(PLUGIN_PATH)),--plugin-path "$(PLUGIN_PATH)",)
QPA_PLATFORM ?= offscreen
ARTIFACTS_DIR ?= artifacts
COVERAGE_DIR ?= $(ARTIFACTS_DIR)/coverage
COVERAGE_LAYERS ?= unit,qt,e2e,plugins
VQ_DIR_ARGS := $(if $(strip $(VQ_DIR)),--vq-dir "$(VQ_DIR)",)
VISUAL_MODE ?= auto
VISUAL_GOLDENS_DIR ?= visual/goldens
VISUAL_REPORT_DIR ?= $(ARTIFACTS_DIR)/visual-report
PERF_MODE ?= enforce
PERF_REPORT_DIR ?= $(ARTIFACTS_DIR)/perf
PERF_APPEND_REPORT ?= 0
PERF_VQ_APPEND_REPORT ?= 1
PERF_APPEND_ARGS := $(if $(filter 1 true yes,$(PERF_APPEND_REPORT)),--perf-append-report,)
PERF_VQ_APPEND_ARGS := $(if $(filter 1 true yes,$(PERF_VQ_APPEND_REPORT)),--perf-append-report,)
DOCKER_VISUAL_IMAGE ?= nulz-studio-e2e-visual:local
DOCKER_PLATFORM ?= linux/amd64

.PHONY: help sync check static-check lint format-check typecheck typecheck-bridge typecheck-lab-plugins check-deps check-deadcode check-file-limits check-shell check-workflows check-toml hooks-install test-unit test-e2e test-plugin-conformance test-plugin-vq test-plugins test-visual test-perf test-perf-vq coverage coverage-report docker-visual-build docker-visual-test docker-visual-update-goldens test-all clean

help:
	@echo "nulz studio E2E targets:"
	@echo "  make check              Run full static analysis (ruff, format, ty, deptry, vulture, file-limits, shellcheck, actionlint, tombi)"
	@echo "  make static-check       Alias for make check"
	@echo "  make lint               Run ruff check across the repository"
	@echo "  make format-check       Run ruff format --check across the repository"
	@echo "  make typecheck          Run strict ty type checking on toolkit-free harness, visual, lab, tests, suites, and scripts"
	@echo "  make typecheck-bridge   Run strict ty type checking on plugins/nulz_e2e_bridge against STUDIO_QT_ENV/STUDIO_PYTHON"
	@echo "  make typecheck-lab-plugins Run strict ty type checking on lab/plugins against STUDIO_DIR"
	@echo "  make check-deps         Run deptry dependency checks"
	@echo "  make check-deadcode     Run vulture dead-code detection"
	@echo "  make check-file-limits  Enforce [tool.file_limits] physical line-count limits"
	@echo "  make check-shell        Run shellcheck on tracked and untracked shell scripts"
	@echo "  make check-workflows    Run actionlint (with shellcheck) on GitHub Actions workflows"
	@echo "  make check-toml         Run tombi lint across tracked TOML files"
	@echo "  make hooks-install      Install local pre-commit hooks from .pre-commit-config.yaml"
	@echo "  make test-unit          Run unit and contract tests under tests/"
	@echo "  make test-e2e           Run live out-of-process E2E suites under suites/"
	@echo "  make test-plugin-conformance Run universal plugin conformance suite under plugin_suites/_conformance/"
	@echo "  make test-plugin-vq     Run deep nulz.vq plugin regression suite under plugin_suites/vq/"
	@echo "  make test-plugins       Run all plugin conformance and ecosystem suites under plugin_suites/"
	@echo "  make test-visual        Run visual regression suite"
	@echo "  make test-perf          Run core out-of-process performance regression suite under perf_suites/core/"
	@echo "  make test-perf-vq       Run nulz.vq out-of-process performance regression suite under perf_suites/vq/"
	@echo "  make coverage           Collect multi-layer coverage (COVERAGE_LAYERS=$(COVERAGE_LAYERS)) and generate reports"
	@echo "  make coverage-report    Rebuild coverage reports from existing data under COVERAGE_DIR"
	@echo "  make test-all           Run check, typecheck-bridge, typecheck-lab-plugins, test-unit, and test-e2e"

sync:
	$(UV) sync

lint:
	$(UV_RUN) ruff check .

format-check:
	$(UV_RUN) ruff format --check .

typecheck:
	$(UV_RUN) ty check --exclude plugins/nulz_e2e_bridge --exclude lab/plugins
	$(UV_RUN) ty check --python-platform win32 --exclude plugins/nulz_e2e_bridge --exclude lab/plugins

STUDIO_SDK_SRC := $(STUDIO_DIR)/packages/nulz-studio-sdk/src
STUDIO_SDK_TY_ARGS := $(if $(wildcard $(STUDIO_SDK_SRC)),--extra-search-path "$(STUDIO_SDK_SRC)",)

typecheck-bridge:
	$(UV_RUN) ty check --python "$(if $(strip $(STUDIO_PYTHON)),$(STUDIO_PYTHON),$(STUDIO_QT_ENV))" $(STUDIO_SDK_TY_ARGS) --extra-search-path "$(STUDIO_DIR)" plugins/nulz_e2e_bridge

typecheck-lab-plugins:
	$(UV_RUN) ty check $(STUDIO_SDK_TY_ARGS) --extra-search-path "$(STUDIO_DIR)" lab/plugins
	$(UV_RUN) ty check --python-platform win32 $(STUDIO_SDK_TY_ARGS) --extra-search-path "$(STUDIO_DIR)" lab/plugins

check-deps:
	$(UV_RUN) deptry .

check-deadcode:
	$(UV_RUN) vulture

check-file-limits:
	$(UV_RUN) python scripts/check_file_limits.py

check-shell:
	@set -euo pipefail; \
	files=(); \
	if git rev-parse --is-inside-work-tree >/dev/null 2>&1; then \
		while IFS= read -r -d '' f; do \
			[[ -f "$$f" && ! -L "$$f" ]] && files+=("$$f"); \
		done < <(git ls-files -z --cached --others --exclude-standard -- '*.sh'); \
	else \
		while IFS= read -r -d '' f; do \
			[[ -f "$$f" && ! -L "$$f" ]] && files+=("$$f"); \
		done < <(find . -path './.git' -prune -o -path './.venv' -prune -o -path './artifacts' -prune -o -path './tmp' -prune -o -type f -name '*.sh' -print0); \
	fi; \
	if (( $${#files[@]} > 0 )); then \
		$(UV_RUN) shellcheck -- "$${files[@]}"; \
	fi

check-workflows:
	$(UV_RUN) actionlint -shellcheck shellcheck

check-toml:
	$(UV_RUN) tombi lint --offline --error-on-warnings

static-check: lint format-check typecheck check-deps check-deadcode check-file-limits check-shell check-workflows check-toml

check: static-check

hooks-install:
	$(UV_RUN) pre-commit install

test-unit:
	$(UV_RUN) pytest -q tests --studio-dir "$(STUDIO_DIR)" $(STUDIO_PYTHON_ARGS)

test-e2e:
	$(UV_RUN) pytest -q suites \
		--studio-dir "$(STUDIO_DIR)" \
		$(STUDIO_PYTHON_ARGS) \
		--qpa-platform "$(QPA_PLATFORM)" \
		--artifacts-dir "$(ARTIFACTS_DIR)"

test-plugin-conformance:
	$(UV_RUN) pytest -q plugin_suites/_conformance \
		--studio-dir "$(STUDIO_DIR)" \
		$(STUDIO_PYTHON_ARGS) \
		--vq-dir "$(VQ_DIR)" \
		$(PLUGIN_ZIP_ARGS) \
		$(PLUGIN_PATH_ARGS) \
		--qpa-platform "$(QPA_PLATFORM)" \
		--artifacts-dir "$(ARTIFACTS_DIR)"

test-plugin-vq:
	$(UV_RUN) pytest -q plugin_suites/vq \
		--studio-dir "$(STUDIO_DIR)" \
		$(STUDIO_PYTHON_ARGS) \
		--vq-dir "$(VQ_DIR)" \
		$(PLUGIN_ZIP_ARGS) \
		$(PLUGIN_PATH_ARGS) \
		--qpa-platform "$(QPA_PLATFORM)" \
		--artifacts-dir "$(ARTIFACTS_DIR)"

test-plugins:
	$(UV_RUN) pytest -q plugin_suites \
		--studio-dir "$(STUDIO_DIR)" \
		$(STUDIO_PYTHON_ARGS) \
		--vq-dir "$(VQ_DIR)" \
		$(PLUGIN_ZIP_ARGS) \
		$(PLUGIN_PATH_ARGS) \
		--qpa-platform "$(QPA_PLATFORM)" \
		--artifacts-dir "$(ARTIFACTS_DIR)"

test-visual:
	$(UV_RUN) pytest -q suites/test_visual_regression.py suites/test_visual_rom_builder.py \
		--studio-dir "$(STUDIO_DIR)" \
		$(STUDIO_PYTHON_ARGS) \
		--qpa-platform "$(QPA_PLATFORM)" \
		--artifacts-dir "$(ARTIFACTS_DIR)" \
		--visual-mode "$(VISUAL_MODE)" \
		--visual-goldens-dir "$(VISUAL_GOLDENS_DIR)" \
		--visual-report-dir "$(VISUAL_REPORT_DIR)"

test-perf:
	$(UV_RUN) pytest -q perf_suites/core \
		--studio-dir "$(STUDIO_DIR)" \
		$(STUDIO_PYTHON_ARGS) \
		--qpa-platform "$(QPA_PLATFORM)" \
		--artifacts-dir "$(ARTIFACTS_DIR)" \
		--perf-mode "$(PERF_MODE)" \
		--perf-report-dir "$(PERF_REPORT_DIR)" \
		$(PERF_APPEND_ARGS)

test-perf-vq:
	$(UV_RUN) pytest -q perf_suites/vq \
		--studio-dir "$(STUDIO_DIR)" \
		$(STUDIO_PYTHON_ARGS) \
		--vq-dir "$(VQ_DIR)" \
		$(PLUGIN_ZIP_ARGS) \
		$(PLUGIN_PATH_ARGS) \
		--qpa-platform "$(QPA_PLATFORM)" \
		--artifacts-dir "$(ARTIFACTS_DIR)" \
		--perf-mode "$(PERF_MODE)" \
		--perf-report-dir "$(PERF_REPORT_DIR)" \
		$(PERF_VQ_APPEND_ARGS)

coverage:
	$(UV_RUN) python scripts/measure_coverage.py run \
		--layers "$(COVERAGE_LAYERS)" \
		--studio-dir "$(STUDIO_DIR)" \
		$(STUDIO_PYTHON_ARGS) \
		$(VQ_DIR_ARGS) \
		--qpa-platform "$(QPA_PLATFORM)" \
		--artifacts-dir "$(ARTIFACTS_DIR)" \
		--out "$(COVERAGE_DIR)"

coverage-report:
	$(UV_RUN) python scripts/measure_coverage.py report "$(COVERAGE_DIR)" \
		--studio-dir "$(STUDIO_DIR)" \
		$(STUDIO_PYTHON_ARGS) \
		--json-out "$(COVERAGE_DIR)/coverage.json" \
		--markdown-out "$(COVERAGE_DIR)/coverage.md" \
		--badges-dir "$(COVERAGE_DIR)/badges" \
		--html-dir "$(COVERAGE_DIR)/html"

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

test-all: check typecheck-bridge typecheck-lab-plugins test-unit test-e2e

clean:
	rm -rf "$(ARTIFACTS_DIR)" .pytest_cache .ruff_cache
