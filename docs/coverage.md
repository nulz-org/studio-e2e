# nulz studio Coverage Report

- **Generated (UTC):** `2026-12-27T03:06:59Z`
- **studio SHA:** `20afc61c0dad`
- **studio-e2e SHA:** `cbad4bb07122`
- **vq SHA:** `ed9a6b535355`

> [!WARNING]
> - Input 'linux-e2e' (e2e) skipped 1 corrupt/empty .coverage shard(s).

## Totals

| Scope | Raw Covered / Stmts | Raw % | Runtime-Only Covered / Stmts | Runtime-Only % |
| --- | ---: | ---: | ---: | ---: |
| Unit (`tests/` + SDK) | 41,520 / 86,533 | 48.0% | 40,789 / 85,360 | 47.8% |
| Qt (`qt_tests/`) | 54,109 / 86,533 | 62.5% | 54,109 / 85,360 | 63.4% |
| Studio Self (`unit + qt`) | 71,196 / 86,533 | 82.3% | 70,465 / 85,360 | 82.6% |
| E2E Suites (`suites/`) | 63,390 / 86,533 | 73.3% | 63,390 / 85,360 | 74.3% |
| E2E Plugins (`plugin_suites/`) | 33,870 / 86,533 | 39.1% | 33,870 / 85,360 | 39.7% |
| E2E All (`e2e + plugins`) | 64,157 / 86,533 | 74.1% | 64,157 / 85,360 | 75.2% |
| Total (`unit + qt + e2e + plugins`) | 75,514 / 86,533 | 87.3% | 74,783 / 85,360 | 87.6% |

*Runtime-Only* excludes build and packaging-only scripts: `nulz/_package_macos_validate.py`, `nulz/_package_windows_validate.py`, `nulz/package_locks.py`, `nulz/package_macos.py`, `nulz/package_windows.py`, `nulz/transport/j2534_bridge/build.py`.

## Subsystem Breakdown

| Subsystem | Files | Stmts | Unit % | Qt % | Studio Self % | E2E All % | Total % |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `nulz (core)` | 79 | 16,648 | 83.7% | 51.2% | 84.6% | 67.6% | 86.9% |
| `nulz/agent` | 21 | 4,871 | 82.9% | 43.3% | 83.6% | 67.5% | 85.5% |
| `nulz/flashing` | 11 | 1,537 | 83.1% | 71.9% | 84.1% | 70.1% | 85.9% |
| `nulz/formats` | 4 | 582 | 87.5% | 62.2% | 87.5% | 77.3% | 88.0% |
| `nulz/mcp` | 27 | 4,936 | 78.2% | 30.9% | 79.3% | 76.1% | 86.3% |
| `nulz/plugins` | 24 | 2,231 | 86.0% | 57.8% | 87.2% | 77.5% | 88.5% |
| `nulz/protocols` | 9 | 1,284 | 86.4% | 35.3% | 86.4% | 72.0% | 87.2% |
| `nulz/qt_ui` | 134 | 36,866 | 0.0% | 79.3% | 79.3% | 81.7% | 88.3% |
| `nulz/rom` | 27 | 7,128 | 86.4% | 61.1% | 87.6% | 71.8% | 88.0% |
| `nulz/telemetry` | 4 | 20 | 85.0% | 70.0% | 85.0% | 85.0% | 85.0% |
| `nulz/transport` | 19 | 3,510 | 77.6% | 23.6% | 78.0% | 32.4% | 78.9% |
| `nulz_studio_sdk` | 32 | 6,920 | 86.4% | 62.1% | 87.0% | 76.3% | 87.8% |

## Lowest E2E Coverage Files (Runtime-Only)

| File | Stmts | Total % | E2E % |
| --- | ---: | ---: | ---: |
| `nulz/plugins/api_runtime.py` | 3 | 0.0% | 0.0% |
| `nulz/protocols/uds_types.py` | 3 | 0.0% | 0.0% |
| `nulz/telemetry/dynamic.py` | 3 | 0.0% | 0.0% |
| `nulz/transport/j2534_bridge/__init__.py` | 2 | 0.0% | 0.0% |
| `nulz/_updater_macos_archive.py` | 258 | 76.0% | 10.5% |
| `nulz/agent/cli_windows.py` | 360 | 65.6% | 10.6% |
| `nulz/transport/gs_usb_defs.py` | 128 | 83.6% | 11.7% |
| `nulz/transport/sm2_connection.py` | 482 | 84.2% | 12.4% |
| `nulz/transport/j2534_connection.py` | 421 | 80.5% | 12.8% |
| `nulz/transport/j2534_api.py` | 406 | 71.2% | 14.3% |
| `nulz/flashing/simulator.py` | 136 | 86.8% | 14.7% |
| `nulz/transport/gs_usb_connection.py` | 203 | 94.1% | 17.7% |
| `nulz/agent/opencode_context.py` | 167 | 61.1% | 19.2% |
| `nulz/transport/sm2_defs.py` | 171 | 83.6% | 21.6% |
| `nulz/_pe.py` | 51 | 92.2% | 23.5% |
| `nulz/transport/serial_kline.py` | 269 | 80.7% | 23.8% |
| `nulz/_sources_calibration.py` | 214 | 86.4% | 24.3% |
| `nulz/audio.py` | 224 | 68.3% | 32.1% |
| `nulz/transport/python_can.py` | 227 | 79.7% | 33.5% |
| `nulz/qt_ui/dialogs/_dtc_dialog_ops.py` | 244 | 52.9% | 35.2% |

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
| `nulz/agent/cli_windows.py` | 360 | 65.6% | 10.6% | 65.6% |
| `nulz/qt_ui/agent/element_picker.py` | 176 | 40.9% | 66.5% | 66.5% |
| `nulz/audio.py` | 224 | 68.3% | 32.1% | 68.3% |
| `nulz/qt_ui/agent/chat_attachments.py` | 184 | 61.4% | 65.2% | 68.5% |
| `nulz/qt_ui/notifications.py` | 116 | 30.2% | 69.0% | 69.0% |
| `nulz/mcp/tools_write_rom.py` | 255 | 65.1% | 63.9% | 69.8% |
| `packages/nulz-studio-sdk/src/nulz_studio_sdk/uds.py` | 408 | 69.6% | 47.3% | 70.1% |
| `nulz/qt_ui/rom/card_3d_surface.py` | 353 | 44.5% | 62.3% | 70.8% |
| `nulz/transport/j2534_api.py` | 406 | 71.2% | 14.3% | 71.2% |
| `nulz/qt_ui/widgets/note.py` | 414 | 56.8% | 70.5% | 71.7% |
| `nulz/qt_ui/launch.py` | 204 | 66.7% | 65.7% | 72.5% |

## Collected Inputs

| Label | Layer | Platform | Python | QPA | Valid Shards | Skipped Corrupt | Exit Code |
| --- | --- | --- | --- | --- | ---: | ---: | ---: |
| `linux-e2e` | `e2e` | `linux-x86_64` | `3.11.18` | `offscreen` | 338 | 1 | 0 |
| `linux-plugins` | `plugins` | `linux-x86_64` | `3.11.18` | `offscreen` | 36 | 0 | 0 |
| `linux-qt` | `qt` | `linux-x86_64` | `3.11.18` | `offscreen` | 5 | 0 | 0 |
| `linux-unit` | `unit` | `linux-x86_64` | `3.11.18` | `-` | 43 | 0 | 0 |
