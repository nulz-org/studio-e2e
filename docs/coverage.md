# nulz studio Coverage Report

- **Generated (UTC):** `2026-12-28T04:57:26Z`
- **studio SHA:** `20afc61c0dad`
- **studio-e2e SHA:** `e6cee9eb3a3b`
- **vq SHA:** `a9fe8e578ea3`

> [!WARNING]
> - Input 'linux-unit' (unit) skipped 1 corrupt/empty .coverage shard(s).

## Totals

| Scope | Raw Covered / Stmts | Raw % | Runtime-Only Covered / Stmts | Runtime-Only % |
| --- | ---: | ---: | ---: | ---: |
| Unit (`tests/` + SDK) | 41,518 / 86,533 | 48.0% | 40,787 / 85,360 | 47.8% |
| Qt (`qt_tests/`) | 54,080 / 86,533 | 62.5% | 54,080 / 85,360 | 63.4% |
| Studio Self (`unit + qt`) | 71,191 / 86,533 | 82.3% | 70,460 / 85,360 | 82.5% |
| E2E Suites (`suites/`) | 65,453 / 86,533 | 75.6% | 65,453 / 85,360 | 76.7% |
| E2E Plugins (`plugin_suites/`) | 34,121 / 86,533 | 39.4% | 34,121 / 85,360 | 40.0% |
| E2E All (`e2e + plugins`) | 66,140 / 86,533 | 76.4% | 66,140 / 85,360 | 77.5% |
| Total (`unit + qt + e2e + plugins`) | 75,842 / 86,533 | 87.6% | 75,111 / 85,360 | 88.0% |

*Runtime-Only* excludes build and packaging-only scripts: `nulz/_package_macos_validate.py`, `nulz/_package_windows_validate.py`, `nulz/package_locks.py`, `nulz/package_macos.py`, `nulz/package_windows.py`, `nulz/transport/j2534_bridge/build.py`.

## Subsystem Breakdown

| Subsystem | Files | Stmts | Unit % | Qt % | Studio Self % | E2E All % | Total % |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `nulz (core)` | 79 | 16,648 | 83.7% | 51.1% | 84.6% | 70.0% | 87.4% |
| `nulz/agent` | 21 | 4,871 | 83.0% | 43.1% | 83.6% | 72.9% | 86.4% |
| `nulz/flashing` | 11 | 1,537 | 83.1% | 71.9% | 84.1% | 70.9% | 86.2% |
| `nulz/formats` | 4 | 582 | 87.5% | 62.2% | 87.5% | 77.3% | 88.0% |
| `nulz/mcp` | 27 | 4,936 | 78.2% | 30.8% | 79.3% | 76.1% | 86.3% |
| `nulz/plugins` | 24 | 2,231 | 86.0% | 57.8% | 87.2% | 75.5% | 88.4% |
| `nulz/protocols` | 9 | 1,284 | 86.4% | 35.3% | 86.4% | 73.9% | 87.2% |
| `nulz/qt_ui` | 134 | 36,866 | 0.0% | 79.3% | 79.3% | 82.2% | 88.5% |
| `nulz/rom` | 27 | 7,128 | 86.4% | 61.1% | 87.6% | 71.9% | 88.0% |
| `nulz/telemetry` | 4 | 20 | 85.0% | 70.0% | 85.0% | 85.0% | 85.0% |
| `nulz/transport` | 19 | 3,510 | 77.5% | 23.6% | 77.9% | 63.2% | 82.2% |
| `nulz_studio_sdk` | 32 | 6,920 | 86.4% | 62.1% | 87.0% | 77.0% | 87.9% |

## Lowest E2E Coverage Files (Runtime-Only)

| File | Stmts | Total % | E2E % |
| --- | ---: | ---: | ---: |
| `nulz/plugins/api_runtime.py` | 3 | 0.0% | 0.0% |
| `nulz/protocols/uds_types.py` | 3 | 0.0% | 0.0% |
| `nulz/telemetry/dynamic.py` | 3 | 0.0% | 0.0% |
| `nulz/transport/j2534_bridge/__init__.py` | 2 | 0.0% | 0.0% |
| `nulz/flashing/simulator.py` | 136 | 86.8% | 14.7% |
| `nulz/agent/opencode_context.py` | 167 | 61.1% | 19.2% |
| `nulz/_sources_calibration.py` | 214 | 86.4% | 24.3% |
| `nulz/transport/serial_kline.py` | 269 | 80.7% | 25.3% |
| `nulz/qt_ui/dialogs/_dtc_dialog_ops.py` | 244 | 52.9% | 35.2% |
| `nulz/agent/cli_windows.py` | 360 | 65.6% | 35.3% |
| `nulz/qt_ui/services.py` | 70 | 85.7% | 40.0% |
| `nulz/qt_ui/agent/_helpers.py` | 18 | 44.4% | 44.4% |
| `nulz/transport/sm2_defs.py` | 171 | 83.6% | 46.2% |
| `nulz/rom/checksum_core.py` | 231 | 80.5% | 46.8% |
| `packages/nulz-studio-sdk/src/nulz_studio_sdk/uds.py` | 408 | 70.1% | 47.3% |
| `nulz/_controller_sessions.py` | 385 | 84.2% | 48.1% |
| `nulz/mcp/tools_diagnostics.py` | 279 | 78.9% | 48.4% |
| `nulz/qt_ui/widgets/_common.py` | 20 | 50.0% | 50.0% |
| `nulz/sources.py` | 333 | 83.8% | 50.2% |
| `nulz/qt_ui/icons.py` | 133 | 76.7% | 50.4% |

## Lowest Total Coverage Files (Runtime-Only)

| File | Stmts | Studio Self % | E2E All % | Total % |
| --- | ---: | ---: | ---: | ---: |
| `nulz/plugins/api_runtime.py` | 3 | 0.0% | 0.0% | 0.0% |
| `nulz/protocols/uds_types.py` | 3 | 0.0% | 0.0% | 0.0% |
| `nulz/telemetry/dynamic.py` | 3 | 0.0% | 0.0% | 0.0% |
| `nulz/transport/j2534_bridge/__init__.py` | 2 | 0.0% | 0.0% | 0.0% |
| `nulz/qt_ui/agent/_helpers.py` | 18 | 38.9% | 44.4% | 44.4% |
| `nulz/qt_ui/widgets/_common.py` | 20 | 50.0% | 50.0% | 50.0% |
| `nulz/qt_ui/dialogs/_dtc_dialog_ops.py` | 244 | 38.5% | 35.2% | 52.9% |
| `nulz/agent/opencode_context.py` | 167 | 61.1% | 19.2% | 61.1% |
| `nulz/virtuals.py` | 247 | 64.4% | 65.2% | 65.2% |
| `nulz/agent/cli_windows.py` | 360 | 65.6% | 35.3% | 65.6% |
| `nulz/qt_ui/agent/element_picker.py` | 176 | 40.9% | 66.5% | 66.5% |
| `nulz/qt_ui/agent/chat_attachments.py` | 184 | 61.4% | 65.2% | 68.5% |
| `nulz/mcp/tools_write_rom.py` | 255 | 65.1% | 63.9% | 69.8% |
| `packages/nulz-studio-sdk/src/nulz_studio_sdk/uds.py` | 408 | 69.6% | 47.3% | 70.1% |
| `nulz/qt_ui/rom/card_3d_surface.py` | 353 | 44.5% | 62.3% | 70.8% |
| `nulz/qt_ui/notifications.py` | 116 | 30.2% | 71.6% | 71.6% |
| `nulz/qt_ui/widgets/note.py` | 414 | 56.8% | 70.5% | 71.7% |
| `nulz/mcp/tools_write_ui.py` | 151 | 72.8% | 66.2% | 73.5% |
| `nulz/plugins/catalog_net.py` | 69 | 73.9% | 73.9% | 73.9% |
| `nulz/qt_ui/launch.py` | 204 | 66.7% | 67.6% | 74.5% |

## Collected Inputs

| Label | Layer | Platform | Python | QPA | Valid Shards | Skipped Corrupt | Exit Code |
| --- | --- | --- | --- | --- | ---: | ---: | ---: |
| `linux-e2e` | `e2e` | `linux-x86_64` | `3.11.16` | `xcb` | 236 | 0 | 0 |
| `macos-e2e` | `e2e` | `darwin-arm64` | `3.11.9` | `offscreen` | 233 | 0 | 1 |
| `windows-e2e` | `e2e` | `windows-amd64` | `3.11.9` | `offscreen` | 229 | 0 | 0 |
| `windows-ui-e2e` | `e2e` | `windows-amd64` | `3.11.9` | `windows` | 1 | 0 | 0 |
| `linux-plugins` | `plugins` | `linux-x86_64` | `3.11.16` | `xcb` | 36 | 0 | 0 |
| `macos-plugins` | `plugins` | `darwin-arm64` | `3.11.9` | `offscreen` | 36 | 0 | 0 |
| `windows-plugins` | `plugins` | `windows-amd64` | `3.11.9` | `offscreen` | 36 | 0 | 0 |
| `linux-qt` | `qt` | `linux-x86_64` | `3.11.16` | `offscreen` | 5 | 0 | 0 |
| `linux-unit` | `unit` | `linux-x86_64` | `3.11.16` | `-` | 42 | 1 | 0 |
