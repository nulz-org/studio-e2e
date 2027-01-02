"""Shared helpers, constants, and studio_python preamble for VQ ROM Builder E2E suites."""

from __future__ import annotations

import time
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from harness.app_launcher import REPO_ROOT
from plugin_suites.vq.virtual_hitachi_ecu import VirtualHitachiVqCore
from plugin_suites.vq.virtual_hitachi_server import VirtualHitachiServer

if TYPE_CHECKING:
    from collections.abc import Callable

    from harness.bridge_client import BridgeClient

_VQ_PLUGIN_ID = "nulz.vq"
_VQ_BUILDER_ID = "nulz.vq.rom_builder"
_ECU_PACK_PLUGIN_DIR = REPO_ROOT / "lab" / "plugins" / "nulz_e2e_ecu_pack"
_VQBH_SLOT_SIZE = 0x180

_SH7059_ALL_16_LAYOUTS: tuple[str, ...] = (
    "1bu4a",
    "1ek7a",
    "1me3b",
    "1mh2a",
    "1my2a",
    "1nd",
    "1nk6a",
    "1pn5a",
    "1ww3b",
    "3wj0c",
    "6ga0b",
    "6gc0b",
    "6ge0c",
    "6wa0b",
    "ey00e",
    "jl26b",
)
_SH7059_COHERENT_CALL_BOUNDS = (0x02B6E0, 0x034600)
_SH7059_COHERENT_SYM_BOUNDS = (0x021218, 0x02137C)

_VQ428_EIGHT_LAYOUTS: tuple[tuple[str, str, bool], ...] = (
    ("1bu4a", "1BU4A", False),
    ("1ww3b", "1WW3B", False),
    ("1mh2a", "1MH2A", False),
    ("1nk6a", "1NK6A", False),
    ("1my2a", "1MY2A", False),
    ("6ga0b", "6GA0B", True),
    ("6gc0b", "6GC0B", True),
    ("6ge0c", "6GE0C", True),
)

_REQUIRED_LAYOUT_IDS: frozenset[str] = frozenset(
    {"7mfk", "1me3b", "jk78c", "jk71b", "jk75c", *_SH7059_ALL_16_LAYOUTS}
)
_HW_VERIFIED_7MFK: frozenset[str] = frozenset(
    {"map_switching", "launch_control", "can_telemetry", "rotational_idle", "live_tuning"}
)
_HW_VERIFIED_1ME3B: frozenset[str] = frozenset({"map_switching", "can_telemetry", "live_tuning"})
_TIGHT_SH7058_LAYOUTS: tuple[tuple[str, str], ...] = (("jk71b", "JK71B"), ("jk75c", "JK75C"))


def _skip_if_studio_bin(studio_bin: Path | None, reason: str) -> None:
    if studio_bin is not None:
        pytest.skip(reason)  # ty: ignore[invalid-argument-type, too-many-positional-arguments]


def _resolve_vq_rom_images_dir(request: pytest.FixtureRequest) -> Path:
    raw_vq_dir = request.config.getoption("--vq-dir")
    candidates: list[Path] = []
    if raw_vq_dir is not None and str(raw_vq_dir).strip():
        candidates.append(Path(str(raw_vq_dir)).expanduser().resolve() / "rom-images")
    candidates.append((REPO_ROOT.parent / "vq" / "rom-images").resolve())
    for cand in candidates:
        if cand.is_dir():
            return cand
    reason = "Real VQ stock ROM binaries (rom-images/) unavailable; pass --vq-dir"
    pytest.skip(reason)  # ty: ignore[invalid-argument-type, too-many-positional-arguments]
    raise AssertionError("unreachable")


def _stock_rom_path(rom_images_dir: Path, rom_id: str) -> Path:
    matches = sorted(rom_images_dir.glob(f"*-{rom_id.upper()}/*.bin"))
    assert matches, f"Missing stock ROM binary for {rom_id} under {rom_images_dir}"
    return matches[0]


def _wait_until(
    predicate: Callable[[], bool],
    *,
    timeout: float = 20.0,
    poll_interval: float = 0.05,
    description: str = "condition",
) -> None:
    deadline = time.monotonic() + timeout
    while True:
        if predicate():
            return
        if time.monotonic() >= deadline:
            raise TimeoutError(f"Timed out after {timeout:.2f}s waiting for {description}")
        time.sleep(poll_interval)


def _is_widget_visible(client: BridgeClient, ui_id: str) -> bool:
    res = client.query({"ui_id": ui_id, "visible_only": False}, limit=1)
    matches = res.get("matches")
    return bool(isinstance(matches, list) and matches and matches[0].get("visible"))


def _browse_rom_in_builder(client: BridgeClient, rom_path: Path) -> None:
    client.click({"ui_id": "dialog.rom_builder.browse_source_btn"}, async_dispatch=True)
    client.wait_for_modal(class_name="QFileDialog")
    client.dialog_action("set_file", file_path=rom_path, accept=True)
    client.wait_for_modal(ui_id="dialog.rom_builder")


def _assert_hw_untested_badge_matches(
    client: BridgeClient,
    feature_id: str,
    *,
    expect_untested: bool,
) -> None:
    ui_id = f"dialog.rom_builder.feature.{feature_id}.hw_untested_badge"
    if expect_untested:
        badge = client.get_widget_info({"ui_id": ui_id, "visible_only": False})
        assert badge.get("visible") is True and badge.get("text") == "HW Untested", (
            feature_id,
            badge,
        )
    else:
        assert not _is_widget_visible(client, ui_id), (
            f"Unexpected HW Untested badge for verified feature {feature_id}"
        )


def _wait_lt_effective_ready(
    client: BridgeClient,
    lt_pool_ui: str,
    expected_text: str,
    *,
    description: str,
) -> None:
    _wait_until(
        lambda: (
            client.get_widget_info({"ui_id": f"{lt_pool_ui}.effective"}).get("text")
            == expected_text
            and bool(
                client.get_widget_info({"ui_id": "dialog.rom_builder.build_btn"}).get("enabled")
            )
        ),
        timeout=20.0,
        description=description,
    )


def _wait_enabled(
    client: BridgeClient,
    ui_id: str,
    *,
    timeout: float = 20.0,
    description: str,
) -> None:
    _wait_until(
        lambda: bool(client.get_widget_info({"ui_id": ui_id}).get("enabled")),
        timeout=timeout,
        description=description,
    )


def _start_vq_server(cal_id: str, rom_bytes: bytes) -> VirtualHitachiServer:
    core = VirtualHitachiVqCore(cal_id=cal_id)
    core.state.rom = bytearray(rom_bytes)
    core.state.rpm = 0.0
    core.state.vbat_v = 13.4
    server = VirtualHitachiServer(host="127.0.0.1", port=0, broadcast_hz=0.0, core=core)
    server.start()
    return server


_HOST_HELPER_PREAMBLE = r"""
import importlib, json, struct, sys
from pathlib import Path
from nulz.plugins.builtins import create_plugin_host
from nulz_studio_sdk import RomBuilderRequest, TransportConfig
from nulz_studio_sdk.host_discovery import load_dir_plugin
from nulz_studio_sdk.protocols import IsoTpRequestClient


def _make_host(vq_dir, ecu_pack_dir=None):
    host = create_plugin_host(
        include_dbc=False, include_flashers=False, include_subaru=False, include_entry_points=False
    )
    vq_rec = load_dir_plugin(host, vq_dir, disabled=frozenset())
    assert vq_rec.state == "loaded", f"nulz.vq failed: {vq_rec.state} {vq_rec.error}"
    if ecu_pack_dir is not None:
        ecu_rec = load_dir_plugin(
            host, ecu_pack_dir, disabled=frozenset(), enabled=frozenset({"nulz.e2e.ecu_pack"})
        )
        assert ecu_rec.state == "loaded", f"ecu pack failed: {ecu_rec.state} {ecu_rec.error}"
    return host


def _req(feats=(), **kw):
    return RomBuilderRequest(selected_features=tuple(feats), **kw)


def _can_cfg(addr):
    return TransportConfig(
        provider_id="e2e-virtual-can", interface="virtual-can",
        channel=addr, bitrate=500000, listen_only=False,
    )


def _eff_opts(plan):
    if not hasattr(plan, "effective_feature_options"):
        return None
    return {k: dict(v) for k, v in plan.effective_feature_options.items()}


class _DirectPduTransport:
    def __init__(self, can_conn):
        self._client = IsoTpRequestClient(can_conn, tx_id=0x7E0, rx_id=0x7E8)

    def request(self, pdu, *, timeout_s=2.0):
        return bytes(self._client.request(pdu, timeout_s=timeout_s))

    def flush(self):
        fn = getattr(self._client.connection, "flush", None)
        if callable(fn):
            fn()


def _catch(fn, exc_cls):
    try:
        fn()
    except exc_cls as exc:
        return type(exc).__name__, str(exc)
    return "", ""


def _erased_runs(img, win):
    spans, cur = [], win.start
    for ex in sorted(win.excluded_ranges, key=lambda r: (r.start, r.end)):
        if cur < ex.start:
            spans.append((cur, ex.start))
        cur = max(cur, ex.end)
    if cur < win.end:
        spans.append((cur, win.end))
    runs = []
    for slo, shi in spans:
        pos = slo
        while (idx := img.find(b"\xff", pos, shi)) >= 0:
            end = idx + 1
            while end < shi and img[end] == 0xFF:
                end += 1
            runs.append((idx, end))
            pos = end
    return runs


def _dirty_erased_bytes(buf, runs, target_bytes):
    rem = target_bytes
    for lo, hi in runs:
        if rem <= 0:
            break
        take = min(hi - lo, rem)
        buf[lo : lo + take] = b"\xaa" * take
        rem -= take
    assert rem == 0, f"insufficient erased bytes to dirty {target_bytes} B (rem={rem})"
"""
