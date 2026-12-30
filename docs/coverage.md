# nulz studio Coverage

Live cross-platform coverage numbers are maintained automatically on the orphan [`coverage-data`](https://github.com/nulz-org/studio-e2e/tree/coverage-data) branch rather than committed as static snapshots on `master`.

## Live Reports

- **Full Markdown report** (totals, subsystem breakdown, lowest-covered runtime modules, and collected inputs): [`coverage.md` (`coverage-data`)](https://github.com/nulz-org/studio-e2e/blob/coverage-data/coverage.md)
- **Machine-readable summary**: [`coverage.json` (`coverage-data`)](https://github.com/nulz-org/studio-e2e/blob/coverage-data/coverage.json)
- **Shields.io endpoint payloads**: [`badges/` (`coverage-data`)](https://github.com/nulz-org/studio-e2e/tree/coverage-data/badges)
- **HTML report**: uploaded as the `e2e-coverage-report` artifact on every `E2E Nightly` and coverage-enabled `E2E On-Demand` workflow run.

## Scopes and Methodology

- **Unit (`tests/` + SDK)**: toolkit-free unit test suite in `nulz-org/studio`.
- **Qt (`qt_tests/`)**: offscreen Qt UI test suite in `nulz-org/studio`.
- **Studio Self (`unit + qt`)**: combined `nulz-org/studio` test suites.
- **E2E Suites (`suites/`)**: cross-platform out-of-process E2E suites (Linux XCB, macOS, Windows).
- **E2E Plugins (`plugin_suites/`)**: plugin conformance and `nulz.vq` ecosystem E2E suites.
- **E2E All (`e2e + plugins`)**: combined out-of-process E2E and plugin suites.
- **Total (`unit + qt + e2e + plugins`)**: union of all layers across `nulz` and `nulz_studio_sdk`.
- **Runtime-Only**: excludes build and packaging-only scripts (`nulz/_package_macos_validate.py`, `nulz/_package_windows_validate.py`, `nulz/package_locks.py`, `nulz/package_macos.py`, `nulz/package_windows.py`, `nulz/transport/j2534_bridge/build.py`).

## Automated Publishing Rules

CI updates `coverage-data` via `.github/workflows/_publish-coverage.yml` and `scripts/publish_coverage_branch.py` only when all of the following hold:

- The workflow runs on `nulz-org/studio-e2e@master` in source mode against `nulz-org/studio@master` and `nulz-org/vq@master` with no `pytest_args` filter.
- All cross-platform coverage layers (`studio-self-coverage`, `linux-e2e`, `macos-e2e`, `windows-e2e`, `plugin-suites-linux`) and the full E2E matrix succeed.
- The snapshot changed relative to the existing `coverage-data` branch (ignoring generation timestamps).

Each publish writes a single orphan commit with `--force-with-lease` so repository clone size does not grow with historical coverage JSON blobs.

## Local Collection

Collect and render reports locally without modifying any repository virtualenvs:

```bash
make coverage STUDIO_DIR=../studio VQ_DIR=../vq
make coverage-report STUDIO_DIR=../studio
```

To regenerate Shields.io badge payloads from an existing `coverage.json`:

```bash
uv run --frozen python scripts/measure_coverage.py badges artifacts/coverage/coverage.json --out artifacts/coverage/badges
```
