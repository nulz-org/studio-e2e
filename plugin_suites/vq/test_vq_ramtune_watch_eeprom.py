"""Deep E2E tests for VQ RamTune v1, Dynamic Watch, 10 FA EEPROM, XML checksums, and 1ME3B."""

from __future__ import annotations

import json
import shutil
import struct
from typing import TYPE_CHECKING, Any

import pytest

from harness.app_launcher import REPO_ROOT
from plugin_suites.vq.test_vq_rom_diagnostics_flash_mcp import (
    _parse_mcp_json,
    _run_studio_python_json,
)
from plugin_suites.vq.virtual_hitachi_ecu import VirtualHitachiVqCore
from plugin_suites.vq.virtual_hitachi_ramtune import VirtualHitachiRamTune
from plugin_suites.vq.virtual_hitachi_server import VirtualHitachiServer
from plugin_suites.vq.vq_rom_fixture import (
    SH7059_ROM_SIZE,
    build_nissan_xml_checksum_fixture,
    build_vq_synthetic_rom,
    recalculate_vq_rom_checksums,
    verify_vq_rom_checksums,
)

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from harness.app_launcher import StudioSession

pytestmark = [pytest.mark.e2e, pytest.mark.plugin, pytest.mark.plugin_vq]

_VQ_PLUGIN_ID = "nulz.vq"
_ECU_PACK_PLUGIN_DIR = REPO_ROOT / "lab" / "plugins" / "nulz_e2e_ecu_pack"
_LTCF_CONFIG_ADDR = 0x000DBF00
_LTCF_FP = 0x374D464B
_MSCF_CONFIG_ADDR = 0x000D6800
_MSCF_SELECTOR_HOOK_ADDR = 0x000CE8DC
_MSCF_SELECTOR_HOOK_TARGET = 0x000D2108
_ME3B_3D_ADDR = 0x0F4FC
_ME3B_EXPECTED_CHECKSUM_KEYS: frozenset[str] = frozenset(
    {
        "sum16_a",
        "sum16_b",
        "boot_sum16",
        "vector_sum16",
        "runtime_a_sum",
        "runtime_a_xor",
        "runtime_b_sum",
        "runtime_b_xor",
    }
)


def _embed_ltcf_jk08a(rom_bytes: bytes, fingerprint: int = _LTCF_FP) -> bytes:
    buf = bytearray(rom_bytes)
    # Embed Map Switching (selector_host_call + MSCF v2) alongside LTCF so the VQ overlay
    # provider attaches Map 1 table renames and ms_limiter_shadow live-tuning metadata.
    struct.pack_into(">I", buf, _MSCF_SELECTOR_HOOK_ADDR, _MSCF_SELECTOR_HOOK_TARGET)
    buf[_MSCF_CONFIG_ADDR : _MSCF_CONFIG_ADDR + 0x20] = b"\x00" * 0x20
    buf[_MSCF_CONFIG_ADDR : _MSCF_CONFIG_ADDR + 5] = b"MSCF\x02"
    struct.pack_into(">I", buf, _MSCF_CONFIG_ADDR + 0x1C, 0xA55A5AA5)

    buf[_LTCF_CONFIG_ADDR : _LTCF_CONFIG_ADDR + 0x18] = b"\x00" * 0x18
    buf[_LTCF_CONFIG_ADDR : _LTCF_CONFIG_ADDR + 4] = b"LTCF"
    struct.pack_into(">I", buf, _LTCF_CONFIG_ADDR + 0x0C, fingerprint & 0xFFFFFFFF)
    buf[_LTCF_CONFIG_ADDR + 0x14 : _LTCF_CONFIG_ADDR + 0x18] = b"LT01"
    # Seed Map 1 limiter tables to match VirtualHitachiRamTune initial shadows so arm() is clean.
    struct.pack_into(">4H", buf, 0x934E, 7000, 7100, 7200, 7300)
    struct.pack_into(">H", buf, 0x942C, 6800)
    return recalculate_vq_rom_checksums(buf, "JK08A")


_RAMTUNE_PROBE_SCRIPT = r"""
import json, struct, sys, threading
from pathlib import Path
from nulz.plugins.builtins import create_plugin_host
from nulz.plugins.host_discovery import load_dir_plugin
from nulz.rom.defs import load_definition_pack
from nulz.rom.engine import RomSession
from nulz.rom.overlays import materialize_rom_overlay, resolve_rom_image
from nulz_studio_sdk import LiveSyncState, LiveTuningError, TransportConfig, TransportError
from lab.virtual_ecu.client import VirtualEcuControlClient

vq_dir = Path(sys.argv[1])
ecu_pack_dir = Path(sys.argv[2])
addr = sys.argv[3]
rom_path = Path(sys.argv[4])
rom_bytes = rom_path.read_bytes()

host = create_plugin_host(
    include_dbc=False,
    include_flashers=False,
    include_subaru=False,
    include_entry_points=False,
)
vq_rec = load_dir_plugin(host, vq_dir, disabled=frozenset())
ecu_rec = load_dir_plugin(
    host,
    ecu_pack_dir,
    disabled=frozenset(),
    enabled=frozenset({"nulz.e2e.ecu_pack"}),
)
assert vq_rec.state == "loaded", f"nulz.vq failed: {vq_rec.state} {vq_rec.error}"
assert ecu_rec.state == "loaded", f"ecu pack failed: {ecu_rec.state} {ecu_rec.error}"

pack = load_definition_pack(host.bundled_rom_definition_paths()[0])
jk_base, jk_res = resolve_rom_image(
    rom_bytes,
    pack,
    overlay_registry=host.rom_overlay_providers,
)
assert jk_base is not None, "Failed to match JK08A ROM definition"
assert jk_res is not None and jk_res.match_kind == "patched", (
    f"Expected patched JK08A overlay resolution, got {jk_res!r}"
)
jk_def = materialize_rom_overlay(jk_base, jk_res)

can_prov = host.transports.get("e2e-virtual-can")
lt_prov = host.live_tuning_providers.get("vq.ramtune_v1")
assert lt_prov is not None and lt_prov.supports_rom(jk_def) is True


class _SharedCanController:
    def __init__(self, conn) -> None:
        self._conn = conn
        self._lock = threading.Lock()
        self._rx_listeners = {}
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

    def emit_lifecycle(self, event_name: str) -> None:
        with self._lock:
            listeners = list(self._lc_listeners)
        for cb in listeners:
            cb(event_name)

    def stop(self) -> None:
        self._stop.set()
        self._thread.join(timeout=2.0)


def _find_table_id(session, name: str) -> str:
    for tbl in session.definition.tables:
        if tbl.name == name:
            return tbl.id
    raise AssertionError(f"Table {name!r} not found in JK08A definition")


session = RomSession(
    jk_def,
    rom_bytes,
    checksum_registry=host.checksums,
    base_definition=jk_base,
    resolution=jk_res,
)
maf_factor_tid = _find_table_id(session, "MAF Factor")
ms_fc_tid = _find_table_id(session, "Map 1 - Engine Speed Limit - Fuel Cut")
maf_b1_tid = _find_table_id(session, "MAF Sensor Transfer - Bank 1")
maf_b2_tid = _find_table_id(session, "MAF Sensor Transfer - Bank 2")

cfg = TransportConfig(
    provider_id="e2e-virtual-can",
    interface="virtual-can",
    channel=addr,
    bitrate=500000,
    listen_only=False,
)

with VirtualEcuControlClient.from_addr(addr) as ctrl, can_prov.open(cfg) as can_conn:
    stub = _SharedCanController(can_conn)
    try:
        # 1. LTCF fingerprint mismatch blocks arming fail-closed.
        ctrl.command("set_ramtune_state", build_fingerprint=0xDEADBEEF)
        mgr = lt_prov.create_manager(session, stub, initial_active_map_slot=0)
        fp_err = ""
        try:
            mgr.arm()
        except LiveTuningError as exc:
            fp_err = str(exc)
        assert fp_err and not mgr.armed, f"Expected fingerprint mismatch error, got {fp_err!r}"

        # 2. Valid LTCF fingerprint arms cleanly.
        ctrl.command(
            "set_ramtune_state",
            build_fingerprint=None,
            mscf_present=True,
            active_map_slot=0,
        )
        st_arm = mgr.arm()
        assert st_arm.armed is True and st_arm.fingerprint_hex == "0x374D464B"
        pool_size = mgr.pool_size

        # 3. Direct scalar write (MAF Factor, scalar_id=1, 1 byte uint8 at 0x8A27, x/250 scaling).
        assert session.write_table_cells(maf_factor_tid, {(0, 0): 0.0120}, label="Edit MAF Factor")
        scalar_state = mgr.table_state(maf_factor_tid).value
        scalar_expected = bytes(session.working[0x8A27:0x8A28])
        scalar_readback = mgr.provider.read_bytes(1, 0x02, 1)

        # 4. ms_limiter_shadow write (Map 1 Fuel Cut, scalar_id=7, sub_off=0).
        mgr.on_active_map_slot_changed(0)
        assert session.write_table_cells(ms_fc_tid, {(0, 0): 7400.0}, label="Edit Fuel Cut")
        ms_state = mgr.table_state(ms_fc_tid).value
        ms_expected = bytes(session.working[0x934E:0x9350])
        ms_readback = mgr.provider.read_bytes(2, 0, 2)

        # 5. Dual-MAF linked mirror table write allocates slots & pool for both banks.
        assert session.write_table_cells(maf_b1_tid, {(0, 0): 10.0}, label="Edit MAF B1")
        b1_mapped = mgr.is_table_mapped(maf_b1_tid)
        b2_mapped = mgr.is_table_mapped(maf_b2_tid)
        slots_after_maf = [
            {
                "slot": a.slot,
                "rom_addr": a.rom_addr,
                "pool_off": a.pool_off,
                "length": a.length,
                "rb_match": mgr.provider.read_bytes(0, a.pool_off, 2)
                == bytes(session.working[a.rom_addr : a.rom_addr + 2]),
            }
            for a in mgr.active_slots
        ]
        pool_used = mgr.pool_used
        stats_mapped = ctrl.get_stats()

        # 6. Corrupt readback triggers ram_diverged & FAILED state.
        ctrl.command("set_ramtune_state", read_xor_mask=0xFF)
        assert session.write_table_cells(maf_factor_tid, {(0, 0): 0.0160}, label="Bad readback")
        corrupt_diverged = mgr.ram_diverged
        corrupt_scalar_state = mgr.table_state(maf_factor_tid).value
        ctrl.command("set_ramtune_state", read_xor_mask=0)
        assert session.write_table_cells(maf_factor_tid, {(0, 0): 0.0200}, label="Clean readback")
        recovered_scalar_state = mgr.table_state(maf_factor_tid).value

        # 7. Disarm keeping RAM overlays, then reconnect with a fresh manager and recover slots.
        st_keep = mgr.disarm(revert=False)
        stats_keep = ctrl.get_stats()
        mgr.close()

        mgr2 = lt_prov.create_manager(session, stub, initial_active_map_slot=0)
        st_reconn = mgr2.arm()
        reconn_slots = len(mgr2.active_slots)

        # 8. simulate_ecu_reset wipes ECU RAM pool -> fail-closed disarm.
        ctrl.command("simulate_ecu_reset")
        mgr2.on_ecu_reset()
        st_after_reset = mgr2.status()
        stats_after_reset = ctrl.get_stats()
        mgr2.close()

        # 9. Bus disconnect disarms fail-closed.
        mgr3 = lt_prov.create_manager(session, stub, initial_active_map_slot=0)
        mgr3.arm()
        assert session.write_table_cells(maf_factor_tid, {(0, 0): 0.0240}, label="Before drop")
        stub.emit_lifecycle("disconnected")
        mgr3.on_bus_disconnect()
        st_after_drop = mgr3.status()
        mgr3.close()

        # 10. Fresh arm + revert_all clears overlays cleanly.
        mgr4 = lt_prov.create_manager(session, stub, initial_active_map_slot=0)
        mgr4.arm()
        st_reverted = mgr4.revert_all()
        stats_reverted = ctrl.get_stats()
        mgr4.close()
    finally:
        stub.stop()

payload = {
    "fp_err": fp_err,
    "pool_size": pool_size,
    "scalar_state": scalar_state,
    "scalar_rb_match": scalar_readback == scalar_expected,
    "ms_state": ms_state,
    "ms_rb_match": ms_readback == ms_expected,
    "b1_mapped": b1_mapped,
    "b2_mapped": b2_mapped,
    "slots_after_maf": slots_after_maf,
    "pool_used": pool_used,
    "ecu_slots_mapped": stats_mapped["ramtune_active_slots"],
    "corrupt_diverged": corrupt_diverged,
    "corrupt_scalar_state": corrupt_scalar_state,
    "recovered_scalar_state": recovered_scalar_state,
    "keep_armed": st_keep.armed,
    "keep_locked": st_keep.locked_keep_ram,
    "ecu_locked_keep": stats_keep["ramtune_locked"],
    "ecu_slots_keep": stats_keep["ramtune_active_slots"],
    "reconn_armed": st_reconn.armed,
    "reconn_slots": reconn_slots,
    "reset_armed": st_after_reset.armed,
    "reset_diverged": st_after_reset.ram_diverged,
    "reset_allocs": len(st_after_reset.allocations),
    "ecu_reset_slots": stats_after_reset["ramtune_active_slots"],
    "ecu_reset_locked": stats_after_reset["ramtune_locked"],
    "drop_armed": st_after_drop.armed,
    "drop_connected": st_after_drop.connected,
    "drop_diverged": st_after_drop.ram_diverged,
    "drop_error": st_after_drop.last_error,
    "revert_armed": st_reverted.armed,
    "revert_diverged": st_reverted.ram_diverged,
    "ecu_revert_slots": stats_reverted["ramtune_active_slots"],
}
print("__NULZ_VQ_E2E_JSON__:" + json.dumps(payload))
"""

_WATCH_PROBE_SCRIPT = r"""
import json, sys, time
from pathlib import Path
from nulz.plugins.builtins import create_plugin_host
from nulz.plugins.host_discovery import load_dir_plugin
from nulz_studio_sdk import TransportConfig
from lab.virtual_ecu.client import VirtualEcuControlClient

vq_dir = Path(sys.argv[1])
ecu_pack_dir = Path(sys.argv[2])
addr = sys.argv[3]

host = create_plugin_host(
    include_dbc=False,
    include_flashers=False,
    include_subaru=False,
    include_entry_points=False,
)
assert load_dir_plugin(host, vq_dir, disabled=frozenset()).state == "loaded"
assert (
    load_dir_plugin(
        host,
        ecu_pack_dir,
        disabled=frozenset(),
        enabled=frozenset({"nulz.e2e.ecu_pack"}),
    ).state
    == "loaded"
)

can_prov = host.transports.get("e2e-virtual-can")
watch_v3 = host.dynamic_watch.get("vq.watch_v3")
ncs_watch = host.dynamic_watch.get("nissan.ncs_0x2c") or host.dynamic_watch.get("nissan.ncs_0xac")
ncs_proto = host.protocols.get("nissan_ncs")
assert watch_v3 is not None and ncs_watch is not None and ncs_proto is not None
ncs_provider_id = ncs_watch.provider_id

cat = watch_v3.catalog_for({"layout": "7mfk", "rom_id": "JK08A"})
assert cat is not None
by_key = {sig.channel.key: sig for sig in cat.signals}
sigs = [
    by_key["alpha_n_flow"],
    by_key["calculated_load"],
    by_key["etc_airflow_compensation_word_1218"],
]

cfg = TransportConfig(
    provider_id="e2e-virtual-can",
    interface="virtual-can",
    channel=addr,
    bitrate=500000,
    listen_only=False,
)


def _wait_watch_frames(conn, target_gen: int, timeout_s: float = 5.0):
    deadline = time.monotonic() + timeout_s
    saw_echo = False
    decoded = {}
    while time.monotonic() < deadline:
        frame = conn.recv_frame(timeout_s=0.1)
        if frame is None:
            continue
        if frame.arbitration_id == 0x6F8 and len(frame.data) == 8:
            watch_v3.update_watch_state_echo(frame.data[6])
            if (frame.data[6] & 0x3F) == target_gen:
                saw_echo = True
        elif frame.arbitration_id == 0x6F9 and len(frame.data) == 8:
            d = watch_v3.decode_watch_frame(frame.data)
            if d:
                decoded.update(d)
        if saw_echo and len(decoded) == 3:
            return saw_echo, decoded
    raise AssertionError(
        f"Timed out waiting for 0x6F8/0x6F9 watch frames (saw_echo={saw_echo}, decoded={decoded!r})"
    )


with VirtualEcuControlClient.from_addr(addr) as ctrl, can_prov.open(cfg) as can_conn:
    ctrl.command("set_ram_bytes", addr=0xFFFF1170, data_hex="4D")
    ctrl.command("set_ram_bytes", addr=0xFFFF413E, data_hex="80")
    ctrl.command("set_ram_bytes", addr=0xFFFF23FA, data_hex="04D2")

    # Part A: vq.watch_v3 (0x6FF -> 0x6F8/0x6F9).
    plan_v3 = watch_v3.plan(sigs, divider=1)
    watch_v3.apply(can_conn, plan_v3)
    saw_echo, v3_decoded = _wait_watch_frames(can_conn, plan_v3.generation)
    v3_confirmed = watch_v3.status().confirmed
    stats_v3_active = ctrl.get_stats()
    watch_v3.clear(can_conn)
    time.sleep(0.15)
    stats_v3_cleared = ctrl.get_stats()
    v3_active_after_clear = watch_v3.status().active

    # Part B: Nissan NCS dynamic LID (nissan.ncs_0x2c or nissan.ncs_0xac).
    ncs = ncs_proto.create_session(can_conn)
    ncs.open()
    try:
        ncs.start_diagnostic_session(0xC0)
        plan_ncs = ncs_watch.plan(sigs, divider=1)
        if ncs_provider_id == "nissan.ncs_0x2c":
            st_ncs = ncs_watch.apply(ncs, plan_ncs, allow_bench_fallback=False)
            ncs_lid = ncs_watch.active_lid
            ncs_mode = ncs_watch.mode
            ncs_sample_1 = ncs_watch.read_sample(ncs)

            ctrl.command("set_ram_bytes", addr=0xFFFF1170, data_hex="99")
            ctrl.command("set_ram_bytes", addr=0xFFFF23FA, data_hex="1234")
            ncs_sample_2 = ncs_watch.read_sample(ncs)
            ncs_watch.clear(ncs)

            # Fallback path when ECU rejects 0x2C with NRC 0x22.
            ctrl.command("set_fault", reject_0x2c_with_nrc22=True)
            ncs_watch.apply(ncs, plan_ncs, allow_bench_fallback=True)
            fb_mode = ncs_watch.mode
            fb_sample = ncs_watch.read_sample(ncs)
            ncs_watch.clear(ncs)
            ctrl.command("set_fault", reject_0x2c_with_nrc22=False)
            ncs_active_after_clear = ncs_watch.status().active
        else:
            st_ncs = ncs_watch.apply(ncs, plan_ncs)
            ncs_lid = ncs_watch.lid
            ncs_mode = "0xac"
            raw_1 = ncs.nissan_read_dynamic_lid(lid=ncs_watch.lid)
            ncs_sample_1 = ncs_watch.decode_lid_response(raw_1)

            ctrl.command("set_ram_bytes", addr=0xFFFF1170, data_hex="99")
            ctrl.command("set_ram_bytes", addr=0xFFFF23FA, data_hex="1234")
            raw_2 = ncs.nissan_read_dynamic_lid(lid=ncs_watch.lid)
            ncs_sample_2 = ncs_watch.decode_lid_response(raw_2)
            ncs_watch.clear(ncs)
            ncs_active_after_clear = ncs_watch.status().active
            fb_mode = None
            fb_sample = None
    finally:
        ncs.close()

payload = {
    "v3_saw_echo": saw_echo,
    "v3_confirmed": v3_confirmed,
    "v3_decoded": v3_decoded,
    "v3_ecu_active": stats_v3_active["watch_active"],
    "v3_ecu_cleared": not stats_v3_cleared["watch_active"],
    "v3_active_after_clear": v3_active_after_clear,
    "ncs_provider_id": ncs_provider_id,
    "ncs_active": st_ncs.active,
    "ncs_confirmed": st_ncs.confirmed,
    "ncs_lid": ncs_lid,
    "ncs_mode": ncs_mode,
    "ncs_sample_1": ncs_sample_1,
    "ncs_sample_2": ncs_sample_2,
    "ncs_active_after_clear": ncs_active_after_clear,
    "fb_mode": fb_mode,
    "fb_sample": fb_sample,
}
print("__NULZ_VQ_E2E_JSON__:" + json.dumps(payload))
"""

_EEPROM_PROBE_SCRIPT = r"""
import json, sys
from pathlib import Path
from nulz.plugins.builtins import create_plugin_host
from nulz.plugins.host_discovery import load_dir_plugin
from nulz_studio_sdk import TransportConfig
from lab.virtual_ecu.client import VirtualEcuControlClient

vq_dir = Path(sys.argv[1])
ecu_pack_dir = Path(sys.argv[2])
addr = sys.argv[3]
backup_path = Path(sys.argv[4])

host = create_plugin_host(
    include_dbc=False,
    include_flashers=False,
    include_subaru=False,
    include_entry_points=False,
)
assert load_dir_plugin(host, vq_dir, disabled=frozenset()).state == "loaded"
assert (
    load_dir_plugin(
        host,
        ecu_pack_dir,
        disabled=frozenset(),
        enabled=frozenset({"nulz.e2e.ecu_pack"}),
    ).state
    == "loaded"
)

can_prov = host.transports.get("e2e-virtual-can")
hitachi = host.flash_providers.get("hitachi.can_native")
cfg = TransportConfig(
    provider_id="e2e-virtual-can",
    interface="virtual-can",
    channel=addr,
    bitrate=500000,
    listen_only=False,
)

with VirtualEcuControlClient.from_addr(addr) as ctrl, can_prov.open(cfg) as can_conn:
    ctrl.command("set_vq_state", rpm=0.0, vbat_v=13.4)
    reboots_0 = int(ctrl.get_stats()["reboot_count"])
    raw_ecu_hex = ctrl.command("read_eeprom_slice", addr=0, size=4096)["data_hex"]
    eep_orig = hitachi.read_eeprom(can_conn, use_ram_kernel=True, auto_reboot=False)
    assert len(eep_orig) == 4096
    assert eep_orig == bytes.fromhex(raw_ecu_hex)

    # Unconfirmed write must fail closed.
    unconf = hitachi.write_eeprom(can_conn, eep_orig, confirmed=False)

    # Modify two 32-byte pages, write without auto_reboot, then call explicit reboot_ecu().
    eep_mod = bytearray(eep_orig)
    for i in range(32):
        eep_mod[0x0020 + i] = (0xA0 + i) & 0xFF
        eep_mod[0x0100 + i] = (0x50 + i) & 0xFF
    eep_mod_bytes = bytes(eep_mod)
    write_no_reboot = hitachi.write_eeprom(
        can_conn,
        eep_mod_bytes,
        confirmed=True,
        backup_path=backup_path,
        only_changed_pages=True,
        auto_reboot=False,
    )
    reboot_res = hitachi.reboot_ecu(can_conn)
    reboots_1 = int(ctrl.get_stats()["reboot_count"])

    # Write a third page with auto_reboot=True and verify WDT reboot count increments again.
    eep_mod2 = bytearray(eep_mod_bytes)
    for i in range(32):
        eep_mod2[0x0200 + i] = (0xC0 + i) & 0xFF
    eep_mod2_bytes = bytes(eep_mod2)
    write_auto_reboot = hitachi.write_eeprom(
        can_conn,
        eep_mod2_bytes,
        confirmed=True,
        only_changed_pages=True,
        auto_reboot=True,
    )
    reboots_2 = int(ctrl.get_stats()["reboot_count"])

    # Full readback with auto_reboot=True must match the modified image.
    eep_readback = hitachi.read_eeprom(can_conn, use_ram_kernel=True, auto_reboot=True)
    reboots_3 = int(ctrl.get_stats()["reboot_count"])

payload = {
    "orig_size": len(eep_orig),
    "backup_matches_orig": backup_path.is_file() and backup_path.read_bytes() == eep_orig,
    "unconf_ok": unconf.ok,
    "unconf_modified": unconf.ecu_modified,
    "write_no_reboot_ok": write_no_reboot.ok,
    "write_no_reboot_modified": write_no_reboot.ecu_modified,
    "write_no_reboot_detail": write_no_reboot.detail,
    "reboot_ok": reboot_res.ok,
    "reboot_detail": reboot_res.detail,
    "write_auto_reboot_ok": write_auto_reboot.ok,
    "write_auto_reboot_detail": write_auto_reboot.detail,
    "readback_matches": eep_readback == eep_mod2_bytes,
    "reboots": [reboots_0, reboots_1, reboots_2, reboots_3],
}
print("__NULZ_VQ_E2E_JSON__:" + json.dumps(payload))
"""

_XML_CHECKSUM_PROBE_SCRIPT = r"""
import json, sys
from pathlib import Path
from types import SimpleNamespace
from nulz.plugins.builtins import create_plugin_host
from nulz.plugins.host_discovery import load_dir_plugin

vq_dir = Path(sys.argv[1])
cases = json.loads(sys.argv[2])

host = create_plugin_host(
    include_dbc=False,
    include_flashers=False,
    include_subaru=False,
    include_entry_points=False,
)
assert load_dir_plugin(host, vq_dir, disabled=frozenset()).state == "loaded"
provider = next(
    (p for p in host.checksums.providers() if p.provider_id == "nissan-std"),
    None,
)
assert provider is not None

results = {}
for case in cases:
    variant = case["variant"]
    rom_path = Path(case["rom_path"])
    out_path = Path(case["out_path"])
    raw = rom_path.read_bytes()
    defn = SimpleNamespace(
        rom_id=SimpleNamespace(xmlid=f"SYNTH_{variant}", checksum_module=variant),
        checksum_layout=None,
        xml_checksums=[
            SimpleNamespace(
                type=e["type"],
                start=e["start"],
                end=e["end"],
                sum_loc=e["sum_loc"],
                xor_loc=e["xor_loc"],
                skip_loc=e["skip_loc"],
            )
            for e in case["entries"]
        ],
    )
    can_handle = provider.can_handle(defn)
    orig_report = provider.verify(raw, defn)
    corrupted = bytearray(raw)
    corrupt_off = case["corrupt_off"]
    corrupted[corrupt_off] ^= 0x5A
    bad_report = provider.verify(corrupted, defn)
    recalced = provider.recalculate(corrupted, defn)
    fixed_report = provider.verify(recalced, defn)
    out_path.write_bytes(recalced)
    results[variant] = {
        "can_handle": bool(can_handle),
        "orig_valid": bool(orig_report.valid),
        "bad_valid": bool(bad_report.valid),
        "fixed_valid": bool(fixed_report.valid),
        "domain_keys": sorted(d.key for d in fixed_report.domains),
    }

print("__NULZ_VQ_E2E_JSON__:" + json.dumps({"results": results}))
"""


def test_vq_ramtune_v1_full_lifecycle(
    studio_dir: Path,
    studio_python: Path,
    studio_bin: Path | None,
    vq_plugin_dir: Path,
    tmp_path: Path,
) -> None:
    if studio_bin is not None:
        pytest.skip("VqLiveTuningManager direct probe requires source checkout")  # ty: ignore[invalid-argument-type, too-many-positional-arguments]

    rom_bytes = _embed_ltcf_jk08a(build_vq_synthetic_rom("JK08A"))
    rom_path = tmp_path / "jk08a_ltcf.bin"
    rom_path.write_bytes(rom_bytes)

    server = VirtualHitachiServer(host="127.0.0.1", port=0, broadcast_hz=0.0, cal_id="JK08A")
    server.core.state.rom = bytearray(rom_bytes)
    server.core.ramtune.attach_rom(server.core.state.rom)
    server.start()
    try:
        addr = f"{server.host}:{server.port}"
        probe = _run_studio_python_json(
            studio_dir,
            studio_python,
            _RAMTUNE_PROBE_SCRIPT,
            [str(vq_plugin_dir / _VQ_PLUGIN_ID), str(_ECU_PACK_PLUGIN_DIR), addr, str(rom_path)],
            timeout=120.0,
        )
    finally:
        server.stop()

    assert "mismatch" in probe["fp_err"].lower()
    assert probe["pool_size"] == 3008
    assert probe["scalar_state"] == "synced"
    assert probe["scalar_rb_match"] is True
    assert probe["ms_state"] == "synced"
    assert probe["ms_rb_match"] is True
    assert probe["b1_mapped"] is True
    assert probe["b2_mapped"] is True
    assert len(probe["slots_after_maf"]) >= 2
    assert all(slot["rb_match"] is True for slot in probe["slots_after_maf"])
    assert probe["pool_used"] >= 256
    assert probe["ecu_slots_mapped"] >= 2
    assert probe["corrupt_diverged"] is True
    assert probe["corrupt_scalar_state"] == "failed"
    assert probe["recovered_scalar_state"] == "synced"
    assert probe["keep_armed"] is False
    assert probe["keep_locked"] is True
    assert probe["ecu_locked_keep"] is True
    assert probe["ecu_slots_keep"] >= 2
    assert probe["reconn_armed"] is True
    assert probe["reconn_slots"] == len(probe["slots_after_maf"])
    assert probe["reset_armed"] is False
    assert probe["reset_diverged"] is True
    assert probe["reset_allocs"] == 0
    assert probe["ecu_reset_slots"] == 0
    assert probe["ecu_reset_locked"] is True
    assert probe["drop_armed"] is False
    assert probe["drop_connected"] is False
    assert probe["drop_diverged"] is True
    assert "disconnect" in probe["drop_error"].lower()
    assert probe["revert_armed"] is False
    assert probe["revert_diverged"] is False
    assert probe["ecu_revert_slots"] == 0


def test_vq_dynamic_watch_v3_and_ncs_0x2c(
    studio_dir: Path,
    studio_python: Path,
    studio_bin: Path | None,
    vq_plugin_dir: Path,
) -> None:
    if studio_bin is not None:
        pytest.skip("Dynamic Watch provider direct probe requires source checkout")  # ty: ignore[invalid-argument-type, too-many-positional-arguments]

    server = VirtualHitachiServer(host="127.0.0.1", port=0, broadcast_hz=20.0, cal_id="JK08A")
    server.start()
    try:
        addr = f"{server.host}:{server.port}"
        probe = _run_studio_python_json(
            studio_dir,
            studio_python,
            _WATCH_PROBE_SCRIPT,
            [str(vq_plugin_dir / _VQ_PLUGIN_ID), str(_ECU_PACK_PLUGIN_DIR), addr],
            timeout=90.0,
        )
    finally:
        server.stop()

    assert probe["v3_saw_echo"] is True
    assert probe["v3_confirmed"] is True
    assert probe["v3_ecu_active"] is True
    assert probe["v3_ecu_cleared"] is True
    assert probe["v3_active_after_clear"] is False

    for sample in (probe["v3_decoded"], probe["ncs_sample_1"]):
        assert sample["watch:alpha_n_flow"] == pytest.approx(0x4D, abs=1e-6)
        assert sample["watch:calculated_load"] == pytest.approx(
            0x80 * (100.0 / 255.0),
            abs=0.05,
        )
        assert sample["watch:etc_airflow_compensation_word_1218"] == pytest.approx(0x04D2, abs=1e-6)

    assert probe["ncs_active"] is True
    assert probe["ncs_confirmed"] is True
    assert probe["ncs_active_after_clear"] is False
    if probe["ncs_provider_id"] == "nissan.ncs_0x2c":
        assert 0xE0 <= int(probe["ncs_lid"]) <= 0xEF
        assert probe["ncs_mode"] == "0x2c"
        assert probe["fb_mode"] == "0x23_fb"
        samples_2 = (probe["ncs_sample_2"], probe["fb_sample"])
    else:
        assert probe["ncs_provider_id"] == "nissan.ncs_0xac"
        assert 0x80 <= int(probe["ncs_lid"]) <= 0xFE
        assert probe["ncs_mode"] == "0xac"
        samples_2 = (probe["ncs_sample_2"],)
    for sample in samples_2:
        assert sample["watch:alpha_n_flow"] == pytest.approx(0x99, abs=1e-6)
        assert sample["watch:calculated_load"] == pytest.approx(
            0x80 * (100.0 / 255.0),
            abs=0.05,
        )
        assert sample["watch:etc_airflow_compensation_word_1218"] == pytest.approx(0x1234, abs=1e-6)


def test_vq_hitachi_eeprom_10fa_and_wdt_reboot(
    studio_dir: Path,
    studio_python: Path,
    studio_bin: Path | None,
    vq_plugin_dir: Path,
    tmp_path: Path,
) -> None:
    if studio_bin is not None:
        pytest.skip("Hitachi 10 FA EEPROM kernel probe requires source checkout")  # ty: ignore[invalid-argument-type, too-many-positional-arguments]

    backup_path = tmp_path / "eeprom_backup.bin"
    server = VirtualHitachiServer(
        host="127.0.0.1",
        port=0,
        broadcast_hz=0.0,
        cal_id="JK08A",
        enable_10fa=True,
    )
    server.start()
    try:
        addr = f"{server.host}:{server.port}"
        probe = _run_studio_python_json(
            studio_dir,
            studio_python,
            _EEPROM_PROBE_SCRIPT,
            [
                str(vq_plugin_dir / _VQ_PLUGIN_ID),
                str(_ECU_PACK_PLUGIN_DIR),
                addr,
                str(backup_path),
            ],
            timeout=180.0,
        )
    finally:
        server.stop()

    assert probe["orig_size"] == 4096
    assert probe["backup_matches_orig"] is True
    assert probe["unconf_ok"] is False
    assert probe["unconf_modified"] is False
    assert probe["write_no_reboot_ok"] is True
    assert probe["write_no_reboot_modified"] is True
    assert "CRC-16" in probe["write_no_reboot_detail"]
    assert probe["reboot_ok"] is True
    assert "WDT" in probe["reboot_detail"]
    assert probe["write_auto_reboot_ok"] is True
    assert "WDT" in probe["write_auto_reboot_detail"]
    assert probe["readback_matches"] is True
    r0, r1, r2, r3 = probe["reboots"]
    assert r1 > r0
    assert r2 > r1
    assert r3 > r2


def test_vq_nissan_xml_checksum_provider_all_variants(
    studio_dir: Path,
    studio_python: Path,
    studio_bin: Path | None,
    vq_plugin_dir: Path,
    tmp_path: Path,
) -> None:
    if studio_bin is not None:
        pytest.skip("NissanXmlChecksumProvider direct probe requires source checkout")  # ty: ignore[invalid-argument-type, too-many-positional-arguments]

    import json

    from plugin_suites.vq.vq_rom_fixture import verify_nissan_xml_checksums

    cases: list[dict[str, Any]] = []
    entries_by_variant: dict[str, Any] = {}
    out_paths: dict[str, Path] = {}
    corrupt_offs = {
        "nissan-std": 0x008400,
        "nissan-alt": 0x020420,
        "nissan-alt2": 0x008400,
    }
    for variant, corrupt_off in corrupt_offs.items():
        rom, entries = build_nissan_xml_checksum_fixture(variant)
        rom_path = tmp_path / f"{variant}.bin"
        out_path = tmp_path / f"{variant}_recalced.bin"
        rom_path.write_bytes(rom)
        entries_by_variant[variant] = entries
        out_paths[variant] = out_path
        cases.append(
            {
                "variant": variant,
                "rom_path": str(rom_path),
                "out_path": str(out_path),
                "corrupt_off": corrupt_off,
                "entries": [
                    {
                        "type": e.type,
                        "start": e.start,
                        "end": e.end,
                        "sum_loc": e.sum_loc,
                        "xor_loc": e.xor_loc,
                        "skip_loc": e.skip_loc,
                    }
                    for e in entries
                ],
            }
        )

    probe = _run_studio_python_json(
        studio_dir,
        studio_python,
        _XML_CHECKSUM_PROBE_SCRIPT,
        [str(vq_plugin_dir / _VQ_PLUGIN_ID), json.dumps(cases)],
        timeout=60.0,
    )
    results = probe["results"]
    for variant in corrupt_offs:
        res = results[variant]
        assert res["can_handle"] is True
        assert res["orig_valid"] is True
        assert res["bad_valid"] is False
        assert res["fixed_valid"] is True
        recalced = out_paths[variant].read_bytes()
        assert verify_nissan_xml_checksums(recalced, entries_by_variant[variant]).valid is True
    assert {"sum16_a", "sum16_b"} <= set(results["nissan-alt2"]["domain_keys"])


def test_vq_1me3b_sh7059_edit_recalc_export_live(
    studio_launcher: Callable[..., StudioSession],
    vq_plugin_dir: Path,
    tmp_path: Path,
) -> None:
    me3b_bytes = build_vq_synthetic_rom("1ME3B")
    assert len(me3b_bytes) == SH7059_ROM_SIZE
    me3b_path = tmp_path / "1me3b.bin"
    export_path = tmp_path / "1me3b_edited.bin"
    me3b_path.write_bytes(me3b_bytes)

    session = studio_launcher(
        demo=False,
        no_auto_connect=True,
        extra_plugin_dirs=(vq_plugin_dir,),
        extra_enabled_plugins=(_VQ_PLUGIN_ID,),
    )
    mcp = session.mcp_http()
    mcp.initialize()

    open_res = _parse_mcp_json(
        mcp.call_tool("open_rom_session", {"action": "open", "path": str(me3b_path)})
    )
    assert open_res["rom_id"] == "1ME3B"

    info = _parse_mcp_json(mcp.call_tool("get_rom_info"))
    assert info["loaded"] is True
    assert info["xmlid"] == "1ME3B"
    cs = info["checksums"]
    assert cs["all_ok"] is True
    assert cs["layout_key"] == "sh7059_1me3b"
    assert {str(d["key"]) for d in cs["domains"]} >= _ME3B_EXPECTED_CHECKSUM_KEYS

    tables_res = _parse_mcp_json(
        mcp.call_tool("list_rom_tables", {"search": f"0x{_ME3B_3D_ADDR:05X}"})
    )
    me3b_3d_matches = [
        str(row["id"])
        for row in tables_res.get("tables", ())
        if isinstance(row, dict) and int(str(row.get("address", "0x0")), 16) == _ME3B_3D_ADDR
    ]
    assert me3b_3d_matches, f"Expected 1ME3B table at 0x{_ME3B_3D_ADDR:05X}, got {tables_res!r}"
    me3b_3d_table_id = me3b_3d_matches[0]

    before_tbl = _parse_mcp_json(mcp.call_tool("read_rom_table", {"table_id": me3b_3d_table_id}))
    orig_raw = struct.unpack_from(">H", me3b_bytes, _ME3B_3D_ADDR)[0]
    orig_phys = float(before_tbl["values"][0][0])
    target_phys = orig_phys - 1.0 if orig_raw > 0x8000 else orig_phys + 1.0

    rev0 = int(info["revision"])
    edit_res = _parse_mcp_json(
        mcp.call_tool(
            "edit_rom_cells",
            {
                "table_id": me3b_3d_table_id,
                "op": "set_cells",
                "expected_revision": rev0,
                "rationale": "E2E VQ 1ME3B SH7059 edit",
                "updates": [{"row": 0, "col": 0, "value": target_phys}],
            },
        )
    )
    assert int(edit_res["revision"]) > rev0

    after_tbl = _parse_mcp_json(mcp.call_tool("read_rom_table", {"table_id": me3b_3d_table_id}))
    assert float(after_tbl["values"][0][0]) == pytest.approx(target_phys, abs=0.06)

    export_res = _parse_mcp_json(
        mcp.call_tool(
            "export_rom_bin",
            {
                "output_path": str(export_path),
                "recalculate_checksums": True,
                "overwrite": True,
                "rationale": "E2E VQ 1ME3B SH7059 checksum export",
            },
        )
    )
    assert export_res["exported"] is True
    assert export_res["checksums_recalculated"] is True
    assert export_res["checksums"]["valid"] is True

    exported = export_path.read_bytes()
    assert len(exported) == SH7059_ROM_SIZE
    assert struct.unpack_from(">H", exported, _ME3B_3D_ADDR)[0] != orig_raw

    reopen_res = _parse_mcp_json(
        mcp.call_tool("open_rom_session", {"action": "open", "path": str(export_path)})
    )
    assert reopen_res["rom_id"] == "1ME3B"
    reopened_tbl = _parse_mcp_json(mcp.call_tool("read_rom_table", {"table_id": me3b_3d_table_id}))
    assert float(reopened_tbl["values"][0][0]) == pytest.approx(target_phys, abs=0.06)

    me3b_cs = verify_vq_rom_checksums(exported, "1ME3B")
    assert me3b_cs.valid is True, f"Exported 1ME3B checksums invalid: {me3b_cs.mismatches!r}"
    assert {d.key for d in me3b_cs.domains} == _ME3B_EXPECTED_CHECKSUM_KEYS


_VQBH_LIVE_TUNING_PROBE_SCRIPT = r"""
import importlib
import json
import os
import struct
import sys
import threading
from pathlib import Path

from nulz.plugins.builtins import create_plugin_host
from nulz.plugins.host_discovery import load_dir_plugin
from nulz.rom.engine import RomSession
from nulz.rom.models import RomDefinition, RomIdDef
from nulz_studio_sdk import (
    LiveTuningError,
    LiveTuningRomMeta,
    TransportConfig,
    TransportError,
)

vq_dir = Path(sys.argv[1])
ecu_pack_dir = Path(sys.argv[2])
custom_pack_dir = Path(sys.argv[3])
addr = sys.argv[4]
base_rom_path = Path(sys.argv[5])

os.environ["NULZ_VQ_DATA_PACK"] = str(custom_pack_dir)

host = create_plugin_host(
    include_dbc=False,
    include_flashers=False,
    include_subaru=False,
    include_entry_points=False,
)
vq_rec = load_dir_plugin(host, vq_dir, disabled=frozenset())
ecu_rec = load_dir_plugin(
    host,
    ecu_pack_dir,
    disabled=frozenset(),
    enabled=frozenset({"nulz.e2e.ecu_pack"}),
)
assert vq_rec.state == "loaded", f"nulz.vq failed: {vq_rec.state} {vq_rec.error}"
assert ecu_rec.state == "loaded", f"ecu pack failed: {ecu_rec.state} {ecu_rec.error}"

lt_prov = host.live_tuning_providers.get("vq.ramtune_v1")
assert lt_prov is not None, "vq.ramtune_v1 not registered"
lt_mod = importlib.import_module(type(lt_prov).__module__)
vqbh = importlib.import_module(f"{lt_mod.__package__}.vq_rom_builder.vqbh")

custom_anchor = 0x0F0000
reloc_pool_base = 0xFFFF6200
reloc_pool_size = 2048
reloc_cfg_addr = 0x0D5400
expected_fp = 0x4C545632

img = bytearray(base_rom_path.read_bytes())
img[reloc_cfg_addr : reloc_cfg_addr + 0x80] = b"\x00" * 0x80
img[reloc_cfg_addr : reloc_cfg_addr + 4] = b"LTCF"
struct.pack_into(">I", img, reloc_cfg_addr + 0x0C, expected_fp)
img[reloc_cfg_addr + 0x14 : reloc_cfg_addr + 0x18] = b"LT01"

blob = vqbh.encode_vqbh(
    vqbh.VqBuildHeader(
        code_layout_id="7mfk",
        checksum_layout_id="sh7058_7mfkavn86",
        features_mask=vqbh.mask_from_features(["live_tuning"]),
        sections=(vqbh.SectionEntry("LT_CFG", reloc_cfg_addr, 0x80),),
        lt_pool_ram_base=reloc_pool_base,
        lt_pool_size=reloc_pool_size,
        anchor_addr=custom_anchor,
    )
)
img[custom_anchor : custom_anchor + len(blob)] = blob


def _make_session(live_tuning_meta: LiveTuningRomMeta, stock_bytes: bytearray) -> RomSession:
    rom_def = RomDefinition(
        rom_id=RomIdDef(
            xmlid="JK08A",
            internal_id_address=0x8204,
            internal_id_string="1JK08A00000",
            file_size=len(stock_bytes),
        ),
        checksum_layout=None,
        tables=(),
        live_tuning=live_tuning_meta,
    )
    return RomSession(rom_def, bytes(stock_bytes))


empty_lt_meta = LiveTuningRomMeta(
    protocol="vq_ramtune_v1",
    allowed_windows=((0x8200, 0x20000),),
    protocol_meta={},
)
sess_vqbh = _make_session(empty_lt_meta, img)

can_prov = host.transports.get("e2e-virtual-can")
can_cfg = TransportConfig(
    provider_id="e2e-virtual-can",
    interface="virtual-can",
    channel=addr,
    bitrate=500000,
    listen_only=False,
)


def _capture_lt_error(fn):
    try:
        fn()
    except LiveTuningError as exc:
        return str(exc)
    return ""


class _CanController:
    def __init__(self, conn) -> None:
        self._conn = conn
        self._lock = threading.Lock()
        self._rx = {}
        self._lc = []
        self._stop = threading.Event()
        self._t = threading.Thread(target=self._loop, daemon=True)
        self._t.start()

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                frame = self._conn.recv_frame(timeout_s=0.05)
            except TransportError:
                break
            if frame is None:
                continue
            with self._lock:
                cbs = list(self._rx.get(frame.arbitration_id, ()))
            for cb in cbs:
                cb(frame.arbitration_id, frame.data)

    def send_can_frame(self, arb_id: int, data: bytes, *, command: str = "") -> bool:
        del command
        self._conn.send_frame(arb_id, data)
        return True

    def add_can_rx_listener(self, arb_id: int, cb) -> None:
        with self._lock:
            self._rx.setdefault(int(arb_id), []).append(cb)

    def remove_can_rx_listener(self, cb) -> None:
        with self._lock:
            for k in list(self._rx):
                self._rx[k] = [x for x in self._rx[k] if x != cb]

    def add_bus_lifecycle_listener(self, cb) -> None:
        with self._lock:
            if cb not in self._lc:
                self._lc.append(cb)

    def remove_bus_lifecycle_listener(self, cb) -> None:
        with self._lock:
            self._lc = [x for x in self._lc if x != cb]

    def stop(self) -> None:
        self._stop.set()
        self._t.join(timeout=2.0)


with can_prov.open(can_cfg) as conn:
    ctrl = _CanController(conn)
    try:
        mgr = lt_prov.create_manager(sess_vqbh, ctrl)
        try:
            status = mgr.arm()
            armed_ok = bool(status.armed)
            armed_fp = str(status.fingerprint_hex)
            armed_pool_size = int(mgr.pool_size)
            recovered_allocs = [
                {
                    "rom_addr": int(a.rom_addr),
                    "length": int(a.length),
                    "pool_off": a.protocol_meta.get("pool_off"),
                }
                for a in status.allocations
            ]
        finally:
            mgr.close()

        # Corrupt VQBH CRC fails closed on create_manager.
        bad_img = bytearray(img)
        bad_img[custom_anchor + len(blob) - 1] ^= 0xFF
        corrupt_err = _capture_lt_error(
            lambda: lt_prov.create_manager(_make_session(empty_lt_meta, bad_img), ctrl)
        )

        # Missing both protocol_meta and VQBH fails closed on arm() for pool_base/size/config.
        no_vqbh_img = bytearray(img)
        no_vqbh_img[custom_anchor : custom_anchor + vqbh.VQBH_SLOT_SIZE] = (
            b"\xff" * vqbh.VQBH_SLOT_SIZE
        )
        mgr_no_base = lt_prov.create_manager(_make_session(empty_lt_meta, no_vqbh_img), ctrl)
        try:
            no_base_err = _capture_lt_error(mgr_no_base.arm)
        finally:
            mgr_no_base.close()

        mgr_no_size = lt_prov.create_manager(
            _make_session(empty_lt_meta, no_vqbh_img), ctrl, pool_base=reloc_pool_base
        )
        try:
            no_size_err = _capture_lt_error(mgr_no_size.arm)
        finally:
            mgr_no_size.close()

        no_cfg_meta = LiveTuningRomMeta(
            protocol="vq_ramtune_v1",
            allowed_windows=((0x8200, 0x20000),),
            protocol_meta={"pool_base": reloc_pool_base, "pool_size": reloc_pool_size},
        )
        mgr_no_cfg = lt_prov.create_manager(_make_session(no_cfg_meta, no_vqbh_img), ctrl)
        try:
            no_cfg_err = _capture_lt_error(mgr_no_cfg.arm)
        finally:
            mgr_no_cfg.close()
    finally:
        ctrl.stop()

print(
    "__NULZ_VQ_E2E_JSON__:"
    + json.dumps(
        {
            "armed_ok": armed_ok,
            "armed_fp": armed_fp,
            "armed_pool_size": armed_pool_size,
            "recovered_allocs": recovered_allocs,
            "corrupt_err": corrupt_err,
            "no_base_err": no_base_err,
            "no_size_err": no_size_err,
            "no_cfg_err": no_cfg_err,
        }
    )
)
"""


def test_vq_live_tuning_provider_vqbh_pool_config_and_fail_closed(
    studio_dir: Path,
    studio_python: Path,
    studio_bin: Path | None,
    vq_plugin_dir: Path,
    tmp_path: Path,
) -> None:
    """Verify VqLiveTuningProvider resolves pool/config from VQBH + data_pack and fails closed."""
    if studio_bin is not None:
        msg = "VQ LiveTuning VQBH contract test requires source checkout"
        pytest.skip(msg)  # ty: ignore[invalid-argument-type, too-many-positional-arguments]

    custom_pack = tmp_path / "vq_lt_vqbh_pack"
    shutil.copytree(vq_plugin_dir / _VQ_PLUGIN_ID / "data", custom_pack)
    rd_index_path = custom_pack / "rom-defs" / "index.json"
    rd_index = json.loads(rd_index_path.read_text(encoding="utf-8"))
    for entry in rd_index["code_layouts"]:
        if entry["code_layout_id"] == "7mfk":
            entry["header_anchor_addr"] = 0x0F0000
    rd_index_path.write_text(json.dumps(rd_index, indent=2), encoding="utf-8")

    reloc_pool_base = 0xFFFF6200
    reloc_pool_off = 0x40
    seeded_rom_addr = 0x8200
    seeded_len = 4
    base_rom = bytearray(build_vq_synthetic_rom("JK08A"))
    base_rom[0x0D5400 : 0x0D5400 + 0x80] = b"\x00" * 0x80
    base_rom[0x0D5400 : 0x0D5400 + 4] = b"LTCF"
    struct.pack_into(">I", base_rom, 0x0D5400 + 0x0C, 0x4C545632)
    base_rom[0x0D5400 + 0x14 : 0x0D5400 + 0x18] = b"LT01"
    base_rom_path = tmp_path / "jk08a_vqbh_lt.bin"
    base_rom_path.write_bytes(bytes(base_rom))

    core = VirtualHitachiVqCore(cal_id="JK08A")
    core.state.rom = bytearray(base_rom)
    core.ramtune = VirtualHitachiRamTune(
        "JK08A",
        core.state.rom,
        pool_base=reloc_pool_base,
        pool_size=2048,
        ltcf_config_addr=0x0D5400,
    )
    # Seed one active slot at relocated pool_base + 0x40 so arm() proves relocated pool_base
    # on the wire via public status.allocations (instead of inspecting private manager attrs).
    struct.pack_into(
        ">II",
        core.ramtune.redirect_table,
        0,
        seeded_rom_addr,
        reloc_pool_base + reloc_pool_off,
    )
    struct.pack_into(">HBB", core.ramtune.redirect_meta, 0, seeded_len, 0, 1)
    core.ramtune.active_count = 1
    core.ramtune.pool[reloc_pool_off : reloc_pool_off + seeded_len] = bytes(
        core.state.rom[seeded_rom_addr : seeded_rom_addr + seeded_len]
    )
    server = VirtualHitachiServer(host="127.0.0.1", port=0, broadcast_hz=0.0, core=core)
    server.start()
    try:
        probe = _run_studio_python_json(
            studio_dir,
            studio_python,
            _VQBH_LIVE_TUNING_PROBE_SCRIPT,
            [
                str(vq_plugin_dir / _VQ_PLUGIN_ID),
                str(_ECU_PACK_PLUGIN_DIR),
                str(custom_pack),
                f"{server.host}:{server.port}",
                str(base_rom_path),
            ],
            timeout=90.0,
        )
    finally:
        server.stop()

    assert probe["armed_ok"] is True
    assert probe["armed_fp"] == "0x4C545632"
    assert probe["armed_pool_size"] == 2048
    assert probe["recovered_allocs"] == [
        {"rom_addr": seeded_rom_addr, "length": seeded_len, "pool_off": reloc_pool_off}
    ]
    assert "Corrupt VQBH" in probe["corrupt_err"]
    assert "pool_base unavailable" in probe["no_base_err"]
    assert "pool_size unavailable" in probe["no_size_err"]
    assert "config_addr unavailable" in probe["no_cfg_err"]
