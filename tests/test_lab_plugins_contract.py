"""Contract and live-protocol integration tests for lab plugins against nulz studio."""

from __future__ import annotations

import ast
import json
import os
import subprocess
from typing import TYPE_CHECKING, Any

from harness.app_launcher import REPO_ROOT
from lab.mock_catalog_updater import build_sample_plugin_zip
from lab.virtual_ecu import VirtualEcuProcess

if TYPE_CHECKING:
    from pathlib import Path

LAB_PLUGINS_DIR = REPO_ROOT / "lab" / "plugins"
ECU_PACK_DIR = LAB_PLUGINS_DIR / "nulz_e2e_ecu_pack"
ROM_BUILDER_DIR = LAB_PLUGINS_DIR / "nulz_e2e_rom_builder"
ROM_OVERLAY_DIR = LAB_PLUGINS_DIR / "nulz_e2e_rom_overlay"
SERVICES_MOCK_DIR = LAB_PLUGINS_DIR / "nulz_e2e_services_mock"
HW_STUBS_DIR = LAB_PLUGINS_DIR / "nulz_e2e_hw_stubs"
ECU_PACK_ID = "nulz.e2e.ecu_pack"
ROM_BUILDER_ID = "nulz.e2e.rom_builder"
ROM_OVERLAY_ID = "nulz.e2e.rom_overlay"
SERVICES_MOCK_ID = "nulz.e2e.services_mock"
HW_STUBS_ID = "nulz.e2e.hw_stubs"


def _run_studio_python(
    studio_dir: Path,
    studio_python: Path,
    script: str,
) -> dict[str, Any]:
    env = dict(os.environ)
    existing_py = env.get("PYTHONPATH", "")
    parts = [p for p in existing_py.split(os.pathsep) if p] if existing_py else []
    env["PYTHONPATH"] = os.pathsep.join([str(studio_dir), str(REPO_ROOT), *parts])

    proc = subprocess.run(
        [str(studio_python), "-c", script],
        env=env,
        capture_output=True,
        text=True,
        timeout=60.0,
        check=False,
    )
    assert proc.returncode == 0, (
        f"studio_python subprocess failed (code={proc.returncode}):\n"
        f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"
    )
    return json.loads(proc.stdout.strip())


def test_lab_plugins_directory_layout_and_no_symlinks() -> None:
    assert LAB_PLUGINS_DIR.is_dir(), f"Missing lab plugins directory: {LAB_PLUGINS_DIR}"
    assert not LAB_PLUGINS_DIR.is_symlink()
    symlinks = [str(p) for p in LAB_PLUGINS_DIR.rglob("*") if p.is_symlink()]
    assert not symlinks, f"Symlinks are forbidden under lab/plugins/: {symlinks}"

    for plugin_dir in (
        ECU_PACK_DIR,
        ROM_BUILDER_DIR,
        ROM_OVERLAY_DIR,
        SERVICES_MOCK_DIR,
        HW_STUBS_DIR,
    ):
        assert plugin_dir.is_dir(), f"Missing plugin dir: {plugin_dir}"
        assert (plugin_dir / "plugin.toml").is_file(), f"Missing plugin.toml in {plugin_dir}"


def test_lab_plugins_contract_and_toolkit_free_load(
    studio_dir: Path,
    studio_python: Path,
    tmp_path: Path,
) -> None:
    sample_zip, _sha = build_sample_plugin_zip(
        tmp_path / "e2e-sample-catalog-1.0.0.zip",
        plugin_id="e2e.sample.catalog",
        version="1.0.0",
    )

    script = f"""
import importlib, json, sys
from pathlib import Path
from nulz.rom.providers import default_format_registry
from nulz_studio_sdk import PluginHost, inspect_plugin_package, verify_plugin_contract

plugins_dir = Path({str(LAB_PLUGINS_DIR)!r})
targets = [
    ({ECU_PACK_ID!r}, Path({str(ECU_PACK_DIR)!r})),
    ({ROM_BUILDER_ID!r}, Path({str(ROM_BUILDER_DIR)!r})),
    ({ROM_OVERLAY_ID!r}, Path({str(ROM_OVERLAY_DIR)!r})),
    ({SERVICES_MOCK_ID!r}, Path({str(SERVICES_MOCK_DIR)!r})),
    ({HW_STUBS_ID!r}, Path({str(HW_STUBS_DIR)!r})),
]
results = {{}}
for pid, pdir in targets:
    pkg_manifest, entrypoint = inspect_plugin_package(pdir)
    mod_name, attr_path = entrypoint.split(":", 1)
    pdir_str = str(pdir)
    sys.path.insert(0, pdir_str)
    try:
        obj = importlib.import_module(mod_name)
        for attr in attr_path.split("."):
            obj = getattr(obj, attr)
        plugin_instance = obj() if callable(obj) else obj
    finally:
        if pdir_str in sys.path:
            sys.path.remove(pdir_str)
    report = verify_plugin_contract(plugin_instance)
    assert pkg_manifest.plugin_id == pid, (pkg_manifest.plugin_id, pid)
    host_default = PluginHost(rom_formats=default_format_registry())
    recs_default = host_default.load_core(
        include_entry_points=False,
        plugin_dirs=(plugins_dir,),
        enabled_ids=(),
    )
    host_enabled = PluginHost(rom_formats=default_format_registry())
    recs_enabled = host_enabled.load_core(
        include_entry_points=False,
        plugin_dirs=(plugins_dir,),
        enabled_ids=(pid,),
    )
    data_pack = host_enabled.get_plugin_data_pack(pid)
    data_pack_keys = list(data_pack.asset_keys()) if data_pack is not None else []
    unloaded = host_enabled.unload_plugin(pid)
    results[pid] = {{
        "passed": report.passed,
        "plugin_id": report.plugin_id,
        "api_version": report.manifest.api_version if report.manifest else None,
        "default_enabled": report.manifest.default_enabled if report.manifest else None,
        "capabilities": list(report.manifest.capabilities) if report.manifest else [],
        "data_pack_keys": data_pack_keys,
        "errors": [{{"code": i.code, "message": i.message}} for i in report.errors],
        "warnings": [{{"code": i.code, "message": i.message}} for i in report.warnings],
        "default_states": {{r.plugin_id: r.state for r in recs_default}},
        "enabled_states": {{r.plugin_id: r.state for r in recs_enabled}},
        "enabled_errors": {{r.plugin_id: r.error for r in recs_enabled if r.error}},
        "unloaded": unloaded,
    }}

sample_report = verify_plugin_contract(Path({str(sample_zip)!r}))
payload = {{
    "plugins": results,
    "sample_zip": {{
        "passed": sample_report.passed,
        "plugin_id": sample_report.plugin_id,
        "errors": [{{"code": i.code, "message": i.message}} for i in sample_report.errors],
        "warnings": [{{"code": i.code, "message": i.message}} for i in sample_report.warnings],
    }},
    "pyside6_imported": any(k == "PySide6" or k.startswith("PySide6.") for k in sys.modules),
    "shiboken6_imported": any(k == "shiboken6" or k.startswith("shiboken6.") for k in sys.modules),
}}
print(json.dumps(payload))
"""

    data = _run_studio_python(studio_dir, studio_python, script)
    assert data["pyside6_imported"] is False
    assert data["shiboken6_imported"] is False

    ecu = data["plugins"][ECU_PACK_ID]
    assert ecu["passed"] is True, f"ecu_pack errors: {ecu['errors']}"
    assert ecu["plugin_id"] == ECU_PACK_ID
    assert ecu["api_version"] == "1.1"
    assert ecu["default_enabled"] is False
    assert len(ecu["capabilities"]) == 8
    assert "service_action" in ecu["capabilities"]
    assert ecu["data_pack_keys"] == ["dtc_catalog", "notes"]
    assert ecu["errors"] == []
    assert ecu["warnings"] == []
    assert ecu["default_states"][ECU_PACK_ID] == "disabled"
    assert ecu["enabled_states"][ECU_PACK_ID] == "loaded", ecu["enabled_errors"]
    assert ecu["unloaded"] is True

    svc = data["plugins"][SERVICES_MOCK_ID]
    assert svc["passed"] is True, f"services_mock errors: {svc['errors']}"
    assert svc["plugin_id"] == SERVICES_MOCK_ID
    assert svc["default_enabled"] is False
    assert svc["capabilities"] == []
    assert svc["errors"] == []
    assert svc["warnings"] == []
    assert svc["default_states"][SERVICES_MOCK_ID] == "disabled"
    assert svc["enabled_states"][SERVICES_MOCK_ID] == "loaded", svc["enabled_errors"]
    assert svc["unloaded"] is True

    hw = data["plugins"][HW_STUBS_ID]
    assert hw["passed"] is True, f"hw_stubs errors: {hw['errors']}"
    assert hw["plugin_id"] == HW_STUBS_ID
    assert hw["default_enabled"] is False
    assert hw["capabilities"] == []
    assert hw["errors"] == []
    assert hw["warnings"] == []
    assert hw["default_states"][HW_STUBS_ID] == "disabled"
    assert hw["enabled_states"][HW_STUBS_ID] == "loaded", hw["enabled_errors"]
    assert hw["unloaded"] is True

    ovl = data["plugins"][ROM_OVERLAY_ID]
    assert ovl["passed"] is True, f"rom_overlay errors: {ovl['errors']}"
    assert ovl["plugin_id"] == ROM_OVERLAY_ID
    assert ovl["api_version"] == "1.5"
    assert ovl["default_enabled"] is False
    assert sorted(ovl["capabilities"]) == [
        "live_tuning",
        "rom_definition_source",
        "rom_image_resolver",
        "rom_overlay_provider",
    ]
    assert ovl["errors"] == []
    assert ovl["warnings"] == []
    assert ovl["default_states"][ROM_OVERLAY_ID] == "disabled"
    assert ovl["enabled_states"][ROM_OVERLAY_ID] == "loaded", ovl["enabled_errors"]
    assert ovl["unloaded"] is True

    rb = data["plugins"][ROM_BUILDER_ID]
    assert rb["passed"] is True, f"rom_builder errors: {rb['errors']}"
    assert rb["plugin_id"] == ROM_BUILDER_ID
    assert rb["api_version"] == "1.6"
    assert rb["default_enabled"] is False
    assert sorted(rb["capabilities"]) == [
        "checksum",
        "flash",
        "live_tuning",
        "rom_builder",
        "rom_definition_source",
        "rom_image_resolver",
        "rom_overlay_provider",
    ]
    assert rb["errors"] == []
    assert rb["warnings"] == []
    assert rb["default_states"][ROM_BUILDER_ID] == "disabled"
    assert rb["enabled_states"][ROM_BUILDER_ID] == "loaded", rb["enabled_errors"]
    assert rb["unloaded"] is True

    sample = data["sample_zip"]
    assert sample["passed"] is True, f"sample zip errors: {sample['errors']}"
    assert sample["plugin_id"] == "e2e.sample.catalog"
    assert sample["errors"] == []
    assert sample["warnings"] == []


def test_real_studio_protocols_and_flashing_against_virtual_ecu(
    studio_dir: Path,
    studio_python: Path,
    tmp_path: Path,
) -> None:
    backup_dir = tmp_path / "flash_backups"
    backup_dir.mkdir()
    rom_defs_path = ECU_PACK_DIR / "nulz_e2e_ecu_pack" / "fixtures" / "rom-defs.json"

    with VirtualEcuProcess(broadcast_hz=50.0) as proc:
        script = f"""
import hashlib, json, struct, sys, time
from pathlib import Path

from lab.virtual_ecu import (
    VirtualEcuControlClient,
    build_synthetic_dbc_text,
    build_synthetic_rom_image,
)
from lab.virtual_ecu.protocol_state import DEFAULT_CAL_ID, DEFAULT_CVN, DEFAULT_VIN
from lab.virtual_ecu.rom_fixture import REV_LIMIT_ADDR, REV_LIMIT_MIRROR_ADDR, SYNTH_ROM_ID
from nulz.flashing.engine import FlashStateMachine, expected_confirmation_token
from nulz.flashing.types import FlashPolicy
from nulz.plugins.dbc_can import DbcCanProtocol
from nulz.plugins.host import PluginHost
from nulz.protocols.obd2 import Obd2Protocol
from nulz.protocols.ssm import SsmProtocol
from nulz.protocols.uds import UdsProtocol
from nulz.rom.providers import default_format_registry
from nulz.transport.base import TransportConfig

ecu_addr = {proc.address!r}
plugins_dir = Path({str(LAB_PLUGINS_DIR)!r})
rom_defs_path = Path({str(rom_defs_path)!r})
backup_dir = Path({str(backup_dir)!r})

host = PluginHost(rom_formats=default_format_registry())
recs = host.load_core(
    include_entry_points=False,
    plugin_dirs=(plugins_dir,),
    enabled_ids=({ECU_PACK_ID!r},),
)
assert any(r.plugin_id == {ECU_PACK_ID!r} and r.state == "loaded" for r in recs)

can_provider = host.transports.get("e2e-virtual-can")
kline_provider = host.transports.get("e2e-virtual-kline")
flash_provider = host.flash_providers.get("e2e.uds_flash")
assert can_provider is not None
assert kline_provider is not None
assert flash_provider is not None
assert flash_provider.capabilities().write_hardware_qualified is True

pack = host.rom_formats.load_mixed(rom_defs_path)
rom_def = pack.roms[0]
checksum_provider = host.checksums.resolve(rom_def)
assert checksum_provider is not None

ctrl = VirtualEcuControlClient.from_addr(ecu_addr)
try:
    # 1. OBD-II over ISO-TP CAN with NRC 0x78 injected on Mode 09
    ctrl.reset()
    ctrl.clear_tx_log()
    can_conn = can_provider.open(TransportConfig(interface="virtual-can", channel=ecu_addr))
    try:
        obd = Obd2Protocol().create_session(can_conn)
        obd.open()
        supported = obd.discover_supported_pids()
        assert 0x0C in supported and 0x42 in supported
        obd_sample = obd.poll_once()
        assert obd_sample.values["obd:rpm"] == 2400.0
        ff_dtc, ff_vals = obd.read_freeze_frame()
        assert ff_dtc == "P0300"
        assert ff_vals["Engine Speed"][0] == 2650.0
        dtcs = obd.read_dtcs(include_pending=True, include_permanent=False)
        dtc_codes = [d.code for d in dtcs]
        assert "P0300" in dtc_codes and "P0171" in dtc_codes and "P0420" in dtc_codes

        nrc_before = ctrl.get_stats()["stats"]["nrc78_emitted"]
        ctrl.set_fault(nrc78_sid=0x09, nrc78_count=2)
        info = obd.read_ecu_info(timeout_s=2.0)
        nrc_after = ctrl.get_stats()["stats"]["nrc78_emitted"]
        assert info.vin == DEFAULT_VIN
        assert info.cal_id == DEFAULT_CAL_ID
        assert info.cvn == DEFAULT_CVN.hex().upper()
        assert nrc_after - nrc_before == 2

        assert obd.clear_dtcs() is True
        assert obd.read_dtcs(include_pending=True, include_permanent=False) == []
        obd.close()

        # 2. UDS diagnostics
        ctrl.reset()
        uds = UdsProtocol().create_session(can_conn)
        uds.open()
        sess_body = uds.start_diagnostic_session(0x03)
        assert sess_body[0] == 0x03
        uds_info = uds.read_ecu_info()
        assert uds_info.vin == DEFAULT_VIN
        assert uds_info.cal_id == DEFAULT_CAL_ID
        assert uds_info.part_number != ""
        assert uds_info.extra["ecu_sw_number"] == SYNTH_ROM_ID
        uds_dtcs = uds.read_dtcs()
        assert len(uds_dtcs) == 2
        assert uds.clear_dtcs() is True
        assert uds.read_dtcs() == []
        uds.close()

        # 3. SSM2 over CAN
        ctrl.reset()
        ssm_can = SsmProtocol().create_session(can_conn, transport_mode="can")
        ssm_can.open()
        init_can = ssm_can.ecu_init()
        assert init_can.ecu_id != ""
        assert ssm_can.read_block(0x0010, 12) == SYNTH_ROM_ID.encode("ascii")
        ssm_can.close()
    finally:
        can_conn.close()

    # 4. SSM2 over K-Line
    kline_conn = kline_provider.open(TransportConfig(interface="kline", channel=ecu_addr))
    try:
        ssm_kline = SsmProtocol().create_session(kline_conn, transport_mode="kline")
        ssm_kline.open()
        init_kline = ssm_kline.ecu_init()
        assert init_kline.ecu_id != ""
        assert ssm_kline.read_block(0x0010, 12) == SYNTH_ROM_ID.encode("ascii")
        ssm_kline.close()
    finally:
        kline_conn.close()

    # 5. Passive DBC CAN decode with zero TX
    ctrl.reset()
    ctrl.clear_tx_log()
    passive_conn = can_provider.open(
        TransportConfig(interface="virtual-can", channel=ecu_addr, listen_only=True)
    )
    try:
        dbc = DbcCanProtocol()
        dbc.add_dbc_text(build_synthetic_dbc_text(), source_name="virtual-ecu.dbc")
        dbc_session = dbc.create_session(passive_conn)
        dbc_session.open()
        deadline = time.monotonic() + 2.0
        lp_vals = {{}}
        wanted = {{
            "dbc:telemetryframe.engine_rpm",
            "dbc:telemetryframe.coolant_temp",
            "dbc:telemetryframe.throttle_pos",
            "dbc:telemetryframe.battery_voltage",
        }}
        while time.monotonic() < deadline:
            sample = dbc_session.poll_once(timeout_s=0.1)
            if sample.logparam_values:
                lp_vals.update(sample.logparam_values)
                if wanted <= set(lp_vals):
                    break
        dbc_session.close()
    finally:
        passive_conn.close()
    assert abs(lp_vals["dbc:telemetryframe.engine_rpm"] - 2400.0) < 0.5
    assert abs(lp_vals["dbc:telemetryframe.coolant_temp"] - 88.0) < 0.5
    assert abs(lp_vals["dbc:telemetryframe.throttle_pos"] - 35.0) < 0.5
    assert abs(lp_vals["dbc:telemetryframe.battery_voltage"] - 13.4) < 0.01
    passive_stats = ctrl.get_stats()
    assert passive_stats["stats"]["can_rx_frames"] == 0
    assert passive_stats["tx_log"] == []

    # 6. FlashStateMachine + E2EUdsFlashProvider end-to-end
    ctrl.reset()
    orig_image = build_synthetic_rom_image()
    live_policy = FlashPolicy(
        read_only=False,
        dry_run=False,
        backup_dir=backup_dir,
    )
    fsm = FlashStateMachine(checksum_registry=host.checksums)
    flash_conn = can_provider.open(TransportConfig(interface="virtual-can", channel=ecu_addr))
    try:
        read_out = fsm.read_rom(flash_provider, flash_conn)
        assert read_out.ok is True
        assert read_out.rom_bytes is not None
        assert len(read_out.rom_bytes) == 0x2000
        assert read_out.rom_bytes == orig_image

        # Low-VBAT preflight failure
        ctrl.set_vbat(10.9)
        orig_sha = hashlib.sha256(orig_image).hexdigest()
        orig_token = expected_confirmation_token(SYNTH_ROM_ID, orig_sha, operation="write")
        low_vbat_pf = fsm.preflight_write(
            flash_provider,
            flash_conn,
            orig_image,
            rom_definition=rom_def,
            policy=live_policy,
            confirmed=True,
            confirm_token=orig_token,
        )
        assert low_vbat_pf.passed is False
        assert "battery_voltage" in [c.code for c in low_vbat_pf.blocking_failures]

        # Restore VBAT, modify a cell + recalc checksum, write with NRC 0x78 on 0x31
        ctrl.set_vbat(13.4)
        mod_buf = bytearray(orig_image)
        struct.pack_into(">H", mod_buf, REV_LIMIT_ADDR, 7200)
        struct.pack_into(">H", mod_buf, REV_LIMIT_MIRROR_ADDR, 7200)
        mod_image = checksum_provider.recalculate(mod_buf, rom_def)
        mod_sha = hashlib.sha256(mod_image).hexdigest()
        mod_token = expected_confirmation_token(SYNTH_ROM_ID, mod_sha, operation="write")

        nrc31_before = ctrl.get_stats()["stats"]["nrc78_emitted"]
        ctrl.set_fault(nrc78_sid=0x31, nrc78_count=2)
        write_out = fsm.write_rom(
            flash_provider,
            flash_conn,
            mod_image,
            rom_definition=rom_def,
            policy=live_policy,
            confirmed=True,
            confirm_token=mod_token,
            mode="full",
        )
        nrc31_after = ctrl.get_stats()["stats"]["nrc78_emitted"]
        assert write_out.ok is True, write_out.error
        assert write_out.state == "complete"
        assert nrc31_after - nrc31_before == 2
        verify_read = fsm.read_rom(flash_provider, flash_conn)
        assert verify_read.ok is True
        assert verify_read.rom_bytes == mod_image

        # PONR fault on transfer block 2 -> ecu_corrupted_possible + ecu_corrupted
        fault_buf = bytearray(mod_image)
        struct.pack_into(">H", fault_buf, REV_LIMIT_ADDR, 7400)
        struct.pack_into(">H", fault_buf, REV_LIMIT_MIRROR_ADDR, 7400)
        fault_image = checksum_provider.recalculate(fault_buf, rom_def)
        fault_sha = hashlib.sha256(fault_image).hexdigest()
        fault_token = expected_confirmation_token(SYNTH_ROM_ID, fault_sha, operation="write")

        ctrl.set_fault(fail_transfer_block=2)
        fail_out = fsm.write_rom(
            flash_provider,
            flash_conn,
            fault_image,
            rom_definition=rom_def,
            policy=live_policy,
            confirmed=True,
            confirm_token=fault_token,
            mode="full",
        )
        assert fail_out.ok is False
        assert fail_out.ecu_corrupted_possible is True
        assert ctrl.get_stats()["ecu_corrupted"] is True

        # Clear fault, reject wrong recovery token, then recover with valid RECOVER-... token
        ctrl.set_fault(fail_transfer_block=None)
        bad_rec = fsm.recover_ecu(
            flash_provider,
            flash_conn,
            orig_image,
            rom_definition=rom_def,
            policy=live_policy,
            confirmed=True,
            confirm_token="RECOVER-WRONG-00000000",
        )
        assert bad_rec.ok is False
        assert bad_rec.preflight is not None
        assert "operator_confirmation" in [c.code for c in bad_rec.preflight.blocking_failures]

        rec_token = expected_confirmation_token(SYNTH_ROM_ID, orig_sha, operation="recovery")
        rec_out = fsm.recover_ecu(
            flash_provider,
            flash_conn,
            orig_image,
            rom_definition=rom_def,
            policy=live_policy,
            confirmed=True,
            confirm_token=rec_token,
        )
        assert rec_out.ok is True, rec_out.error
        assert rec_out.state == "complete"
        assert ctrl.get_stats()["ecu_corrupted"] is False
        post_rec_read = fsm.read_rom(flash_provider, flash_conn)
        assert post_rec_read.ok is True
        assert post_rec_read.rom_bytes == orig_image
    finally:
        flash_conn.close()
finally:
    ctrl.close()

payload = {{
    "ok": True,
    "pyside6_imported": any(k == "PySide6" or k.startswith("PySide6.") for k in sys.modules),
    "shiboken6_imported": any(k == "shiboken6" or k.startswith("shiboken6.") for k in sys.modules),
}}
print(json.dumps(payload))
"""

        data = _run_studio_python(studio_dir, studio_python, script)
        assert data["ok"] is True
        assert data["pyside6_imported"] is False
        assert data["shiboken6_imported"] is False


def test_virtual_transports_listen_only_raise_transport_error(
    studio_dir: Path,
    studio_python: Path,
) -> None:
    with VirtualEcuProcess(broadcast_hz=0.0) as proc:
        script = f"""
import json, sys
from pathlib import Path

from lab.virtual_ecu import VirtualEcuControlClient
from nulz.plugins.host import PluginHost
from nulz.rom.providers import default_format_registry
from nulz.transport.base import TransportConfig, TransportError

ecu_addr = {proc.address!r}
plugins_dir = Path({str(LAB_PLUGINS_DIR)!r})

host = PluginHost(rom_formats=default_format_registry())
recs = host.load_core(
    include_entry_points=False,
    plugin_dirs=(plugins_dir,),
    enabled_ids=({ECU_PACK_ID!r},),
)
assert any(r.plugin_id == {ECU_PACK_ID!r} and r.state == "loaded" for r in recs)

can_provider = host.transports.get("e2e-virtual-can")
kline_provider = host.transports.get("e2e-virtual-kline")
assert can_provider is not None
assert kline_provider is not None

ctrl = VirtualEcuControlClient.from_addr(ecu_addr)
try:
    ctrl.reset()
    can_conn = can_provider.open(
        TransportConfig(interface="virtual-can", channel=ecu_addr, listen_only=True)
    )
    try:
        try:
            can_conn.send_frame(0x7E0, b"\\x02\\x01\\x00\\x00\\x00\\x00\\x00\\x00")
        except BaseException as exc:
            can_exc = exc
        else:
            raise AssertionError("VirtualCanConnection.send_frame must fail in listen_only mode")
    finally:
        can_conn.close()

    kline_conn = kline_provider.open(
        TransportConfig(interface="kline", channel=ecu_addr, listen_only=True)
    )
    try:
        try:
            kline_conn.write_bytes(b"\\x80\\x10\\xF0\\x01\\xBF\\x40")
        except BaseException as exc:
            kline_exc = exc
        else:
            raise AssertionError("VirtualKlineConnection.write_bytes must fail in listen_only mode")
    finally:
        kline_conn.close()

    assert isinstance(can_exc, TransportError), f"expected TransportError, got {{type(can_exc)}}"
    assert not isinstance(can_exc, OSError)
    assert isinstance(kline_exc, TransportError), (
        f"expected TransportError, got {{type(kline_exc)}}"
    )
    assert not isinstance(kline_exc, OSError)
    stats = ctrl.get_stats()["stats"]
    assert stats["can_rx_frames"] == 0
    assert stats["listen_only_rejected"] == 0
finally:
    ctrl.close()

payload = {{
    "ok": True,
    "pyside6_imported": any(k == "PySide6" or k.startswith("PySide6.") for k in sys.modules),
    "shiboken6_imported": any(k == "shiboken6" or k.startswith("shiboken6.") for k in sys.modules),
}}
print(json.dumps(payload))
"""

        data = _run_studio_python(studio_dir, studio_python, script)
        assert data["ok"] is True
        assert data["pyside6_imported"] is False
        assert data["shiboken6_imported"] is False


def test_virtual_can_eof_close_wakeup_and_reopen_flush(
    studio_dir: Path,
    studio_python: Path,
) -> None:
    script = f"""
import json, sys, threading, time
from pathlib import Path

from lab.virtual_ecu import VirtualEcuProcess
from nulz.model import FrameRecord
from nulz.plugins.host import PluginHost
from nulz.rom.providers import default_format_registry
from nulz.transport.base import TransportConfig, TransportError

plugins_dir = Path({str(LAB_PLUGINS_DIR)!r})
repo_root = Path({str(REPO_ROOT)!r})

host = PluginHost(rom_formats=default_format_registry())
recs = host.load_core(
    include_entry_points=False,
    plugin_dirs=(plugins_dir,),
    enabled_ids=({ECU_PACK_ID!r},),
)
assert any(r.plugin_id == {ECU_PACK_ID!r} and r.state == "loaded" for r in recs)

can_provider = host.transports.get("e2e-virtual-can")
assert can_provider is not None

# 1. Server stop/EOF while open must raise TransportError instead of returning None forever.
eof_proc = VirtualEcuProcess(broadcast_hz=50.0, repo_root=repo_root)
eof_proc.start()
eof_conn = None
try:
    eof_conn = can_provider.open(
        TransportConfig(interface="virtual-can", channel=eof_proc.address)
    )
    first_frame = eof_conn.recv_frame(timeout_s=1.0)
    assert first_frame is not None, "expected broadcast frame before stopping VirtualECU"
    eof_proc.stop()
    deadline = time.monotonic() + 2.0
    eof_raised = False
    while time.monotonic() < deadline:
        try:
            frame = eof_conn.recv_frame(timeout_s=1.0)
        except TransportError:
            eof_raised = True
            break
        assert frame is not None, (
            "recv_frame returned None instead of raising TransportError on EOF"
        )
    assert eof_raised, "VirtualCanConnection did not raise TransportError after server EOF"
finally:
    if eof_conn is not None:
        eof_conn.close()
    eof_proc.stop()

# 2. close() from another thread wakes blocking recv_frame(timeout_s=5.0) with TransportError.
idle_proc = VirtualEcuProcess(broadcast_hz=0.0, repo_root=repo_root)
idle_proc.start()
wake_conn = None
reopen_conn = None
closer_thread = None
try:
    wake_conn = can_provider.open(
        TransportConfig(interface="virtual-can", channel=idle_proc.address)
    )

    def _close_soon() -> None:
        time.sleep(0.1)
        wake_conn.close()

    closer_thread = threading.Thread(target=_close_soon, daemon=True)
    t0 = time.monotonic()
    closer_thread.start()
    try:
        wake_conn.recv_frame(timeout_s=5.0)
    except TransportError:
        elapsed = time.monotonic() - t0
    else:
        raise AssertionError("blocking recv_frame must raise TransportError when close() is called")
    closer_thread.join(timeout=2.0)
    assert elapsed < 1.0, f"close() wakeup took too long: {{elapsed:.3f}}s"

    # 3. Reopening a connection clears any stale frames left in _rx_queue.
    reopen_conn = can_provider.open(
        TransportConfig(interface="virtual-can", channel=idle_proc.address)
    )
    reopen_conn.close()
    stale = FrameRecord(
        arbitration_id=0x123,
        data=b"\\xDE\\xAD",
        timestamp=0.0,
        received_monotonic=0.0,
        is_extended_id=False,
        dlc=2,
    )
    reopen_conn._rx_queue.put(stale)
    assert not reopen_conn._rx_queue.empty()
    reopen_conn.open()
    assert reopen_conn._rx_queue.empty(), "open() did not flush stale _rx_queue items"
    assert reopen_conn.recv_frame(timeout_s=0.1) is None
finally:
    if wake_conn is not None:
        wake_conn.close()
    if closer_thread is not None:
        closer_thread.join(timeout=2.0)
    if reopen_conn is not None:
        reopen_conn.close()
    idle_proc.stop()

payload = {{
    "ok": True,
    "pyside6_imported": any(k == "PySide6" or k.startswith("PySide6.") for k in sys.modules),
    "shiboken6_imported": any(k == "shiboken6" or k.startswith("shiboken6.") for k in sys.modules),
}}
print(json.dumps(payload))
"""

    data = _run_studio_python(studio_dir, studio_python, script)
    assert data["ok"] is True
    assert data["pyside6_imported"] is False
    assert data["shiboken6_imported"] is False


def test_services_mock_selective_override_and_https_validation(
    studio_dir: Path,
    studio_python: Path,
    tmp_path: Path,
) -> None:
    for py_file in SERVICES_MOCK_DIR.rglob("*.py"):
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in ast.walk(tree):
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                imported = [alias.name for alias in node.names]
                assert "_validate_https_url" not in imported, f"private import in {py_file}"
            elif isinstance(node, ast.Name):
                assert node.id != "_validate_https_url", f"private ref in {py_file}"
            elif isinstance(node, ast.Attribute):
                assert node.attr != "_validate_https_url", f"private attr in {py_file}"

    cfg_path = tmp_path / "mock_services.json"
    script = f"""
import json, os, sys, urllib.request
from pathlib import Path

sys.path.insert(0, str(Path({str(SERVICES_MOCK_DIR)!r})))
from nulz.updater import UpdateError
from nulz_e2e_services_mock import CONFIG_ENV_VAR, E2EServicesMockPlugin

cfg_path = Path({str(cfg_path)!r})
prev_env = os.environ.get(CONFIG_ENV_VAR)

class _FakeUiContext:
    def __init__(self) -> None:
        self.calls = []
        self.cleanups = []
        self.window = None

    def override_services(self, **kwargs):
        self.calls.append(kwargs)
        keys = tuple(sorted(kwargs))
        def _undo():
            self.calls.append({{"_undo": keys}})
        return _undo

    def add_cleanup(self, fn):
        self.cleanups.append(fn)

def _run_case(payload):
    cfg_path.write_text(json.dumps(payload), encoding="utf-8")
    os.environ[CONFIG_ENV_VAR] = str(cfg_path)
    ctx = _FakeUiContext()
    plugin = E2EServicesMockPlugin()
    plugin.register_ui(ctx)
    return ctx

try:
    ctx_cat = _run_case({{"catalog": {{"entries": [], "routes": {{}}}}, "updater": None}})
    assert len(ctx_cat.calls) == 1
    assert list(ctx_cat.calls[0].keys()) == ["plugin_catalog"]
    catalog_svc = ctx_cat.calls[0]["plugin_catalog"]

    for bad_url, expected_fragment in (
        ("http://api.github.com/repos/nulz-org/example/releases", "non-HTTPS"),
        ("https://evil.example.com/repos/nulz-org/example/releases", "untrusted host"),
        ("https://evil.example.com/plugin.zip", "untrusted host"),
    ):
        req = urllib.request.Request(bad_url)
        try:
            catalog_svc.urlopen_fn(req)
        except UpdateError as exc:
            assert expected_fragment in str(exc), f"unexpected UpdateError for {{bad_url}}: {{exc}}"
        else:
            raise AssertionError(f"expected UpdateError for disallowed URL: {{bad_url}}")

    ctx_upd = _run_case(
        {{
            "catalog": None,
            "updater": {{"repo": "nulz-org/studio", "current_version": "1.0.0", "routes": {{}}}},
        }}
    )
    assert len(ctx_upd.calls) == 1
    assert list(ctx_upd.calls[0].keys()) == ["updates"]

    ctx_none = _run_case({{"catalog": None, "updater": None}})
    assert ctx_none.calls == []
finally:
    if prev_env is None:
        os.environ.pop(CONFIG_ENV_VAR, None)
    else:
        os.environ[CONFIG_ENV_VAR] = prev_env

payload = {{
    "ok": True,
    "pyside6_imported": any(k == "PySide6" or k.startswith("PySide6.") for k in sys.modules),
    "shiboken6_imported": any(k == "shiboken6" or k.startswith("shiboken6.") for k in sys.modules),
}}
print(json.dumps(payload))
"""

    data = _run_studio_python(studio_dir, studio_python, script)
    assert data["ok"] is True
    assert data["pyside6_imported"] is False
    assert data["shiboken6_imported"] is False


def test_live_tuning_manager_over_real_can_and_virtual_ecu(
    studio_dir: Path,
    studio_python: Path,
) -> None:
    rom_defs_path = ECU_PACK_DIR / "nulz_e2e_ecu_pack" / "fixtures" / "rom-defs.json"

    with VirtualEcuProcess(broadcast_hz=20.0) as proc:
        script = f"""
import json, sys, threading
from pathlib import Path

from lab.virtual_ecu import VirtualEcuControlClient, build_synthetic_rom_image
from nulz.plugins.host import PluginHost
from nulz.rom.engine import RomSession
from nulz.rom.live_tuning import LiveTuningError
from nulz.rom.providers import default_format_registry
from nulz.transport.base import TransportConfig, TransportError

ecu_addr = {proc.address!r}
plugins_dir = Path({str(LAB_PLUGINS_DIR)!r})
rom_defs_path = Path({str(rom_defs_path)!r})

host = PluginHost(rom_formats=default_format_registry())
recs = host.load_core(
    include_entry_points=False,
    plugin_dirs=(plugins_dir,),
    enabled_ids=({ECU_PACK_ID!r},),
)
assert any(r.plugin_id == {ECU_PACK_ID!r} and r.state == "loaded" for r in recs)

can_provider = host.transports.get("e2e-virtual-can")
lt_provider = host.live_tuning_providers.get("e2e.live_tuning")
assert can_provider is not None
assert lt_provider is not None

pack = host.rom_formats.load_mixed(rom_defs_path)
rom_def = pack.roms[0]
assert lt_provider.supports_rom(rom_def) is True
session = RomSession(rom_def, build_synthetic_rom_image(), checksum_registry=host.checksums)

class _SharedCanStubController:
    def __init__(self, conn) -> None:
        self._conn = conn
        self.control_active = False
        self._lock = threading.Lock()
        self._rx_listeners = {{}}
        self._lc_listeners = []
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._rx_loop, daemon=True)
        self._thread.start()

    def _rx_loop(self) -> None:
        while not self._stop.is_set():
            try:
                frame = self._conn.recv_frame(timeout_s=0.05)
            except TransportError:
                break
            if frame is None:
                continue
            with self._lock:
                callbacks = list(self._rx_listeners.get(frame.arbitration_id, ()))
            for cb in callbacks:
                cb(frame.arbitration_id, frame.data)

    def send_can_frame(self, arb_id: int, data: bytes, *, command: str = "") -> bool:
        del command
        if not self.control_active:
            return False
        self._conn.send_frame(arb_id, data)
        return True

    def add_can_rx_listener(self, arb_id: int, cb) -> None:
        with self._lock:
            self._rx_listeners.setdefault(int(arb_id), []).append(cb)

    def remove_can_rx_listener(self, cb) -> None:
        with self._lock:
            for arb_id in list(self._rx_listeners):
                bucket = [item for item in self._rx_listeners[arb_id] if item != cb]
                if bucket:
                    self._rx_listeners[arb_id] = bucket
                else:
                    del self._rx_listeners[arb_id]

    def add_bus_lifecycle_listener(self, cb) -> None:
        with self._lock:
            if cb not in self._lc_listeners:
                self._lc_listeners.append(cb)

    def remove_bus_lifecycle_listener(self, cb) -> None:
        with self._lock:
            if cb in self._lc_listeners:
                self._lc_listeners.remove(cb)

    def rx_listener_count(self) -> int:
        with self._lock:
            return sum(len(v) for v in self._rx_listeners.values())

    def lifecycle_listener_count(self) -> int:
        with self._lock:
            return len(self._lc_listeners)

    def stop(self) -> None:
        self._stop.set()
        self._thread.join(timeout=2.0)

ctrl = VirtualEcuControlClient.from_addr(ecu_addr)
can_conn = None
stub = None
mgr = None
try:
    ctrl.reset()
    can_conn = can_provider.open(TransportConfig(interface="virtual-can", channel=ecu_addr))
    stub = _SharedCanStubController(can_conn)
    mgr = lt_provider.create_manager(session, stub)
    assert stub.rx_listener_count() == 1
    assert stub.lifecycle_listener_count() == 1

    # Arming while control_active=False must fail with LiveTuningError.
    try:
        mgr.arm()
    except LiveTuningError:
        pass
    else:
        raise AssertionError("mgr.arm() must raise LiveTuningError when control_active=False")

    # Arm via real CAN 0x7A0/0x7A8 PING and edit a cell in fuel_main.
    stub.control_active = True
    armed_status = mgr.arm()
    assert armed_status.armed is True and armed_status.connected is True

    cur_val = session.read_cell("fuel_main", 0, 0)
    new_val = round(cur_val + 0.5, 2)
    assert session.write_table_cells("fuel_main", {{(0, 0): new_val}}) is True
    edit_stats = ctrl.get_stats()
    assert edit_stats["live_ram_patch_count"] > 0
    assert edit_stats["stats"]["live_tuning_writes"] >= 1
    assert mgr.readback_verify_all() == (True, [])

    # Reset ECU behind manager's back -> readback detects real RAM divergence.
    ctrl.command("reset")
    assert ctrl.get_stats()["live_ram_patch_count"] == 0
    ok_div, div_errors = mgr.readback_verify_all()
    assert ok_div is False and len(div_errors) > 0

    # reconnect_sync() re-patches ECU RAM and restores parity.
    mgr.reconnect_sync()
    sync_stats = ctrl.get_stats()
    assert sync_stats["live_ram_patch_count"] > 0
    assert sync_stats["stats"]["live_tuning_writes"] >= 1
    assert mgr.readback_verify_all() == (True, [])

    # revert_all() clears all RAM patches on ECU.
    mgr.revert_all()
    rev_stats = ctrl.get_stats()
    assert rev_stats["live_ram_patch_count"] == 0
    assert rev_stats["stats"]["live_tuning_reverts"] >= 1

    mgr.close()
    assert stub.rx_listener_count() == 0
    assert stub.lifecycle_listener_count() == 0
    mgr = None
finally:
    if mgr is not None:
        mgr.close()
    if stub is not None:
        stub.stop()
    if can_conn is not None:
        can_conn.close()
    ctrl.close()

payload = {{
    "ok": True,
    "pyside6_imported": any(k == "PySide6" or k.startswith("PySide6.") for k in sys.modules),
    "shiboken6_imported": any(k == "shiboken6" or k.startswith("shiboken6.") for k in sys.modules),
}}
print(json.dumps(payload))
"""

        data = _run_studio_python(studio_dir, studio_python, script)
        assert data["ok"] is True
        assert data["pyside6_imported"] is False
        assert data["shiboken6_imported"] is False


def test_hw_stubs_register_ui_replaces_and_restores_transports(
    studio_dir: Path,
    studio_python: Path,
    tmp_path: Path,
) -> None:
    cfg_path = tmp_path / "hw_stubs.json"
    script = f"""
import json, os, sys, types
from pathlib import Path

sys.path.insert(0, str(Path({str(HW_STUBS_DIR)!r})))
from nulz_e2e_hw_stubs import CONFIG_ENV_VAR, E2EHwStubsPlugin
from nulz_e2e_hw_stubs.plugin import _ensure_repo_root_on_path

cfg_path = Path({str(cfg_path)!r})
expected_repo_root = Path({str(REPO_ROOT)!r}).resolve()
prev_env = os.environ.get(CONFIG_ENV_VAR)

_ensure_repo_root_on_path()
assert str(expected_repo_root) in sys.path
assert (expected_repo_root / "lab" / "usb_stubs").is_dir()

class _FakeRegistry:
    def __init__(self, items):
        self._items = dict(items)

    def get(self, pid):
        if pid not in self._items:
            raise KeyError(pid)
        return self._items[pid]

    def register(self, provider):
        self._items[provider.provider_id] = provider

    def unregister(self, pid):
        self._items.pop(pid, None)

class _FakeUiContext:
    def __init__(self, reg):
        self.cleanups = []
        self.window = types.SimpleNamespace(
            controller=types.SimpleNamespace(transport_registry=reg)
        )

    def add_cleanup(self, fn):
        self.cleanups.append(fn)

orig_gs = types.SimpleNamespace(provider_id="gs_usb", marker="orig_gs")
orig_sm2 = types.SimpleNamespace(provider_id="sm2", marker="orig_sm2")
orig_sk = types.SimpleNamespace(provider_id="serial-kline", marker="orig_sk")
reg = _FakeRegistry({{
    "gs_usb": orig_gs,
    "sm2": orig_sm2,
    "serial-kline": orig_sk,
}})

try:
    os.environ.pop(CONFIG_ENV_VAR, None)
    plugin = E2EHwStubsPlugin()
    plugin.register_ui(_FakeUiContext(reg))
    assert reg.get("serial-kline") is orig_sk

    cfg_path.write_text(
        json.dumps(
            {{"ecu_addr": "127.0.0.1:12345", "providers": ["gs_usb", "sm2", "serial-kline"]}}
        ),
        encoding="utf-8",
    )
    os.environ[CONFIG_ENV_VAR] = str(cfg_path)
    had_serial = "serial" in sys.modules
    if not had_serial:
        sys.modules["serial"] = types.ModuleType("serial")
    try:
        ctx = _FakeUiContext(reg)
        plugin.register_ui(ctx)
        replaced_sk = reg.get("serial-kline")
        assert replaced_sk is not orig_sk
        assert replaced_sk.provider_id == "serial-kline"
        assert ctx.cleanups
        for fn in ctx.cleanups:
            fn()
        assert reg.get("serial-kline") is orig_sk
        assert reg.get("gs_usb") is orig_gs
        assert reg.get("sm2") is orig_sm2
    finally:
        if not had_serial:
            sys.modules.pop("serial", None)
finally:
    if prev_env is None:
        os.environ.pop(CONFIG_ENV_VAR, None)
    else:
        os.environ[CONFIG_ENV_VAR] = prev_env

payload = {{
    "ok": True,
    "pyside6_imported": any(k == "PySide6" or k.startswith("PySide6.") for k in sys.modules),
    "shiboken6_imported": any(k == "shiboken6" or k.startswith("shiboken6.") for k in sys.modules),
}}
print(json.dumps(payload))
"""
    data = _run_studio_python(studio_dir, studio_python, script)
    assert data["ok"] is True
    assert data["pyside6_imported"] is False
    assert data["shiboken6_imported"] is False


def test_virtual_kline_connection_set_baudrate_contract(
    studio_dir: Path,
    studio_python: Path,
) -> None:
    with VirtualEcuProcess(broadcast_hz=0.0) as proc:
        script = f"""
import json, socket, threading
from pathlib import Path

from nulz.plugins.host import PluginHost
from nulz.rom.providers import default_format_registry
from nulz.transport.base import TransportConfig, TransportError

ecu_addr = {proc.address!r}
plugins_dir = Path({str(LAB_PLUGINS_DIR)!r})

host = PluginHost(rom_formats=default_format_registry())
recs = host.load_core(
    include_entry_points=False,
    plugin_dirs=(plugins_dir,),
    enabled_ids=({ECU_PACK_ID!r},),
)
assert any(r.plugin_id == {ECU_PACK_ID!r} and r.state == "loaded" for r in recs)

kline_provider = host.transports.get("e2e-virtual-kline")
assert kline_provider is not None

cfg = TransportConfig(interface="kline", channel=ecu_addr, bitrate=10400)
conn = kline_provider.open(cfg)
try:
    assert conn.baudrate == 10400
    conn.set_baudrate(125000)
    assert conn.baudrate == 125000

    for bad, exc_type in ((0, ValueError), (-1, ValueError), (True, TypeError)):
        raised = False
        try:
            conn.set_baudrate(bad)
        except exc_type:
            raised = True
        assert raised, (bad, exc_type)
        assert conn.baudrate == 125000
finally:
    conn.close()

# Closed connection raises TransportError without mutating baudrate.
closed_raised = False
try:
    conn.set_baudrate(62500)
except TransportError:
    closed_raised = True
assert closed_raised is True
assert conn.baudrate == 125000

# Reopening resets local baudrate to config.bitrate to stay aligned with fresh TCP socket.
conn.open()
try:
    assert conn.baudrate == 10400
    conn.set_baudrate(62500)
    assert conn.baudrate == 62500
finally:
    conn.close()

# Server error or mismatched response type must raise TransportError without mutating baudrate.
responses = [
    {{"type": "error", "error": "rejected"}},
    {{"type": "pong"}},
    {{"type": "kline_baudrate", "baudrate": -5}},
]
srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
srv.bind(("127.0.0.1", 0))
srv.listen(4)
srv_port = int(srv.getsockname()[1])

def _serve() -> None:
    try:
        client, _addr = srv.accept()
        with client:
            buf = b""
            for payload in responses:
                while b"\\n" not in buf:
                    chunk = client.recv(4096)
                    if not chunk:
                        return
                    buf += chunk
                _line, buf = buf.split(b"\\n", 1)
                client.sendall((json.dumps(payload) + "\\n").encode("utf-8"))
    finally:
        srv.close()

t = threading.Thread(target=_serve, daemon=True)
t.start()

err_conn = kline_provider.open(
    TransportConfig(interface="kline", channel=f"127.0.0.1:{{srv_port}}", bitrate=10400)
)
try:
    for target in (62500, 100000, 125000):
        raised = False
        try:
            err_conn.set_baudrate(target)
        except TransportError:
            raised = True
        assert raised is True, target
        assert err_conn.baudrate == 10400
finally:
    err_conn.close()
t.join(timeout=2.0)

print(json.dumps({{"ok": True}}))
"""
        data = _run_studio_python(studio_dir, studio_python, script)
        assert data["ok"] is True
