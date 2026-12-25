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
    assert manifest.schema_version == 1
    assert "nulz.vq" in manifest.plugins
    entry = manifest.get("NULZ.VQ")
    assert entry.plugin_id == "nulz.vq"
    assert entry.api_version == "1.0"
    assert entry.github_repo == "nulz-org/vq"
    assert len(entry.expected_capabilities) == 13
    assert set(entry.expected_capabilities) == {
        "protocol",
        "checksum",
        "flash",
        "live_tuning",
        "preset",
        "event_rule",
        "axis_binding",
        "diagnostics",
        "mcp_extension",
        "can_decoder",
        "demo_source",
        "dynamic_watch",
        "rom_definition_source",
    }
    assert entry.expected_protocols == ("vq-telemetry-v3", "nissan_ncs", "nissan-tcm-kline")
    assert entry.expected_flashers == ("hitachi.can_native", "nissan.tcm.re5r05a_mpc555")
    assert len(entry.expected_diagnostic_targets) == 7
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
    assert len(tcm_report.domains) == 4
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
            assert kline_xchg(b"\x1a\x80") == b"\x5a\x8031036JK00A"
            ctrl.set_dtcs(tcm_kline_dtcs=[[0x1705, 0x60]])
            assert kline_xchg(b"\x18\x00\xff\x00") == b"\x58\x01\x17\x05\x60"
            assert kline_xchg(b"\x14\xff\x00") == b"\x54\xff\x00"
            assert kline_xchg(b"\x18\x00\xff\x00") == b"\x58\x00"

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
