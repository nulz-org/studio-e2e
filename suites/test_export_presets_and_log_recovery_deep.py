"""Deep E2E tests for loop export, events/presets/virtuals/protocol dialogs, and log recovery."""

from __future__ import annotations

import time
from typing import TYPE_CHECKING

import pytest

from lab.virtual_ecu import encode_dbc_telemetry_frame
from suites.test_recording_replay_and_formats import (
    _MLG_DATE,
    _MLG_F32,
    _MLG_FLOAT,
    _MLG_HEADER_SIZE,
    _MLG_U32,
    _TRC_DECODER_PLUGIN_ID,
    _dismiss_active_modal_if_any,
    _open_replay_via_ui,
    _pause_replay_via_ui,
    _wait_for_section,
    _wait_until,
    _write_mlvlg_v2,
    _write_pcan_trc_v1_1,
    _write_trc_decoder_plugin,
)
from suites.test_recording_replay_and_formats import _parse_mcp_payload as _parse_mcp_json
from suites.test_settings_menus_and_dialogs_deep import (
    _assert_message_box_text,
    _set_spin_value,
    _table_cell_text,
    _wait_for_toast,
)
from suites.test_virtuals_events_and_presets import _list_widget_texts
from visual.scenes import VISUAL_SEEK_TIME_S, build_deterministic_replay_csv

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from harness.app_launcher import StudioSession
    from harness.mcp_client import McpHttpClient

pytestmark = pytest.mark.e2e

_PRESET_PLUGIN_ID = "nulz.e2e.preset_provider"
_PRESET_PLUGIN_SOURCE = '''"""Test-only preset provider plugin for PresetsDialog E2E checks."""

from __future__ import annotations

from typing import Any

from nulz_studio_sdk import (
    PluginManifest,
    PresetProvider,
    SessionPreset,
    neutral_default_workspace,
)


class _E2EPresetProvider(PresetProvider):
    provider_id = "e2e.preset_provider"
    display_name = "E2E Presets"
    default_preset_id = ""

    def presets(self) -> tuple[SessionPreset, ...]:
        return (
            SessionPreset(
                id="e2e-builtin-overview",
                name="E2E Overview",
                description="Built-in preset for E2E verification.",
                workspace=neutral_default_workspace(),
            ),
        )


class E2EPresetPlugin:
    manifest = PluginManifest(
        plugin_id="nulz.e2e.preset_provider",
        name="E2E Preset Provider",
        version="0.1.0",
        api_version="1.0",
        description="Supplies a built-in session preset for E2E tests.",
        capabilities=("preset",),
        builtin=False,
        source="external",
        default_enabled=False,
    )

    def register_core(self, ctx: Any) -> None:
        ctx.register_preset(_E2EPresetProvider())


def create_plugin() -> E2EPresetPlugin:
    return E2EPresetPlugin()
'''


def _write_preset_plugin(plugin_root: Path) -> Path:
    pack_dir = plugin_root / "nulz_e2e_preset_provider"
    pkg_dir = pack_dir / "e2e_preset_provider"
    pkg_dir.mkdir(parents=True, exist_ok=True)
    (pack_dir / "plugin.toml").write_text(
        "[plugin]\n"
        f'id = "{_PRESET_PLUGIN_ID}"\n'
        'name = "E2E Preset Provider"\n'
        'version = "0.1.0"\n'
        'api_version = "1.0"\n'
        'entrypoint = "e2e_preset_provider:create_plugin"\n'
        "default_enabled = false\n"
        'capabilities = ["preset"]\n'
        'description = "Supplies a built-in session preset for E2E tests."\n',
        encoding="utf-8",
        newline="\n",
    )
    (pkg_dir / "__init__.py").write_text(_PRESET_PLUGIN_SOURCE, encoding="utf-8", newline="\n")
    return plugin_root


def _seek_paused(mcp: McpHttpClient, target_s: float) -> None:
    _parse_mcp_json(mcp.call_tool("control_replay", {"action": "seek", "position_s": target_s}))
    _wait_for_section(
        mcp,
        "replay",
        lambda r: (
            r.get("phase") == "paused" and abs(float(r.get("position_s", -1.0)) - target_s) <= 0.25
        ),
        f"seek to {target_s:.1f}s settled",
    )


def test_export_loop_mlg_trc_and_validation(
    studio_launcher: Callable[..., StudioSession],
    tmp_path: Path,
) -> None:
    plugin_root = _write_trc_decoder_plugin(tmp_path / "plugins")
    mlg_fields = (
        ("Date", "s", "Time", _MLG_U32, _MLG_DATE, 1.0, 0.0, 0),
        ("Elapsed", "s", "Time", _MLG_F32, _MLG_FLOAT, 1.0, 0.0, 3),
        ("engine_rpm", "RPM", "Engine", _MLG_F32, _MLG_FLOAT, 1.0, 0.0, 0),
        ("coolant_temp_c", "degC", "Engine", _MLG_F32, _MLG_FLOAT, 1.0, 0.0, 1),
    )
    mlg_rows = [
        (
            round(i * 0.1, 3),
            (1_767_225_600 + int(i * 0.1), round(i * 0.1, 3), 2500.0 + i * 25.0, 90.0),
        )
        for i in range(51)
    ]
    src_mlg = _write_mlvlg_v2(
        tmp_path / "source_5s.mlg",
        fields=mlg_fields,
        rows=mlg_rows,
        markers=((2.5, "In Range Mark"), (4.8, "Out Mark")),
    )
    out_mlg = tmp_path / "excerpt_out.mlg"

    can_id, payload = encode_dbc_telemetry_frame(
        rpm=3000.0, coolant_c=91.0, throttle_pct=50.0, vbat_v=13.8
    )
    src_trc = _write_pcan_trc_v1_1(
        tmp_path / "source_5s.trc",
        [(round(i * 0.1, 3), can_id, payload) for i in range(51)],
    )
    out_trc = tmp_path / "excerpt_out.trc"

    session = studio_launcher(
        demo=False,
        no_auto_connect=True,
        extra_plugin_dirs=(plugin_root,),
        extra_enabled_plugins=(_TRC_DECODER_PLUGIN_ID,),
    )
    client = session.client
    mcp = session.mcp_http()
    mcp.initialize()

    try:
        _open_replay_via_ui(session, mcp, src_mlg, expected_kind="MLG")
        _pause_replay_via_ui(client, mcp)
        _seek_paused(mcp, 1.5)
        client.click({"ui_id": "replay.in"})
        _seek_paused(mcp, 4.0)
        client.click({"ui_id": "replay.out"})
        _wait_for_section(
            mcp,
            "replay",
            lambda r: r.get("loop_in_s") is not None and r.get("loop_out_s") is not None,
            "MLG loop set",
        )

        client.click({"ui_id": "replay.export"}, async_dispatch=True)
        client.wait_for_modal(ui_id="dialog.export_loop")
        client.set_text({"ui_id": "dialog.export_loop.path"}, "")
        client.click({"ui_id": "dialog.export_loop.export_btn"})
        client.process_events(rounds=2)
        assert (
            "destination file path"
            in str(
                client.get_widget_info({"ui_id": "dialog.export_loop.error"}).get("text", "")
            ).lower()
        )

        client.click({"ui_id": "dialog.export_loop.mlg_radio"})
        client.set_text({"ui_id": "dialog.export_loop.path"}, str(out_mlg))
        client.click({"ui_id": "dialog.export_loop.export_btn"})
        client.wait_for_no_modal()
        _wait_until(
            lambda: out_mlg.is_file() and out_mlg.stat().st_size > _MLG_HEADER_SIZE,
            description="MLG excerpt written",
        )

        reloaded_mlg = _open_replay_via_ui(session, mcp, out_mlg, expected_kind="MLG")
        assert 2.0 <= float(reloaded_mlg["duration_s"]) <= 2.7
        mlg_events = _parse_mcp_json(mcp.call_tool("list_events")).get("events", [])
        in_range = [e for e in mlg_events if e.get("label") == "In Range Mark"]
        assert in_range and 0.5 <= float(in_range[0]["time_s"]) <= 1.5
        assert all(e.get("label") != "Out Mark" for e in mlg_events)

        _open_replay_via_ui(session, mcp, src_trc, expected_kind="TRC")
        _pause_replay_via_ui(client, mcp)
        _seek_paused(mcp, 1.0)
        client.click({"ui_id": "replay.in"})
        _seek_paused(mcp, 3.5)
        client.click({"ui_id": "replay.out"})
        _wait_for_section(
            mcp,
            "replay",
            lambda r: r.get("loop_in_s") is not None and r.get("loop_out_s") is not None,
            "TRC loop set",
        )
        client.click({"ui_id": "replay.export"}, async_dispatch=True)
        client.wait_for_modal(ui_id="dialog.export_loop")
        client.click({"ui_id": "dialog.export_loop.trc_radio"})
        client.set_text({"ui_id": "dialog.export_loop.path"}, str(out_trc))
        client.click({"ui_id": "dialog.export_loop.export_btn"})
        client.wait_for_no_modal()
        _wait_until(
            lambda: out_trc.is_file() and out_trc.stat().st_size > 100,
            description="TRC excerpt written",
        )

        reloaded_trc = _open_replay_via_ui(session, mcp, out_trc, expected_kind="TRC")
        assert 2.0 <= float(reloaded_trc["duration_s"]) <= 2.7
        _pause_replay_via_ui(client, mcp)
        snap = _parse_mcp_json(mcp.call_tool("get_live_snapshot", {"channels": ["engine_rpm"]}))
        assert float(snap["values"]["engine_rpm"]) == pytest.approx(3000.0, abs=1.0)
    finally:
        _dismiss_active_modal_if_any(session)


def test_events_presets_virtuals_and_protocol_info_deep(
    studio_launcher: Callable[..., StudioSession],
    tmp_path: Path,
) -> None:
    replay_csv = build_deterministic_replay_csv(tmp_path / "deep_dialogs.csv")
    bad_json = tmp_path / "invalid_session.json"
    bad_json.write_text("{not valid json", encoding="utf-8")

    preset_root = _write_preset_plugin(tmp_path / "preset_plugins")
    session = studio_launcher(
        demo=True,
        extra_plugin_dirs=(preset_root,),
        extra_enabled_plugins=(_PRESET_PLUGIN_ID,),
    )
    client = session.client
    mcp = session.mcp_http()
    mcp.initialize()

    try:
        # ProtocolInfoDialog -> Connection Settings... opens SettingsDialog on Connection page.
        client.trigger_action(ui_id="menu.tools.protocol", async_dispatch=True)
        client.wait_for_modal(ui_id="dialog.protocol_info")
        client.click({"ui_id": "dialog.protocol_info.settings_btn"}, async_dispatch=True)
        client.wait_for_dialog(ui_id="dialog.settings", modal=False)
        client.wait_for({"ui_id": "dialog.settings.provider", "visible_only": True})
        client.dialog_action("reject", locator={"ui_id": "dialog.settings"})
        client.wait_for_dialog_closed(ui_id="dialog.settings")

        # EventsDialog in live mode without replay: seek_btn disabled.
        client.trigger_action(ui_id="menu.rec.events", async_dispatch=True)
        client.wait_for_modal(ui_id="dialog.events")
        assert client.get_widget_info({"ui_id": "dialog.events.seek_btn"})["enabled"] is False
        client.dialog_action("reject")
        client.wait_for_no_modal()

        # PresetsDialog: built-in/plugin presets disable rename/delete, overwrite, invalid JSON.
        client.trigger_action(ui_id="menu.file.presets", async_dispatch=True)
        client.wait_for_modal(ui_id="dialog.presets")
        preset_rows = _list_widget_texts(client, {"ui_id": "dialog.presets.list"})
        assert any("Demo Preset" in row and "[Built-in]" in row for row in preset_rows)
        assert any("E2E Overview" in row and "[Built-in]" in row for row in preset_rows)
        for protected_label in ("Demo Preset", "E2E Overview"):
            client.select_list_item({"ui_id": "dialog.presets.list"}, text_contains=protected_label)
            assert (
                client.get_widget_info({"ui_id": "dialog.presets.rename_btn"})["enabled"] is False
            )
            assert (
                client.get_widget_info({"ui_id": "dialog.presets.delete_btn"})["enabled"] is False
            )

        for name in ("Preset A", "Preset B"):
            client.click({"ui_id": "dialog.presets.save_btn"}, async_dispatch=True)
            client.wait_for_modal(class_name="QInputDialog")
            client.type_text(
                name, locator={"class_name": "QLineEdit", "scope": "modal"}, clear=True
            )
            client.dialog_action("accept")
            client.wait_for_modal(ui_id="dialog.presets")

        client.select_list_item({"ui_id": "dialog.presets.list"}, text_contains="Preset B")
        client.click({"ui_id": "dialog.presets.rename_btn"}, async_dispatch=True)
        client.wait_for_modal(class_name="QInputDialog")
        client.type_text(
            "Preset A", locator={"class_name": "QLineEdit", "scope": "modal"}, clear=True
        )
        client.dialog_action("accept", async_dispatch=True)
        client.wait_for_modal(class_name="QMessageBox")
        _assert_message_box_text(client, "already exists", required_buttons={"Yes", "No"})
        client.dialog_action("button", button="Yes")
        client.wait_for_modal(ui_id="dialog.presets")
        names_after = _list_widget_texts(client, {"ui_id": "dialog.presets.list"})
        assert sum(1 for n in names_after if "Preset A" in n) == 1
        assert all("Preset B" not in n for n in names_after)

        client.click({"ui_id": "dialog.presets.import_btn"}, async_dispatch=True)
        client.wait_for_modal(class_name="QFileDialog")
        client.dialog_action("set_file", file_path=bad_json, accept=True)
        client.wait_for_modal(ui_id="dialog.presets")
        assert (
            "invalid session json"
            in str(
                client.get_widget_info({"ui_id": "dialog.presets.error"}).get("text", "")
            ).lower()
        )
        client.dialog_action("reject")
        client.wait_for_no_modal()

        _parse_mcp_json(
            mcp.call_tool(
                "control_replay",
                {
                    "action": "open",
                    "path": str(replay_csv),
                    "paused": True,
                    "seek_s": VISUAL_SEEK_TIME_S,
                },
            )
        )
        _wait_for_section(mcp, "replay", lambda r: r.get("active") is True, "replay active")
        _parse_mcp_json(
            mcp.call_tool("manage_markers", {"action": "add", "time_s": 5.0, "label": "Dbl Seek"})
        )

        # EventsDialog: non-manual rename_btn disabled when present; double-click row seeks.
        client.trigger_action(ui_id="menu.rec.events", async_dispatch=True)
        client.wait_for_modal(ui_id="dialog.events")
        all_rows = int(client.get_widget_info({"ui_id": "dialog.events.table"})["count"])
        for row_idx in range(all_rows):
            if _table_cell_text(client, "dialog.events.table", row_idx, 1) != "Manual":
                client.select_list_item({"ui_id": "dialog.events.table"}, row=row_idx)
                assert (
                    client.get_widget_info({"ui_id": "dialog.events.rename_btn"})["enabled"]
                    is False
                )
                break
        client.select_combo({"ui_id": "dialog.events.filter"}, text="Manual")
        client.select_list_item(
            {"ui_id": "dialog.events.table"}, text="Dbl Seek", column=2, double_click=True
        )
        client.wait_for_no_modal()
        _wait_for_section(
            mcp,
            "replay",
            lambda r: abs(float(r.get("position_s", -1.0)) - 5.0) <= 0.4,
            "double-click event row sought to 5.0s",
        )

        # VirtualsDialog: chained virtual, cycle detection, digits_spin preview, save empty.
        client.trigger_action(ui_id="menu.ch.virtuals", async_dispatch=True)
        client.wait_for_modal(ui_id="dialog.virtuals")
        initial_virtual_count = int(
            client.get_widget_info({"ui_id": "dialog.virtuals.list"})["count"]
        )
        assert initial_virtual_count == 8
        client.click({"ui_id": "dialog.virtuals.add_btn"})
        client.set_text({"ui_id": "dialog.virtuals.name"}, "Chain A")
        client.set_text({"ui_id": "dialog.virtuals.alias"}, "chain_a")
        client.set_text({"ui_id": "dialog.virtuals.formula"}, "rpm / 1000")
        _set_spin_value(client, {"ui_id": "dialog.virtuals"}, "QSpinBox", 0, "0")
        prev0 = str(client.get_widget_info({"ui_id": "dialog.virtuals.preview"}).get("text", ""))
        assert "." not in prev0.split("(", maxsplit=1)[0]
        _set_spin_value(client, {"ui_id": "dialog.virtuals"}, "QSpinBox", 0, "3")
        prev3 = str(client.get_widget_info({"ui_id": "dialog.virtuals.preview"}).get("text", ""))
        assert "." in prev3.split("(", maxsplit=1)[0]

        client.click({"ui_id": "dialog.virtuals.add_btn"})
        client.set_text({"ui_id": "dialog.virtuals.name"}, "Chain B")
        client.set_text({"ui_id": "dialog.virtuals.alias"}, "chain_b")
        client.set_text({"ui_id": "dialog.virtuals.formula"}, "chain_a * 2")
        _wait_until(
            lambda: str(
                client.get_widget_info({"ui_id": "dialog.virtuals.validation"}).get("text", "")
            ).startswith("Valid formula"),
            description="chained virtual formula accepted",
        )
        client.select_list_item({"ui_id": "dialog.virtuals.list"}, text_contains="Chain A")
        client.set_text({"ui_id": "dialog.virtuals.formula"}, "chain_b + 1")
        _wait_until(
            lambda: (
                "circular"
                in str(
                    client.get_widget_info({"ui_id": "dialog.virtuals.validation"}).get("text", "")
                ).lower()
            ),
            description="circular dependency detected",
        )
        client.set_text({"ui_id": "dialog.virtuals.formula"}, "rpm / 1000")
        _wait_until(
            lambda: str(
                client.get_widget_info({"ui_id": "dialog.virtuals.validation"}).get("text", "")
            ).startswith("Valid formula"),
            description="chain_a restored",
        )
        client.click({"ui_id": "dialog.virtuals.save_btn"})
        client.wait_for_no_modal()

        snap = _parse_mcp_json(
            mcp.call_tool("get_live_snapshot", {"channels": ["fx:chain_a", "fx:chain_b"]})
        )
        assert float(snap["values"]["fx:chain_b"]) == pytest.approx(
            float(snap["values"]["fx:chain_a"]) * 2.0, abs=0.05
        )

        client.trigger_action(ui_id="menu.ch.virtuals", async_dispatch=True)
        client.wait_for_modal(ui_id="dialog.virtuals")
        total_virtuals = int(client.get_widget_info({"ui_id": "dialog.virtuals.list"})["count"])
        assert total_virtuals == initial_virtual_count + 2
        for _ in range(total_virtuals):
            client.click({"ui_id": "dialog.virtuals.del_btn"})
            client.process_events(rounds=1)
        assert int(client.get_widget_info({"ui_id": "dialog.virtuals.list"})["count"]) == 0
        client.click({"ui_id": "dialog.virtuals.save_btn"})
        client.wait_for_no_modal()
        _wait_for_toast(client, "Updated virtual parameters (0)")
        assert _parse_mcp_json(mcp.call_tool("list_virtuals")).get("count") == 0
    finally:
        _dismiss_active_modal_if_any(session)


def test_corrupt_logs_recovery_candump_and_tsv(
    studio_launcher: Callable[..., StudioSession],
    tmp_path: Path,
) -> None:
    plugin_root = _write_trc_decoder_plugin(tmp_path / "plugins")
    good_csv = build_deterministic_replay_csv(tmp_path / "valid_recovery.csv")

    bad_magic_mlg = tmp_path / "bad_magic.mlg"
    bad_magic_mlg.write_bytes(b"NOTMLG" + b"\x00" * 64)
    fields = (("Elapsed", "s", "Time", _MLG_F32, _MLG_FLOAT, 1.0, 0.0, 3),)
    valid_bytes = _write_mlvlg_v2(
        tmp_path / "temp_valid.mlg", fields=fields, rows=[(0.0, (0.0,)), (0.1, (0.1,))]
    ).read_bytes()
    truncated_mlg = tmp_path / "truncated.mlg"
    truncated_mlg.write_bytes(valid_bytes[:-3])
    bad_crc_mlg = tmp_path / "bad_crc.mlg"
    crc_mut = bytearray(valid_bytes)
    crc_mut[-1] ^= 0xFF
    bad_crc_mlg.write_bytes(bytes(crc_mut))

    bad_trc = tmp_path / "bad_version.trc"
    bad_trc.write_text(";$FILEVERSION=2.0\n", encoding="ascii")
    empty_csv = tmp_path / "empty.csv"
    empty_csv.write_text("", encoding="utf-8")
    bad_csv = tmp_path / "garbage.csv"
    bad_csv.write_text("col_a,col_b\nfoo,bar\n", encoding="utf-8")

    can_id, payload = encode_dbc_telemetry_frame(
        rpm=2800.0, coolant_c=89.0, throttle_pct=40.0, vbat_v=13.9
    )
    tail_trc = _write_pcan_trc_v1_1(
        tmp_path / "incomplete_tail.trc",
        [(round(i * 0.1, 3), can_id, payload) for i in range(10)],
    )
    with tail_trc.open("a", encoding="ascii") as fh:
        fh.write("      11) 1000.000000 Rx 0200 8 00 11")

    candump_log = tmp_path / "sample_candump.log"
    candump_hex = payload.hex().upper()
    candump_log.write_text(
        "\n".join(
            f"({1_767_225_600.0 + i * 0.1:.6f}) vcan0 {can_id:03X}#{candump_hex}" for i in range(25)
        )
        + "\n",
        encoding="ascii",
        newline="\n",
    )
    tsv_path = tmp_path / "sample_replay.tsv"
    tsv_path.write_text(
        "\n".join(
            [
                "time_s\tengine_rpm\tcoolant_temp_c\tthrottle_pct",
                *[f"{i * 0.1:.2f}\t{2100 + i * 10}\t92.5\t35.0" for i in range(20)],
            ]
        )
        + "\n",
        encoding="utf-8",
        newline="\n",
    )

    session = studio_launcher(
        demo=False,
        no_auto_connect=True,
        extra_plugin_dirs=(plugin_root,),
        extra_enabled_plugins=(_TRC_DECODER_PLUGIN_ID,),
    )
    client = session.client
    mcp = session.mcp_http()
    mcp.initialize()

    try:
        for bad_file in (bad_magic_mlg, truncated_mlg, bad_crc_mlg, bad_trc, empty_csv, bad_csv):
            client.trigger_action(ui_id="menu.file.open", async_dispatch=True)
            client.wait_for_modal(class_name="QFileDialog")
            client.dialog_action("set_file", file_path=bad_file, accept=True)
            client.wait_for_no_modal()
            _wait_for_toast(client, "replay failed")
            _wait_for_section(
                mcp,
                "replay",
                lambda r: r.get("active") is False and r.get("loading") is not True,
                f"recovery after {bad_file.name}",
            )

        _open_replay_via_ui(session, mcp, good_csv, expected_kind="CSV")
        tail_state = _open_replay_via_ui(session, mcp, tail_trc, expected_kind="TRC")
        assert float(tail_state["duration_s"]) == pytest.approx(0.9, abs=0.1)

        cd_state = _open_replay_via_ui(session, mcp, candump_log, expected_kind="candump")
        assert float(cd_state["duration_s"]) == pytest.approx(2.4, abs=0.1)
        _pause_replay_via_ui(client, mcp)
        cd_snap = _parse_mcp_json(mcp.call_tool("get_live_snapshot", {"channels": ["engine_rpm"]}))
        assert float(cd_snap["values"]["engine_rpm"]) == pytest.approx(2800.0, abs=1.0)

        tsv_state = _open_replay_via_ui(session, mcp, tsv_path, expected_kind="CSV")
        assert float(tsv_state["duration_s"]) == pytest.approx(1.9, abs=0.1)
        _pause_replay_via_ui(client, mcp)
        tsv_snap = _parse_mcp_json(mcp.call_tool("get_live_snapshot", {"channels": ["engine_rpm"]}))
        assert float(tsv_snap["values"]["engine_rpm"]) >= 2100.0

        # Live .tsv recording via menu.rec.csv selecting TSV filter in QFileDialog.
        client.trigger_action(ui_id="menu.rec.replay")
        client.trigger_action(ui_id="menu.conn.demo")
        _wait_for_section(mcp, "connection", lambda c: c.get("mode") == "demo", "demo active")
        tsv_rec_path = session.logs_dir / "live_capture.tsv"
        client.trigger_action(ui_id="menu.rec.csv", async_dispatch=True)
        client.wait_for_modal(class_name="QFileDialog")
        client.select_combo(
            {"object_name": "fileTypeCombo", "scope": "modal"}, text="TSV Logs (*.tsv)"
        )
        client.dialog_action("set_file", file_path=tsv_rec_path, accept=True)
        client.wait_for_no_modal()
        _wait_for_section(mcp, "recording", lambda r: r.get("recording") is True, "TSV rec started")
        time.sleep(0.5)
        client.trigger_action(ui_id="menu.rec.toggle")
        _wait_for_section(
            mcp, "recording", lambda r: r.get("recording") is False, "TSV rec stopped"
        )
        assert tsv_rec_path.is_file()
        assert "\t" in tsv_rec_path.read_text(encoding="utf-8").splitlines()[0]
    finally:
        _dismiss_active_modal_if_any(session)
