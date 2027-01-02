"""E2E tests for nulz.vq 1.17.0+ ZIP packaging, VqRomImageResolver, and prefix-free checksums."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import stat
import struct
import subprocess
import sys
import tomllib
import zipfile
import zlib
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest

from plugin_suites.vq import assert_vq_version_at_least
from plugin_suites.vq.vq_rom_fixture import (
    SH7058_ROM_SIZE,
    SH7059_ROM_SIZE,
    build_vq_synthetic_rom,
    recalculate_vq_rom_checksums,
    verify_vq_rom_checksums,
)

if TYPE_CHECKING:
    from collections.abc import Callable

    from harness.app_launcher import StudioSession
    from plugin_suites._conformance.packaging import ResolvedPluginPackage

pytestmark = [pytest.mark.e2e, pytest.mark.plugin, pytest.mark.plugin_vq]

_VQ_PLUGIN_ID = "nulz.vq"
_VQ_ROM_RESOLVER_ID = "nulz.vq.rom_resolver"
_VQ_OVERLAY_PROVIDER_ID = "nulz.vq.patch_overlays"
_PROBE_MARKER = "__NULZ_VQ_RESOLVER_JSON__:"

_EXPECTED_ROM_BUILDER_FILES: frozenset[str] = frozenset(
    {
        "vq_rom_builder/__init__.py",
        "vq_rom_builder/_builder_types.py",
        "vq_rom_builder/_identify_parse.py",
        "vq_rom_builder/_patch_pack_validate.py",
        "vq_rom_builder/allocator.py",
        "vq_rom_builder/builder.py",
        "vq_rom_builder/errors.py",
        "vq_rom_builder/feature_graph.py",
        "vq_rom_builder/identify.py",
        "vq_rom_builder/mailbox.py",
        "vq_rom_builder/patch_pack.py",
        "vq_rom_builder/relocator.py",
        "vq_rom_builder/vqbh.py",
    }
)
_EXPECTED_FLASHER_EXTRA_FILES: frozenset[str] = frozenset({"hitachi_flasher/vqbh_probe.py"})
_FORBIDDEN_BUILD_TIME_FILES: frozenset[str] = frozenset({"elf_parser.py", "asm_prep.py"})

_LOW_ROM_IMMUTABLE_END = 0x007000
_CODE_REGION_START = 0x020000
_CODE_FP_DOMAIN = b"vq-code-fp-v1\x00"
_LOW_ROM_FP_DOMAIN = b"vq-low-fp-v1\x00"
_VQBH_MAGIC = b"VQBH"
_VQBH_VERSION = 1
_VQBH_VERSION_V2 = 2
_VQBH_PREFIX_SIZE = 12
_VQBH_SLOT_SIZE = 0x180
_VQBH_TEST_ANCHOR = 0x0FE000
_VQBH_V2_SECTION_CODES: dict[str, int] = {
    "MS_SLOTS": 1,
    "MS_CFG": 2,
    "MS_PE": 3,
    "CAN_CFG": 4,
    "LT_CFG": 5,
    "LC_CFG": 6,
    "RI_CFG": 7,
    "MS_SLOTS_CVTC": 8,
    "MS_SLOTS_IGN_STATE": 9,
    "LT_SCALARS": 10,
    "LC_EFF": 11,
    "MS_SLOTS_ALT": 12,
}
_JK08A_RELOC_MS_SLOTS_BASE = 0x0E4000
_JK08A_SLOT2_FUEL_COMP_OFFSET = 3328
_JK08A_RELOC_SLOT2_FUEL_COMP_ADDR = _JK08A_RELOC_MS_SLOTS_BASE + _JK08A_SLOT2_FUEL_COMP_OFFSET

_JK08A_FUEL_COMP_ADDR = 0x0A29A
_JK08A_SLOT2_FUEL_COMP_ID = "patch:map_switching:slot2:0x0A29A:Fuel Compensation - Main"
_JK08A_SLOT2_FUEL_COMP_ADDR = 0x0D3100
_JK08A_SELECTOR_HOOK_ADDR = 0x0CE8DC
_JK08A_SELECTOR_HOOK_DIRECT = 0x000D2108
_JK08A_MS_CFG_ADDR = 0x0D6800
_JK08A_MS_PE_ADDR = 0x0D7200
_JK08A_LT_CFG_ADDR = 0x0DBF00
_LTCF_FP = 0x374D464B
_SUPERSEDED_1A35C_KEY32 = 4176918645
_SH7059_BL_HASH_END = 28414


def _parse_mcp_json(result: dict[str, Any]) -> dict[str, Any]:
    assert not result.get("isError"), f"MCP tool returned error: {result!r}"
    content = result.get("content")
    assert isinstance(content, list) and content, f"Expected non-empty MCP content: {result!r}"
    first = content[0]
    assert isinstance(first, dict) and isinstance(first.get("text"), str)
    parsed = json.loads(first["text"])
    assert isinstance(parsed, dict)
    return parsed


def _run_studio_python_json(
    studio_dir: Path,
    studio_python: Path,
    script: str,
    args: list[str],
    *,
    extra_env: dict[str, str] | None = None,
    timeout: float = 90.0,
) -> dict[str, Any]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("NULZ_")}
    env["PYTHONUTF8"] = "1"
    env.setdefault("QT_QPA_PLATFORM", "offscreen")
    sdk_src = studio_dir / "packages" / "nulz-studio-sdk" / "src"
    py_entries = [str(studio_dir)]
    if sdk_src.is_dir():
        py_entries.insert(0, str(sdk_src))
    env["PYTHONPATH"] = os.pathsep.join(py_entries)
    if extra_env is not None:
        env.update(extra_env)

    proc = subprocess.run(
        [str(studio_python), "-c", script, *args],
        cwd=str(studio_dir),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        check=False,
    )
    assert proc.returncode == 0, (
        f"studio_python probe failed (rc={proc.returncode}):\n"
        f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    )
    for line in reversed(proc.stdout.splitlines()):
        if line.startswith(_PROBE_MARKER):
            payload = json.loads(line[len(_PROBE_MARKER) :])
            assert isinstance(payload, dict)
            return payload
    raise AssertionError(
        f"studio_python probe did not emit {_PROBE_MARKER}\nSTDOUT:\n{proc.stdout}"
    )


def _safe_extract_zip_packages(
    zip_path: Path,
    dest_dir: Path,
    *,
    prefixes: tuple[str, ...] = ("vq_rom_builder/", "hitachi_flasher/"),
) -> None:
    """Safely extract selected stdlib package subtrees from a plugin ZIP archive."""
    dest_root = dest_dir.resolve()
    dest_root.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(zip_path, "r") as zf:
        for info in zf.infolist():
            mode = info.external_attr >> 16
            if stat.S_ISLNK(mode):
                raise ValueError(f"Refusing to extract symlink entry: {info.filename!r}")
            raw_name = info.filename
            if "\x00" in raw_name or "\\" in raw_name or raw_name.startswith("/"):
                raise ValueError(f"Refusing to extract unsafe entry: {info.filename!r}")
            if not any(raw_name.startswith(prefix) for prefix in prefixes):
                continue
            parts = [part for part in raw_name.split("/") if part and part != "."]
            if not parts:
                continue
            if any(part == ".." for part in parts):
                raise ValueError(f"Refusing to extract traversal entry: {info.filename!r}")
            target = (dest_root / "/".join(parts)).resolve()
            if not target.is_relative_to(dest_root) or target == dest_root:
                raise ValueError(f"Extracted path escapes target directory: {info.filename!r}")
            if info.is_dir() or stat.S_ISDIR(mode):
                target.mkdir(parents=True, exist_ok=True)
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            with zf.open(info, "r") as src, target.open("wb") as dst:
                dst.write(src.read())


def _stamp_repeated_rom_id(buf: bytearray, rom_id: str) -> None:
    stamp = f"1{rom_id}00000".encode("ascii")
    assert len(stamp) == 11
    buf[0x8204:0x820F] = stamp
    buf[0x820F:0x821A] = stamp


def _compute_masked_fingerprints(
    image: bytes | bytearray,
    masked_ranges: list[list[int]],
) -> tuple[str, str]:
    low = bytearray(image[:_LOW_ROM_IMMUTABLE_END])
    code = bytearray(image[_CODE_REGION_START:])
    for start, end in masked_ranges:
        if end <= _LOW_ROM_IMMUTABLE_END:
            low[start:end] = b"\x00" * (end - start)
        elif start >= _CODE_REGION_START:
            code[start - _CODE_REGION_START : end - _CODE_REGION_START] = b"\x00" * (end - start)
    low_fp = hashlib.sha256(_LOW_ROM_FP_DOMAIN + low).hexdigest()
    code_fp = hashlib.sha256(_CODE_FP_DOMAIN + low + b"\x00" + code).hexdigest()
    return code_fp, low_fp


def _encode_vqbh(
    code_layout_id: str,
    checksum_layout_id: str,
    *,
    base_xmlid: str = "",
    features_mask: int = 0,
    features: tuple[str, ...] = (),
) -> bytes:
    body: dict[str, Any] = {
        "code_layout_id": code_layout_id,
        "checksum_layout_id": checksum_layout_id,
        "features_mask": int(features_mask),
        "patch_pack_version": "e2e-test",
    }
    if base_xmlid:
        body["base_xmlid"] = base_xmlid
    if features:
        body["features"] = list(features)
    payload = json.dumps(body, separators=(",", ":"), sort_keys=True, ensure_ascii=True).encode()
    total_size = _VQBH_PREFIX_SIZE + len(payload)
    zero_hdr = struct.pack(">4sHHI", _VQBH_MAGIC, _VQBH_VERSION, total_size, 0)
    crc = zlib.crc32(zero_hdr + payload) & 0xFFFFFFFF
    return struct.pack(">4sHHI", _VQBH_MAGIC, _VQBH_VERSION, total_size, crc) + payload


def _encode_vqbh_v2(
    code_layout_id: str,
    checksum_layout_id: str,
    *,
    base_xmlid: str = "",
    features_mask: int = 0,
    sections: tuple[tuple[str, int, int], ...] = (),
    lt_pool_ram_base: int = 0,
    lt_pool_size: int = 0,
    base_can_id: int = 0,
    flash_windows: tuple[tuple[int, int], ...] = (),
) -> bytes:
    def _pack_ascii(text: str) -> bytes:
        raw = text.encode("ascii")
        return bytes((len(raw),)) + raw

    chunks: list[bytes] = [
        struct.pack(
            ">IIIBBHBBBB",
            int(features_mask),
            int(lt_pool_ram_base),
            int(lt_pool_size),
            0xFF,
            0xFF,
            int(base_can_id),
            len(sections),
            len(flash_windows),
            0,
            0,
        ),
        _pack_ascii(code_layout_id),
        _pack_ascii(checksum_layout_id),
        _pack_ascii("e2e-test-v2"),
        _pack_ascii(base_xmlid),
    ]
    for sec_id, addr, size in sections:
        chunks.append(struct.pack(">BII", _VQBH_V2_SECTION_CODES[sec_id], addr, size))
    for start, end in flash_windows:
        chunks.append(struct.pack(">II", start, end))
    body = b"".join(chunks)
    total_size = _VQBH_PREFIX_SIZE + len(body)
    zero_hdr = struct.pack(">4sHHI", _VQBH_MAGIC, _VQBH_VERSION_V2, total_size, 0)
    crc = zlib.crc32(zero_hdr + body) & 0xFFFFFFFF
    return struct.pack(">4sHHI", _VQBH_MAGIC, _VQBH_VERSION_V2, total_size, crc) + body


def _embed_jk08a_ms_lt_markers(buf: bytearray) -> None:
    struct.pack_into(">I", buf, _JK08A_SELECTOR_HOOK_ADDR, _JK08A_SELECTOR_HOOK_DIRECT)
    buf[_JK08A_MS_CFG_ADDR : _JK08A_MS_CFG_ADDR + 0x20] = b"\x00" * 0x20
    buf[_JK08A_MS_CFG_ADDR : _JK08A_MS_CFG_ADDR + 5] = b"MSCF\x02"
    buf[_JK08A_MS_CFG_ADDR + 5] = 0x03
    buf[_JK08A_MS_CFG_ADDR + 6] = 10
    struct.pack_into(">I", buf, _JK08A_MS_CFG_ADDR + 0x1C, 0xA55A5AA5)
    buf[_JK08A_SLOT2_FUEL_COMP_ADDR : _JK08A_SLOT2_FUEL_COMP_ADDR + 256] = bytes([132]) * 256

    buf[_JK08A_MS_PE_ADDR : _JK08A_MS_PE_ADDR + 0x10] = b"\x00" * 0x10
    buf[_JK08A_MS_PE_ADDR : _JK08A_MS_PE_ADDR + 5] = b"MSPE\x01"
    buf[_JK08A_MS_PE_ADDR + 5] = 0x01
    struct.pack_into(">H", buf, _JK08A_MS_PE_ADDR + 6, 25)
    struct.pack_into(">I", buf, _JK08A_MS_PE_ADDR + 0x0C, 0x5AA5A55A)

    buf[_JK08A_LT_CFG_ADDR : _JK08A_LT_CFG_ADDR + 0x80] = b"\x00" * 0x80
    buf[_JK08A_LT_CFG_ADDR : _JK08A_LT_CFG_ADDR + 4] = b"LTCF"
    struct.pack_into(">I", buf, _JK08A_LT_CFG_ADDR + 0x0C, _LTCF_FP)
    buf[_JK08A_LT_CFG_ADDR + 0x14 : _JK08A_LT_CFG_ADDR + 0x18] = b"LT01"


def _write_boot_sum16(buf: bytearray) -> None:
    total = 0
    for off in range(0, 0x5FFE, 2):
        total = (total + struct.unpack_from(">H", buf, off)[0]) & 0xFFFF
    struct.pack_into(">H", buf, 0x5FFE, total)


def _build_resolver_images_and_custom_pack(
    vq_plugin_dir: Path,
    tmp_path: Path,
) -> tuple[Path, dict[str, Path]]:
    """Build synthetic ROM fixtures and a derived NULZ_VQ_DATA_PACK matching their fingerprints."""
    src_data = vq_plugin_dir / _VQ_PLUGIN_ID / "data"
    custom_pack = tmp_path / "custom_vq_data_pack"
    shutil.copytree(src_data, custom_pack)

    rom_index_path = custom_pack / "rom-defs" / "index.json"
    rom_index: dict[str, Any] = json.loads(rom_index_path.read_text(encoding="utf-8"))
    layout_by_id = {str(e["code_layout_id"]): e for e in rom_index["code_layouts"]}

    # 1. known_stock: JK08A (SH7058 1 MiB) with repeated embedded ID 1JK08A00000.
    stock_buf = bytearray(build_vq_synthetic_rom("JK08A"))
    _stamp_repeated_rom_id(stock_buf, "JK08A")
    stock_buf[_JK08A_FUEL_COMP_ADDR : _JK08A_FUEL_COMP_ADDR + 256] = bytes([128]) * 256
    jk_stock = recalculate_vq_rom_checksums(stock_buf, "JK08A")

    # 2. calibration_variant: same code/low-ROM as jk_stock, unlisted ROM ID 9ZZ9Z in calibration.
    var_buf = bytearray(jk_stock)
    _stamp_repeated_rom_id(var_buf, "9ZZ9Z")
    var_buf[_JK08A_FUEL_COMP_ADDR] = 136
    jk_variant = recalculate_vq_rom_checksums(var_buf, "JK08A")

    # 3. patched (legacy VQ magic): altered code region + MSCF/MSPE/LTCF overlay markers.
    legacy_buf = bytearray(jk_stock)
    legacy_buf[0x040000] ^= 0x5A
    _embed_jk08a_ms_lt_markers(legacy_buf)
    jk_patched_legacy = recalculate_vq_rom_checksums(legacy_buf, "JK08A")

    # 4. patched (VQBH): unlisted embedded ROM ID 9ZZ9Z + mutated prefix byte [0x7500] (<0x8200,
    #    >=0x7000 so low_rom_fingerprint_sha256 stays intact) + signed VQBH header pointing to
    #    JK08A. pack.match_image() returns None so live Studio resolution proves VqRomImageResolver.
    vqbh_buf = bytearray(jk_patched_legacy)
    _stamp_repeated_rom_id(vqbh_buf, "9ZZ9Z")
    vqbh_buf[0x7500] ^= 0x5A
    # map_switching (0x01) | live_tuning (0x10) | mspe (0x20) = 0x31
    vqbh_hdr = _encode_vqbh(
        "7mfk",
        "sh7058_7mfkavn86",
        base_xmlid="JK08A",
        features_mask=0x31,
        features=("map_switching", "live_tuning"),
    )
    vqbh_buf[_VQBH_TEST_ANCHOR : _VQBH_TEST_ANCHOR + len(vqbh_hdr)] = vqbh_hdr
    jk_patched_vqbh = recalculate_vq_rom_checksums(vqbh_buf, "JK08A")

    # 4B. patched (VQBH v2 with relocated sections, NO legacy MSCF/MSPE/LTCF at canonical addrs):
    #     proves VqRomImageResolver + VqRomDefinitionOverlayProvider materialize relocated tables
    #     end-to-end inside live Studio + MCP (including --studio-bin).
    reloc_buf = bytearray(jk_stock)
    _stamp_repeated_rom_id(reloc_buf, "9ZZ9Z")
    reloc_buf[0x7500] ^= 0x3C
    reloc_buf[_JK08A_SLOT2_FUEL_COMP_ADDR : _JK08A_SLOT2_FUEL_COMP_ADDR + 256] = bytes([0xAA]) * 256
    reloc_buf[_JK08A_RELOC_SLOT2_FUEL_COMP_ADDR : _JK08A_RELOC_SLOT2_FUEL_COMP_ADDR + 256] = (
        bytes([132]) * 256
    )
    vqbh_v2_hdr = _encode_vqbh_v2(
        "7mfk",
        "sh7058_7mfkavn86",
        base_xmlid="JK08A",
        features_mask=0x31,
        sections=(
            ("MS_SLOTS", _JK08A_RELOC_MS_SLOTS_BASE, 4392),
            ("MS_SLOTS_ALT", 0x0E6000, 320),
            ("MS_CFG", 0x0E7000, 32),
            ("MS_PE", 0x0E7200, 16),
            ("LT_CFG", 0x0E7400, 128),
        ),
        lt_pool_ram_base=0xFFFF6600,
        lt_pool_size=2560,
        base_can_id=0x6E0,
        flash_windows=((0x0E4000, 0x0E8000),),
    )
    reloc_buf[_VQBH_TEST_ANCHOR : _VQBH_TEST_ANCHOR + len(vqbh_v2_hdr)] = vqbh_v2_hdr
    jk_patched_vqbh_v2_reloc = recalculate_vq_rom_checksums(reloc_buf, "JK08A")

    # 5. superseded: 1A35C -> 1A45B (SH7059 1.5 MiB) with real bootloader + key32 + boot_sum16.
    sup_buf = bytearray(build_vq_synthetic_rom("1ME3B", key32=_SUPERSEDED_1A35C_KEY32))
    for off in range(0x5FDE):
        sup_buf[off] = (off * 37 + 17) & 0xFF
    struct.pack_into(">I", sup_buf, 0x5FE0, _SUPERSEDED_1A35C_KEY32)
    _write_boot_sum16(sup_buf)
    sup_buf[0x8000], sup_buf[0x8080] = 0xF0, 0xF0
    _stamp_repeated_rom_id(sup_buf, "1A35C")
    sup_buf[0x030000] ^= 0x3C
    superseded_1a35c = bytes(sup_buf)
    sup_bl_sha = hashlib.sha256(superseded_1a35c[:_SH7059_BL_HASH_END]).hexdigest()

    # 6. Fail-closed .dat-style image: 1A35C with blanked 0xFF prefix (no real bootloader).
    dat_buf = bytearray(superseded_1a35c)
    dat_buf[:0x8200] = b"\xff" * 0x8200
    dat_1a35c = bytes(dat_buf)

    # 7. Fail-closed unqualified 6GG0C / 1UX0E images (both 1UX0A marker and qualified=False).
    gg_1ux0a_buf = bytearray(superseded_1a35c)
    _stamp_repeated_rom_id(gg_1ux0a_buf, "6GG0C")
    gg_1ux0a_buf[0x6F00:0x6F05] = b"1UX0A"
    gg_1ux0a = bytes(gg_1ux0a_buf)

    gg_fp_buf = bytearray(superseded_1a35c)
    _stamp_repeated_rom_id(gg_fp_buf, "6GG0C")
    gg_fp_buf[0x030000] ^= 0xA5
    gg_fp_buf[0x6F00:0x6F05] = b"ZZZZZ"
    gg_fp = bytes(gg_fp_buf)

    # 8. SH7059 1ME3B with mutated vector_sum16 tail [0x7100] (retained) and intact boot_sum16.
    me3b_pf_buf = bytearray(build_vq_synthetic_rom("1ME3B"))
    me3b_pf_buf[0x7100] ^= 0x33
    me3b_prefix_free = bytes(me3b_pf_buf)

    # Patch custom index.json fingerprints for 7mfk and 6gg0c (preserving 6gg0c qualified=False).
    mfk_entry = layout_by_id["7mfk"]
    mfk_code_fp, mfk_low_fp = _compute_masked_fingerprints(jk_stock, mfk_entry["masked_ranges"])
    mfk_entry["code_fingerprint_sha256"] = mfk_code_fp
    mfk_entry["low_rom_fingerprint_sha256"] = mfk_low_fp
    mfk_entry["header_anchor_addr"] = _VQBH_TEST_ANCHOR

    gg_entry = layout_by_id["6gg0c"]
    assert gg_entry["qualified"] is False
    gg_code_fp, gg_low_fp = _compute_masked_fingerprints(gg_fp, gg_entry["masked_ranges"])
    gg_entry["code_fingerprint_sha256"] = gg_code_fp
    gg_entry["low_rom_fingerprint_sha256"] = gg_low_fp
    rom_index_path.write_text(json.dumps(rom_index, indent=2), encoding="utf-8")

    # Patch custom supersessions.romdef.json allowed_bootloader_sha256 for 1A35C.
    sup_path = custom_pack / "rom-defs" / "supersessions.romdef.json"
    sup_doc: dict[str, Any] = json.loads(sup_path.read_text(encoding="utf-8"))
    sup_doc["supersessions"]["1A35C"]["allowed_bootloader_sha256"] = [sup_bl_sha]
    sup_path.write_text(json.dumps(sup_doc, indent=2), encoding="utf-8")

    img_dir = tmp_path / "resolver_images"
    img_dir.mkdir(parents=True, exist_ok=True)
    raw_map: dict[str, bytes] = {
        "known_stock": jk_stock,
        "calibration_variant": jk_variant,
        "patched_legacy": jk_patched_legacy,
        "patched_vqbh": jk_patched_vqbh,
        "patched_vqbh_v2_reloc": jk_patched_vqbh_v2_reloc,
        "superseded": superseded_1a35c,
        "dat_no_bootloader": dat_1a35c,
        "unqualified_6gg0c_1ux0a": gg_1ux0a,
        "unqualified_6gg0c_fp": gg_fp,
        "me3b_prefix_free": me3b_prefix_free,
    }
    paths: dict[str, Path] = {}
    for name, payload in raw_map.items():
        path = img_dir / f"{name}.bin"
        path.write_bytes(payload)
        paths[name] = path
    return custom_pack, paths


_PACKAGING_CONTRACT_PROBE = r"""
import json
import sys
from pathlib import Path

from nulz_studio_sdk import verify_plugin_contract

zip_path = Path(sys.argv[1])
report_16 = verify_plugin_contract(zip_path, api_version="1.6")
report_15 = verify_plugin_contract(zip_path, api_version="1.5")
pyside_after_contract = any(k == "PySide6" or k.startswith("PySide6.") for k in sys.modules)

print(
    "__NULZ_VQ_RESOLVER_JSON__:"
    + json.dumps(
        {
            "v16_passed": bool(report_16.passed),
            "v16_plugin_id": str(report_16.plugin_id),
            "v16_errors": [f"{e.code}:{e.message}" for e in report_16.errors],
            "v16_warnings": [f"{w.code}:{w.message}" for w in report_16.warnings],
            "v16_rom_image_resolver": list(
                report_16.owned_capabilities.get("rom_image_resolver", ())
            ),
            "v16_rom_overlay_provider": list(
                report_16.owned_capabilities.get("rom_overlay_provider", ())
            ),
            "v16_rom_builder": list(report_16.owned_capabilities.get("rom_builder", ())),
            "v15_passed": bool(report_15.passed),
            "v15_error_codes": [str(e.code) for e in report_15.errors],
            "pyside_after_contract": pyside_after_contract,
        }
    )
)
"""


_STDLIB_ROM_BUILDER_IMPORT_PROBE = r"""
import importlib
import json
import sys

extract_dir = sys.argv[1]
sys.path.insert(0, extract_dir)

mod_pkg = importlib.import_module("vq_rom_builder")
mod_types = importlib.import_module("vq_rom_builder._builder_types")
mod_alloc = importlib.import_module("vq_rom_builder.allocator")
mod_builder = importlib.import_module("vq_rom_builder.builder")
mod_err = importlib.import_module("vq_rom_builder.errors")
mod_fg = importlib.import_module("vq_rom_builder.feature_graph")
mod_rel = importlib.import_module("vq_rom_builder.relocator")
mod_id = importlib.import_module("vq_rom_builder.identify")
mod_parse = importlib.import_module("vq_rom_builder._identify_parse")
mod_mb = importlib.import_module("vq_rom_builder.mailbox")
mod_pp = importlib.import_module("vq_rom_builder.patch_pack")
mod_pp_val = importlib.import_module("vq_rom_builder._patch_pack_validate")
mod_vqbh = importlib.import_module("vq_rom_builder.vqbh")
mod_hf_probe = importlib.import_module("hitachi_flasher.vqbh_probe")

allowed_roots = sys.stdlib_module_names | set(sys.builtin_module_names) | {
    "vq_rom_builder",
    "hitachi_flasher",
    "__main__",
}
non_stdlib_roots = sorted(
    {name.split(".", 1)[0] for name in sys.modules} - allowed_roots
)

print(
    "__NULZ_VQ_RESOLVER_JSON__:"
    + json.dumps(
        {
            "non_stdlib_roots": non_stdlib_roots,
            "imported_symbols": {
                "pkg_all_count": len(getattr(mod_pkg, "__all__", ())),
                "build_plan_type": isinstance(getattr(mod_types, "BuildPlan", None), type),
                "address_interval_type": isinstance(
                    getattr(mod_alloc, "AddressInterval", None), type
                ),
                "min_patch_flash_addr": getattr(mod_alloc, "MIN_PATCH_FLASH_ADDR", None) == 0x8200,
                "plan_build": callable(getattr(mod_builder, "plan_build", None)),
                "build_rom": callable(getattr(mod_builder, "build_rom", None)),
                "resolve_feature_subset": callable(
                    getattr(mod_fg, "resolve_feature_subset", None)
                ),
                "identify_error": isinstance(getattr(mod_err, "IdentifyError", None), type),
                "relocate_template": callable(getattr(mod_rel, "relocate_template", None)),
                "classify_rom_image": callable(getattr(mod_id, "classify_rom_image", None)),
                "encode_vq_build_header": callable(
                    getattr(mod_id, "encode_vq_build_header", None)
                ),
                "catalog_from_dicts": callable(getattr(mod_parse, "catalog_from_dicts", None)),
                "allocate_mailboxes": callable(getattr(mod_mb, "allocate_mailboxes", None)),
                "scan_mailbox_table": callable(getattr(mod_mb, "scan_mailbox_table", None)),
                "loads_patch_pack": callable(getattr(mod_pp, "loads_patch_pack", None)),
                "loads_patch_pack_index": callable(getattr(mod_pp, "loads_patch_pack_index", None)),
                "loads_patch_pack_shard": callable(getattr(mod_pp, "loads_patch_pack_shard", None)),
                "validate_patch_pack_shard_doc": callable(
                    getattr(mod_pp, "validate_patch_pack_shard_doc", None)
                ),
                "canonical_json_sha256": callable(
                    getattr(mod_pp_val, "canonical_json_sha256", None)
                ),
                "extract_overlay_index_for_identify": callable(
                    getattr(mod_pp, "extract_overlay_index_for_identify", None)
                ),
                "encode_vqbh": callable(getattr(mod_vqbh, "encode_vqbh", None)),
                "parse_vqbh": callable(getattr(mod_vqbh, "parse_vqbh", None)),
                "rollback_vqbh_image": callable(getattr(mod_vqbh, "rollback_vqbh_image", None)),
                "cal_region_patch_windows": callable(
                    getattr(mod_hf_probe, "cal_region_patch_windows", None)
                ),
                "find_vqbh_in_image": callable(getattr(mod_hf_probe, "find_vqbh_in_image", None)),
            },
        }
    )
)
"""


_RESOLVER_DIRECT_PROBE = r"""
import importlib
import json
import os
import sys
from pathlib import Path

from nulz.plugins.builtins import create_plugin_host
from nulz.plugins.host_discovery import load_dir_plugin
from nulz.rom.defs import load_definition_pack
from nulz.rom.overlays import materialize_rom_overlay, resolve_rom_image

vq_dir = Path(sys.argv[1])
images_manifest = json.loads(Path(sys.argv[2]).read_text(encoding="utf-8"))
custom_pack_dir = sys.argv[3]

if custom_pack_dir:
    os.environ["NULZ_VQ_DATA_PACK"] = custom_pack_dir
else:
    os.environ.pop("NULZ_VQ_DATA_PACK", None)

host = create_plugin_host(
    include_dbc=False,
    include_flashers=False,
    include_subaru=False,
    include_entry_points=False,
)
rec = load_dir_plugin(host, vq_dir, disabled=frozenset())
assert rec.state == "loaded", f"nulz.vq failed: {rec.state} {rec.error}"

resolver = host.rom_image_resolvers.get("nulz.vq.rom_resolver")
assert resolver is not None, "nulz.vq.rom_resolver not registered"
pack = load_definition_pack(host.bundled_rom_definition_paths()[0])

resolver_mod = importlib.import_module(type(resolver).__module__)
ident_mod = resolver_mod._import_rom_identify()
catalog = resolver._ensure_catalog()
assert catalog is not None, "VqRomImageResolver catalog failed to load"

out: dict[str, object] = {
    "plugin_version": str(rec.manifest.version),
    "api_version": str(rec.manifest.api_version),
    "resolver_ids": [getattr(p, "resolver_id", "") for p in host.rom_image_resolvers.providers()],
    "cases": {},
}

for name, img_path_str in images_manifest.items():
    if name == "me3b_prefix_free":
        continue
    raw = Path(img_path_str).read_bytes()
    pack_match = pack.match_image(raw)
    raw_cls = ident_mod.classify_rom_image(raw, catalog)
    direct = resolver.resolve_image(raw, pack=pack)
    warns: list[str] = []
    base, resolved = resolve_rom_image(
        raw,
        pack,
        resolver_registry=host.rom_image_resolvers,
        overlay_registry=host.rom_overlay_providers,
        warnings=warns,
    )
    mat_features: list[str] = []
    if base is not None:
        mat = materialize_rom_overlay(base, resolved)
        mat_features = [f.id for f in mat.detected_features]
    out["cases"][name] = {
        "pack_match_is_none": pack_match is None,
        "direct_is_none": direct is None,
        "direct_reject_reason": getattr(raw_cls, "reject_reason", None),
        "direct_match_kind": direct.match_kind if direct is not None else None,
        "direct_base_xmlid": direct.base_xmlid if direct is not None else None,
        "direct_code_layout_id": direct.code_layout_id if direct is not None else None,
        "direct_checksum_layout_id": direct.checksum_layout_id if direct is not None else None,
        "direct_details": dict(direct.details) if direct is not None else None,
        "direct_warnings": list(direct.warnings) if direct is not None else [],
        "direct_has_overlay": (direct.overlay is not None) if direct is not None else False,
        "studio_base_xmlid": base.rom_id.xmlid if base is not None else None,
        "studio_match_kind": resolved.match_kind if resolved is not None else None,
        "studio_code_layout_id": resolved.code_layout_id if resolved is not None else None,
        "studio_checksum_layout_id": resolved.checksum_layout_id if resolved is not None else None,
        "studio_features": mat_features,
        "studio_warnings": warns,
    }

# Also test truncated image directly against resolver (must fail closed to None).
trunc = Path(images_manifest["known_stock"]).read_bytes()[:-16]
out["truncated_is_none"] = resolver.resolve_image(trunc, pack=pack) is None

print("__NULZ_VQ_RESOLVER_JSON__:" + json.dumps(out))
"""


_CHECKSUM_PREFIX_FREE_PROBE = r"""
import json
import sys
from pathlib import Path
from types import SimpleNamespace

from nulz_studio_sdk import ChecksumError

from nulz.plugins.builtins import create_plugin_host
from nulz.plugins.host_discovery import load_dir_plugin
from nulz.rom.defs import load_definition_pack

vq_dir = Path(sys.argv[1])
jk_path = Path(sys.argv[2])
me3b_path = Path(sys.argv[3])

host = create_plugin_host(
    include_dbc=False,
    include_flashers=False,
    include_subaru=False,
    include_entry_points=False,
)
rec = load_dir_plugin(host, vq_dir, disabled=frozenset())
assert rec.state == "loaded", f"nulz.vq failed: {rec.state} {rec.error}"

prov = next((p for p in host.checksums.providers() if p.provider_id == "hitachi-sh705x"), None)
assert prov is not None, "hitachi-sh705x provider not registered"
pack = load_definition_pack(host.bundled_rom_definition_paths()[0])

jk_raw = jk_path.read_bytes()
me3b_raw = me3b_path.read_bytes()
jk_def = pack.match_image(jk_raw)
me3b_def = pack.match_image(me3b_raw)
assert jk_def is not None and me3b_def is not None

# 1. SH7058 (JK08A): prefix-free default on bundled definition + pinned differing stock prefix.
jk_edited = bytearray(jk_raw)
jk_edited[0x0100] ^= 0x55
jk_edited[0x0A29A] ^= 0x11
jk_verify_before = prov.verify(jk_edited, jk_def)
jk_recalc = prov.recalculate(jk_edited, jk_def)
jk_verify_after = prov.verify(jk_recalc, jk_def)
jk_prefix_preserved = jk_recalc[:0x8200] == bytes(jk_edited[:0x8200])

pinned_layout = SimpleNamespace(
    key=jk_def.checksum_layout.key,
    rom_size=jk_def.checksum_layout.rom_size,
    sum16_domains=jk_def.checksum_layout.sum16_domains,
    runtime32_domains=jk_def.checksum_layout.runtime32_domains,
    recalculation_order=jk_def.checksum_layout.recalculation_order,
    build_stock_prefix=SimpleNamespace(end=0x8200, sha256="0" * 64, retained_sum16=None),
)
pinned_def = SimpleNamespace(
    rom_id=jk_def.rom_id,
    checksum_layout=pinned_layout,
    xml_checksums=(),
)
pinned_default_verify_valid = prov.verify(jk_recalc, pinned_def).valid
pinned_default_recalc = prov.recalculate(jk_edited, pinned_def)
pinned_default_recalc_valid = (
    pinned_default_recalc[:0x8200] == bytes(jk_edited[:0x8200])
    and prov.verify(pinned_default_recalc, pinned_def).valid
)

strict_verify_error = ""
try:
    prov.verify(jk_recalc, pinned_def, strict_stock_prefix=True)
except ChecksumError as exc:
    strict_verify_error = str(exc)

strict_recalc_error = ""
try:
    prov.recalculate(jk_edited, pinned_def, strict_stock_prefix=True)
except ChecksumError as exc:
    strict_recalc_error = str(exc)

# 2. SH7059 (1ME3B): retained vector_sum16 below 0x7000 + strict boot_sum16 enforcement.
me_edited = bytearray(me3b_raw)
me_edited[0x7100] ^= 0x33  # inside vector_sum16 [0x6000..0x8200), outside boot_sum16 [0..0x5FFE)
me_edited[0x09000] ^= 0x22
me_recalc = prov.recalculate(me_edited, me3b_def)
me_verify_after = prov.verify(me_recalc, me3b_def)
me_domains = {d.key: d for d in me_verify_after.domains}
me_prefix_preserved = me_recalc[:0x8200] == bytes(me_edited[:0x8200])

me_bad_boot = bytearray(me_recalc)
me_bad_boot[0x5FFE] ^= 0x01
me_bad_boot_rep = prov.verify(me_bad_boot, me3b_def)
me_bad_boot_recalc_error = ""
try:
    prov.recalculate(me_bad_boot, me3b_def)
except ChecksumError as exc:
    me_bad_boot_recalc_error = str(exc)

print(
    "__NULZ_VQ_RESOLVER_JSON__:"
    + json.dumps(
        {
            "jk_bundled_stock_prefix_is_none": jk_def.checksum_layout.build_stock_prefix is None,
            "jk_verify_before_valid": jk_verify_before.valid,
            "jk_verify_after_valid": jk_verify_after.valid,
            "jk_prefix_preserved": jk_prefix_preserved,
            "pinned_default_verify_valid": pinned_default_verify_valid,
            "pinned_default_recalc_valid": pinned_default_recalc_valid,
            "strict_verify_error": strict_verify_error,
            "strict_recalc_error": strict_recalc_error,
            "me_verify_after_valid": me_verify_after.valid,
            "me_prefix_preserved": me_prefix_preserved,
            "me_vector_sum16_retained": bool(me_domains["vector_sum16"].retained),
            "me_vector_sum16_differs": (
                me_domains["vector_sum16"].stored != me_domains["vector_sum16"].calculated
            ),
            "me_boot_sum16_retained": bool(me_domains["boot_sum16"].retained),
            "me_boot_sum16_valid": (
                me_domains["boot_sum16"].stored == me_domains["boot_sum16"].calculated
            ),
            "me_bad_boot_valid": me_bad_boot_rep.valid,
            "me_bad_boot_mismatches": [d.key for d in me_bad_boot_rep.mismatches],
            "me_bad_boot_recalc_error": me_bad_boot_recalc_error,
        }
    )
)
"""


def _run_isolated_stdlib_import_probe(extract_dir: Path) -> dict[str, Any]:
    """Run ``python -I -S`` so ``vq_rom_builder`` imports without site-packages or host paths."""
    proc = subprocess.run(
        [sys.executable, "-I", "-S", "-c", _STDLIB_ROM_BUILDER_IMPORT_PROBE, str(extract_dir)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30.0,
        check=False,
    )
    assert proc.returncode == 0, (
        f"isolated stdlib import probe failed (rc={proc.returncode}):\n"
        f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    )
    for line in reversed(proc.stdout.splitlines()):
        if line.startswith(_PROBE_MARKER):
            payload = json.loads(line[len(_PROBE_MARKER) :])
            assert isinstance(payload, dict)
            return payload
    raise AssertionError(
        f"isolated stdlib import probe did not emit {_PROBE_MARKER}\nSTDOUT:\n{proc.stdout}"
    )


def test_vq_plugin_zip_packaging_rom_builder_and_sdk_contract(
    vq_plugin_package: ResolvedPluginPackage,
    studio_dir: Path,
    studio_python: Path,
    studio_bin: Path | None,
    tmp_path: Path,
) -> None:
    """Verify nulz-plugin-vq v1.17.0+ ZIP contents, vq_rom_builder/vqbh_probe imports, and SDK."""
    zip_path = vq_plugin_package.zip_path
    with zipfile.ZipFile(zip_path, "r") as zf:
        names = set(zf.namelist())
        missing_rb = sorted(_EXPECTED_ROM_BUILDER_FILES - names)
        assert not missing_rb, f"Missing bundled vq_rom_builder modules in {zip_path}: {missing_rb}"
        missing_hf = sorted(_EXPECTED_FLASHER_EXTRA_FILES - names)
        assert not missing_hf, (
            f"Missing bundled hitachi_flasher modules in {zip_path}: {missing_hf}"
        )
        assert "data_pack_patch.py" in names
        assert "data_pack_sharded.py" in names
        for mod in (
            "protocols_chassis_dids.py",
            "protocols_chassis_can.py",
            "protocols_chassis_can_services.py",
            "protocols_chassis_kline.py",
            "protocols_chassis_kline_services.py",
            "protocols_body_dids.py",
            "service_actions_chassis_catalog.py",
            "service_actions_chassis.py",
            "service_actions_body_catalog.py",
            "service_actions_body.py",
            "service_actions_bcm_ipdm_catalog.py",
            "service_actions_bcm_ipdm.py",
        ):
            assert mod in names, f"Missing bundled module {mod!r} in {zip_path}"
        assert "data/patch-pack.json" not in names
        assert "data/patch-pack/index.json" in names
        assert not any(name.startswith("data/patch-overlays/") for name in names)

        forbidden_hits = sorted(
            name for name in names if Path(name).name in _FORBIDDEN_BUILD_TIME_FILES
        )
        assert not forbidden_hits, f"Build-time modules leaked into plugin ZIP: {forbidden_hits}"

        plugin_meta = tomllib.loads(zf.read("plugin.toml").decode("utf-8"))["plugin"]
        assert plugin_meta["id"] == _VQ_PLUGIN_ID
        assert plugin_meta["api_version"] == "1.6"
        assert_vq_version_at_least(plugin_meta["version"], (1, 25, 0))
        assert {"rom_image_resolver", "rom_builder"} <= set(plugin_meta["capabilities"])

        pack_meta = tomllib.loads(zf.read("data/pack.toml").decode("utf-8"))["pack"]
        assert pack_meta["version"] == plugin_meta["version"]
        assert pack_meta["patch_pack"] == "patch-pack"
        assert pack_meta["assets"]["patch_pack"] == "patch-pack"
        assert "patch_overlays" not in pack_meta

        # Exactly one sharded-v1 index.json in ZIP (data/rom-defs/index.json).
        sharded_v1_indices = [
            n
            for n in sorted(names)
            if n.endswith("/index.json")
            and json.loads(zf.read(n).decode("utf-8")).get("pack_format") == "sharded-v1"
        ]
        assert sharded_v1_indices == ["data/rom-defs/index.json"]

        rom_index = json.loads(zf.read("data/rom-defs/index.json").decode("utf-8"))
        assert rom_index["pack_format"] == "sharded-v1"
        assert rom_index["supersessions_file"] == "supersessions.romdef.json"
        code_layouts = rom_index["code_layouts"]
        assert len(code_layouts) >= 34
        assert len({e["code_fingerprint_sha256"] for e in code_layouts}) == len(code_layouts)
        for entry in code_layouts:
            anchor = entry.get("header_anchor_addr")
            flash_size = int(entry["flash_size"])
            assert (
                isinstance(anchor, int)
                and not isinstance(anchor, bool)
                and anchor >= _CODE_REGION_START
                and anchor + _VQBH_SLOT_SIZE <= flash_size
            ), (
                f"Invalid header_anchor_addr on code_layout "
                f"{entry.get('code_layout_id')!r}: {anchor!r}"
            )
        anchor_by_layout = {
            str(e["code_layout_id"]): int(e["header_anchor_addr"]) for e in code_layouts
        }
        assert anchor_by_layout["7mfk"] == 0x0E1A00
        assert anchor_by_layout["jk78c"] == 0x0FF400
        assert anchor_by_layout["1me3b"] == 0x17FE00
        qualified_count = sum(1 for e in code_layouts if e.get("qualified") is True)
        assert qualified_count >= 33
        gg0c = next(e for e in code_layouts if e["code_layout_id"] == "6gg0c")
        assert gg0c["qualified"] is False
        assert gg0c["excluded_reason"] == "unqualified_1ux0e_image"

        patch_pack = json.loads(zf.read("data/patch-pack/index.json").decode("utf-8"))
        assert patch_pack["pack_format"] == "patch-pack-sharded-v1"
        pp_layouts = patch_pack["layouts"]
        assert len(pp_layouts) >= 33
        pp_zip_jsons = {
            n.removeprefix("data/patch-pack/")
            for n in names
            if n.startswith("data/patch-pack/") and n.endswith(".json")
        }
        assert pp_zip_jsons == {"index.json", *(f"{lid}.json" for lid in pp_layouts)}
        for lid, lay in pp_layouts.items():
            shard_zip_path = f"data/patch-pack/{lid}.json"
            assert shard_zip_path in names, f"Missing patch-pack shard {shard_zip_path}"
            shard_doc = json.loads(zf.read(shard_zip_path).decode("utf-8"))
            canon = json.dumps(shard_doc, separators=(",", ":"), sort_keys=True, ensure_ascii=True)
            assert lay["shard_sha256"] == hashlib.sha256(canon.encode("utf-8")).hexdigest()
            assert shard_doc["pack_format"] == "patch-pack-shard-v1"
            assert shard_doc["layout_id"] == lid
            cs_map = lay.get("checksum_layout_by_rom")
            assert isinstance(cs_map, dict) and cs_map, (
                f"Missing checksum_layout_by_rom on patch-pack layout {lid!r}"
            )
            assert set(cs_map) == set(lay["roms"])
            assert all(isinstance(v, str) and bool(v) for v in cs_map.values())
            pp_anchor = lay.get("header_anchor_addr")
            assert (
                isinstance(pp_anchor, int)
                and not isinstance(pp_anchor, bool)
                and pp_anchor >= _CODE_REGION_START
                and pp_anchor + _VQBH_SLOT_SIZE <= int(lay["flash_size"])
            ), f"Invalid header_anchor_addr on patch-pack layout {lid!r}: {pp_anchor!r}"
            assert pp_anchor == anchor_by_layout[str(lid)]
        can_shared = [
            t["id"]
            for t in patch_pack["overlay_descriptors"]["shared_tables"]
            if t.get("section_id") == "CAN_CFG"
        ]
        assert {"patch:can_telemetry:enabled", "patch:can_telemetry:tick_divisor"} <= set(
            can_shared
        )

    if studio_bin is None:
        contract_probe = _run_studio_python_json(
            studio_dir,
            studio_python,
            _PACKAGING_CONTRACT_PROBE,
            [str(zip_path)],
            timeout=90.0,
        )
        assert contract_probe["v16_passed"] is True, (
            f"verify_plugin_contract(1.6) failed: {contract_probe!r}"
        )
        assert contract_probe["v16_plugin_id"] == _VQ_PLUGIN_ID
        assert contract_probe["v16_errors"] == []
        assert contract_probe["v16_warnings"] == []
        assert contract_probe["v16_rom_image_resolver"] == [_VQ_ROM_RESOLVER_ID]
        assert contract_probe["v16_rom_overlay_provider"] == [_VQ_OVERLAY_PROVIDER_ID]
        assert contract_probe["v16_rom_builder"] == ["nulz.vq.rom_builder"]
        assert contract_probe["v15_passed"] is False
        assert "api_incompatible" in contract_probe["v15_error_codes"]
        assert contract_probe["pyside_after_contract"] is False

    # Always verify stdlib-only isolated import of vq_rom_builder + hitachi_flasher.vqbh_probe.
    extract_dir = tmp_path / "isolated_rom_builder"
    _safe_extract_zip_packages(zip_path, extract_dir)
    import_probe = _run_isolated_stdlib_import_probe(extract_dir)
    assert import_probe["non_stdlib_roots"] == [], (
        f"Non-stdlib dependencies imported by vq_rom_builder/vqbh_probe: "
        f"{import_probe['non_stdlib_roots']!r}"
    )
    symbols = import_probe["imported_symbols"]
    assert symbols["pkg_all_count"] > 0
    for key in (
        "build_plan_type",
        "address_interval_type",
        "min_patch_flash_addr",
        "plan_build",
        "build_rom",
        "resolve_feature_subset",
        "identify_error",
        "relocate_template",
        "classify_rom_image",
        "encode_vq_build_header",
        "catalog_from_dicts",
        "allocate_mailboxes",
        "scan_mailbox_table",
        "loads_patch_pack",
        "loads_patch_pack_index",
        "loads_patch_pack_shard",
        "validate_patch_pack_shard_doc",
        "canonical_json_sha256",
        "extract_overlay_index_for_identify",
        "encode_vqbh",
        "parse_vqbh",
        "rollback_vqbh_image",
        "cal_region_patch_windows",
        "find_vqbh_in_image",
    ):
        assert symbols[key] is True, f"Missing expected bundled symbol {key}: {symbols!r}"


def _assert_rom_info_dialog(
    session: StudioSession,
    *,
    expected_match_kind: str,
    expected_layouts: str,
    expect_warn_role: bool = False,
    expected_warning_substr: str = "",
    expected_features: tuple[str, ...] = (),
) -> None:
    client = session.client
    client.trigger_action(ui_id="menu.rom.info", async_dispatch=True)
    client.wait_for_modal(ui_id="dialog.rom_info")
    try:
        kind_info = client.get_widget_info({"ui_id": "dialog.rom_info.match_kind"})
        assert kind_info["text"] == expected_match_kind
        if expect_warn_role:
            assert (kind_info.get("properties") or {}).get("role") == "warn", kind_info
        assert client.get_widget_info({"ui_id": "dialog.rom_info.layouts"})["text"] == (
            expected_layouts
        )
        if expected_features:
            feats_txt = str(
                client.get_widget_info({"ui_id": "dialog.rom_info.detected_features"})["text"]
            )
            for label in expected_features:
                assert label in feats_txt, feats_txt
        if expected_warning_substr:
            warn_lbl = client.get_widget_info(
                {
                    "class_name": "QLabel",
                    "text_contains": expected_warning_substr,
                    "within": {"ui_id": "dialog.rom_info"},
                }
            )
            assert expected_warning_substr in str(warn_lbl.get("text") or "")
    finally:
        client.dialog_action("accept")
        client.wait_for_no_modal()


def _assert_direct_resolver_probes(
    studio_dir: Path,
    studio_python: Path,
    vq_root: Path,
    manifest_json: Path,
    custom_pack: Path,
) -> None:
    """Verify VqRomImageResolver directly on both unmodified bundled and custom data packs."""
    # 1. Real unmodified bundled data pack fails closed to None for every synthetic/.dat/6GG0C case.
    bundled_probe = _run_studio_python_json(
        studio_dir,
        studio_python,
        _RESOLVER_DIRECT_PROBE,
        [str(vq_root), str(manifest_json), ""],
        timeout=90.0,
    )
    assert _VQ_ROM_RESOLVER_ID in bundled_probe["resolver_ids"]
    assert bundled_probe["truncated_is_none"] is True
    for fail_case in (
        "known_stock",
        "calibration_variant",
        "patched_legacy",
        "patched_vqbh",
        "superseded",
        "dat_no_bootloader",
        "unqualified_6gg0c_1ux0a",
        "unqualified_6gg0c_fp",
    ):
        assert bundled_probe["cases"][fail_case]["direct_is_none"] is True, (
            f"Expected bundled resolver fail-closed None for {fail_case}: "
            f"{bundled_probe['cases'][fail_case]!r}"
        )

    # 2. Custom pack aligned to synthetic fingerprints exercises every RomMatchKind branch.
    custom_probe = _run_studio_python_json(
        studio_dir,
        studio_python,
        _RESOLVER_DIRECT_PROBE,
        [str(vq_root), str(manifest_json), str(custom_pack)],
        timeout=90.0,
    )
    assert custom_probe["truncated_is_none"] is True
    cases = custom_probe["cases"]

    c_stock = cases["known_stock"]
    assert c_stock["direct_match_kind"] == "known_stock"
    assert c_stock["direct_base_xmlid"] == "JK08A"
    assert c_stock["direct_code_layout_id"] == "7mfk"
    assert c_stock["direct_checksum_layout_id"] == "sh7058_7mfkavn86"
    assert c_stock["direct_has_overlay"] is False

    c_var = cases["calibration_variant"]
    assert c_var["pack_match_is_none"] is True
    assert c_var["direct_match_kind"] == "calibration_variant"
    assert c_var["direct_base_xmlid"] == "JK08A"
    assert c_var["direct_code_layout_id"] == "7mfk"
    assert c_var["direct_details"]["embedded_rom_id"] == "9ZZ9Z"
    assert c_var["studio_base_xmlid"] == "JK08A"
    assert c_var["studio_match_kind"] == "calibration_variant"

    c_leg = cases["patched_legacy"]
    assert c_leg["direct_match_kind"] == "patched"
    assert c_leg["direct_base_xmlid"] == "JK08A"
    assert c_leg["direct_has_overlay"] is True
    assert c_leg["direct_details"]["patch_format"] == "legacy_vq_magic"
    assert {"map_switching", "live_tuning"} <= set(c_leg["studio_features"])

    c_vqbh = cases["patched_vqbh"]
    assert c_vqbh["pack_match_is_none"] is True
    assert c_vqbh["direct_match_kind"] == "patched"
    assert c_vqbh["direct_base_xmlid"] == "JK08A"
    assert c_vqbh["direct_has_overlay"] is True
    assert c_vqbh["direct_details"]["patch_format"] == "vq_build_header"
    assert c_vqbh["direct_details"]["anchor_addr"] == _VQBH_TEST_ANCHOR
    assert c_vqbh["direct_details"]["embedded_rom_id"] == "9ZZ9Z"
    assert {"map_switching", "live_tuning"} <= set(c_vqbh["studio_features"])

    c_sup = cases["superseded"]
    assert c_sup["pack_match_is_none"] is True
    assert c_sup["direct_match_kind"] == "superseded"
    assert c_sup["direct_base_xmlid"] == "1A45B"
    assert c_sup["direct_code_layout_id"] == "1pn5a"
    assert c_sup["direct_checksum_layout_id"] == "sh7059_1pn5a"
    assert c_sup["direct_details"]["requires_full_write"] is True
    assert c_sup["direct_details"]["required_write_mode"] == "full"
    assert c_sup["direct_details"]["flash_command"] == "34 82"
    assert any("34 82" in str(w) for w in c_sup["direct_warnings"])
    assert c_sup["studio_base_xmlid"] == "1A45B"
    assert c_sup["studio_match_kind"] == "superseded"

    expected_reject_reasons = {
        "dat_no_bootloader": "supersession_missing_bootloader",
        "unqualified_6gg0c_1ux0a": "unqualified_1ux0e_image",
        "unqualified_6gg0c_fp": "unqualified_1ux0e_image",
    }
    for rejected, reason in expected_reject_reasons.items():
        case = cases[rejected]
        assert case["direct_is_none"] is True, (
            f"Expected fail-closed None for {rejected}, got {case!r}"
        )
        assert case["direct_reject_reason"] == reason, (
            f"Expected reject_reason={reason!r} for {rejected}, got {case!r}"
        )
    dat_case = cases["dat_no_bootloader"]
    assert dat_case["studio_base_xmlid"] is None
    assert dat_case["studio_match_kind"] is None
    assert dat_case["studio_code_layout_id"] is None


def test_vq_rom_image_resolver_match_kinds_and_fail_closed_e2e(
    studio_launcher: Callable[..., StudioSession],
    studio_dir: Path,
    studio_python: Path,
    studio_bin: Path | None,
    vq_plugin_dir: Path,
    tmp_path: Path,
) -> None:
    """Verify VqRomImageResolver across all 4 match kinds and fail-closed rejections in Studio."""
    custom_pack, image_paths = _build_resolver_images_and_custom_pack(vq_plugin_dir, tmp_path)
    manifest_json = tmp_path / "resolver_images_manifest.json"
    manifest_json.write_text(
        json.dumps({k: str(v) for k, v in image_paths.items()}), encoding="utf-8"
    )

    if studio_bin is None:
        _assert_direct_resolver_probes(
            studio_dir,
            studio_python,
            vq_plugin_dir / _VQ_PLUGIN_ID,
            manifest_json,
            custom_pack,
        )

    # Live Studio Qt + MCP session with NULZ_VQ_DATA_PACK pointed at custom_pack.
    session = studio_launcher(
        demo=False,
        no_auto_connect=True,
        extra_plugin_dirs=(vq_plugin_dir,),
        extra_enabled_plugins=(_VQ_PLUGIN_ID,),
        extra_env={"NULZ_VQ_DATA_PACK": str(custom_pack)},
    )
    mcp = session.mcp_http()
    mcp.initialize()

    host_info = session.client.get_plugin_host_info()
    assert _VQ_ROM_RESOLVER_ID in (
        (host_info.get("registries") or {}).get("rom_image_resolvers") or ()
    )

    # known_stock
    open_stock = _parse_mcp_json(
        mcp.call_tool(
            "open_rom_session", {"action": "open", "path": str(image_paths["known_stock"])}
        )
    )
    assert open_stock["rom_id"] == "JK08A"
    assert open_stock["match_kind"] == "known_stock"
    assert open_stock["code_layout_id"] == "7mfk"
    assert open_stock["checksum_layout_id"] == "sh7058_7mfkavn86"
    _assert_rom_info_dialog(
        session,
        expected_match_kind="Known Stock",
        expected_layouts="7mfk / sh7058_7mfkavn86",
    )

    # calibration_variant (unlisted ROM ID 9ZZ9Z -> resolved exclusively by VqRomImageResolver)
    open_var = _parse_mcp_json(
        mcp.call_tool(
            "open_rom_session", {"action": "open", "path": str(image_paths["calibration_variant"])}
        )
    )
    assert open_var["rom_id"] == "JK08A"
    assert open_var["match_kind"] == "calibration_variant"
    assert open_var["code_layout_id"] == "7mfk"
    assert open_var["checksum_layout_id"] == "sh7058_7mfkavn86"
    _assert_rom_info_dialog(
        session,
        expected_match_kind="Calibration Variant",
        expected_layouts="7mfk / sh7058_7mfkavn86",
    )

    # patched (VQBH with unlisted 9ZZ9Z ID + mutated <0x8200 prefix -> resolved solely by resolver;
    # real cell edit + prefix-free export verifies recalculated checksums and preserved [:0x8200])
    open_patched = _parse_mcp_json(
        mcp.call_tool(
            "open_rom_session", {"action": "open", "path": str(image_paths["patched_vqbh"])}
        )
    )
    assert open_patched["rom_id"] == "JK08A"
    assert open_patched["match_kind"] == "patched"
    assert open_patched["code_layout_id"] == "7mfk"
    assert {"map_switching", "live_tuning"} <= {
        str(f["id"]) for f in open_patched["detected_features"]
    }
    tbls = _parse_mcp_json(mcp.call_tool("list_rom_tables", {"search": "Map 2 - Fuel"}))
    assert any(t["name"] == "Map 2 - Fuel Compensation - Main" for t in tbls["tables"])
    _assert_rom_info_dialog(
        session,
        expected_match_kind="Patched",
        expected_layouts="7mfk / sh7058_7mfkavn86",
        expected_features=("Map Switching (5-Slot)", "Dynamic RamTune (LTCF v1)"),
    )
    patched_info = _parse_mcp_json(mcp.call_tool("get_rom_info", {}))
    rev0 = int(patched_info["revision"])
    edit_res = _parse_mcp_json(
        mcp.call_tool(
            "edit_rom_cells",
            {
                "table_id": _JK08A_SLOT2_FUEL_COMP_ID,
                "op": "set_cells",
                "expected_revision": rev0,
                "rationale": "E2E VQBH patched cell edit before prefix-free checksum export",
                "updates": [{"row": 0, "col": 1, "value": 109.375}],
            },
        )
    )
    assert int(edit_res["revision"]) > rev0

    orig_patched_bytes = image_paths["patched_vqbh"].read_bytes()
    exported_path = tmp_path / "patched_exported.bin"
    exp_res = _parse_mcp_json(
        mcp.call_tool(
            "export_rom_bin",
            {
                "output_path": str(exported_path),
                "recalculate_checksums": True,
                "overwrite": True,
                "rationale": "E2E VQBH patched prefix-free checksum export verification",
            },
        )
    )
    assert exp_res.get("exported") is True
    assert exp_res.get("checksums_recalculated") is True
    assert exp_res["checksums"]["valid"] is True
    exported_bytes = exported_path.read_bytes()
    assert len(exported_bytes) == SH7058_ROM_SIZE
    assert exported_bytes[:0x8200] == orig_patched_bytes[:0x8200]
    assert exported_bytes[_JK08A_SLOT2_FUEL_COMP_ADDR + 1] == 140
    orig_patched_cs = {
        d.key: d.stored for d in verify_vq_rom_checksums(orig_patched_bytes, "JK08A").domains
    }
    exported_cs_rep = verify_vq_rom_checksums(exported_bytes, "JK08A")
    assert exported_cs_rep.valid is True
    assert {d.key: d.stored for d in exported_cs_rep.domains} != orig_patched_cs

    # patched VQBH v2 with relocated sections (no legacy MSCF/LTCF at canonical addresses;
    # runs under --studio-bin too): read + edit + export modifies relocated address only.
    open_reloc = _parse_mcp_json(
        mcp.call_tool(
            "open_rom_session",
            {"action": "open", "path": str(image_paths["patched_vqbh_v2_reloc"])},
        )
    )
    assert open_reloc["rom_id"] == "JK08A"
    assert open_reloc["match_kind"] == "patched"
    assert open_reloc["code_layout_id"] == "7mfk"
    reloc_feats = {str(f["id"]): f for f in open_reloc["detected_features"]}
    assert {"map_switching", "live_tuning"} <= set(reloc_feats)
    assert reloc_feats["map_switching"]["details"].get("mspe") is True
    reloc_info = _parse_mcp_json(mcp.call_tool("get_rom_info", {}))
    reloc_lt = reloc_info["live_tuning"]
    assert reloc_lt["supported"] is True
    assert int(reloc_lt["protocol_meta"]["pool_base"]) == 0xFFFF6600
    assert int(reloc_lt["protocol_meta"]["pool_size"]) == 2560
    assert int(reloc_lt["protocol_meta"]["config_addr"]) == 0x0E7400
    reloc_tbl = _parse_mcp_json(
        mcp.call_tool("read_rom_table", {"table_id": _JK08A_SLOT2_FUEL_COMP_ID})
    )
    assert abs(float(reloc_tbl["values"][0][0]) - 103.125) < 0.05
    reloc_edit = _parse_mcp_json(
        mcp.call_tool(
            "edit_rom_cells",
            {
                "table_id": _JK08A_SLOT2_FUEL_COMP_ID,
                "op": "set_cells",
                "expected_revision": int(reloc_info["revision"]),
                "rationale": "E2E VQBH v2 relocated table edit",
                "updates": [{"row": 0, "col": 1, "value": 109.375}],
            },
        )
    )
    assert int(reloc_edit["revision"]) > int(reloc_info["revision"])
    orig_reloc_bytes = image_paths["patched_vqbh_v2_reloc"].read_bytes()
    reloc_exp_path = tmp_path / "patched_vqbh_v2_reloc_exported.bin"
    reloc_exp_res = _parse_mcp_json(
        mcp.call_tool(
            "export_rom_bin",
            {
                "output_path": str(reloc_exp_path),
                "recalculate_checksums": True,
                "overwrite": True,
                "rationale": "E2E VQBH v2 relocated export verification",
            },
        )
    )
    assert reloc_exp_res.get("exported") is True
    assert reloc_exp_res["checksums"]["valid"] is True
    reloc_exp_bytes = reloc_exp_path.read_bytes()
    assert len(reloc_exp_bytes) == SH7058_ROM_SIZE
    assert reloc_exp_bytes[:0x8200] == orig_reloc_bytes[:0x8200]
    assert reloc_exp_bytes[_JK08A_RELOC_SLOT2_FUEL_COMP_ADDR + 1] == 140
    assert reloc_exp_bytes[_JK08A_SLOT2_FUEL_COMP_ADDR + 1] == 0xAA
    assert verify_vq_rom_checksums(reloc_exp_bytes, "JK08A").valid is True

    # SH7059 1ME3B live prefix-free check (retained vector_sum16 even under --studio-bin).
    orig_me3b_bytes = image_paths["me3b_prefix_free"].read_bytes()
    open_me3b = _parse_mcp_json(
        mcp.call_tool(
            "open_rom_session", {"action": "open", "path": str(image_paths["me3b_prefix_free"])}
        )
    )
    assert open_me3b["rom_id"] == "1ME3B"
    me3b_info = _parse_mcp_json(mcp.call_tool("get_rom_info", {}))
    assert me3b_info["checksums"]["all_ok"] is True
    me3b_tbls = _parse_mcp_json(
        mcp.call_tool("list_rom_tables", {"search": "Fuel Compensation - Main"})
    )
    me3b_tid = str(me3b_tbls["tables"][0]["id"])
    me3b_before = _parse_mcp_json(mcp.call_tool("read_rom_table", {"table_id": me3b_tid}))
    orig_val = float(me3b_before["values"][0][0])
    target_val = orig_val - 2.0 if orig_val > 10.0 else orig_val + 2.0
    me3b_edit = _parse_mcp_json(
        mcp.call_tool(
            "edit_rom_cells",
            {
                "table_id": me3b_tid,
                "op": "set_cells",
                "expected_revision": int(me3b_info["revision"]),
                "rationale": "E2E SH7059 retained vector_sum16 prefix-free export check",
                "updates": [{"row": 0, "col": 0, "value": target_val}],
            },
        )
    )
    assert int(me3b_edit["revision"]) > int(me3b_info["revision"])
    me3b_exp_path = tmp_path / "1me3b_prefix_free_exported.bin"
    me3b_exp_res = _parse_mcp_json(
        mcp.call_tool(
            "export_rom_bin",
            {
                "output_path": str(me3b_exp_path),
                "recalculate_checksums": True,
                "overwrite": True,
                "rationale": "E2E SH7059 prefix-free export verification",
            },
        )
    )
    assert me3b_exp_res.get("exported") is True
    assert me3b_exp_res.get("checksums_recalculated") is True
    assert me3b_exp_res["checksums"]["valid"] is True
    me3b_exp_bytes = me3b_exp_path.read_bytes()
    assert len(me3b_exp_bytes) == SH7059_ROM_SIZE
    assert me3b_exp_bytes[:0x8200] == orig_me3b_bytes[:0x8200]
    orig_me3b_cs = {
        d.key: d.stored
        for d in verify_vq_rom_checksums(orig_me3b_bytes, "1ME3B").domains
        if d.key != "vector_sum16"
    }
    me3b_cs_rep = verify_vq_rom_checksums(me3b_exp_bytes, "1ME3B")
    assert [d.key for d in me3b_cs_rep.mismatches] == ["vector_sum16"]
    assert {d.key: d.stored for d in me3b_cs_rep.domains if d.key != "vector_sum16"} != orig_me3b_cs

    # superseded (1A35C -> 1A45B, mandatory full write 34 82)
    open_sup = _parse_mcp_json(
        mcp.call_tool(
            "open_rom_session", {"action": "open", "path": str(image_paths["superseded"])}
        )
    )
    assert open_sup["rom_id"] == "1A45B"
    assert open_sup["match_kind"] == "superseded"
    assert open_sup["code_layout_id"] == "1pn5a"
    assert open_sup["checksum_layout_id"] == "sh7059_1pn5a"
    sup_info = _parse_mcp_json(mcp.call_tool("get_rom_info", {}))
    assert sup_info["match_kind"] == "superseded"
    assert any("34 82" in str(w) for w in sup_info.get("warnings") or ()), sup_info
    _assert_rom_info_dialog(
        session,
        expected_match_kind="Superseded",
        expected_layouts="1pn5a / sh7059_1pn5a",
        expect_warn_role=True,
        expected_warning_substr="34 82",
    )

    # fail-closed .dat without bootloader must fail to open (unrecognized).
    dat_res = mcp.call_tool(
        "open_rom_session", {"action": "open", "path": str(image_paths["dat_no_bootloader"])}
    )
    assert dat_res.get("isError") is True, f"Expected fail-closed error for .dat image: {dat_res!r}"


def test_vq_hitachi_sh705x_checksum_provider_prefix_free_and_strict(
    studio_dir: Path,
    studio_python: Path,
    studio_bin: Path | None,
    vq_plugin_dir: Path,
    tmp_path: Path,
) -> None:
    """Verify prefix-free HitachiSh705xChecksumProvider default, strict opt-in, and SH7059 rules."""
    if studio_bin is not None:
        msg = "Direct HitachiSh705xChecksumProvider probe requires studio_python"
        pytest.skip(msg)  # ty: ignore[invalid-argument-type, too-many-positional-arguments]

    jk_path = tmp_path / "jk08a_cs.bin"
    me3b_path = tmp_path / "1me3b_cs.bin"
    jk_path.write_bytes(build_vq_synthetic_rom("JK08A"))
    me3b_path.write_bytes(build_vq_synthetic_rom("1ME3B"))

    probe = _run_studio_python_json(
        studio_dir,
        studio_python,
        _CHECKSUM_PREFIX_FREE_PROBE,
        [str(vq_plugin_dir / _VQ_PLUGIN_ID), str(jk_path), str(me3b_path)],
        timeout=60.0,
    )
    assert probe["jk_bundled_stock_prefix_is_none"] is True
    assert probe["jk_verify_before_valid"] is False
    assert probe["jk_verify_after_valid"] is True
    assert probe["jk_prefix_preserved"] is True
    assert probe["pinned_default_verify_valid"] is True
    assert probe["pinned_default_recalc_valid"] is True
    assert "stock prefix below 0x8200 differs" in probe["strict_verify_error"]
    assert "stock prefix below 0x8200 differs" in probe["strict_recalc_error"]

    assert probe["me_verify_after_valid"] is True
    assert probe["me_prefix_preserved"] is True
    assert probe["me_vector_sum16_retained"] is True
    assert probe["me_vector_sum16_differs"] is True
    assert probe["me_boot_sum16_retained"] is False
    assert probe["me_boot_sum16_valid"] is True
    assert probe["me_bad_boot_valid"] is False
    assert probe["me_bad_boot_mismatches"] == ["boot_sum16"]
    assert "boot_sum16" in probe["me_bad_boot_recalc_error"]
