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

On Linux under Xvfb, run with `xvfb-run -a -s "-screen 0 1600x1000x24" make test-e2e QPA_PLATFORM=xcb`.
