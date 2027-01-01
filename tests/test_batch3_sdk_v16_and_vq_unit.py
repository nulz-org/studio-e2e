"""Standalone unit tests for Batch 3: SDK 1.6 conformance, SemVer, and VQ body simulator."""

from __future__ import annotations

import struct
from typing import TYPE_CHECKING

import pytest

from lab.virtual_ecu.client import VirtualEcuCanLink, VirtualEcuControlClient, VirtualEcuKlineLink
from plugin_suites._conformance._checks import (
    assert_loaded_plugin_conformance,
    assert_unloaded_plugin_cleanup,
    registry_checks,
)
from plugin_suites._conformance.manifest import load_plugin_manifest
from plugin_suites.vq import VirtualHitachiServer, assert_vq_version_at_least
from plugin_suites.vq.virtual_hitachi_body import (
    AUTO_DRIVE_POS_RX_CAN_ID,
    AUTO_DRIVE_POS_TX_CAN_ID,
    HEADLAMP_LEVELIZER_KLINE_TARGET_ADDR,
    METER_EARLY_RX_CAN_ID,
    METER_EARLY_TX_CAN_ID,
)
from plugin_suites.vq.virtual_hitachi_chassis import ABS_KLINE_TARGET_ADDR, AWD_KLINE_TARGET_ADDR
from plugin_suites.vq.virtual_hitachi_ecu import (
    BCM_RX_CAN_ID,
    BCM_TX_CAN_ID,
    IPDM_RX_CAN_ID,
    IPDM_TX_CAN_ID,
)
from plugin_suites.vq.virtual_hitachi_watch import decode_kwp_frame, encode_kwp_frame

if TYPE_CHECKING:
    from pathlib import Path


def _isotp_exchange(can: VirtualEcuCanLink, tx_id: int, rx_id: int, pdu: bytes) -> bytes:
    """Send a single-frame ISO-TP request and reassemble SF or multi-frame response."""
    assert len(pdu) <= 7
    can.send_frame(tx_id, bytes((len(pdu),)) + pdu)
    deadline_frames = 32
    expected_len = 0
    buf = bytearray()
    next_sn = 1
    for _ in range(deadline_frames):
        frame = can.recv_frame(timeout_s=2.0)
        assert frame is not None, f"Timed out waiting for 0x{rx_id:03X}"
        arb_id, data, _ext, _ts = frame
        if arb_id != rx_id or not data:
            continue
        pci = data[0] >> 4
        if pci == 0:
            length = data[0] & 0x0F
            return bytes(data[1 : 1 + length])
        if pci == 1:
            expected_len = ((data[0] & 0x0F) << 8) | data[1]
            buf.extend(data[2:])
            can.send_frame(tx_id, b"\x30\x00\x00\x00\x00\x00\x00\x00")
            if len(buf) >= expected_len:
                return bytes(buf[:expected_len])
        elif pci == 2 and expected_len > 0:
            assert (data[0] & 0x0F) == (next_sn & 0x0F)
            next_sn = (next_sn + 1) & 0x0F
            buf.extend(data[1:])
            if len(buf) >= expected_len:
                return bytes(buf[:expected_len])
    raise AssertionError(f"Incomplete ISO-TP response on 0x{rx_id:03X}")


def _kline_exchange(kl: VirtualEcuKlineLink, target: int, pdu: bytes) -> bytes:
    kl.write_bytes(encode_kwp_frame(pdu, target=target, source=0xF1))
    raw_resp = kl.read_bytes(256)
    parsed = decode_kwp_frame(raw_resp)
    assert parsed is not None, f"Malformed KWP frame: {raw_resp.hex()}"
    _dst, src, resp_pdu = parsed
    assert src == target
    return bytes(resp_pdu)


def test_conformance_sdk_v16_rom_builders_standalone(tmp_path: Path) -> None:
    """Verify conformance manifest and registry checks support SDK 1.6 rom_builders."""
    manifest_path = tmp_path / "manifest.toml"
    manifest_path.write_text(
        """schema_version = 1

[plugins."e2e.sample.builder"]
plugin_id = "e2e.sample.builder"
name = "Sample ROM Builder Plugin"
github_repo = "nulz-org/sample-builder"
asset_prefix = "sample-builder-"
asset_suffix = ".zip"
api_version = "1.6"
default_enabled = false
requires_restart_on_toggle = false
suite_path = "plugin_suites/sample"
local_checkout_dirname = "sample"
build_module = ""
build_pythonpath = ""
expected_capabilities = ["rom_builder"]
expected_rom_builders = ["sample.builder"]
""",
        encoding="utf-8",
    )
    manifest = load_plugin_manifest(manifest_path)
    entry = manifest.get("e2e.sample.builder")
    assert entry.api_version == "1.6"
    assert entry.expected_rom_builders == ("sample.builder",)
    assert dict(registry_checks(entry))["rom_builders"] == ("sample.builder",)

    loaded_info = {
        "loaded_plugin_ids": ["e2e.sample.builder"],
        "plugins": [
            {
                "plugin_id": "e2e.sample.builder",
                "api_version": "1.6",
                "state": "loaded",
                "ui_loaded": True,
                "error": "",
                "ui_error": "",
                "owned_capabilities": ["rom_builder"],
            }
        ],
        "registries": {"rom_builders": ["sample.builder"]},
    }
    rec = assert_loaded_plugin_conformance(entry, loaded_info, check_mcp_extra_servers=False)
    assert rec["plugin_id"] == "e2e.sample.builder"
    with pytest.raises(AssertionError, match=r"Stale registries\.rom_builders"):
        assert_unloaded_plugin_cleanup(entry, loaded_info)
    assert_unloaded_plugin_cleanup(
        entry,
        {"loaded_plugin_ids": [], "plugins": [], "registries": {"rom_builders": []}},
    )


def test_assert_vq_version_at_least_dev_and_semver() -> None:
    """Validate SemVer 2.0.0 helper accepts dev 0.0.0 and valid releases while rejecting bad."""
    assert_vq_version_at_least("0.0.0", (1, 20, 0))
    assert_vq_version_at_least("1.20.0", (1, 20, 0))
    assert_vq_version_at_least("1.20.1-rc.1", (1, 20, 0))
    assert_vq_version_at_least("1.24.0", (1, 20, 0))
    assert_vq_version_at_least("1.24.0-rc.1", (1, 20, 0))
    for bad in (
        "0.0.0-dev",
        " 0.0.0\n",
        " 1.24.0 ",
        "1.20.0-rc.1",
        "1.19.9",
        "1.13.1-rc.1",
        "",
        "not-a-ver",
        None,
        120,
    ):
        with pytest.raises(AssertionError):
            assert_vq_version_at_least(bad, (1, 20, 0))


def test_virtual_hitachi_body_meter_early_hll_and_bcm_ipdm() -> None:
    """Verify VirtualHitachiServer extensions for meter_early, ADP UDS, HLL K-Line, and BCM/IPDM."""
    server = VirtualHitachiServer(broadcast_hz=0.0, cal_id="JK08A")
    server.start()
    try:
        host, port = server.address
        with (
            VirtualEcuControlClient(host, port) as ctrl,
            VirtualEcuCanLink(host, port) as can,
            VirtualEcuKlineLink(host, port) as kl,
        ):
            # 1. Early Meter (0x75B/0x77B): 21 83 ECU ID + DTC read/clear.
            ctrl.command("set_module_dtcs", module="nissan.vq.meter_early", dtcs=[[0xD000, 0x60]])
            assert _isotp_exchange(
                can, METER_EARLY_TX_CAN_ID, METER_EARLY_RX_CAN_ID, b"\x10\xc0"
            ) == (b"\x50\xc0")
            r2183 = _isotp_exchange(can, METER_EARLY_TX_CAN_ID, METER_EARLY_RX_CAN_ID, b"\x21\x83")
            assert r2183.startswith(b"\x61\x83") and b"27760-JK100" in r2183
            assert _isotp_exchange(
                can, METER_EARLY_TX_CAN_ID, METER_EARLY_RX_CAN_ID, b"\x17\xff\x00"
            ) == struct.pack(">BBHB", 0x57, 1, 0xD000, 0x60)

            # 2. Auto Drive Positioner UDS-only dialect (10 C0 -> NRC 12, 10 03 -> OK, UDS 31).
            ctrl.command("set_chassis_state", module="nissan.vq.auto_drive_pos", uds_only=True)
            assert (
                _isotp_exchange(
                    can, AUTO_DRIVE_POS_TX_CAN_ID, AUTO_DRIVE_POS_RX_CAN_ID, b"\x10\xc0"
                )
                == b"\x7f\x10\x12"
            )
            assert (
                _isotp_exchange(
                    can, AUTO_DRIVE_POS_TX_CAN_ID, AUTO_DRIVE_POS_RX_CAN_ID, b"\x10\x03"
                )
                == b"\x50\x03"
            )
            assert (
                _isotp_exchange(
                    can, AUTO_DRIVE_POS_TX_CAN_ID, AUTO_DRIVE_POS_RX_CAN_ID, b"\x31\x01\x04\x02"
                )
                == b"\x71\x01\x04\x02\x01"
            )
            assert (
                _isotp_exchange(
                    can, AUTO_DRIVE_POS_TX_CAN_ID, AUTO_DRIVE_POS_RX_CAN_ID, b"\x31\x03\x04\x02"
                )
                == b"\x71\x03\x04\x02\x02"
            )

            # 3. K-Line Headlamp Levelizer (0x71): 3B 00, 21 00, 30 01, 3B 01 02 00 55.
            assert _kline_exchange(kl, HEADLAMP_LEVELIZER_KLINE_TARGET_ADDR, b"\x81") == (
                b"\xc1\xef\x8f"
            )
            bm3b = _kline_exchange(kl, HEADLAMP_LEVELIZER_KLINE_TARGET_ADDR, b"\x3b\x00")
            assert bm3b[:2] == b"\x7b\x00" and len(bm3b) == 6
            bm21 = _kline_exchange(kl, HEADLAMP_LEVELIZER_KLINE_TARGET_ADDR, b"\x21\x00")
            assert bm21[:2] == b"\x61\x00" and len(bm21) == 6
            assert (
                _kline_exchange(kl, HEADLAMP_LEVELIZER_KLINE_TARGET_ADDR, b"\x3b\x01\x02\x00\x55")
                == b"\x7b\x01\x02\x00\x55"
            )
            # AWD/ABS K-Line without read_lids/write_lids return NRC 0x11 on SID 0x21/0x3B bitmaps.
            assert _kline_exchange(kl, AWD_KLINE_TARGET_ADDR, b"\x21\x00") == b"\x7f\x21\x11"
            assert _kline_exchange(kl, ABS_KLINE_TARGET_ADDR, b"\x3b\x00") == b"\x7f\x3b\x11"

            # 4. BCM captured 4 banks + SpecB trailer + enforce_c0_nrc80 + stop_dialect + IPDM 0x80.
            assert _isotp_exchange(can, BCM_TX_CAN_ID, BCM_RX_CAN_ID, b"\x30\x00") == (
                b"\x70\x00" + bytes.fromhex("45E68A51")
            )
            assert _isotp_exchange(can, BCM_TX_CAN_ID, BCM_RX_CAN_ID, b"\x30\x60") == (
                b"\x70\x60" + bytes.fromhex("000003FA")
            )
            assert _isotp_exchange(can, BCM_TX_CAN_ID, BCM_RX_CAN_ID, b"\x30\x80") == (
                b"\x7f\x30\x12"
            )
            assert _isotp_exchange(can, BCM_TX_CAN_ID, BCM_RX_CAN_ID, b"\x30\x3b\x11") == (
                b"\x7f\x30\x13"
            )
            assert _isotp_exchange(can, BCM_TX_CAN_ID, BCM_RX_CAN_ID, b"\x30\x3b\x11\x00") == (
                b"\x70\x3b\x11\x00"
            )
            ctrl.command("set_chassis_state", module="nissan.vq.bcm", enforce_c0_nrc80=True)
            assert _isotp_exchange(can, BCM_TX_CAN_ID, BCM_RX_CAN_ID, b"\x30\x00") == (
                b"\x7f\x30\x80"
            )
            assert _isotp_exchange(can, BCM_TX_CAN_ID, BCM_RX_CAN_ID, b"\x10\xc0") == b"\x50\xc0"
            assert _isotp_exchange(can, BCM_TX_CAN_ID, BCM_RX_CAN_ID, b"\x30\x00") == (
                b"\x70\x00" + bytes.fromhex("45E68A51")
            )
            ctrl.command(
                "set_chassis_state",
                module="nissan.vq.bcm",
                enforce_c0_nrc80=False,
                stop_dialect="short_term_off",
                s3_nrc80_once=True,
            )
            assert _isotp_exchange(can, BCM_TX_CAN_ID, BCM_RX_CAN_ID, b"\x30\x3b\x11\x00") == (
                b"\x7f\x30\x80"
            )
            assert _isotp_exchange(can, BCM_TX_CAN_ID, BCM_RX_CAN_ID, b"\x30\x3b\x11\x00") == (
                b"\x7f\x30\x12"
            )
            assert _isotp_exchange(can, BCM_TX_CAN_ID, BCM_RX_CAN_ID, b"\x30\x3b\x20\x00") == (
                b"\x70\x3b\x20\x00"
            )
            assert _isotp_exchange(can, IPDM_TX_CAN_ID, IPDM_RX_CAN_ID, b"\x30\x00") == (
                b"\x70\x00" + bytes.fromhex("89D20000")
            )
            assert _isotp_exchange(can, IPDM_TX_CAN_ID, IPDM_RX_CAN_ID, b"\x30\x80") == (
                b"\x7f\x30\x12"
            )
    finally:
        server.stop()
