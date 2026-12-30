# nulz studio Coverage Report

- **Generated (UTC):** `2026-12-30T12:07:46Z`
- **studio SHA:** `c7cad28cfdbb`
- **studio-e2e SHA:** `bb10e403696b`
- **vq SHA:** `4a68e74b714e`

> [!WARNING]
> - Input 'linux-unit' (unit) skipped 2 corrupt/empty .coverage shard(s).

## Totals

| Scope | Raw Covered / Stmts | Raw % | Runtime-Only Covered / Stmts | Runtime-Only % |
| --- | ---: | ---: | ---: | ---: |
| Unit (`tests/` + SDK) | 49,805 / 99,286 | 50.2% | 49,074 / 98,113 | 50.0% |
| Qt (`qt_tests/`) | 64,251 / 99,286 | 64.7% | 64,251 / 98,113 | 65.5% |
| Studio Self (`unit + qt`) | 83,760 / 99,286 | 84.4% | 83,029 / 98,113 | 84.6% |
| E2E Suites (`suites/`) | 75,793 / 99,286 | 76.3% | 75,793 / 98,113 | 77.3% |
| E2E Plugins (`plugin_suites/`) | 41,937 / 99,286 | 42.2% | 41,937 / 98,113 | 42.7% |
| E2E All (`e2e + plugins`) | 76,391 / 99,286 | 76.9% | 76,391 / 98,113 | 77.9% |
| Total (`unit + qt + e2e + plugins`) | 87,902 / 99,286 | 88.5% | 87,171 / 98,113 | 88.8% |

*Runtime-Only* excludes build and packaging-only scripts: `nulz/_package_macos_validate.py`, `nulz/_package_windows_validate.py`, `nulz/package_locks.py`, `nulz/package_macos.py`, `nulz/package_windows.py`, `nulz/transport/j2534_bridge/build.py`.

## Subsystem Breakdown

| Subsystem | Files | Stmts | Unit % | Qt % | Studio Self % | E2E All % | Total % |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `nulz (core)` | 85 | 20,426 | 86.7% | 58.1% | 87.6% | 73.0% | 89.3% |
| `nulz/agent` | 23 | 5,698 | 83.4% | 40.1% | 84.0% | 72.6% | 86.4% |
| `nulz/flashing` | 11 | 1,537 | 83.1% | 71.9% | 84.1% | 71.4% | 86.3% |
| `nulz/formats` | 4 | 593 | 89.0% | 60.0% | 89.0% | 77.7% | 89.5% |
| `nulz/mcp` | 33 | 6,027 | 81.5% | 30.8% | 82.2% | 78.8% | 87.8% |
| `nulz/plugins` | 24 | 2,294 | 86.5% | 58.1% | 87.7% | 80.0% | 89.1% |
| `nulz/protocols` | 11 | 1,889 | 88.0% | 43.5% | 88.1% | 79.1% | 88.5% |
| `nulz/qt_ui` | 143 | 40,938 | 0.0% | 81.9% | 81.9% | 81.2% | 89.2% |
| `nulz/rom` | 31 | 8,128 | 87.4% | 63.2% | 88.5% | 75.5% | 88.9% |
| `nulz/telemetry` | 6 | 550 | 86.0% | 63.5% | 88.4% | 39.8% | 88.4% |
| `nulz/transport` | 19 | 3,711 | 78.6% | 23.3% | 79.0% | 62.6% | 82.9% |
| `nulz_studio_sdk` | 34 | 7,495 | 86.4% | 63.7% | 86.8% | 77.4% | 87.7% |

## Lowest E2E Coverage Files (Runtime-Only)

| File | Stmts | Total % | E2E % |
| --- | ---: | ---: | ---: |
| `nulz/plugins/api_runtime.py` | 3 | 0.0% | 0.0% |
| `nulz/protocols/uds_types.py` | 3 | 0.0% | 0.0% |
| `nulz/transport/j2534_bridge/__init__.py` | 2 | 0.0% | 0.0% |
| `nulz/qt_ui/dialogs/_dynamic_watch_ui.py` | 128 | 94.5% | 11.7% |
| `nulz/qt_ui/dialogs/dynamic_watch_dialog.py` | 493 | 83.8% | 14.0% |
| `nulz/qt_ui/dialogs/protocol_params_dialog.py` | 116 | 90.5% | 14.7% |
| `nulz/flashing/simulator.py` | 136 | 86.8% | 14.7% |
| `nulz/agent/opencode_context.py` | 167 | 61.1% | 19.2% |
| `nulz/transport/serial_kline.py` | 269 | 80.7% | 25.3% |
| `nulz/rom/manager_paths.py` | 90 | 60.0% | 32.2% |
| `nulz/qt_ui/dialogs/_dtc_dialog_ops.py` | 257 | 53.7% | 34.2% |
| `nulz/telemetry/watch_manager.py` | 445 | 87.6% | 34.8% |
| `nulz/agent/cli_windows.py` | 360 | 65.6% | 35.3% |
| `nulz/jep.py` | 288 | 89.2% | 38.9% |
| `nulz/qt_ui/services.py` | 70 | 85.7% | 40.0% |
| `nulz/qt_ui/dialogs/_ecu_tools_ops.py` | 242 | 54.1% | 41.7% |
| `nulz/transport/sm2_defs.py` | 347 | 86.2% | 42.9% |
| `nulz/qt_ui/agent/_helpers.py` | 18 | 44.4% | 44.4% |
| `packages/nulz-studio-sdk/src/nulz_studio_sdk/uds.py` | 421 | 69.8% | 47.0% |
| `nulz/mcp/tools_diagnostics.py` | 271 | 86.3% | 47.2% |

## Lowest Total Coverage Files (Runtime-Only)

| File | Stmts | Studio Self % | E2E All % | Total % |
| --- | ---: | ---: | ---: | ---: |
| `nulz/plugins/api_runtime.py` | 3 | 0.0% | 0.0% | 0.0% |
| `nulz/protocols/uds_types.py` | 3 | 0.0% | 0.0% | 0.0% |
| `nulz/transport/j2534_bridge/__init__.py` | 2 | 0.0% | 0.0% | 0.0% |
| `nulz/qt_ui/agent/_helpers.py` | 18 | 38.9% | 44.4% | 44.4% |
| `nulz/qt_ui/dialogs/_dtc_dialog_ops.py` | 257 | 40.1% | 34.2% | 53.7% |
| `nulz/qt_ui/dialogs/_ecu_tools_ops.py` | 242 | 54.1% | 41.7% | 54.1% |
| `nulz/qt_ui/widgets/_common.py` | 27 | 59.3% | 59.3% | 59.3% |
| `nulz/rom/manager_paths.py` | 90 | 60.0% | 32.2% | 60.0% |
| `nulz/agent/opencode_context.py` | 167 | 61.1% | 19.2% | 61.1% |
| `nulz/agent/cli_windows.py` | 360 | 65.6% | 35.3% | 65.6% |
| `nulz/qt_ui/agent/element_picker.py` | 176 | 40.9% | 66.5% | 66.5% |
| `nulz/rom/live_tuning.py` | 57 | 66.7% | 66.7% | 66.7% |
| `nulz/qt_ui/_shell_protocol_menu.py` | 234 | 66.2% | 65.4% | 68.4% |
| `nulz/qt_ui/agent/chat_attachments.py` | 184 | 61.4% | 65.2% | 68.5% |
| `nulz/qt_ui/rom/ui_helpers.py` | 55 | 54.5% | 67.3% | 69.1% |
| `packages/nulz-studio-sdk/src/nulz_studio_sdk/uds.py` | 421 | 69.4% | 47.0% | 69.8% |
| `nulz/qt_ui/notifications.py` | 116 | 30.2% | 71.6% | 71.6% |
| `nulz/qt_ui/widgets/note.py` | 414 | 58.9% | 70.5% | 71.7% |
| `nulz/mcp/tools_write_rom.py` | 256 | 66.4% | 66.4% | 71.9% |
| `nulz/qt_ui/rom/card_3d_surface.py` | 361 | 45.7% | 61.8% | 72.0% |

## Collected Inputs

| Label | Layer | Platform | Python | QPA | Valid Shards | Skipped Corrupt | Exit Code |
| --- | --- | --- | --- | --- | ---: | ---: | ---: |
| `linux-e2e` | `e2e` | `linux-x86_64` | `3.11.16` | `xcb` | 288 | 0 | 0 |
| `macos-e2e` | `e2e` | `darwin-arm64` | `3.11.9` | `offscreen` | 287 | 0 | 0 |
| `windows-e2e` | `e2e` | `windows-amd64` | `3.11.9` | `offscreen` | 281 | 0 | 0 |
| `windows-ui-e2e` | `e2e` | `windows-amd64` | `3.11.9` | `windows` | 1 | 0 | 0 |
| `linux-plugins` | `plugins` | `linux-x86_64` | `3.11.16` | `xcb` | 54 | 0 | 0 |
| `macos-plugins` | `plugins` | `darwin-arm64` | `3.11.9` | `offscreen` | 54 | 0 | 0 |
| `windows-plugins` | `plugins` | `windows-amd64` | `3.11.9` | `offscreen` | 54 | 0 | 0 |
| `linux-qt` | `qt` | `linux-x86_64` | `3.11.16` | `offscreen` | 11 | 0 | 0 |
| `linux-unit` | `unit` | `linux-x86_64` | `3.11.16` | `-` | 57 | 2 | 0 |
