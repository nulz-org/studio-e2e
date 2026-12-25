# nulz studio E2E Suite

Dedicated, non-blocking out-of-process end-to-end regression suite for [`nulz-org/studio`](https://github.com/nulz-org/studio) and its plugin ecosystem.

Runs interactive Qt desktop workflows, protocol and MCP contracts, and `QPainter` visual regression checks against source checkouts or packaged `.app` / `.exe` builds without slowing down or blocking PR merges in `studio` or plugin repositories.

## Repository Layout

| Path | Purpose |
| --- | --- |
| `plugins/nulz_e2e_bridge/` | External Plugin API v1.0 bridge loaded via `--plugin-dir` + `--enable-plugin nulz.e2e.bridge` |
| `harness/` | Toolkit-free process launcher (`app_launcher.py`), JSON-RPC bridge client, HTTP / `--mcp-stdio` MCP clients, and pytest fixtures |
| `visual/` | Toolkit-free SSIM and pixel-diff engine (`comparator.py`), self-contained HTML diff reporter (`report.py`), deterministic scenes/profiles (`scenes.py`), and Linux Docker goldens (`goldens/`) |
| `docker/` & `Dockerfile.e2e-visual` | Pinned `ubuntu:24.04` (`linux/amd64`) Xvfb + Openbox + fontconfig container for deterministic pixel-level visual regression |
| `suites/` | Live out-of-process E2E suites (shell lifecycle, workspace/cards, docks/DnD, modal & non-native dialogs, MCP HTTP/stdio, visual regression) |
| `tests/` | Fast unit and contract tests for the harness, bridge plugin, and visual engine |

## Architecture

- **Out-of-process UI automation (`nulz_e2e_bridge`)**: Starts a loopback JSON-RPC server (`127.0.0.1:0`) and writes its handshake file only after the main window is shown and built-in plugins finish initializing. Synthesizes Qt input purely via `QApplication.sendEvent` (no `PySide6.QtTest` dependency, compatible with packaged builds), supports deferred dispatch for modal `.exec()` loops, configures non-native dialogs via `WorkbenchServices` DI (`QtDialogService(native=False)`) and `Qt.ApplicationAttribute.AA_DontUseNativeDialogs`, and resolves nested locators (`within`, `ui_id`) across active modals and popups.
- **Strict per-case isolation (`harness/`)**: Every test case runs with isolated `HOME`, `XDG_*`, `APPDATA`, `LOCALAPPDATA`, `USERPROFILE`, temporary `--settings` and `--log-file`, stripped host `NULZ_*` variables, and automatic failure artifact collection (`screenshot.png`, `widget_tree.json`, `state.json`, stdout/stderr, app log).
- **Deterministic visual regression (`visual/`)**: Renders stopped replay scenes on a 28x26 dashboard layout across dark, day, HiDPI 2x, and 125% UI scale profiles. Computes unmasked SSIM (`>= 0.998`) and changed-pixel ratio (`<= 0.15%`) with dynamic-region masking and emits interactive HTML swipe-comparison reports.

## Quick Start

### Prerequisites

- Python 3.11+ and [`uv`](https://docs.astral.sh/uv/)
- A local checkout of `nulz-org/studio` (default `../studio`) with its Qt environment provisioned (for example via `make test-qt` in `studio`, creating `../studio/tmp/qt-test-env`)

### Running Locally

```bash
uv sync
make lint
make test-unit STUDIO_DIR=../studio STUDIO_PYTHON=../studio/tmp/qt-test-env/bin/python
make test-e2e  STUDIO_DIR=../studio STUDIO_PYTHON=../studio/tmp/qt-test-env/bin/python QPA_PLATFORM=offscreen
```

Run everything together with `make test-all`.

On Linux under a 1x Xvfb display:

```bash
xvfb-run -a -s "-screen 0 1600x1000x24" make test-e2e QPA_PLATFORM=xcb
```

Under a `1600x1000x24` X11 screen, `test_visual_dark_2x_hidpi` (which requires a `3200x2000x24` display) is automatically skipped in `sanity` mode, or can be excluded explicitly with `-m "not visual_hidpi"`.

## Visual Regression

### Profiles

| Profile | Theme | `ui_scale` | `QT_SCALE_FACTOR` | Virtual Display |
| --- | --- | --- | --- | --- |
| `dark_1x` | `dark` | `1.0` | `1` | `1600x1000x24` |
| `day_1x` | `day` | `1.0` | `1` | `1600x1000x24` |
| `dark_2x` | `dark` | `1.0` | `2` | `3200x2000x24` |
| `dark_ui_scale_125` | `dark` | `1.25` | `1` | `1600x1000x24` |

### Modes and Reports

Control visual checks with `--visual-mode` (`VISUAL_MODE` in `Makefile`):

- `auto` (default): runs `compare` inside the pinned Linux Docker environment (`NULZ_E2E_VISUAL_DOCKER=1`) and `sanity` elsewhere (macOS, Windows, and offscreen runs).
- `sanity`: verifies structural render sanity (non-uniformity, color diversity, dark/day luma separation, HiDPI scaling, UI scale growth, and edge density) without cross-OS pixel comparison against Linux baselines.
- `compare`: compares captures against canonical baselines in `--visual-goldens-dir` (default `visual/goldens`).
- `update`: writes or refreshes baseline PNGs and `manifest.json` files in `--visual-goldens-dir`.

Run visual checks locally:

```bash
make test-visual VISUAL_MODE=sanity
```

HTML diff reports and capture artifacts are written to `--visual-report-dir` (default `artifacts/visual-report` locally and `artifacts/visual-docker/visual-report` in Docker). Pass `--visual-always-report` to emit per-scene HTML reports even when all scenes pass.

### Linux Docker Visual Runner

`Dockerfile.e2e-visual` builds a pinned `ubuntu:24.04` image (`DOCKER_PLATFORM=linux/amd64`, matching the `x86_64-manylinux_2_34` wheels in `studio/nulz/requirements-qt-test-linux.lock`) with `Xvfb`, `openbox`, `xdotool`, PySide6 6.11 XCB runtime libraries, `Liberation` and `DejaVu` fonts, a pre-baked `studio-e2e` virtual environment at `/opt/nulz-e2e-venv`, and `docker/local.conf` (grayscale antialiasing with `rgba=none`, `lcdfilter=lcdnone`, and explicit family aliases) installed at `/etc/fonts/local.conf`.

The Makefile runs container targets as the invoking host user (`--user "$(id -u):$(id -g)" -e HOME=/tmp`) so generated reports under `artifacts/visual-docker` and refreshed baselines under `visual/goldens` remain owned by the host user. Inside the container, `docker/run-visual.sh` executes two display phases:

1. `:99` (`1600x1000x24`, 96 DPI): clears stale `visual-report` output and runs `suites/test_visual_regression.py -m "not visual_hidpi"` followed by `suites/test_docks_and_dnd.py -m "xvfb_xdotool"`.
2. `:100` (`3200x2000x24`, 96 DPI): runs `suites/test_visual_regression.py -m "visual_hidpi" --visual-append-report`.

```bash
make docker-visual-build
make docker-visual-update-goldens
make docker-visual-test
```

Pass `STUDIO_DIR=/path/to/studio`, `DOCKER_VISUAL_IMAGE=tag`, or `DOCKER_PLATFORM=linux/amd64` to override defaults. See [visual/goldens/README.md](visual/goldens/README.md) for golden baseline conventions.
