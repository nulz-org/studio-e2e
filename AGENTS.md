# nulz studio E2E Suite - Contributor and Agent Rules

Repository: `nulz-org/studio-e2e`
Product: Dedicated non-blocking out-of-process E2E regression suite for `nulz studio` and its plugin ecosystem.

- If `AGENTS.local.md` exists in the repository root, read and apply it as machine-local rules alongside this file (re-read it after context compaction).

---

## Core Architectural Boundaries

1. **Isolated Bridge Plugin Directory**:
   - `plugins/` must contain only `nulz_e2e_bridge` (nested Python package layout, no symlinks or stray files).
   - Additional synthetic test plugins (for example virtual ECU test packs) belong in a dedicated directory such as `lab/plugins/` and are loaded selectively via `LaunchConfig.extra_plugin_dirs`.
   - Enforced automatically by `tests/test_bridge_plugin_contract.py`.

2. **Toolkit-Free Harness, Visual Engine, and Core Bridge Loading**:
   - Modules under `harness/`, `visual/`, and `tests/` must never import `PySide6`, `PySide6QtAds`, or `shiboken6`.
   - `plugins/nulz_e2e_bridge/` must remain toolkit-free on `load_core()` (no top-level Qt imports) and must never depend on `PySide6.QtTest` so it works inside packaged `.app` and `.exe` builds.

3. **Preserve Production Security Invariants**:
   - Never weaken `nulz-org/studio` production security boundaries (HTTPS allowlists, port 443 validation, SHA-256 verification, J2534 registry discovery, or CAN TX confirmation gates) for test convenience.

---

## Required Verification Gates

Run locally before opening a pull request:

| Gate | Command | Scope |
| --- | --- | --- |
| Static Analysis | `make check` (alias `make static-check`) | `ruff check`, `ruff format --check`, strict `ty` (host and `win32`, excluding `plugins/nulz_e2e_bridge` and `lab/plugins`), `deptry`, `vulture`, `scripts/check_file_limits.py`, `shellcheck`, `actionlint`, and `tombi` |
| Bridge Type Check | `make typecheck-bridge` | Strict `ty` check on `plugins/nulz_e2e_bridge` against `STUDIO_QT_ENV`/`STUDIO_PYTHON` and `STUDIO_DIR` |
| Lab Plugins Type Check | `make typecheck-lab-plugins` | Strict `ty` check on `lab/plugins` against `STUDIO_DIR` (host and `win32`) |
| Pre-commit Hooks | `make hooks-install` | Installs local Git hooks from `.pre-commit-config.yaml` |
| Unit & Contract Tests | `make test-unit` | `tests/` (harness, bridge plugin contract, bridge runtime contract, visual engine, virtual lab) |
| Live E2E Suites | `make test-e2e` | `suites/` against an isolated `nulz studio` subprocess |
| Full Suite | `make test-all` | Runs `check`, `typecheck-bridge`, `typecheck-lab-plugins`, `test-unit`, and `test-e2e` |

---

## Code Style & Git Conventions

- All repository code, docstrings, comments, documentation, and commit messages are written in clean, neutral, professional English using ASCII punctuation.
- Never commit or push directly to `master` (`master` is protected by a repository ruleset requiring pull requests). Always create a dedicated branch (for example, `feat/...`, `fix/...`, `docs/...`, `chore/...`) and merge via a pull request.
- Use Conventional Commits: `type(scope): concise present-tense description`.
- Write documentation and commit/PR descriptions as self-contained artifacts describing the current state, without process narrative or phase labels.
- Do not include AI, model, or tool attribution trailers or footers in commits, code, or documentation.
