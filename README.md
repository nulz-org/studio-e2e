# nulz studio E2E Suite (`nulz-org/studio-e2e`)

Dedicated, non-blocking end-to-end regression suite for `nulz studio` and its plugin ecosystem.

## Architecture

- `plugins/nulz_e2e_bridge/`: External `nulz studio` plugin loaded via `--plugin-dir` + `--enable-plugin nulz.e2e.bridge`.
  - Runs a loopback JSON-RPC server (`127.0.0.1:0`) with delayed handshake (`NULZ_E2E_HANDSHAKE_FILE`) written only after the main window is shown and `rom_plugin` / `agent_plugin` finish initializing.
  - Supports `async_dispatch=True` for actions that enter nested modal `.exec()` event loops.
  - Synthesizes Qt input purely through `QApplication.sendEvent` (no `PySide6.QtTest` dependency, compatible with packaged `.app` / `.exe` builds).
  - Supports synthetic `QDragEnterEvent` / `QDragMoveEvent` / `QDropEvent` MIME drops (`DOCK_MIME_TYPE`, `CHANNEL_MIME_TYPE`) without `QDrag.exec()` event-loop deadlocks.
- `harness/`: Toolkit-free test harness (`app_launcher.py`, `bridge_client.py`, `mcp_client.py`, `fixtures.py`) providing strict per-case OS environment isolation, SUT lifecycle management, failure artifact collection, and direct HTTP / `--mcp-stdio` MCP clients.
- `suites/`: End-to-end test suites covering main shell, workspace/cards, DockHost/DnD, modal & non-native file/color dialogs, and MCP contracts.
- `tests/`: Fast unit and plugin-contract tests for the harness and bridge plugin.

## Running Locally

```bash
uv sync
make lint
make test-unit STUDIO_DIR=../studio STUDIO_PYTHON=../studio/tmp/qt-test-env/bin/python
make test-e2e  STUDIO_DIR=../studio STUDIO_PYTHON=../studio/tmp/qt-test-env/bin/python QPA_PLATFORM=offscreen
```

On Linux under Xvfb, run with `xvfb-run -a -s "-screen 0 1600x1000x24" make test-e2e QPA_PLATFORM=xcb`. Under a `1600x1000x24` XCB screen, `test_visual_dark_2x_hidpi` (which requires a `3200x2000x24` virtual display) is auto-skipped in `sanity` mode, or can be excluded explicitly with `-m "not visual_hidpi"`.

## Visual Regression (Phase 3)

Visual regression renders stopped replay scenes across four display and theme profiles:

- `dark_1x`: dark theme at 1x scale (`1600x1000x24` virtual display).
- `day_1x`: light/day theme at 1x scale (`1600x1000x24` virtual display).
- `dark_2x`: dark theme at `QT_SCALE_FACTOR=2` (`3200x2000x24` virtual display so a `1440x900` logical / `2880x1800` physical window fits with window-manager frame headroom and no clipping).
- `dark_ui_scale_125`: dark theme at 125% UI scale (`1600x1000x24` virtual display).

### Modes and Reports

Control visual checks with `--visual-mode` (`VISUAL_MODE` in `Makefile`):

- `auto` (default): runs `compare` inside the pinned Linux Docker environment (`NULZ_E2E_VISUAL_DOCKER=1`) and `sanity` elsewhere (macOS, Windows, and offscreen runs).
- `sanity`: runs structural render sanity checks without pixel comparison against Linux goldens.
- `compare`: compares rendered captures against golden baselines in `--visual-goldens-dir` (default `visual/goldens`).
- `update`: writes or refreshes golden baselines in `--visual-goldens-dir`.

HTML diff reports and capture artifacts are written to `--visual-report-dir` (default `artifacts/visual-report` locally and `artifacts/visual-docker/visual-report` in Docker). Run locally with:

```bash
make test-visual VISUAL_MODE=sanity
```

### Linux Docker Visual Runner

`Dockerfile.e2e-visual` builds a pinned `ubuntu:24.04` image (`DOCKER_PLATFORM=linux/amd64`, matching the `x86_64-manylinux_2_34` wheels in `studio/nulz/requirements-qt-test-linux.lock`) with `Xvfb`, `openbox`, `xdotool`, PySide6 6.11 XCB runtime libraries, `Liberation` and `DejaVu` fonts, a pre-baked `studio-e2e` virtual environment at `/opt/nulz-e2e-venv`, and `docker/local.conf` (grayscale antialiasing with `rgba=none`, `lcdfilter=lcdnone`, and explicit family aliases) installed at `/etc/fonts/local.conf`.

The Makefile runs container targets as the invoking host user (`--user "$(id -u):$(id -g)" -e HOME=/tmp`) so generated artifacts under `artifacts/visual-docker` and refreshed baselines under `visual/goldens` are owned by the host user instead of `root`. The runner also prepares writable `XDG_CACHE_HOME`, `XDG_CONFIG_HOME`, and `XDG_RUNTIME_DIR` directories under `/tmp` so arbitrary UIDs absent from `/etc/passwd` work cleanly.

Inside the container, `docker/run-visual.sh` executes two display phases:

1. `:99` (`1600x1000x24`, 96 DPI): clears any stale `visual-report` output and runs `suites/test_visual_regression.py -m "not visual_hidpi"` followed by `suites/test_docks_and_dnd.py -m "xvfb_xdotool"`.
2. `:100` (`3200x2000x24`, 96 DPI): runs `suites/test_visual_regression.py -m "visual_hidpi" --visual-append-report`.

Build the image, refresh goldens, and verify comparisons with:

```bash
make docker-visual-build
make docker-visual-update-goldens
make docker-visual-test
```

Pass `STUDIO_DIR=/path/to/studio`, `DOCKER_VISUAL_IMAGE=tag`, or `DOCKER_PLATFORM=linux/amd64` to override defaults.
