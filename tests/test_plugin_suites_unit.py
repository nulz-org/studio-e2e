"""Standalone unit tests for plugin conformance manifest, packaging, and VQ fixtures."""

from __future__ import annotations

import hashlib
import json
import os
import socket
import struct
import time
import zipfile
from pathlib import Path
from typing import Any

import pytest

from lab.virtual_ecu import (
    VirtualEcuCanLink,
    VirtualEcuControlClient,
    VirtualEcuKlineLink,
    VirtualEcuProcess,
)
from lab.virtual_ecu.isotp import segment_isotp_payload
from lab.virtual_ecu.server import VirtualEcuServer
from plugin_suites._conformance import (
    is_prerelease_version,
    load_plugin_manifest,
    read_plugin_override_id,
    read_plugin_zip_manifest,
)
from plugin_suites._conformance.packaging import (
    build_catalog_scenario_from_package,
    build_rolling_update_zip,
    build_synthetic_conformance_plugin,
    package_plugin_dir_to_zip,
)
from plugin_suites.vq import (
    ECM_RX_CAN_ID,
    ECM_TX_CAN_ID,
    MPC555_ROM_SIZE,
    SH7058_ROM_SIZE,
    SH7059_ROM_SIZE,
    TAIL_MAGIC,
    TCM_KLINE_SOURCE_ADDR,
    TCM_KLINE_TARGET_ADDR,
    TCM_RX_CAN_ID,
    TCM_TX_CAN_ID,
    VQ_TELEMETRY_BASE_CAN_ID,
    VQ_TELEMETRY_PROTOCOL_VERSION,
    VQ_TELEMETRY_SCHEMA_CRC16,
    VirtualHitachiServer,
    append_crc16_f0b8,
    build_tcm_mpc555_synthetic_rom,
    build_vq_synthetic_rom,
    derive_key_27,
    feistel_decrypt,
    feistel_encrypt,
    recalculate_vq_rom_checksums,
    verify_crc16_f0b8,
    verify_dual_sum16,
    verify_tcm_mpc555_checksums,
    verify_vq_rom_checksums,
)
from plugin_suites.vq.vq_rom_fixture import (
    CAL_START,
    FEISTEL_KEY_OFFSET,
    has_valid_boot_header_flags,
    has_valid_tail_magic,
)

_FLOW_CONTROL_CTS = b"\x30\x00\x00\x00\x00\x00\x00\x00"


def _sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest().lower()


def _kwp_encode(payload: bytes, *, target: int, source: int) -> bytes:
    length = len(payload)
    if length <= 63:
        header = bytes((0x80 | length, target & 0xFF, source & 0xFF))
    else:
        header = bytes((0x80, target & 0xFF, source & 0xFF, length & 0xFF))
    body = header + payload
    return body + bytes((sum(body) & 0xFF,))


def _kwp_decode(raw: bytes) -> tuple[int, int, bytes]:
    assert len(raw) >= 5
    fmt = raw[0]
    assert (fmt & 0xC0) == 0x80
    target, source = raw[1], raw[2]
    length = fmt & 0x3F
    idx = 3
    if length == 0:
        length = raw[idx]
        idx += 1
    end = idx + length
    assert len(raw) == end + 1
    assert raw[end] == (sum(raw[:end]) & 0xFF)
    return target, source, raw[idx:end]


def _recv_matching_frame(
    link: VirtualEcuCanLink,
    can_id: int,
    *,
    timeout_s: float = 2.0,
) -> bytes:
    deadline = time.monotonic() + timeout_s
    while True:
        remaining = deadline - time.monotonic()
        assert remaining > 0, f"Timed out waiting for CAN frame 0x{can_id:X}"
        item = link.recv_frame(timeout_s=min(remaining, 0.25))
        if item is None:
            continue
        rx_id, data, is_ext, _ts = item
        if rx_id == can_id and not is_ext:
            return data


def _isotp_exchange(
    link: VirtualEcuCanLink,
    tx_id: int,
    rx_id: int,
    payload: bytes,
    *,
    timeout_s: float = 2.0,
) -> bytes:
    tx_frames = segment_isotp_payload(payload)
    link.send_frame(tx_id, tx_frames[0])
    if len(tx_frames) > 1:
        fc = _recv_matching_frame(link, rx_id, timeout_s=timeout_s)
        assert (fc[0] >> 4) == 0x3 and (fc[0] & 0x0F) == 0x0
        for frame in tx_frames[1:]:
            link.send_frame(tx_id, frame)

    first = _recv_matching_frame(link, rx_id, timeout_s=timeout_s)
    pci = (first[0] >> 4) & 0x0F
    if pci == 0x0:
        sf_len = first[0] & 0x0F
        return first[1 : 1 + sf_len]
    assert pci == 0x1, f"Unexpected ISO-TP PCI nibble 0x{pci:X} in {first.hex()}"
    total = ((first[0] & 0x0F) << 8) | first[1]
    buf = bytearray(first[2:8])
    link.send_frame(tx_id, _FLOW_CONTROL_CTS)
    expected_seq = 1
    while len(buf) < total:
        cf = _recv_matching_frame(link, rx_id, timeout_s=timeout_s)
        assert (cf[0] >> 4) == 0x2
        assert (cf[0] & 0x0F) == expected_seq
        take = min(total - len(buf), 7)
        buf.extend(cf[1 : 1 + take])
        expected_seq = (expected_seq + 1) & 0x0F
    return bytes(buf[:total])


def _valid_manifest_toml(
    *,
    schema_version: Any = 1,
    api_version: str = "1.0",
    github_repo: str = "nulz-org/sample",
    expected_capabilities: str = '["protocol", "flash"]',
    extra_top: str = "",
    extra_plugin: str = "",
    table_key: str = "sample.plugin",
    plugin_id: str = "sample.plugin",
) -> str:
    return (
        f"schema_version = {schema_version}\n"
        f"{extra_top}"
        f'\n[plugins."{table_key}"]\n'
        f'plugin_id = "{plugin_id}"\n'
        'name = "Sample Plugin"\n'
        f'github_repo = "{github_repo}"\n'
        'asset_prefix = "sample-"\n'
        'asset_suffix = ".zip"\n'
        f'api_version = "{api_version}"\n'
        "default_enabled = true\n"
        "requires_restart_on_toggle = false\n"
        'suite_path = "plugin_suites/sample"\n'
        f"expected_capabilities = {expected_capabilities}\n"
        f"{extra_plugin}"
    )


def _write_unpacked_plugin_dir(root: Path, *, plugin_id: str, version: str) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    pkg_name = plugin_id.replace(".", "_")
    (root / "plugin.toml").write_text(
        "[plugin]\n"
        f'id = "{plugin_id}"\n'
        'name = "Dir Test Plugin"\n'
        f'version = "{version}"\n'
        'api_version = "1.0"\n'
        f'entrypoint = "{pkg_name}:Plugin"\n'
        'capabilities = ["logparam_alias"]\n'
        "default_enabled = true\n"
        "requires_restart_on_toggle = false\n",
        encoding="utf-8",
    )
    pkg_dir = root / pkg_name
    pkg_dir.mkdir(exist_ok=True)
    (pkg_dir / "__init__.py").write_text("class Plugin:\n    pass\n", encoding="utf-8")
    (root / "__pycache__").mkdir(exist_ok=True)
    (root / "__pycache__" / "junk.pyc").write_bytes(b"pyc")
    (root / ".DS_Store").write_bytes(b"ds")
    (root / "extra.pyc").write_bytes(b"pyc")
    return root


def test_plugin_manifest_loads_and_validates(tmp_path: Path) -> None:
    manifest = load_plugin_manifest()
    assert manifest.schema_version == 1 and "nulz.vq" in manifest.plugins
    entry = manifest.get("NULZ.VQ")
    assert entry.plugin_id == "nulz.vq" and entry.api_version == "1.5"
    assert entry.github_repo == "nulz-org/vq"
    assert len(entry.expected_capabilities) == 20
    assert set(entry.expected_capabilities) == {
        "protocol",
        "checksum",
        "flash",
        "live_tuning",
        "preset",
        "event_rule",
        "axis_binding",
        "diagnostics",
        "service_action",
        "mcp_extension",
        "can_decoder",
        "demo_source",
        "dynamic_watch",
        "rom_definition_source",
        "rom_overlay_provider",
        "rom_image_resolver",
        "toolbar",
        "status_pill",
        "menu",
        "protocol_info_contributor",
    }
    assert entry.expected_protocols == ("vq-telemetry-v3", "nissan_ncs", "nissan-tcm-kline")
    assert entry.expected_checksums == ("hitachi-sh705x", "nissan-std", "bosch-mpc555")
    assert entry.expected_flashers == ("hitachi.can_native", "nissan.tcm.re5r05a_mpc555")
    assert entry.expected_rom_image_resolvers == ("nulz.vq.rom_resolver",)
    assert entry.expected_rom_overlay_providers == ("nulz.vq.patch_overlays",)
    assert entry.expected_diagnostic_targets == (
        "nissan.vq.ecm",
        "nissan.vq.tcm_can",
        "nissan.vq.abs",
        "nissan.vq.meter",
        "nissan.vq.bcm",
        "nissan.vq.ipdm",
        "nissan.vq.tcm_kline",
    )
    assert entry.expected_mcp_extra_servers == ("vq_kb", "vq_consult")

    with pytest.raises(KeyError):
        manifest.get("missing.plugin")

    invalid_cases: list[tuple[str, str, str]] = [
        ("bad_schema", _valid_manifest_toml(schema_version=2), "schema_version"),
        ("bool_schema", _valid_manifest_toml(schema_version="true"), "schema_version"),
        ("bad_api", _valid_manifest_toml(api_version="1.0.0"), "api_version"),
        ("bad_repo", _valid_manifest_toml(github_repo="owner-only"), "github_repo"),
        ("bad_repo_dots", _valid_manifest_toml(github_repo="../repo"), "github_repo"),
        (
            "dup_caps",
            _valid_manifest_toml(expected_capabilities='["protocol", "protocol"]'),
            "duplicate value",
        ),
        ("empty_caps", _valid_manifest_toml(expected_capabilities="[]"), "at least one item"),
        ("unknown_top", _valid_manifest_toml(extra_top='unexpected = "x"\n'), "unknown top-level"),
        ("unknown_plugin", _valid_manifest_toml(extra_plugin='bogus = "y"\n'), "unknown key"),
        (
            "id_mismatch",
            _valid_manifest_toml(table_key="other.plugin", plugin_id="sample.plugin"),
            "does not match plugin_id",
        ),
    ]
    for name, content, match in invalid_cases:
        bad_path = tmp_path / f"{name}.toml"
        bad_path.write_text(content, encoding="utf-8")
        with pytest.raises(ValueError, match=match):
            load_plugin_manifest(bad_path)

    with pytest.raises(FileNotFoundError):
        load_plugin_manifest(tmp_path / "does_not_exist.toml")


def test_conformance_packaging_helpers(tmp_path: Path) -> None:
    synth_pkg = build_synthetic_conformance_plugin(tmp_path / "synth")
    assert synth_pkg.source_kind == "synthetic"
    assert synth_pkg.zip_path.is_file()
    assert synth_pkg.checksums_path.is_file()
    assert synth_pkg.sha256 == _sha256_file(synth_pkg.zip_path)
    assert synth_pkg.sha256 in synth_pkg.checksums_path.read_text(encoding="utf-8")

    synth_manifest = read_plugin_zip_manifest(synth_pkg.zip_path)
    assert synth_manifest["plugin"]["id"] == "e2e.conformance.ref"
    assert synth_manifest["plugin"]["version"] == "1.0.0"
    assert synth_manifest["plugin"]["api_version"] == "1.0"
    assert synth_manifest["plugin"]["capabilities"] == ["logparam_alias", "event_rule"]

    rolling_same = build_rolling_update_zip(
        synth_pkg.zip_path,
        tmp_path / "rolling_same",
        marker_text="rolling-same-version",
    )
    assert rolling_same.version == synth_pkg.version
    assert rolling_same.sha256 != synth_pkg.sha256
    assert rolling_same.sha256 == _sha256_file(rolling_same.zip_path)
    with zipfile.ZipFile(rolling_same.zip_path, "r") as zf:
        assert zf.read("CONFORMANCE_ROLLING_BUILD.txt") == b"rolling-same-version"

    rolling_bumped = build_rolling_update_zip(
        synth_pkg.zip_path,
        tmp_path / "rolling_bumped",
        marker_text="rolling-bumped-version",
        new_version="1.1.0",
    )
    assert rolling_bumped.version == "1.1.0"
    assert "1.1.0" in rolling_bumped.zip_path.name
    assert rolling_bumped.sha256 != synth_pkg.sha256
    assert read_plugin_zip_manifest(rolling_bumped.zip_path)["plugin"]["version"] == "1.1.0"

    manifest = load_plugin_manifest()
    vq_entry = manifest.get("nulz.vq")
    normal_scenario = build_catalog_scenario_from_package(
        vq_entry,
        synth_pkg,
        tmp_path / "catalog_ok",
        release_tag="v1.0.0",
    )
    assert normal_scenario["sha256"] == synth_pkg.sha256
    assert normal_scenario["listed_sha256"] == synth_pkg.sha256
    assert len(normal_scenario["entries"]) == 1
    assert normal_scenario["entries"][0]["plugin_id"] == "nulz.vq"
    assert len(normal_scenario["routes"]) == 3
    sums_ok = Path(normal_scenario["checksums_path"]).read_text(encoding="utf-8")
    assert synth_pkg.sha256 in sums_ok

    corrupt_scenario = build_catalog_scenario_from_package(
        vq_entry,
        synth_pkg,
        tmp_path / "catalog_bad",
        release_tag="v1.0.0",
        corrupt_sha256=True,
    )
    assert corrupt_scenario["sha256"] == synth_pkg.sha256
    assert corrupt_scenario["listed_sha256"] != synth_pkg.sha256
    sums_bad = Path(corrupt_scenario["checksums_path"]).read_text(encoding="utf-8")
    assert corrupt_scenario["listed_sha256"] in sums_bad
    assert synth_pkg.sha256 not in sums_bad

    plugin_dir = _write_unpacked_plugin_dir(
        tmp_path / "dir_src",
        plugin_id="e2e.dir.sample",
        version="2.0.0",
    )
    pkg_a = package_plugin_dir_to_zip(plugin_dir, tmp_path / "dir_out_a", asset_prefix="sample-")
    pkg_b = package_plugin_dir_to_zip(plugin_dir, tmp_path / "dir_out_b", asset_prefix="sample-")
    assert pkg_a.sha256 == pkg_b.sha256
    assert pkg_a.version == "2.0.0"
    with zipfile.ZipFile(pkg_a.zip_path, "r") as zf:
        names = set(zf.namelist())
    assert "plugin.toml" in names
    assert "e2e_dir_sample/__init__.py" in names
    assert not any("__pycache__" in name or name.endswith(".pyc") for name in names)
    assert ".DS_Store" not in names

    pkg_over = package_plugin_dir_to_zip(
        plugin_dir,
        tmp_path / "dir_out_override",
        asset_prefix="sample-",
        version_override="2.1.0",
    )
    assert pkg_over.version == "2.1.0"
    assert read_plugin_zip_manifest(pkg_over.zip_path)["plugin"]["version"] == "2.1.0"

    if os.name == "posix":
        symlink_file = plugin_dir / "link.txt"
        target_file = tmp_path / "outside.txt"
        target_file.write_text("outside", encoding="utf-8")
        symlink_file.symlink_to(target_file)
        with pytest.raises(ValueError, match="symlink"):
            package_plugin_dir_to_zip(plugin_dir, tmp_path / "dir_out_sym")
        symlink_file.unlink()

        symlink_root = tmp_path / "dir_src_link"
        symlink_root.symlink_to(plugin_dir)
        with pytest.raises(ValueError, match="symlink"):
            package_plugin_dir_to_zip(symlink_root, tmp_path / "dir_out_sym_root")


def test_vq_rom_fixture_crypto_and_checksums() -> None:
    pdu = append_crc16_f0b8(b"\x34\x81\x00\x82\x00\x04\xde\xad\xbe\xef")
    assert verify_crc16_f0b8(pdu) is True
    tampered = bytearray(pdu)
    tampered[-1] ^= 0x01
    assert verify_crc16_f0b8(tampered) is False

    assert derive_key_27(bytes.fromhex("58f6058c")) == bytes.fromhex("9d117467")

    key32 = 0x04C9BD9F
    plain = bytes.fromhex("FFFFFFFF")
    cipher = bytes.fromhex("1C85E818")
    assert feistel_encrypt(plain, key32) == cipher
    assert feistel_decrypt(cipher, key32) == plain
    sample_block = bytes(range(128))
    assert feistel_decrypt(feistel_encrypt(sample_block, key32), key32) == sample_block

    jk08a = build_vq_synthetic_rom("JK08A")
    assert len(jk08a) == SH7058_ROM_SIZE
    assert jk08a[0x8205:0x820A] == b"JK08A"
    assert jk08a[0x8000] == 0xF0
    assert jk08a[0x8080] == 0xF0
    assert has_valid_boot_header_flags(jk08a) is True
    assert jk08a[-0x7C:-0x78] == TAIL_MAGIC
    assert has_valid_tail_magic(jk08a) is True
    jk_report = verify_vq_rom_checksums(jk08a, "JK08A")
    assert jk_report.valid is True
    assert all(dom.ok for dom in jk_report.domains)
    assert verify_dual_sum16(jk08a).ok is True

    jk78c = build_vq_synthetic_rom("JK78C", key32=0x7B793BF7, a_6f2e=0x2345, c_ners=0x6789)
    assert len(jk78c) == SH7058_ROM_SIZE
    assert jk78c[0x8205:0x820A] == b"JK78C"
    assert verify_vq_rom_checksums(jk78c, "JK78C").valid is True
    assert verify_dual_sum16(jk78c).ok is True

    mutated = bytearray(jk08a)
    mutated[0x09000] ^= 0x55
    bad_report = verify_vq_rom_checksums(mutated, "JK08A")
    assert bad_report.valid is False
    assert bad_report.mismatches
    fixed = recalculate_vq_rom_checksums(mutated, "JK08A")
    assert verify_vq_rom_checksums(fixed, "JK08A").valid is True

    rom_1me3b = build_vq_synthetic_rom("1ME3B")
    assert len(rom_1me3b) == SH7059_ROM_SIZE
    assert rom_1me3b[0x8205:0x820A] == b"1ME3B"
    assert has_valid_boot_header_flags(rom_1me3b) is True
    assert has_valid_tail_magic(rom_1me3b) is True
    me_report = verify_vq_rom_checksums(rom_1me3b, "1ME3B")
    assert me_report.valid is True
    logical_domains = {
        dom.key.removesuffix("_sum").removesuffix("_xor") for dom in me_report.domains
    }
    assert len(logical_domains) == 6
    assert all(dom.ok for dom in me_report.domains)

    tcm = build_tcm_mpc555_synthetic_rom()
    assert len(tcm) == MPC555_ROM_SIZE
    tcm_report = verify_tcm_mpc555_checksums(tcm)
    assert tcm_report.valid is True
    assert len(tcm_report.domains) == 22
    assert all(dom.ok for dom in tcm_report.domains)


def test_virtual_hitachi_server_can_bootloader_and_tcm_roundtrips() -> None:
    server = VirtualHitachiServer(
        host="127.0.0.1",
        port=0,
        broadcast_hz=25.0,
        cal_id="JK08A",
    )
    server.start()
    try:
        host, port = server.address

        with (
            VirtualEcuControlClient(host, port) as ctrl,
            VirtualEcuCanLink(host, port) as can,
            VirtualEcuKlineLink(host, port) as kline,
        ):
            # Broadcast frames: 0x6F8, 0x6F0, 0x180, 0x551.
            seen: dict[int, bytes] = {}
            want = {
                VQ_TELEMETRY_BASE_CAN_ID + 8,
                VQ_TELEMETRY_BASE_CAN_ID,
                0x180,
                0x551,
            }
            for _ in range(80):
                item = can.recv_frame(timeout_s=0.5)
                if item is None:
                    continue
                cid, data, _is_ext, _ts = item
                if cid in want:
                    seen[cid] = data
                if want.issubset(seen):
                    break
            assert want.issubset(seen)
            ver, schema_crc = struct.unpack_from(">BH", seen[VQ_TELEMETRY_BASE_CAN_ID + 8], 0)
            assert ver == VQ_TELEMETRY_PROTOCOL_VERSION
            assert schema_crc == VQ_TELEMETRY_SCHEMA_CRC16
            assert len(seen[VQ_TELEMETRY_BASE_CAN_ID]) == 8
            assert len(seen[0x180]) == 8
            assert len(seen[0x551]) == 8

            def ecm_xchg(pdu: bytes) -> bytes:
                return _isotp_exchange(can, ECM_TX_CAN_ID, ECM_RX_CAN_ID, pdu)

            def tcm_xchg(pdu: bytes) -> bytes:
                return _isotp_exchange(can, TCM_TX_CAN_ID, TCM_RX_CAN_ID, pdu)

            # ECM ISO-TP diagnostics and NATS 0xFB clear gate.
            assert ecm_xchg(b"\x10\xc0") == b"\x50\xc0"
            assert ecm_xchg(b"\x21\x10") == b"\x61\x101JK08A00000"
            rpm_resp = ecm_xchg(b"\x22\x12\x01")
            assert rpm_resp[:3] == b"\x62\x12\x01"
            assert len(rpm_resp) == 5
            assert ecm_xchg(b"\x10\xfa") == b"\x7f\x10\x11"

            ctrl.set_dtcs(ecm_dtcs=[0x0300], require_fb_for_clear=True)
            assert ecm_xchg(b"\x14\xff\x00") == b"\x7f\x14\x22"
            assert ecm_xchg(b"\x10\xfb") == b"\x50\xfb"
            assert ecm_xchg(b"\x14\xff\x00") == b"\x54\xff\x00"

            # Hitachi bootloader: 10 85 -> 27 81/82 -> 31 81 -> 34 81 (CRC retry) -> 31 82 -> 10 81.
            key_hex = ctrl.command("read_flash_slice", addr=FEISTEL_KEY_OFFSET, size=4)["data_hex"]
            key32 = struct.unpack(">I", bytes.fromhex(key_hex))[0]

            assert ecm_xchg(b"\x10\x85") == b"\x50\x85"
            seed_resp = ecm_xchg(b"\x27\x81")
            assert seed_resp[:2] == b"\x67\x81" and len(seed_resp) == 6
            sec_key = derive_key_27(seed_resp[2:6])
            assert ecm_xchg(b"\x27\x82" + sec_key) == b"\x67\x82"
            assert ecm_xchg(b"\x31\x81\x81\xf0\x5a") == b"\x71\x81\x01"
            assert ecm_xchg(b"\x31\x81\x01") == b"\x71\x81\x02"

            plain_block = bytes((i * 3 + 7) & 0xFF for i in range(128))
            enc_block = feistel_encrypt(plain_block, key32)
            header = bytes(
                (0x34, 0x81, (CAL_START >> 16) & 0xFF, (CAL_START >> 8) & 0xFF, CAL_START & 0xFF)
            ) + bytes((len(enc_block),))
            dl_pdu = append_crc16_f0b8(header + enc_block)

            ctrl.set_fault(fail_crc_once=True)
            assert ecm_xchg(dl_pdu) == b"\x74\x0a"
            assert ecm_xchg(dl_pdu) == b"\x74\x02"

            assert ecm_xchg(b"\x31\x82\x00") == b"\x71\x82\x01"
            verify_resp = ecm_xchg(b"\x31\x82\x01")
            assert verify_resp[:2] == b"\x71\x82" and verify_resp[2] == 0x04

            assert ecm_xchg(b"\x10\x81") == b"\x50\x81"
            written_hex = ctrl.command("read_flash_slice", addr=CAL_START, size=128)["data_hex"]
            assert bytes.fromhex(written_hex) == plain_block

            # TCM CAN 0x7E1 / 0x7E9.
            assert tcm_xchg(b"\x10\xc0") == b"\x50\xc0"
            assert tcm_xchg(b"\x21\x10") == b"\x61\x1031036JK00A"
            ctrl.set_dtcs(tcm_can_dtcs=[[0x1700, 0x60]])
            assert tcm_xchg(b"\x18\x00\xff\x00") == b"\x58\x01\x17\x00\x60"
            assert tcm_xchg(b"\x14\xff\x00") == b"\x54\xff\x00"
            assert tcm_xchg(b"\x18\x00\xff\x00") == b"\x58\x00"

            # TCM K-Line 0x18 / 0xF1.
            def kline_xchg(payload: bytes) -> bytes:
                req = _kwp_encode(
                    payload,
                    target=TCM_KLINE_TARGET_ADDR,
                    source=TCM_KLINE_SOURCE_ADDR,
                )
                kline.write_bytes(req)
                raw_resp = kline.read_bytes(512)
                dst, src, pdu = _kwp_decode(raw_resp)
                assert dst == TCM_KLINE_SOURCE_ADDR
                assert src == TCM_KLINE_TARGET_ADDR
                return pdu

            assert kline_xchg(b"\x81") == b"\xc1\xe9\x8f"
            assert kline_xchg(b"\x1a\x80") == b"\x5a\x01\x08"
            assert kline_xchg(b"\x1a\x81") == b"\x5a\x00JK04C"
            ctrl.set_dtcs(tcm_kline_dtcs=[[0x1705, 0x60]])
            assert kline_xchg(b"\xa2\x00") == b"\xe2\x01\x17\x05"
            assert kline_xchg(b"\x18\x00\xff\x00") == b"\x58\x01\x17\x05\x60"
            assert kline_xchg(b"\x14\xff\x00") == b"\x54\xff\x00"
            assert kline_xchg(b"\xa2\x00") == b"\xe2\x00"

            expected_tcm_slice = build_tcm_mpc555_synthetic_rom()[0x060080:0x060090]
            mem_resp = kline_xchg(b"\x23\x06\x00\x80\x10")
            assert mem_resp == b"\x63" + expected_tcm_slice
    finally:
        server.stop()

    with (
        VirtualEcuProcess(
            server_module="plugin_suites.vq.virtual_hitachi_server",
            extra_args=("--cal-id", "JK08A"),
            broadcast_hz=0.0,
        ) as proc,
        proc.control_client() as ctrl,
        VirtualEcuCanLink(proc.host, proc.port) as can,
        VirtualEcuKlineLink(proc.host, proc.port) as kline,
    ):
        assert ctrl.ping()["ok"] is True
        assert ctrl.get_stats()["cal_id"] == "JK08A"
        assert _isotp_exchange(can, ECM_TX_CAN_ID, ECM_RX_CAN_ID, b"\x10\xc0") == b"\x50\xc0"
        assert (
            _isotp_exchange(can, ECM_TX_CAN_ID, ECM_RX_CAN_ID, b"\x21\x10")
            == b"\x61\x101JK08A00000"
        )
        kline.write_bytes(
            _kwp_encode(
                b"\x81",
                target=TCM_KLINE_TARGET_ADDR,
                source=TCM_KLINE_SOURCE_ADDR,
            )
        )
        dst, src, resp = _kwp_decode(kline.read_bytes(64))
        assert dst == TCM_KLINE_SOURCE_ADDR
        assert src == TCM_KLINE_TARGET_ADDR
        assert resp == b"\xc1\xe9\x8f"


def _raw_control_exchange(
    host: str,
    port: int,
    messages: list[dict[str, Any]],
    *,
    timeout_s: float = 2.0,
) -> list[dict[str, Any]]:
    responses: list[dict[str, Any]] = []
    with socket.create_connection((host, port), timeout=timeout_s) as sock:
        sock.settimeout(timeout_s)
        buf = bytearray()
        for msg in messages:
            raw = (json.dumps(msg, separators=(",", ":")) + "\n").encode("utf-8")
            sock.sendall(raw)
            while b"\n" not in buf:
                chunk = sock.recv(65536)
                assert chunk, f"Server closed TCP connection while handling {msg!r}"
                buf.extend(chunk)
            nl = buf.find(b"\n")
            line = bytes(buf[:nl]).strip()
            del buf[: nl + 1]
            decoded = json.loads(line.decode("utf-8"))
            assert isinstance(decoded, dict)
            responses.append(decoded)
    return responses


def test_prerelease_version_detection_and_catalog_metadata(tmp_path: Path) -> None:
    assert is_prerelease_version("1.0.0") is False
    assert is_prerelease_version("1.0.0+build-123") is False
    assert is_prerelease_version("1.0.0-rc.1") is True
    assert is_prerelease_version("1.0.0-alpha.1+sha-abc") is True

    vq_entry = load_plugin_manifest().get("nulz.vq")
    cases = (
        ("stable", "1.0.0", False),
        ("build_meta_hyphen", "1.0.0+build-123", False),
        ("rc_prerelease", "1.0.0-rc.1", True),
    )
    for case_name, version, expected_prerelease in cases:
        pkg = build_synthetic_conformance_plugin(tmp_path / f"pkg_{case_name}", version=version)
        catalog_dir = tmp_path / f"catalog_{case_name}"
        build_catalog_scenario_from_package(
            vq_entry,
            pkg,
            catalog_dir,
            release_tag=f"v{version}",
        )
        releases_payload = json.loads(
            (catalog_dir / "catalog-releases.json").read_text(encoding="utf-8")
        )
        assert releases_payload[0]["prerelease"] is expected_prerelease


def test_read_plugin_override_id(tmp_path: Path) -> None:
    synth_pkg = build_synthetic_conformance_plugin(tmp_path / "synth_override")
    plugin_dir = _write_unpacked_plugin_dir(
        tmp_path / "dir_override",
        plugin_id="e2e.dir.sample",
        version="2.0.0",
    )
    assert read_plugin_override_id(plugin_zip=synth_pkg.zip_path) == "e2e.conformance.ref"
    assert read_plugin_override_id(plugin_path=plugin_dir) == "e2e.dir.sample"
    assert read_plugin_override_id() is None


def test_virtual_ecu_server_core_control_boundary() -> None:
    hitachi = VirtualHitachiServer(
        host="127.0.0.1",
        port=0,
        broadcast_hz=0.0,
        cal_id="JK08A",
    )
    hitachi.start()
    try:
        host, port = hitachi.address
        raw_resps = _raw_control_exchange(
            host,
            port,
            [
                {"type": "control", "cmd": "set_telemetry", "rpm": 2000.0, "vss_kmh": 55.0},
                {"type": "control", "cmd": "clear_tx_log"},
                {"type": "control", "cmd": "ping"},
            ],
        )
        assert raw_resps[0]["ok"] is False
        assert "unknown control cmd" in str(raw_resps[0].get("error", "")).lower()
        assert raw_resps[1]["ok"] is False
        assert "unknown control cmd" in str(raw_resps[1].get("error", "")).lower()
        assert raw_resps[2]["ok"] is True

        with VirtualEcuControlClient(host, port) as ctrl:
            with pytest.raises(RuntimeError, match="unknown control cmd"):
                ctrl.command("set_telemetry", rpm=2000.0, vss_kmh=55.0)
            with pytest.raises(RuntimeError, match="unknown control cmd"):
                ctrl.command("clear_tx_log")
            assert not hasattr(hitachi.core.state, "vss_kmh")
            assert hitachi.core.state.vehicle_speed_kmh == 0.0
            assert hitachi.core.state.rpm == 850.0
            assert ctrl.ping()["ok"] is True
    finally:
        hitachi.stop()

    default_server = VirtualEcuServer(broadcast_hz=0.0)
    default_server.start()
    try:
        host, port = default_server.address
        with VirtualEcuControlClient(host, port) as ctrl:
            assert ctrl.set_vbat(14.1)["ok"] is True
            assert default_server.core.state.vbat_v == pytest.approx(14.1)

            assert ctrl.set_telemetry(rpm=3100.0, vss_kmh=88.5)["ok"] is True
            assert default_server.core.state.rpm == pytest.approx(3100.0)
            assert default_server.core.state.vss_kmh == pytest.approx(88.5)

            assert (
                ctrl.set_fault(
                    nrc78_sid=0x27,
                    nrc78_count=2,
                    fail_transfer_block=3,
                    ecu_corrupted=True,
                )["ok"]
                is True
            )
            assert default_server.core.state.nrc78_remaining == {0x27: 2}
            assert default_server.core.state.fail_transfer_block == 3
            assert default_server.core.state.ecu_corrupted is True

            assert (
                ctrl.set_dtcs(
                    confirmed=[0x0420],
                    pending=[0x0171],
                    uds=[[0x030012, 0x09]],
                    ssm_active=False,
                    freeze_frame_dtc=0x0420,
                )["ok"]
                is True
            )
            assert default_server.core.state.obd_confirmed_dtcs == [0x0420]
            assert default_server.core.state.obd_pending_dtcs == [0x0171]
            assert default_server.core.state.uds_dtcs == [(0x030012, 0x09)]
            assert default_server.core.state.ssm_dtc_active is False
            assert default_server.core.state.obd_freeze_frame_dtc == 0x0420

            default_server.core.state.tx_log.append({"can_id": 0x7E0, "data_hex": "02010C"})
            assert ctrl.clear_tx_log()["ok"] is True
            assert default_server.core.state.tx_log == []

            with pytest.raises(RuntimeError, match="unknown control cmd"):
                ctrl.command("not_a_real_cmd")
            assert ctrl.ping()["ok"] is True

        raw_default_resps = _raw_control_exchange(
            host,
            port,
            [
                {"type": "control", "cmd": "not_a_real_cmd"},
                {"type": "control", "cmd": "ping"},
            ],
        )
        assert raw_default_resps[0]["ok"] is False
        assert "unknown control cmd" in str(raw_default_resps[0].get("error", "")).lower()
        assert raw_default_resps[1]["ok"] is True
    finally:
        default_server.stop()


def test_virtual_hitachi_ecu_dynamic_rom_id_patch_and_bootloader_controls() -> None:
    server = VirtualHitachiServer(
        host="127.0.0.1",
        port=0,
        broadcast_hz=0.0,
        cal_id="JK08A",
    )
    server.start()
    try:
        host, port = server.address
        with (
            VirtualEcuControlClient(host, port) as ctrl,
            VirtualEcuCanLink(host, port) as can,
        ):
            assert _isotp_exchange(can, ECM_TX_CAN_ID, ECM_RX_CAN_ID, b"\x21\x10") == (
                b"\x61\x101JK08A00000"
            )
            # Patch embedded ROM ID and MSCF header with SUM16_B recalculation.
            ctrl.command("patch_flash_bytes", addr=0x08204, data_hex=b"1JK78C".hex())
            assert _isotp_exchange(can, ECM_TX_CAN_ID, ECM_RX_CAN_ID, b"\x21\x10") == (
                b"\x61\x101JK78C00000"
            )
            orig_sum16_b = bytes(server.core.state.rom[0x020000:0x020002])
            ctrl.command(
                "patch_flash_bytes",
                addr=0x0D6800,
                data_hex=b"MSCF".hex(),
                compensate_sum16_b_addr=0x040000,
            )
            assert verify_dual_sum16(server.core.state.rom).code_ok is True
            assert bytes(server.core.state.rom[0x020000:0x020002]) == orig_sum16_b

            bl_resp = ctrl.command("set_bootloader_mode", in_bootloader=True)
            assert bl_resp["in_bootloader"] is True
            assert server.core.state.in_bootloader is True
    finally:
        server.stop()


def test_virtual_hitachi_ramtune_v1_jk08a_and_1me3b() -> None:
    from plugin_suites.vq.virtual_hitachi_ecu import (
        VQ_CTRL_TX_CAN_ID,
        VQ_RAMTUNE_RX_CAN_ID,
        VirtualHitachiVqCore,
    )
    from plugin_suites.vq.virtual_hitachi_ramtune import (
        COMMIT_MODE_PING_PONG,
        COMMIT_MODE_STAGING,
        COMMIT_MODE_VERIFY_ONLY,
        MAP_FLAG_COPY_FLASH,
        OP_HELLO,
        OP_MAP_COMMIT,
        OP_MAP_PREP,
        OP_READ,
        OP_SCALAR_REVERT,
        OP_SCALAR_SET,
        OP_STREAM_COMMIT,
        OP_STREAM_DATA,
        OP_STREAM_SET,
        OP_UNLOCK,
        OP_UNMAP,
        OP_WRITE_SMALL,
        READ_REGION_MS_LIMITERS,
        READ_REGION_POOL,
        READ_REGION_REDIRECT_TABLE,
        READ_REGION_SCALARS,
        SCALAR_REVERT_ALL,
        SLOT_NONE,
        ST_ERR_ARG,
        ST_ERR_CRC,
        ST_ERR_LOCKED,
        ST_ERR_UNAVAILABLE,
        ST_OK,
        STREAM_MODE_INACTIVE_POOL,
        STREAM_MODE_STAGING,
        UNLOCK_MODE_LOCK_KEEP_RAM,
        UNLOCK_MODE_UNLOCK,
        crc16_ccitt_false,
        crc16_ccitt_false_update,
        derive_ramtune_session_key,
        encode_ramtune_request,
    )

    core = VirtualHitachiVqCore(cal_id="JK08A")

    def xchg(req: bytes) -> tuple[int, int, bytes]:
        replies = core.handle_can_frame(VQ_CTRL_TX_CAN_ID, req)
        assert len(replies) == 1 and replies[0][0] == VQ_RAMTUNE_RX_CAN_ID
        raw = replies[0][1]
        assert len(raw) == 8 and (raw[0] & 0x80) != 0
        assert crc16_ccitt_false(raw[:6]) == int.from_bytes(raw[6:8], "big")
        return raw[0] & 0x7F, raw[1], raw[2:6]

    def stream_write(
        pool_off: int, data: bytes, *, stream_mode: int, commit_mode: int, slot: int
    ) -> int:
        assert (
            xchg(
                encode_ramtune_request(
                    OP_STREAM_SET, struct.pack(">HHB", pool_off, len(data), stream_mode)
                )
            )[1]
            == ST_OK
        )
        crc = 0xFFFF
        for seq, pos in enumerate(range(0, len(data), 4)):
            chunk = data[pos : pos + 4]
            crc = crc16_ccitt_false_update(crc, chunk)
            op, st, d4 = xchg(
                encode_ramtune_request(OP_STREAM_DATA, bytes((seq,)) + chunk.ljust(4, b"\x00"))
            )
            assert op == OP_STREAM_DATA and st == ST_OK and d4[0] == seq
        return xchg(
            encode_ramtune_request(OP_STREAM_COMMIT, struct.pack(">HBBx", crc, slot, commit_mode))
        )[1]

    # HELLO pages 0..2, bad page, bad CRC, locked write, wrong key.
    assert xchg(encode_ramtune_request(OP_HELLO, b"\x00\x00\x00\x00\x00"))[1:] == (
        ST_OK,
        struct.pack(">BHB", 1, 3008, 0x80),
    )
    fp = struct.unpack(">I", xchg(encode_ramtune_request(OP_HELLO, b"\x01\x00\x00\x00\x00"))[2])[0]
    assert fp == 0x374D464B
    assert struct.unpack(
        ">BBH", xchg(encode_ramtune_request(OP_HELLO, b"\x02\x00\x00\x00\x00"))[2]
    ) == (16, 7, 0x0007)
    assert xchg(encode_ramtune_request(OP_HELLO, b"\x03\x00\x00\x00\x00"))[1] == ST_ERR_ARG
    bad = bytearray(encode_ramtune_request(OP_HELLO))
    bad[-1] ^= 0xFF
    assert xchg(bytes(bad))[1] == ST_ERR_CRC
    assert (
        xchg(
            encode_ramtune_request(OP_MAP_PREP, bytes((0, 0x00, 0xA2, 0x9A, MAP_FLAG_COPY_FLASH)))
        )[1]
        == ST_ERR_LOCKED
    )
    key = derive_ramtune_session_key(fp)
    assert (
        xchg(encode_ramtune_request(OP_UNLOCK, struct.pack(">IB", key ^ 1, UNLOCK_MODE_UNLOCK)))[1]
        == ST_ERR_LOCKED
    )
    assert (
        xchg(encode_ramtune_request(OP_UNLOCK, struct.pack(">IB", key, UNLOCK_MODE_UNLOCK)))[1]
        == ST_OK
    )

    # Map slot 0, write_small 1B/2B, staging stream, ping-pong swap, verify-only stream, readback.
    assert (
        xchg(
            encode_ramtune_request(OP_MAP_PREP, bytes((0, 0x00, 0xA2, 0x9A, MAP_FLAG_COPY_FLASH)))
        )[1]
        == ST_OK
    )
    assert xchg(encode_ramtune_request(OP_MAP_COMMIT, struct.pack(">BHH", 0, 0, 16)))[1] == ST_OK
    assert xchg(
        encode_ramtune_request(OP_WRITE_SMALL, struct.pack(">HBBB", (0 << 1) | 0, 3, 0x77, 0))
    )[1:] == (ST_OK, b"\x03\x00\x00\x00")
    assert xchg(
        encode_ramtune_request(OP_WRITE_SMALL, struct.pack(">HBBB", (2 << 1) | 1, 4, 0x12, 0x34))
    )[1:] == (ST_OK, b"\x04\x00\x00\x00")
    assert (
        xchg(encode_ramtune_request(OP_READ, struct.pack(">BHBB", READ_REGION_POOL, 0, 4, 0)))[2][
            :4
        ]
        == b"\x77" + bytes([core.state.rom[0xA29B]]) + b"\x12\x34"
    )
    assert xchg(
        encode_ramtune_request(OP_READ, struct.pack(">BHBB", READ_REGION_REDIRECT_TABLE, 0, 4, 0))
    )[2] == struct.pack(">I", 0xA29A)
    assert (
        stream_write(
            4,
            b"\xde\xad\xbe\xef\x01",
            stream_mode=STREAM_MODE_STAGING,
            commit_mode=COMMIT_MODE_STAGING,
            slot=0,
        )
        == ST_OK
    )
    assert (
        xchg(encode_ramtune_request(OP_READ, struct.pack(">BHBB", READ_REGION_POOL, 4, 4, 0)))[2]
        == b"\xde\xad\xbe\xef"
    )
    replacement = bytes(range(0x20, 0x30))
    assert (
        stream_write(
            0x40,
            replacement,
            stream_mode=STREAM_MODE_INACTIVE_POOL,
            commit_mode=COMMIT_MODE_PING_PONG,
            slot=0,
        )
        == ST_OK
    )
    assert (
        xchg(encode_ramtune_request(OP_READ, struct.pack(">BHBB", READ_REGION_POOL, 0x40, 4, 0)))[2]
        == replacement[:4]
    )
    assert (
        stream_write(
            0x80,
            b"\xaa\xbb\xcc\xdd",
            stream_mode=STREAM_MODE_INACTIVE_POOL,
            commit_mode=COMMIT_MODE_VERIFY_ONLY,
            slot=SLOT_NONE,
        )
        == ST_OK
    )

    # Direct scalar + reject_zero + MSCF limiter shadow + revert.
    assert (
        xchg(encode_ramtune_request(OP_SCALAR_SET, struct.pack(">BBHB", 0, 0, 0, 0x80 | 1)))[1]
        == ST_ERR_ARG
    )
    assert (
        xchg(encode_ramtune_request(OP_SCALAR_SET, struct.pack(">BBHB", 0, 0, 0x4321, 0x80 | 2)))[1]
        == ST_OK
    )
    assert (
        xchg(encode_ramtune_request(OP_READ, struct.pack(">BHBB", READ_REGION_SCALARS, 0, 2, 0)))[
            2
        ][:2]
        == b"\x43\x21"
    )
    assert (
        xchg(encode_ramtune_request(OP_SCALAR_SET, struct.pack(">BBHB", 8, 8, 7500, 0x80 | 3)))[1]
        == ST_OK
    )
    assert xchg(
        encode_ramtune_request(OP_READ, struct.pack(">BHBB", READ_REGION_MS_LIMITERS, 24, 2, 0))
    )[2][:2] == struct.pack(">H", 7500)
    assert core.ramtune.throttle_runtime_mirror == struct.pack(">H", 7500)
    assert (
        xchg(encode_ramtune_request(OP_SCALAR_REVERT, bytes((SCALAR_REVERT_ALL, 0, 0, 0, 0))))[1]
        == ST_OK
    )
    assert xchg(
        encode_ramtune_request(OP_READ, struct.pack(">BHBB", READ_REGION_MS_LIMITERS, 24, 2, 0))
    )[2][:2] == struct.pack(">H", 6800)

    # LOCK_KEEP_RAM preserves active slot while rejecting mutations; simulate_ecu_reset wipes RAM.
    assert (
        xchg(encode_ramtune_request(OP_UNLOCK, struct.pack(">IB", key, UNLOCK_MODE_LOCK_KEEP_RAM)))[
            1
        ]
        == ST_OK
    )
    snap = core.snapshot()
    assert (
        snap["ramtune_locked"] is True
        and snap["ramtune_active_slots"] == 1
        and snap["ramtune_pool_bytes_used"] == 16
        and snap["ramtune_ops"] > 0
    )
    assert xchg(encode_ramtune_request(OP_UNMAP, b"\x00\x00\x00\x00\x00"))[1] == ST_ERR_LOCKED
    res = core.handle_control("simulate_ecu_reset", {})
    assert res is not None and res["reboot_count"] == 1
    assert (
        core.snapshot()["ramtune_active_slots"] == 0
        and core.snapshot()["ramtune_pool_bytes_used"] == 0
    )

    # MSCF unavailable check + 1ME3B profile (scalar 9 curve limiter).
    assert core.handle_control("set_ramtune_state", {"mscf_present": False}) is not None
    assert (
        xchg(encode_ramtune_request(OP_UNLOCK, struct.pack(">IB", key, UNLOCK_MODE_UNLOCK)))[1]
        == ST_OK
    )
    assert (
        xchg(encode_ramtune_request(OP_SCALAR_SET, struct.pack(">BBHB", 7, 0, 7100, 0x80 | 1)))[1]
        == ST_ERR_UNAVAILABLE
    )

    me3b = VirtualHitachiVqCore(cal_id="1ME3B")
    me3b_fp = struct.unpack(
        ">I",
        me3b.handle_can_frame(
            VQ_CTRL_TX_CAN_ID, encode_ramtune_request(OP_HELLO, b"\x01\x00\x00\x00\x00")
        )[0][1][2:6],
    )[0]
    assert me3b_fp == 0x314D4533
    me3b_key = derive_ramtune_session_key(me3b_fp)
    assert (
        me3b.handle_can_frame(
            VQ_CTRL_TX_CAN_ID,
            encode_ramtune_request(OP_UNLOCK, struct.pack(">IB", me3b_key, UNLOCK_MODE_UNLOCK)),
        )[0][1][1]
        == ST_OK
    )
    assert (
        me3b.handle_can_frame(
            VQ_CTRL_TX_CAN_ID,
            encode_ramtune_request(OP_SCALAR_SET, struct.pack(">BBHB", 9, 4, 6900, 0x80 | 5)),
        )[0][1][1]
        == ST_OK
    )
    assert me3b.handle_can_frame(
        VQ_CTRL_TX_CAN_ID,
        encode_ramtune_request(OP_READ, struct.pack(">BHBB", READ_REGION_MS_LIMITERS, 8, 2, 0)),
    )[0][1][2:4] == struct.pack(">H", 6900)


def test_virtual_hitachi_watch_v3_and_ncs_0x2c() -> None:
    from plugin_suites.vq.virtual_hitachi_ecu import (
        VQ_CTRL_TX_CAN_ID,
        VQ_WATCH_RX_CAN_ID,
        VirtualHitachiVqCore,
    )
    from plugin_suites.vq.virtual_hitachi_watch import (
        WATCH_OPCODE_CLEAR,
        WATCH_OPCODE_COMMIT,
        WATCH_OPCODE_SLOT,
        encode_watch_control_frame,
    )

    core = VirtualHitachiVqCore(cal_id="JK08A")
    assert (
        core.handle_control("set_ram_bytes", {"addr": 0xFFFF1000, "data_hex": "123456"}) is not None
    )
    assert (
        core.handle_control("set_ram_bytes", {"addr": 0xFFFF1004, "data_hex": "ABCD"}) is not None
    )

    # Bad CRC bumps cmd_status error counter in 0x6F8.
    bad_watch = bytearray(encode_watch_control_frame(WATCH_OPCODE_CLEAR))
    bad_watch[-1] ^= 0x01
    core.handle_can_frame(VQ_CTRL_TX_CAN_ID, bytes(bad_watch))
    f6f8 = dict(core.broadcast_frames())[VQ_TELEMETRY_BASE_CAN_ID + 8]
    assert f6f8[7] == 0x11

    # Stage 2 groups (gen=7) and commit; check 0x6F8 watch_state echo and 0x6F9 payloads.
    core.handle_can_frame(
        VQ_CTRL_TX_CAN_ID,
        encode_watch_control_frame(
            WATCH_OPCODE_SLOT, (7, (0 << 6) | (0 << 3) | 2, 0xFF, 0x10, 0x00)
        ),
    )
    core.handle_can_frame(
        VQ_CTRL_TX_CAN_ID,
        encode_watch_control_frame(
            WATCH_OPCODE_SLOT, (7, (0 << 6) | (1 << 3) | 1, 0xFF, 0x10, 0x02)
        ),
    )
    core.handle_can_frame(
        VQ_CTRL_TX_CAN_ID,
        encode_watch_control_frame(
            WATCH_OPCODE_SLOT, (7, (1 << 6) | (0 << 3) | 2, 0xFF, 0x10, 0x04)
        ),
    )
    core.handle_can_frame(
        VQ_CTRL_TX_CAN_ID,
        encode_watch_control_frame(WATCH_OPCODE_COMMIT, (7, (0 << 4) | 2, (2 << 4) | 1, 0, 0)),
    )
    bcast = core.broadcast_frames()
    watch_frames = [data for cid, data in bcast if cid == VQ_WATCH_RX_CAN_ID]
    f6f8 = dict(bcast)[VQ_TELEMETRY_BASE_CAN_ID + 8]
    assert f6f8[6] == ((1 << 6) | 7) and f6f8[7] == 0x00
    assert watch_frames == [
        bytes((0x07, 0x12, 0x34, 0x56, 0, 0, 0, 0)),
        bytes((0x47, 0xAB, 0xCD, 0, 0, 0, 0, 0)),
    ]
    core.handle_can_frame(VQ_CTRL_TX_CAN_ID, encode_watch_control_frame(WATCH_OPCODE_CLEAR))
    assert core.snapshot()["watch_active"] is False

    # Nissan NCS 0x2C dynamic LID chaining 0xE0 -> 0xE1 + 0x21 reads + 0x23 RAM read + clear.
    def ecm(pdu: bytes) -> bytes | None:
        return core._dispatch_ecm_pdu(pdu)

    assert ecm(b"\x10\xc0") == b"\x50\xc0"
    def_e0 = b"\x2c\xe0\x03\x01\x03\xff\xff\x10\x00"
    assert ecm(def_e0) == b"\x6c\xe0"
    assert ecm(b"\x21\xe0") == b"\x61\xe0\x12\x34\x56"
    def_e1 = b"\x2c\xe1\x01\x01\x03\xe0\x01\x02\x04\x02\x12\x01\x01"
    assert ecm(def_e1) == b"\x6c\xe1"
    expected_rpm = struct.pack(">H", round(core.state.rpm / 12.5))
    assert ecm(b"\x21\xe1") == b"\x61\xe1\x12\x34\x56" + expected_rpm
    assert ecm(b"\x2c\xe1\x04") == b"\x6c\xe1"
    assert ecm(b"\x21\xe1") == b"\x7f\x21\x12"
    assert ecm(b"\x10\xfb") == b"\x50\xfb"
    assert ecm(b"\x23\xff\xff\x10\x00\x00\x03") == b"\x63\x12\x34\x56"
    assert core.handle_control("set_fault", {"reject_0x2c_with_nrc22": True}) is not None
    assert ecm(def_e0) == b"\x7f\x2c\x22"

    # Nissan NCS 0xAC dynamic LID define + 0x21 read (2B and 4B forms) + RAM mutation.
    ac_addrs = (0xFFFF1000, 0xFFFF1001, 0xFFFF1002, 0xFFFF1004, 0xFFFF1005)
    def_ac = b"\xac\x81" + b"".join(b"\x83" + struct.pack(">I", a) for a in ac_addrs)
    assert ecm(b"\x10\x81") == b"\x50\x81"
    assert ecm(def_ac) == b"\x7f\xac\x22"
    assert ecm(b"\x10\xc0") == b"\x50\xc0"
    assert ecm(b"\xac\x81") == b"\x7f\xac\x12"
    assert ecm(b"\xac\x81\x82\xff\xff\x10\x00") == b"\x7f\xac\x12"
    too_many = b"\xac\x81" + (b"\x83\xff\xff\x10\x00" * 63)
    assert ecm(too_many) == b"\x7f\xac\x31"
    assert ecm(def_ac) == b"\xec\x81"
    assert ecm(b"\x21\x81") == b"\x61\x81\x12\x34\x56\xab\xcd"
    assert ecm(b"\x21\x81\x01\x01") == b"\x61\x81\x12\x34\x56\xab\xcd"
    core.handle_control("set_ram_bytes", {"addr": 0xFFFF1000, "data_hex": "99"})
    core.handle_control("set_ram_bytes", {"addr": 0xFFFF1004, "data_hex": "1234"})
    assert ecm(b"\x21\x81\x01\x01") == b"\x61\x81\x99\x34\x56\x12\x34"


def test_virtual_hitachi_eeprom_10fa_kernel_and_wdt_reboot() -> None:
    from plugin_suites.vq.virtual_hitachi_ecu import VirtualHitachiVqCore
    from plugin_suites.vq.virtual_hitachi_eep import (
        EEP_CMD_ARM_WRITE,
        EEP_CMD_COMMIT_PAGE,
        EEP_CMD_CRC16_MEM,
        EEP_CMD_CRC16_RANGE,
        EEP_CMD_PING,
        EEP_CMD_READ_CHUNK,
        EEP_CMD_READ_MEM,
        EEP_CMD_READ_SR,
        EEP_CMD_REBOOT,
        EEP_CMD_STAGE_PAGE,
        RAM_KERNEL_BASE,
        build_ram_kernel_image,
        compute_commit_crc16,
    )
    from plugin_suites.vq.vq_rom_fixture import crc16_ccitt_reflected

    server = VirtualHitachiServer(broadcast_hz=0.0, cal_id="JK08A", enable_10fa=True)
    server.start()
    try:
        host, port = server.address
        with VirtualEcuControlClient(host, port) as ctrl, VirtualEcuCanLink(host, port) as can:

            def ecm(pdu: bytes) -> bytes:
                return _isotp_exchange(can, ECM_TX_CAN_ID, ECM_RX_CAN_ID, pdu)

            # 0x23 EEPROM mirror with async NRC 0x23 poll.
            ctrl.set_fault(eeprom_nrc23_polls=1)
            assert ecm(b"\x10\xfb") == b"\x50\xfb"
            assert ecm(b"\x23\xff\xfe\x00\x00\x00\x04") == b"\x7f\x23\x23"
            eep0 = ecm(b"\x23\xff\xfe\x00\x00\x00\x04")
            assert eep0[:1] == b"\x63" and len(eep0) == 5

            # Invalid RIPEMD-160 rejected on 31 82 01.
            body = bytearray(0x120)
            struct.pack_into(">I", body, 0xFC, 0xFFFF8900)
            kernel = build_ram_kernel_image(body)
            assert ecm(b"\x10\xfa") == b"\x50\xfa"
            seed = ecm(b"\x27\xfa")
            assert seed[:2] == b"\x67\xfa"
            assert ecm(b"\x27\xfb" + derive_key_27(seed[2:6])) == b"\x67\xfb"
            bad_k = bytearray(kernel)
            bad_k[-1] ^= 0xFF
            for off in range(0, len(bad_k), 0xF0):
                chunk = bytes(bad_k[off : off + 0xF0])
                addr = RAM_KERNEL_BASE + off
                hdr = bytes(
                    (0x34, 0x80, (addr >> 16) & 0xFF, (addr >> 8) & 0xFF, addr & 0xFF, len(chunk))
                )
                assert ecm(append_crc16_f0b8(hdr + chunk)) == b"\x74\x02"
            assert ecm(b"\x31\x82\x00") == b"\x71\x82\x01"
            assert ecm(b"\x31\x82\x01") == b"\x71\x82\x08"

            # Valid kernel upload -> launch -> 0xA0..0xA9 -> WDT reboot (0xA7).
            for off in range(0, len(kernel), 0xF0):
                chunk = kernel[off : off + 0xF0]
                addr = RAM_KERNEL_BASE + off
                hdr = bytes(
                    (0x34, 0x80, (addr >> 16) & 0xFF, (addr >> 8) & 0xFF, addr & 0xFF, len(chunk))
                )
                assert ecm(append_crc16_f0b8(hdr + chunk)) == b"\x74\x02"
            assert ecm(b"\x31\x82\x00") == b"\x71\x82\x01"
            assert ecm(b"\x31\x82\x01") == b"\x71\x82\x02"
            assert ctrl.get_stats()["eep_kernel_active"] is True
            assert ecm(bytes((EEP_CMD_PING,))) == b"\xe0\x00EEP\x11\x06"
            assert ecm(bytes((EEP_CMD_READ_SR,)))[:3] == b"\xe1\x00\x00"
            assert ecm(struct.pack(">BBH", EEP_CMD_READ_CHUNK, 4, 0)) == b"\xe2\x04" + eep0[1:]
            want_eep_crc = crc16_ccitt_reflected(server.core.state.eeprom)
            assert ecm(struct.pack(">BHH", EEP_CMD_CRC16_RANGE, 0, 4096)) == struct.pack(
                ">BBH", 0xE3, 0, want_eep_crc
            )

            new_page = bytes((0xC0 + i) & 0xFF for i in range(32))
            assert ecm(bytes((EEP_CMD_ARM_WRITE, 1)) + b"WREN\x5a") == b"\xe4\x00\x01"
            for off in range(0, 32, 4):
                assert ecm(bytes((EEP_CMD_STAGE_PAGE, off, 4)) + new_page[off : off + 4]) == bytes(
                    (0xE5, 0, off, 4)
                )
            pcrc = compute_commit_crc16(0x0040, new_page)
            assert (
                ecm(struct.pack(">BBHH", EEP_CMD_COMMIT_PAGE, 32, 0x0040, pcrc))
                == b"\xe6\x00\x00\x40\x20\x00"
            )
            got_slice = bytes.fromhex(
                ctrl.command("read_eeprom_slice", addr=0x0040, size=32)["data_hex"]
            )
            assert got_slice == new_page

            rom_chunk = ecm(bytes((EEP_CMD_READ_MEM, 0x00, 0x82, 0x00, 0x00, 0x40)))
            assert rom_chunk[:2] == b"\xe8\x00" and rom_chunk[2:] == bytes(
                server.core.state.rom[0x8200:0x8240]
            )
            want_rom_crc = crc16_ccitt_reflected(server.core.state.rom[0x8200:0x8240])
            assert ecm(
                bytes((EEP_CMD_CRC16_MEM, 0x00, 0x82, 0x00, 0x00, 0x00, 0x40))
            ) == struct.pack(">BBH", 0xE9, 0, want_rom_crc)

            before_reboots = ctrl.get_stats()["reboot_count"]
            assert ecm(bytes((EEP_CMD_REBOOT, 0x5A, 0xA5))) == b"\xe7\x00"
            after = ctrl.get_stats()
            assert after["eep_kernel_active"] is False and after["bootloader_mode"] is False
            assert after["reboot_count"] == before_reboots + 1 and after["eep_commits"] == 1
    finally:
        server.stop()

    # Verify default VirtualHitachiVqCore keeps 10 FA disabled for backward compatibility.
    default_core = VirtualHitachiVqCore()
    assert default_core._dispatch_ecm_pdu(b"\x10\xfa") == b"\x7f\x10\x11"


def test_virtual_hitachi_stock_can_22_ids_and_ncs_extended() -> None:
    from plugin_suites.vq.virtual_hitachi_ecu import VQ_STOCK_CAN_IDS, VirtualHitachiVqCore

    core = VirtualHitachiVqCore(cal_id="JK08A")
    # Default 0.0 g / 0.0 deg/s encodes to the 0x7FFF zero-point on 0x2A0.
    zero_stock = dict(core.emit_stock_can_frames())
    assert struct.unpack_from(">HH", zero_stock[0x2A0], 1) == (0x7FFF, 0x7FFF)

    core.handle_control(
        "set_vq_state",
        {
            "rpm": 3200.0,
            "throttle_pct": 50.0,
            "vehicle_speed_kmh": 72.0,
            "wheel_speed_fl_kmh": 70.0,
            "wheel_speed_fr_kmh": 71.0,
            "wheel_speed_rl_kmh": 74.0,
            "wheel_speed_rr_kmh": 75.0,
            "steering_angle_deg": -24.5,
            "lateral_g": 0.42,
            "yaw_rate_deg_s": 12.6,
            "can_limited_request": 250.0,
            "can_parallel_torque": -40.0,
            "tcm_word_a": None,
            "tcm_word_b": 510.0,
            "can_actual_torque": 226.0,
            "can_request": 10.0,
            "tcm_output_speed": 1800,
            "tcm_turbine_speed": 2400,
            "tcm_target_gear": 4,
            "tcm_gear": 3,
            "tcm_status": 3,
            "tcm_174_alive": 11,
            "tcm_drive_load": 2,
            "tcm_176_alive": 13,
            "gear_raw": 4,
            "at_check_lamp": True,
            "od_off_lamp": True,
            "abs_active": True,
            "brake_switch": True,
            "attesa_snow_lock": True,
            "ecm_1f9_status": True,
            "tcs_gear_keep": True,
            "powershift_sw": True,
            "atf_temp_c": 85.0,
            "mil_on_551": True,
            "ascd_button": 8,
            "stft_b1": 4.0,
            "stft_b2": -3.0,
            "ltft_b1": 2.0,
            "ltft_b2": -1.0,
            "exhaust_cvtc_b1": 12.0,
            "exhaust_cvtc_b2": 11.5,
            "exhaust_cvtc_target": 12.5,
            "exhaust_vtc_duty_b1": 50.0,
            "exhaust_vtc_duty_b2": 25.0,
        },
    )
    stock = dict(core.emit_stock_can_frames())
    assert set(stock.keys()) == set(VQ_STOCK_CAN_IDS) and len(stock) == 23
    assert struct.unpack_from("<h", stock[0x002], 0)[0] == -245
    assert ((stock[0x160][0] << 4) | (stock[0x160][1] >> 4)) == 1300
    assert (((stock[0x160][1] & 0x0F) << 8) | stock[0x160][2]) == 720
    assert ((stock[0x174][0] << 4) | (stock[0x174][1] >> 4)) == 0xFFE
    assert (((stock[0x174][1] & 0x0F) << 8) | stock[0x174][2]) == 1820
    assert stock[0x174][3] == 0x43 and stock[0x174][4] == 0x6B and stock[0x174][5] == 0x80
    assert (
        struct.unpack_from(">HH", stock[0x176], 0) == (1800, 2400)
        and (stock[0x176][6] & 0x0F) == 13
    )
    assert ((stock[0x180][2] << 4) | (stock[0x180][3] >> 4)) == 1252
    assert (((stock[0x180][3] & 0x0F) << 8) | stock[0x180][4]) == 820
    assert (stock[0x1A5][3] & 0x30) == 0x30 and (stock[0x1F9][0] & 0x08) == 0x08
    assert (stock[0x245][3] & 0x18) == 0x00 and (stock[0x2DE][1] & 0x04) == 0x04
    assert struct.unpack_from(">HH", stock[0x284], 0) == (13867, 13672)
    assert struct.unpack_from(">HH", stock[0x285], 0) == (14648, 14453)
    lat_raw, yaw_raw = struct.unpack_from(">HH", stock[0x2A0], 1)
    assert 163.835 - lat_raw * 0.005 == pytest.approx(0.42, abs=0.01)
    assert 6553.4 - yaw_raw * 0.2 == pytest.approx(12.6, abs=0.25)
    assert (stock[0x354][6] & 0x50) == 0x50 and (stock[0x35D][4] & 0x30) == 0x10
    assert stock[0x421][0] == 0x25 and (stock[0x551][3] & 0x20) == 0x20
    assert stock[0x560][:3] == bytes((125, 0x10, ord("R"))) and stock[0x239][3] == 8

    # NCS 0x22 standard DIDs + UDS info DIDs + 0x30 Active Tests + 0x3B Work Support.
    assert core._dispatch_ecm_pdu(b"\x30\x05\x07\x01") == b"\x7f\x30\x22"
    assert core._dispatch_ecm_pdu(b"\x3b\x00") == b"\x7f\x3b\x22"
    assert core._dispatch_ecm_pdu(b"\x10\xc0") == b"\x50\xc0"
    for did in (
        0x1101,
        0x1102,
        0x1103,
        0x1106,
        0x110A,
        0x1123,
        0x1124,
        0x1125,
        0x1126,
        0x1164,
        0x1165,
        0x1166,
        0x1201,
        0x1209,
        0x122F,
        0x1230,
        0xF181,
        0xF187,
        0xF190,
        0xF191,
        0xF195,
    ):
        resp = core._dispatch_ecm_pdu(struct.pack(">BH", 0x22, did))
        assert resp is not None and resp[:3] == struct.pack(">BH", 0x62, did)
    assert core._dispatch_ecm_pdu(b"\x30\x05\x07\x01") == b"\x70\x05\x07\x01"
    assert core._dispatch_ecm_pdu(b"\x3b\x00") == b"\x7b\x00\xf0\x00\x00\x00"
    assert core._dispatch_ecm_pdu(b"\x3b\x02\x10\x55") == b"\x7b\x02\x10\x55"
    snap = core.snapshot()
    assert snap["active_tests_count"] == 1 and snap["work_support_count"] == 1

    # Server broadcast_stock_can_frames emits all 22 IDs to subscribers.
    srv = VirtualHitachiServer(broadcast_hz=0.0, core=core)
    srv.start()
    try:
        with VirtualEcuCanLink(*srv.address) as can:
            emitted = srv.broadcast_stock_can_frames()
            assert {cid for cid, _d in emitted} == set(VQ_STOCK_CAN_IDS)
            seen: set[int] = set()
            for _ in range(32):
                item = can.recv_frame(timeout_s=0.3)
                if item is not None:
                    seen.add(item[0])
                if seen == set(VQ_STOCK_CAN_IDS):
                    break
            assert seen == set(VQ_STOCK_CAN_IDS)
    finally:
        srv.stop()


def test_virtual_hitachi_extra_diag_modules_abs_meter_bcm_ipdm() -> None:
    from plugin_suites.vq.virtual_hitachi_ecu import (
        ABS_RX_CAN_ID,
        ABS_TX_CAN_ID,
        BCM_RX_CAN_ID,
        BCM_TX_CAN_ID,
        IPDM_RX_CAN_ID,
        IPDM_TX_CAN_ID,
        METER_RX_CAN_ID,
        METER_TX_CAN_ID,
    )

    server = VirtualHitachiServer(broadcast_hz=0.0, cal_id="JK08A")
    server.start()
    try:
        host, port = server.address
        modules = (
            ("abs", ABS_TX_CAN_ID, ABS_RX_CAN_ID, 0x5101, b"47660JK00A"),
            ("meter", METER_TX_CAN_ID, METER_RX_CAN_ID, 0xD000, b"24810JK00A"),
            ("bcm", BCM_TX_CAN_ID, BCM_RX_CAN_ID, 0xA192, b"284B1JK00A"),
            ("ipdm", IPDM_TX_CAN_ID, IPDM_RX_CAN_ID, 0xA553, b"284B7JK00A"),
        )
        with VirtualEcuControlClient(host, port) as ctrl, VirtualEcuCanLink(host, port) as can:
            for name, tx_id, rx_id, dtc, part in modules:
                ctrl.command(
                    "set_module_dtcs",
                    module=f"nissan.vq.{name}",
                    dtcs=[[dtc, 0x60]],
                    freeze_frame={"1": "AABBCC"},
                )
                assert _isotp_exchange(can, tx_id, rx_id, b"\x10\xc0") == b"\x50\xc0"
                assert _isotp_exchange(can, tx_id, rx_id, b"\x21\x10") == b"\x61\x10" + part
                assert _isotp_exchange(can, tx_id, rx_id, b"\x17\xff\x00") == struct.pack(
                    ">BBHB", 0x57, 1, dtc, 0x60
                )
                assert _isotp_exchange(can, tx_id, rx_id, b"\x18\x00\xff\x00") == struct.pack(
                    ">BBHB", 0x58, 1, dtc, 0x60
                )
                assert (
                    _isotp_exchange(can, tx_id, rx_id, b"\x12\x00\x01")
                    == b"\x52\x00\x01\xaa\xbb\xcc"
                )
                assert ctrl.get_stats()["module_dtc_counts"][name] == 1
                assert _isotp_exchange(can, tx_id, rx_id, b"\x14\xff\x00") == b"\x54\xff\x00"
                assert _isotp_exchange(can, tx_id, rx_id, b"\x17\xff\x00") == b"\x57\x00"
                assert ctrl.get_stats()["module_dtc_counts"][name] == 0
    finally:
        server.stop()


def test_nissan_xml_checksum_fixtures_std_alt_alt2() -> None:
    from plugin_suites.vq.vq_rom_fixture import (
        build_nissan_xml_checksum_fixture,
        recalculate_nissan_xml_checksums,
        verify_nissan_xml_checksums,
    )

    for variant, expect_domains in (("nissan-std", 2), ("nissan-alt", 2), ("nissan-alt2", 4)):
        rom, entries = build_nissan_xml_checksum_fixture(variant)
        assert verify_nissan_xml_checksums(rom, entries).valid is True
        assert len(verify_nissan_xml_checksums(rom, entries).domains) == expect_domains
        mutated = bytearray(rom)
        mutated[0x20500] ^= 0x3C
        assert verify_nissan_xml_checksums(mutated, entries).valid is False
        repaired = recalculate_nissan_xml_checksums(mutated, entries)
        assert verify_nissan_xml_checksums(repaired, entries).valid is True
