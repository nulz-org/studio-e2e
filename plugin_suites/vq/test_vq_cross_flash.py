"""Out-of-process E2E tests for VQ Hitachi cross-flash, live-key cal writes, and recovery."""

from __future__ import annotations

from pathlib import Path

import pytest

from harness.app_launcher import REPO_ROOT
from plugin_suites.vq.test_vq_rom_diagnostics_flash_mcp import _run_studio_python_json
from plugin_suites.vq.virtual_hitachi_ecu import VirtualHitachiVqCore
from plugin_suites.vq.virtual_hitachi_server import VirtualHitachiServer
from plugin_suites.vq.vq_rom_fixture import (
    CAL_END,
    CAL_START,
    LOW_ROM_END,
    SH7058_ROM_SIZE,
    build_vq_synthetic_rom,
    recalculate_vq_rom_checksums,
)

pytestmark = [pytest.mark.e2e, pytest.mark.plugin, pytest.mark.plugin_vq]

_VQ_PLUGIN_ID = "nulz.vq"
_ECU_PACK_PLUGIN_DIR = REPO_ROOT / "lab" / "plugins" / "nulz_e2e_ecu_pack"
_SRC_KEY32 = 0xCA908466
_TGT_KEY32 = 0x7B793BF7
_CAL_EDIT_ADDR = 0x08500
_MSCF_ADDR = 0x0D6800

_CROSS_FLASH_PROBE_SCRIPT = r"""
import hashlib, json, sys
from pathlib import Path
from nulz.flashing.engine import FlashStateMachine
from nulz.flashing.types import FlashPolicy, expected_confirmation_token
from nulz.plugins.builtins import create_plugin_host
from nulz.plugins.host_discovery import load_dir_plugin
from nulz.rom.defs import load_definition_pack
from nulz_studio_sdk import TransportConfig
from lab.virtual_ecu.client import VirtualEcuControlClient

vq_dir = Path(sys.argv[1])
ecu_pack_dir = Path(sys.argv[2])
addr = sys.argv[3]
src_path = Path(sys.argv[4])
tgt_path = Path(sys.argv[5])
cal1_path = Path(sys.argv[6])
cal2_path = Path(sys.argv[7])
post_cf_read_path = Path(sys.argv[8])
recovered_read_path = Path(sys.argv[9])
backup_dir = Path(sys.argv[10])
backup_dir.mkdir(parents=True, exist_ok=True)

src_rom = src_path.read_bytes()
tgt_rom = tgt_path.read_bytes()
cal1_rom = cal1_path.read_bytes()
cal2_rom = cal2_path.read_bytes()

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

rom_paths = host.bundled_rom_definition_paths()
assert rom_paths, "nulz.vq registered no bundled ROM definition paths"
pack = load_definition_pack(rom_paths[0])
src_def = pack.match_image(src_rom)
tgt_def = pack.match_image(tgt_rom)
assert src_def is not None, "Bundled ROM defs failed to match JK08A"
assert tgt_def is not None, "Bundled ROM defs failed to match JK78C"

can_prov = host.transports.get("e2e-virtual-can")
hitachi = host.flash_providers.get("hitachi.can_native")
can_cfg = TransportConfig(
    provider_id="e2e-virtual-can",
    interface="virtual-can",
    channel=addr,
    bitrate=500000,
    listen_only=False,
)
machine = FlashStateMachine(checksum_registry=host.checksums)


def _summary(outcome):
    pf = outcome.preflight
    return {
        "ok": bool(outcome.ok),
        "state": str(outcome.state),
        "bytes_transferred": int(outcome.bytes_transferred),
        "ecu_corrupted_possible": bool(outcome.ecu_corrupted_possible),
        "backup_path": str(outcome.backup_path) if outcome.backup_path else "",
        "detail": str(outcome.detail),
        "error": str(outcome.error),
        "blocking_codes": [] if pf is None else [c.code for c in pf.blocking_failures],
    }


with VirtualEcuControlClient.from_addr(addr) as ctrl, can_prov.open(can_cfg) as can_conn:
    ctrl.command("set_vq_state", rpm=0.0, vbat_v=13.4)
    ident_src = hitachi.identify_ecu(can_conn)
    tgt_sha = hashlib.sha256(tgt_rom).hexdigest()
    tok_cf = expected_confirmation_token(ident_src.display_id, tgt_sha)

    # 1. Fail-closed without allow_rom_id_mismatch=True.
    pol_default = FlashPolicy(
        read_only=False,
        dry_run=False,
        allow_unqualified_write=True,
        allow_rom_id_mismatch=False,
        require_checksum=True,
        require_rom_id_match=True,
        require_size_match=True,
        require_readback_backup=True,
        verify_after_write=True,
        require_confirmation_token=True,
        min_battery_voltage=11.8,
        backup_dir=backup_dir,
    )
    blocked_mismatch = machine.write_rom(
        hitachi,
        can_conn,
        tgt_rom,
        rom_definition=tgt_def,
        policy=pol_default,
        confirmed=True,
        confirm_token=tok_cf,
        mode="full",
    )

    # 2. TOCTOU guard blocks when expected_ecu_rom_id does not match live ECU.
    pol_toctou = FlashPolicy(
        read_only=False,
        dry_run=False,
        allow_unqualified_write=True,
        allow_rom_id_mismatch=True,
        expected_ecu_rom_id="JK00D",
        require_checksum=True,
        require_rom_id_match=True,
        require_size_match=True,
        require_readback_backup=False,
        verify_after_write=False,
        require_confirmation_token=False,
        min_battery_voltage=11.8,
    )
    blocked_toctou = machine.write_rom(
        hitachi,
        can_conn,
        tgt_rom,
        rom_definition=tgt_def,
        policy=pol_toctou,
        confirmed=True,
        mode="full",
    )

    # 3. Full cross-flash JK08A -> JK78C (distinct key32 + 0x27 keys) with backup + verify.
    pol_cf = FlashPolicy(
        read_only=False,
        dry_run=False,
        allow_unqualified_write=True,
        allow_rom_id_mismatch=True,
        expected_ecu_rom_id="JK08A",
        require_checksum=True,
        require_rom_id_match=True,
        require_size_match=True,
        require_readback_backup=True,
        verify_after_write=True,
        require_confirmation_token=True,
        min_battery_voltage=11.8,
        backup_dir=backup_dir,
    )
    cf_out = machine.write_rom(
        hitachi,
        can_conn,
        tgt_rom,
        rom_definition=tgt_def,
        policy=pol_cf,
        confirmed=True,
        confirm_token=tok_cf,
        mode="full",
        supersessions=pack.supersessions,
    )
    ident_post_cf = hitachi.identify_ecu(can_conn)
    post_cf_read = machine.read_rom(hitachi, can_conn, output_path=post_cf_read_path)

    # 4. Subsequent cal edit on JK78C file (K_TGT in file) -> fast 34 81 with live K_SRC.
    cal1_tok = expected_confirmation_token(
        ident_post_cf.display_id, hashlib.sha256(cal1_rom).hexdigest()
    )
    cal1_out = machine.write_rom(
        hitachi,
        can_conn,
        cal1_rom,
        rom_definition=tgt_def,
        policy=pol_default,
        confirmed=True,
        confirm_token=cal1_tok,
        mode="block",
    )
    cal1_slice_hex = ctrl.command("read_flash_slice", addr=0x08500, size=16)["data_hex"]

    # 5. Re-writing writable-identical JK78C_cal1 -> no-op (0 bytes transferred).
    noop_out = machine.write_rom(
        hitachi,
        can_conn,
        cal1_rom,
        rom_definition=tgt_def,
        policy=pol_default,
        confirmed=True,
        confirm_token=cal1_tok,
        mode="block",
    )

    # 6. Primed-baseline GUI path (require_readback_backup=False) on a fresh connection runs
    #    live probe_cal_only_eligible() -> fast 34 81.
    pol_primed = FlashPolicy(
        read_only=False,
        dry_run=False,
        allow_unqualified_write=True,
        allow_rom_id_mismatch=False,
        require_checksum=True,
        require_rom_id_match=True,
        require_size_match=True,
        require_readback_backup=False,
        verify_after_write=False,
        require_confirmation_token=False,
        min_battery_voltage=11.8,
    )
    with can_prov.open(can_cfg) as primed_conn:
        cal2_out = machine.write_rom(
            hitachi,
            primed_conn,
            cal2_rom,
            rom_definition=tgt_def,
            policy=pol_primed,
            confirmed=True,
            mode="block",
            reference_image=cal1_rom,
        )

    # 7. Inject MSCF patch in live ECU code region with an intentional SUM16_B collision
    #    (compensating at 0x40000 so SUM16_B at 0x20000 still matches cal2_rom/cal1_rom),
    #    then write with primed stock baseline -> canonical MSCF probe catches mismatch and
    #    escalates to full 34 82, overwriting the patched code.
    mscf_payload = b"MSCF" + (b"\x00" * 24) + bytes.fromhex("a55a5aa5")
    ctrl.command(
        "patch_flash_bytes",
        addr=0x0D6800,
        data_hex=mscf_payload.hex(),
        compensate_sum16_b_addr=0x040000,
    )
    sum16_b_before_hex = ctrl.command("read_flash_slice", addr=0x020000, size=2)["data_hex"]
    with can_prov.open(can_cfg) as fresh_conn:
        escalated_out = machine.write_rom(
            hitachi,
            fresh_conn,
            cal1_rom,
            rom_definition=tgt_def,
            policy=pol_primed,
            confirmed=True,
            mode="block",
            reference_image=cal2_rom,
        )
    mscf_after_hex = ctrl.command("read_flash_slice", addr=0x0D6800, size=32)["data_hex"]

    # 8. Bootloader guard blocks normal write, while recover_ecu restores JK08A from backup.
    ctrl.command("set_bootloader_mode", in_bootloader=True)
    ident_bl = hitachi.identify_ecu(can_conn)
    pol_bl_write = FlashPolicy(
        read_only=False,
        dry_run=False,
        allow_unqualified_write=True,
        allow_rom_id_mismatch=True,
        require_checksum=True,
        require_rom_id_match=True,
        require_size_match=True,
        require_readback_backup=False,
        verify_after_write=False,
        require_confirmation_token=False,
        min_battery_voltage=11.8,
    )
    bl_write_blocked = machine.write_rom(
        hitachi,
        can_conn,
        tgt_rom,
        rom_definition=tgt_def,
        policy=pol_bl_write,
        confirmed=True,
        mode="full",
    )
    backup_bytes = Path(cf_out.backup_path).read_bytes()
    pol_rec = FlashPolicy(
        read_only=False,
        dry_run=False,
        allow_unqualified_write=True,
        allow_rom_id_mismatch=False,
        require_checksum=True,
        require_rom_id_match=False,
        require_size_match=True,
        require_readback_backup=False,
        verify_after_write=True,
        require_confirmation_token=False,
        min_battery_voltage=11.8,
    )
    rec_out = machine.recover_ecu(
        hitachi,
        can_conn,
        backup_bytes,
        rom_definition=src_def,
        policy=pol_rec,
        confirmed=True,
    )
    ident_recovered = hitachi.identify_ecu(can_conn)
    recovered_read = machine.read_rom(hitachi, can_conn, output_path=recovered_read_path)

payload = {
    "ident_src": {
        "rom_id": ident_src.rom_id,
        "key32": ident_src.extra.get("key32_5fe0"),
        "in_bootloader": ident_src.in_bootloader,
    },
    "blocked_mismatch": _summary(blocked_mismatch),
    "blocked_toctou": _summary(blocked_toctou),
    "cf": _summary(cf_out),
    "ident_post_cf": {
        "rom_id": ident_post_cf.rom_id,
        "key32": ident_post_cf.extra.get("key32_5fe0"),
        "in_bootloader": ident_post_cf.in_bootloader,
    },
    "post_cf_read": _summary(post_cf_read),
    "cal1": _summary(cal1_out),
    "cal1_slice_hex": cal1_slice_hex,
    "noop": _summary(noop_out),
    "cal2": _summary(cal2_out),
    "sum16_b_before_hex": sum16_b_before_hex,
    "escalated": _summary(escalated_out),
    "mscf_after_hex": mscf_after_hex,
    "ident_bl": {"in_bootloader": ident_bl.in_bootloader},
    "bl_write_blocked": _summary(bl_write_blocked),
    "recovery": _summary(rec_out),
    "ident_recovered": {
        "rom_id": ident_recovered.rom_id,
        "key32": ident_recovered.extra.get("key32_5fe0"),
        "in_bootloader": ident_recovered.in_bootloader,
    },
    "recovered_read": _summary(recovered_read),
}
print("__NULZ_VQ_E2E_JSON__:" + json.dumps(payload))
"""


def test_vq_cross_flash_live_key_post_cal_writes_live_probe_and_recovery(
    studio_dir: Path,
    studio_python: Path,
    studio_bin: Path | None,
    vq_plugin_dir: Path,
    tmp_path: Path,
) -> None:
    if studio_bin is not None:
        reason = (
            "VQ flasher FlashStateMachine harness requires source checkout "
            "(virtual transports are gated by FlashDialog supported_transports)"
        )
        pytest.skip(reason)  # ty: ignore[invalid-argument-type, too-many-positional-arguments]

    src_rom = build_vq_synthetic_rom("JK08A", key32=_SRC_KEY32, a_6f2e=0x1234, c_ners=0x5678)
    tgt_rom = build_vq_synthetic_rom("JK78C", key32=_TGT_KEY32, a_6f2e=0xAAAA, c_ners=0xBBBB)

    cal1_buf = bytearray(tgt_rom)
    for i in range(16):
        cal1_buf[_CAL_EDIT_ADDR + i] = (0x40 + i) & 0xFF
    cal1_rom = recalculate_vq_rom_checksums(cal1_buf, "JK78C")

    cal2_buf = bytearray(cal1_rom)
    cal2_buf[_CAL_EDIT_ADDR + 32] ^= 0x5A
    cal2_rom = recalculate_vq_rom_checksums(cal2_buf, "JK78C")

    src_path = tmp_path / "src_jk08a.bin"
    tgt_path = tmp_path / "tgt_jk78c.bin"
    cal1_path = tmp_path / "tgt_jk78c_cal1.bin"
    cal2_path = tmp_path / "tgt_jk78c_cal2.bin"
    post_cf_read_path = tmp_path / "post_cf_readback.bin"
    recovered_read_path = tmp_path / "recovered_readback.bin"
    backup_dir = tmp_path / "backups"
    src_path.write_bytes(src_rom)
    tgt_path.write_bytes(tgt_rom)
    cal1_path.write_bytes(cal1_rom)
    cal2_path.write_bytes(cal2_rom)

    core = VirtualHitachiVqCore(cal_id="JK08A")
    core.state.rom = bytearray(src_rom)
    server = VirtualHitachiServer(
        host="127.0.0.1",
        port=0,
        broadcast_hz=0.0,
        core=core,
    )
    server.start()
    try:
        addr = f"{server.host}:{server.port}"
        probe = _run_studio_python_json(
            studio_dir,
            studio_python,
            _CROSS_FLASH_PROBE_SCRIPT,
            [
                str(vq_plugin_dir / _VQ_PLUGIN_ID),
                str(_ECU_PACK_PLUGIN_DIR),
                addr,
                str(src_path),
                str(tgt_path),
                str(cal1_path),
                str(cal2_path),
                str(post_cf_read_path),
                str(recovered_read_path),
                str(backup_dir),
            ],
            timeout=240.0,
        )
    finally:
        server.stop()

    assert probe["ident_src"] == {
        "rom_id": "JK08A",
        "key32": f"0x{_SRC_KEY32:08X}",
        "in_bootloader": False,
    }

    assert probe["blocked_mismatch"]["ok"] is False
    assert "rom_id_match" in probe["blocked_mismatch"]["blocking_codes"]

    assert probe["blocked_toctou"]["ok"] is False
    assert "rom_id_match" in probe["blocked_toctou"]["blocking_codes"]

    cf = probe["cf"]
    assert cf["ok"] is True, f"Cross-flash failed: {cf!r}"
    assert cf["bytes_transferred"] == SH7058_ROM_SIZE - LOW_ROM_END
    assert cf["backup_path"] and Path(cf["backup_path"]).is_file()

    assert probe["ident_post_cf"] == {
        "rom_id": "JK78C",
        "key32": f"0x{_SRC_KEY32:08X}",
        "in_bootloader": False,
    }
    assert probe["post_cf_read"]["ok"] is True
    assert post_cf_read_path.read_bytes() == src_rom[:LOW_ROM_END] + tgt_rom[LOW_ROM_END:]

    cal1 = probe["cal1"]
    assert cal1["ok"] is True, f"Post-cross-flash cal1 write failed: {cal1!r}"
    assert cal1["bytes_transferred"] == CAL_END - CAL_START
    assert probe["cal1_slice_hex"] == cal1_rom[_CAL_EDIT_ADDR : _CAL_EDIT_ADDR + 16].hex().upper()

    noop = probe["noop"]
    assert noop["ok"] is True, f"Writable-identical no-op failed: {noop!r}"
    assert noop["bytes_transferred"] == 0

    cal2 = probe["cal2"]
    assert cal2["ok"] is True, f"Primed-baseline cal2 write failed: {cal2!r}"
    assert cal2["bytes_transferred"] == CAL_END - CAL_START

    assert probe["sum16_b_before_hex"] == cal1_rom[CAL_END : CAL_END + 2].hex().upper()
    escalated = probe["escalated"]
    assert escalated["ok"] is True, f"MSCF-patched escalation write failed: {escalated!r}"
    assert escalated["bytes_transferred"] == SH7058_ROM_SIZE - LOW_ROM_END
    assert probe["mscf_after_hex"] == cal1_rom[_MSCF_ADDR : _MSCF_ADDR + 32].hex().upper()

    assert probe["ident_bl"]["in_bootloader"] is True
    assert probe["bl_write_blocked"]["ok"] is False
    assert "ecu_mode" in probe["bl_write_blocked"]["blocking_codes"]

    rec = probe["recovery"]
    assert rec["ok"] is True, f"Recovery failed: {rec!r}"
    assert probe["ident_recovered"] == {
        "rom_id": "JK08A",
        "key32": f"0x{_SRC_KEY32:08X}",
        "in_bootloader": False,
    }
    assert probe["recovered_read"]["ok"] is True
    assert recovered_read_path.read_bytes() == src_rom
