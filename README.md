# nulz studio E2E Suite

Non-blocking end-to-end and visual regression suite for [`nulz-org/studio`](https://github.com/nulz-org/studio) and its plugin ecosystem.

## Overview

Tests launch `nulz studio` out of process against a source checkout or packaged build, drive the UI through an opt-in automation bridge plugin, and run each test case in an isolated workspace with automatic failure artifact capture.

| Path | Role |
| --- | --- |
| `plugins/nulz_e2e_bridge/` | External automation bridge plugin exposing a local JSON-RPC interface |
| `harness/` | Process launcher, bridge/MCP clients, and pytest fixtures |
| `lab/` | Out-of-process VirtualECU, mock CLI agent, catalog/updater builders, and test plugins |
| `visual/` | Visual diff engine, HTML report generator, scenes, and Linux baselines (`goldens/`) |
| `docker/` & `Dockerfile.e2e-visual` | Pinned Linux Docker environment for pixel-exact visual regression |
| `suites/` | End-to-end UI, MCP, and visual regression suites |
| `plugin_suites/` | Universal plugin conformance and `nulz.vq` ecosystem regression suites |
| `perf_suites/` | Out-of-process performance regression suites (`core/` and `vq/`) with JSON/Markdown reports |
| `tests/` | Unit and contract tests for the harness, bridge, and visual engine |

## Quick Start

Requires Python 3.11, [`uv`](https://docs.astral.sh/uv/), and a local [`nulz-org/studio`](https://github.com/nulz-org/studio) checkout (default `../studio`) with its Qt environment prepared (for example via `make test-qt` in `studio`).

```bash
uv sync
make test-all
```

Run individual targets as needed:

```bash
make check
make test-unit
make test-e2e QPA_PLATFORM=offscreen
make test-plugins VQ_DIR=../vq
make test-perf PERF_MODE=enforce
make test-perf-vq VQ_DIR=../vq PERF_MODE=enforce
make test-visual VISUAL_MODE=sanity
```

Override defaults with `STUDIO_DIR`, `STUDIO_PYTHON`, `VQ_DIR`, `PLUGIN_ZIP`, `PLUGIN_PATH`, or `QPA_PLATFORM` (see [Makefile](Makefile)).

## Visual Regression

Visual checks run in `sanity` mode locally (structural checks without cross-OS pixel diffing) and in `compare` mode inside the pinned Linux Docker image against baselines in `visual/goldens/`.

```bash
make docker-visual-build
make docker-visual-test
make docker-visual-update-goldens
```

HTML diff reports are written to `artifacts/visual-report/` locally or `artifacts/visual-docker/visual-report/` in Docker. See [visual/goldens/README.md](visual/goldens/README.md) for baseline conventions and profiles.

## Performance Regression

Performance suites under `perf_suites/core/` and `perf_suites/vq/` run independently of `make test-e2e` and `make test-plugins`. Use `PERF_MODE=enforce` (default) to gate deterministic invariants and freeze guardrails (keeping diagnostic metrics in `observe` and CPU budgets as soft warnings), or `PERF_MODE=observe` to record baseline metrics into `artifacts/perf/perf-report.json` and `artifacts/perf/perf-report.md` without failing pytest.

## Coverage

<!-- COVERAGE_SUMMARY_START -->
Latest measured snapshot (`nulz-org/studio@b9d510ff05b9`, 2026-12-28):

| Scope | Raw | Runtime-Only |
| --- | ---: | ---: |
| Studio Self (`unit + qt`) | 82.3% | 82.5% |
| E2E Suites (`suites/`) | 75.8% | 76.8% |
| E2E Plugins (`plugin_suites/`) | 39.4% | 40.0% |
| E2E All (`e2e + plugins`) | 76.6% | 77.6% |
| Total (`unit + qt + e2e + plugins`) | 87.7% | 88.1% |
<!-- COVERAGE_SUMMARY_END -->

See [docs/coverage.md](docs/coverage.md) for the full breakdown by subsystem and lowest-covered runtime modules.

Collect and report multi-layer coverage locally without modifying any repository virtualenvs:

```bash
make coverage STUDIO_DIR=../studio VQ_DIR=../vq
make coverage-report STUDIO_DIR=../studio
```

Nightly cross-platform coverage summaries (combining Linux, macOS, and Windows source runs) are published in the `E2E Nightly` workflow step summary and uploaded as the `e2e-coverage-report` artifact.

## CI Workflows

Non-blocking cross-platform runs live in `.github/workflows/e2e-nightly.yml` (daily scheduled matrix) and `.github/workflows/e2e-on-demand.yml` (manual dispatch supporting source refs, packaged release tags via `--studio-bin`, platform toggles, and extra pytest arguments).
