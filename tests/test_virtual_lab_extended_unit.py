"""Extended standalone unit tests for VirtualECU, flash env options, mock services, and CLI."""

from __future__ import annotations

import json
import os
import struct
import subprocess
import time
import zipfile
from pathlib import Path

import pytest

from lab.mock_catalog_updater import (
    build_broken_plugin_zip,
    build_incompatible_catalog_entry,
    build_incompatible_catalog_scenario,
    build_invalid_plugin_zip,
    build_long_notes_updater_scenario,
    build_long_release_notes_markdown,
    build_multi_release_catalog_scenario,
    build_multi_release_updater_scenario,
    build_release_compat_catalog_scenario,
    write_mock_services_config,
)
from lab.virtual_ecu import (
    VirtualEcuCanLink,
    VirtualEcuControlClient,
    VirtualEcuKlineLink,
    VirtualEcuProcess,
)
from lab.virtual_ecu.protocol import ECU_REQUEST_CAN_ID
from tests.test_virtual_lab_unit import (
    _isotp_exchange,
    _MockMcpServer,
    _run_mock_cli,
    _ssm_kline_exchange,
    _wait_dbc_frame,
    ecu,  # noqa: F401
    ecu_process,  # noqa: F401
    mock_mcp_server,  # noqa: F401
)


def _require_studio_python(studio_dir: Path, studio_python: Path) -> Path:
    if not (studio_dir / "nulz").is_dir():
        msg = f"nulz studio checkout not available at {studio_dir}"
        pytest.skip(msg)  # ty: ignore[invalid-argument-type, too-many-positional-arguments]
    if not studio_python.is_file():
        msg = f"nulz studio Python interpreter not available at {studio_python}"
        pytest.skip(msg)  # ty: ignore[invalid-argument-type, too-many-positional-arguments]
    return studio_python


def test_virtual_ecu_extended_obd2_uds_and_drop_data_clients(
    ecu: tuple[VirtualEcuProcess, VirtualEcuControlClient],  # noqa: F811
) -> None:
    proc, ctrl = ecu
    with VirtualEcuCanLink(proc.host, proc.port) as link:
        # fail_multi_pid rejects batched Mode 01 with NRC 0x13 while single-PID works
        ctrl.set_fault(fail_multi_pid=True)
        assert _isotp_exchange(link, ECU_REQUEST_CAN_ID, b"\x01\x0c\x05")[-1] == b"\x7f\x01\x13"
        single = _isotp_exchange(link, ECU_REQUEST_CAN_ID, b"\x01\x0c")[-1]
        assert single[:2] == b"\x41\x0c"
        ctrl.set_fault(fail_multi_pid=False)
        multi = _isotp_exchange(link, ECU_REQUEST_CAN_ID, b"\x01\x0c\x05")[-1]
        assert multi[0] == 0x41 and len(multi) == 6

        # Mode 09 reflects set_identity dynamically
        ctrl.set_identity(vin="TESTVIN0000000009", cal_id="TESTCALID0000009")
        assert _isotp_exchange(link, ECU_REQUEST_CAN_ID, b"\x09\x02")[-1] == (
            b"\x49\x02\x01TESTVIN0000000009"
        )
        assert _isotp_exchange(link, ECU_REQUEST_CAN_ID, b"\x09\x04")[-1] == (
            b"\x49\x04\x01TESTCALID0000009"
        )

        # set_permanent_dtcs -> Mode 0A
        ctrl.set_permanent_dtcs([0x0442, 0x0500])
        assert _isotp_exchange(link, ECU_REQUEST_CAN_ID, b"\x0a")[-1] == (
            b"\x4a\x02\x04\x42\x05\x00"
        )

        # set_uds_dtcs with custom snapshot data -> 0x19 0x04
        ctrl.set_uds_dtcs(
            [(0x030012, 0x2F)],
            snapshots={"0x030012": {"rpm": 3500.0, "coolant_c": 101.0}},
        )
        snap = _isotp_exchange(link, ECU_REQUEST_CAN_ID, b"\x19\x04\x03\x00\x12\xff")[-1]
        assert snap[:8] == b"\x59\x04\x03\x00\x12\x2f\x01\x01"
        rpm_raw, ect_raw = struct.unpack(">HB", snap[8:11])
        assert rpm_raw / 4.0 == pytest.approx(3500.0)
        assert ect_raw - 40 == 101

        # set_nrc78 + set_nrc_override
        ctrl.set_nrc78(1, sid=0x22)
        ctrl.set_nrc_override(0x22, 0x22)
        resps = _isotp_exchange(link, ECU_REQUEST_CAN_ID, b"\x22\xf1\x90")
        assert resps == [b"\x7f\x22\x78", b"\x7f\x22\x22"]
        ctrl.set_nrc_override(0x22, None)
        assert _isotp_exchange(link, ECU_REQUEST_CAN_ID, b"\x22\xf1\x90")[-1] == (
            b"\x62\xf1\x90TESTVIN0000000009"
        )

        # in_bootloader reflected in DID 0xF186
        assert _isotp_exchange(link, ECU_REQUEST_CAN_ID, b"\x22\xf1\x86")[-1] == b"\x62\xf1\x86\x01"
        ctrl.set_fault(in_bootloader=True)
        assert _isotp_exchange(link, ECU_REQUEST_CAN_ID, b"\x22\xf1\x86")[-1] == b"\x62\xf1\x86\x02"
        ctrl.set_fault(in_bootloader=False)
        assert _isotp_exchange(link, ECU_REQUEST_CAN_ID, b"\x22\xf1\x86")[-1] == b"\x62\xf1\x86\x01"

        # drop_data_clients disconnects data sockets while server + control stay alive
        drop_resp = ctrl.drop_data_clients()
        assert drop_resp["ok"] is True
        assert drop_resp["dropped"] >= 1
        assert ctrl.ping()["ok"] is True
        deadline = time.monotonic() + 2.0
        while not link._link.eof and time.monotonic() < deadline:
            time.sleep(0.02)
        assert link._link.eof is True

    with VirtualEcuCanLink(proc.host, proc.port) as reconnected:
        decoded = _wait_dbc_frame(reconnected)
        assert decoded["engine_rpm"] == pytest.approx(2400.0)


def test_e2e_flash_provider_env_options(
    studio_dir: Path,
    studio_python: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    py_exe = _require_studio_python(studio_dir, studio_python)
    sdk_src = studio_dir / "packages" / "nulz-studio-sdk" / "src"
    ecu_pack_dir = str(
        Path(__file__).resolve().parents[1] / "lab" / "plugins" / "nulz_e2e_ecu_pack"
    )
    script = """
import json, os, sys
if os.environ.get("_TEST_SDK_SRC"):
    sys.path.insert(0, os.environ["_TEST_SDK_SRC"])
sys.path.insert(0, os.environ["_TEST_STUDIO_DIR"])
sys.path.insert(0, os.environ["_TEST_ECU_PACK_DIR"])
from nulz_e2e_ecu_pack._flash_provider import (
    E2E_KNOWN_PREV_ROM_ID,
    E2E_KNOWN_SUPERSESSIONS,
    E2E_ROM_ID,
    E2EUdsFlashProvider,
)

class _FakeClient:
    tx_id = 0x7E0
    rx_id = 0x7E8
    is_extended_id = False
    hardware_isotp_max_pdu_size = None
    def __init__(self, session_byte: int) -> None:
        self._session_byte = session_byte
    def request(self, payload: bytes, timeout_s: float = 2.0) -> bytes:
        did = int.from_bytes(payload[1:3], "big")
        if did == 0xF189:
            return b"\\x62\\xf1\\x89" + E2E_ROM_ID.encode("ascii")
        if did == 0xF187:
            return b"\\x62\\xf1\\x87NULZ-E2E-ECU"
        if did == 0xF190:
            return b"\\x62\\xf1\\x90NULZE2EVIRTUAL001"
        if did == 0xF186:
            return bytes((0x62, 0xF1, 0x86, self._session_byte))
        return b"\\x7f\\x22\\x31"

prov = E2EUdsFlashProvider()
caps_default = prov.capabilities()
assert caps_default.protected_prefix_bytes == 0
assert caps_default.erase_blocks == ()
assert caps_default.cal_region_range is None

os.environ["NULZ_E2E_FLASH_PROTECTED_PREFIX"] = "256"
caps_prot = prov.capabilities()
assert caps_prot.protected_prefix_bytes == 256
assert caps_prot.erase_blocks == ((0, 4096), (4096, 8192))
assert caps_prot.cal_region_range == (256, 4096)
assert caps_prot.protected_region_label == "Bootloader"

prov._client = lambda _conn: _FakeClient(0x01)
assert prov.identify_ecu(None).in_bootloader is False
prov._client = lambda _conn: _FakeClient(0x02)
assert prov.identify_ecu(None).in_bootloader is True

prov._client = lambda _conn: _FakeClient(0x01)
os.environ["NULZ_E2E_FLASH_IN_BOOTLOADER"] = "1"
assert prov.identify_ecu(None).in_bootloader is True
os.environ.pop("NULZ_E2E_FLASH_IN_BOOTLOADER", None)

assert E2E_KNOWN_PREV_ROM_ID in E2E_KNOWN_SUPERSESSIONS
assert "E2E_LEGACY_8K" not in E2E_KNOWN_SUPERSESSIONS
assert E2E_KNOWN_SUPERSESSIONS[E2E_KNOWN_PREV_ROM_ID].target == E2E_ROM_ID

from pathlib import Path
from nulz.rom.defs import load_definition_pack
defs_path = (
    Path(os.environ["_TEST_ECU_PACK_DIR"])
    / "nulz_e2e_ecu_pack"
    / "fixtures"
    / "rom-defs.json"
)
pack = load_definition_pack(defs_path)
assert E2E_KNOWN_PREV_ROM_ID in pack.supersessions
assert pack.supersessions[E2E_KNOWN_PREV_ROM_ID].target == E2E_ROM_ID
assert "E2E_LEGACY_8K" not in pack.supersessions
print(json.dumps({"ok": True}))
"""
    monkeypatch.delenv("PYTHONPATH", raising=False)
    env = dict(os.environ)
    env["_TEST_STUDIO_DIR"] = str(studio_dir)
    env["_TEST_SDK_SRC"] = str(sdk_src) if sdk_src.is_dir() else ""
    env["_TEST_ECU_PACK_DIR"] = ecu_pack_dir
    proc = subprocess.run(
        [str(py_exe), "-c", script],
        env=env,
        capture_output=True,
        text=True,
        timeout=30.0,
        check=False,
    )
    assert proc.returncode == 0, f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"
    assert json.loads(proc.stdout.strip())["ok"] is True


def test_new_catalog_updater_builders_and_services_mock_features(tmp_path: Path) -> None:
    incompat_entry = build_incompatible_catalog_entry()
    assert incompat_entry["api_version"] == "99.0"
    incompat_cfg = build_incompatible_catalog_scenario(tmp_path / "incompat")
    assert incompat_cfg["entries"][0]["api_version"] == "99.0"

    broken_core, _sha_c = build_broken_plugin_zip(
        tmp_path / "broken_core.zip", fail_in="register_core"
    )
    with zipfile.ZipFile(broken_core, "r") as zf:
        assert "plugin.toml" in zf.namelist()
        src = zf.read("e2e_sample_catalog/__init__.py").decode("utf-8")
        assert 'raise RuntimeError("intentional broken v2")' in src

    broken_ui, _sha_u = build_broken_plugin_zip(tmp_path / "broken_ui.zip", fail_in="register_ui")
    with zipfile.ZipFile(broken_ui, "r") as zf:
        src = zf.read("e2e_sample_catalog/__init__.py").decode("utf-8")
        assert "def register_ui" in src
        assert 'raise RuntimeError("intentional broken v2")' in src

    missing_zip, _ = build_invalid_plugin_zip(tmp_path / "missing.zip", kind="missing_manifest")
    with zipfile.ZipFile(missing_zip, "r") as zf:
        assert "plugin.toml" not in zf.namelist()

    bad_toml_zip, _ = build_invalid_plugin_zip(tmp_path / "bad_toml.zip", kind="bad_toml")
    with zipfile.ZipFile(bad_toml_zip, "r") as zf:
        assert "[plugin\n" in zf.read("plugin.toml").decode("utf-8")

    notes = build_long_release_notes_markdown(lines=90)
    assert len(notes.splitlines()) >= 90
    long_upd = build_long_notes_updater_scenario(
        tmp_path / "long_upd",
        note_lines=85,
        etag='"etag-long"',
        delay_ms=10,
    )
    assert len(long_upd["release_notes"].splitlines()) >= 85
    api50 = "https://api.github.com/repos/nulz-org/studio/releases?per_page=50"
    assert long_upd["routes"][api50]["etag"] == '"etag-long"'

    multi_upd = build_multi_release_updater_scenario(
        tmp_path / "multi_upd",
        stable_version="1.5.0",
        prerelease_version="2.0.0-rc.1",
        etag='"etag-multi"',
    )
    assert set(multi_upd["artifacts"]) == {"v1.5.0", "v2.0.0-rc.1"}

    multi_cat = build_multi_release_catalog_scenario(
        tmp_path / "multi_cat",
        stable_version="1.0.0",
        prerelease_version="2.0.0-rc.1",
    )
    assert set(multi_cat["artifacts"]) == {"v1.0.0", "v2.0.0-rc.1"}

    compat_cat = build_release_compat_catalog_scenario(
        tmp_path / "compat_cat",
        plugin_id="e2e.compat.unit",
        entry_api_version="1.99",
        release_api_versions=(
            {"min_version": "1.8.0", "api_version": "1.1"},
            {"min_version": "1.10.0", "api_version": "1.3"},
        ),
        releases=(
            {"version": "1.10.0", "api_version": "1.3"},
            {"version": "1.9.0", "api_version": "1.1"},
        ),
        page_size=1,
    )
    assert compat_cat["entries"][0]["api_version"] == "1.99"
    assert compat_cat["entries"][0]["release_api_versions"] == [
        {"min_version": "1.8.0", "api_version": "1.1"},
        {"min_version": "1.10.0", "api_version": "1.3"},
    ]
    assert set(compat_cat["artifacts"]) == {"v1.10.0", "v1.9.0"}
    assert compat_cat["artifacts"]["v1.10.0"]["api_version"] == "1.3"
    assert compat_cat["artifacts"]["v1.9.0"]["api_version"] == "1.1"
    p1_url = "https://api.github.com/repos/nulz-org/e2e-compat-plugin/releases?per_page=30"
    p2_url = f"{p1_url}&page=2"
    assert p1_url in compat_cat["routes"]
    assert p2_url in compat_cat["routes"]
    assert compat_cat["routes"][p1_url]["headers"]["Link"] == f'<{p2_url}>; rel="next"'
    assert "headers" not in compat_cat["routes"][p2_url]


def test_services_mock_etag_delay_timeout_and_remote_refresh(
    studio_dir: Path,
    studio_python: Path,
    tmp_path: Path,
) -> None:
    py_exe = _require_studio_python(studio_dir, studio_python)
    sdk_src = studio_dir / "packages" / "nulz-studio-sdk" / "src"
    multi_upd = build_multi_release_updater_scenario(
        tmp_path / "multi_upd",
        stable_version="1.5.0",
        prerelease_version="2.0.0-rc.1",
        etag='"etag-multi"',
    )
    svc_dir = str(
        Path(__file__).resolve().parents[1] / "lab" / "plugins" / "nulz_e2e_services_mock"
    )
    cfg_path = tmp_path / "services_mock_ext.json"
    remote_url = "https://github.com/nulz-org/studio/releases/download/v1.0.0/plugin-catalog.json"
    remote_doc = {
        "schema_version": "1.0",
        "plugins": [
            {
                "plugin_id": "e2e.remote.cat",
                "name": "Remote Cat",
                "github_repo": "nulz-org/remote-cat",
                "asset_prefix": "remote-cat-",
                "asset_suffix": ".zip",
                "api_version": "1.0",
            },
            {
                "plugin_id": "nulz.vq",
                "name": "Remote VQ API 1.3 Only",
                "github_repo": "nulz-org/vq",
                "asset_prefix": "nulz-plugin-vq-",
                "asset_suffix": ".zip",
                "api_version": "1.3",
            },
        ],
    }
    cfg_host_api_11_path = tmp_path / "services_mock_host_api_11.json"
    write_mock_services_config(
        cfg_host_api_11_path,
        catalog={
            "entries": [],
            "remote_catalog_url": remote_url,
            "cache_path": str(tmp_path / "cat-cache-11.json"),
            "current_app_version": "1.0.0",
            "host_api_version": "1.1",
            "routes": {
                remote_url: {
                    "body": remote_doc,
                    "content_type": "application/json",
                    "status": 200,
                }
            },
        },
    )
    write_mock_services_config(
        cfg_path,
        catalog={
            "entries": [
                {
                    "plugin_id": "e2e.compat.mock",
                    "name": "Compat Mock",
                    "github_repo": "nulz-org/compat-mock",
                    "asset_prefix": "compat-mock-",
                    "asset_suffix": ".zip",
                    "api_version": "1.99",
                    "release_api_versions": [
                        {"min_version": "1.8.0", "api_version": "1.1"},
                        {"min_version": "1.10.0", "api_version": "1.3"},
                    ],
                }
            ],
            "remote_catalog_url": remote_url,
            "cache_path": str(tmp_path / "cat-cache.json"),
            "current_app_version": "1.0.0",
            "host_api_version": "1.3",
            "routes": {
                remote_url: {
                    "body": remote_doc,
                    "content_type": "application/json",
                    "status": 200,
                    "etag": '"cat-v1"',
                    "delay_ms": 30,
                },
                "https://api.github.com/repos/nulz-org/err/releases?per_page=30": {
                    "status": 429,
                    "headers": {"Retry-After": "12", "X-RateLimit-Remaining": "0"},
                    "body": {"message": "rate limited"},
                },
                "https://api.github.com/repos/nulz-org/to/releases?per_page=30": {
                    "error": "timeout",
                },
            },
        },
        updater=multi_upd,
    )
    script = f"""
import json, os, sys, time, urllib.error, urllib.request
from pathlib import Path
if {str(sdk_src) if sdk_src.is_dir() else ""!r}:
    sys.path.insert(0, {str(sdk_src)!r})
sys.path.insert(0, {str(studio_dir)!r})
sys.path.insert(0, {svc_dir!r})
from nulz._github_releases import ReleaseETagCache, format_http_error
from nulz_e2e_services_mock import plugin as svc_mod
from nulz_e2e_services_mock.plugin import _FileBackedCatalogService

svc = _FileBackedCatalogService(Path({str(cfg_path)!r}))
loaded_entries = svc.load_entries()
assert len(loaded_entries) == 1
assert loaded_entries[0].api_version_for_release("1.9.0") == "1.1"
assert loaded_entries[0].api_version_for_release("1.10.0") == "1.3"
assert loaded_entries[0].has_compatible_api_version("1.3") is True
cache = ReleaseETagCache()
t0 = time.monotonic()
entries = svc.refresh_remote_entries(etag_cache=cache)
elapsed = time.monotonic() - t0
assert elapsed >= 0.025, f"delay_ms did not sleep: {{elapsed}}"
assert any(e.plugin_id == "e2e.remote.cat" for e in entries)
vq_13 = next(e for e in entries if e.plugin_id == "nulz.vq")
assert vq_13.name == "Remote VQ API 1.3 Only"

# Explicit host_api_version="1.1" forwards to refresh_remote_catalog_cache and rejects API 1.3
# overlay of bundled nulz.vq while keeping compatible companion e2e.remote.cat.
svc_11 = _FileBackedCatalogService(Path({str(cfg_host_api_11_path)!r}))
entries_11 = svc_11.refresh_remote_entries()
assert any(e.plugin_id == "e2e.remote.cat" for e in entries_11)
vq_11 = next(e for e in entries_11 if e.plugin_id == "nulz.vq")
assert vq_11.name != "Remote VQ API 1.3 Only"

# Verify API 1.0 backwards compatibility on hosts < 1.3 without ReleaseApiVersionRule / kwargs.
orig_rule_cls = svc_mod._RELEASE_API_VERSION_RULE_CLS
try:
    svc_mod._RELEASE_API_VERSION_RULE_CLS = None
    plain_entry = svc_mod._catalog_entry_from_dict({{
        "plugin_id": "e2e.legacy.plain",
        "name": "Plain Entry",
        "github_repo": "nulz-org/plain",
        "asset_prefix": "plain-",
        "api_version": "1.0",
    }})
    assert plain_entry.plugin_id == "e2e.legacy.plain"
    try:
        svc_mod._catalog_entry_from_dict({{
            "plugin_id": "e2e.legacy.rules",
            "name": "Rules Entry",
            "github_repo": "nulz-org/rules",
            "asset_prefix": "rules-",
            "api_version": "1.3",
            "release_api_versions": [{{"min_version": "1.0.0", "api_version": "1.3"}}],
        }})
    except RuntimeError as exc:
        assert "release_api_versions" in str(exc)
    else:
        raise AssertionError("expected RuntimeError for release_api_versions on host < 1.3")
finally:
    svc_mod._RELEASE_API_VERSION_RULE_CLS = orig_rule_cls

def _legacy_fn(url, *, cache_path=None):
    del url, cache_path

assert svc_mod._host_api_kwargs(_legacy_fn, None) == {{}}
try:
    svc_mod._host_api_kwargs(_legacy_fn, "1.1")
except RuntimeError as exc:
    assert "host_api_version" in str(exc)
else:
    raise AssertionError("expected RuntimeError for explicit host_api_version on host < 1.3")

# Second call with ETag returns HTTP 304 and serves cached entries
req_304 = urllib.request.Request({remote_url!r}, headers={{"If-None-Match": '"cat-v1"'}})
resp_304 = svc.urlopen_fn(req_304)
assert resp_304.status == 304
assert resp_304.read() == b""

# 429 with Retry-After formats properly
try:
    svc.urlopen_fn(urllib.request.Request("https://api.github.com/repos/nulz-org/err/releases?per_page=30"))
except urllib.error.HTTPError as exc:
    assert "429" in format_http_error(exc)
    assert "12s" in format_http_error(exc)
else:
    raise AssertionError("expected 429 HTTPError")

# error="timeout" raises TimeoutError
try:
    svc.urlopen_fn(urllib.request.Request("https://api.github.com/repos/nulz-org/to/releases?per_page=30"))
except TimeoutError:
    pass
else:
    raise AssertionError("expected TimeoutError")

print(json.dumps({{"ok": True}}))
"""
    env = dict(os.environ)
    env.pop("PYTHONPATH", None)
    proc = subprocess.run(
        [str(py_exe), "-c", script],
        env=env,
        capture_output=True,
        text=True,
        timeout=30.0,
        check=False,
    )
    assert proc.returncode == 0, f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"
    assert json.loads(proc.stdout.strip())["ok"] is True


def test_mock_cli_new_triggers_and_engines(
    tmp_path: Path,
    mock_mcp_server: tuple[_MockMcpServer, str],  # noqa: F811
) -> None:
    srv, mcp_url = mock_mcp_server
    trace_log = tmp_path / "triggers-trace.jsonl"
    mcp_cfg = tmp_path / "claude-mcp.json"
    mcp_cfg.write_text(
        json.dumps(
            {
                "mcpServers": {
                    "nulz": {
                        "url": mcp_url,
                        "headers": {"Authorization": f"Bearer {srv.expected_token}"},
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    env = dict(os.environ)
    env["NULZ_E2E_MOCK_CLI_LOG"] = str(trace_log)
    env.pop("PYTHONPATH", None)

    claude_argv = [
        "--input-format",
        "stream-json",
        "--output-format",
        "stream-json",
        "--mcp-config",
        str(mcp_cfg),
    ]

    # 1. Trigger inside <workbench_context> must NOT fire
    ctx_only = (
        "<workbench_context>\n"
        "E2E_ERROR_TURN E2E_NEAR_LIMIT E2E_WORK_STEPS\n"
        "Active session agreements (survive compaction):\n"
        "- [agr-1] Keep AFR safe: Never exceed 12.2 at WOT\n"
        "User-attached workbench elements / files for this message:\n"
        '- {"id":"att-abcdef123456","kind":"file","label":"log.csv","asset_id":"asset-1"}\n'
        "</workbench_context>\n\n"
        "E2E_ECHO_AGREEMENTS"
    )
    events = _run_mock_cli(
        claude_argv,
        [{"type": "user", "message": {"role": "user", "content": ctx_only}}],
        cwd=tmp_path,
        env=env,
    )
    res_ev = next(e for e in events if e.get("type") == "result")
    assert res_ev["is_error"] is False
    assert "AGREEMENTS_FOUND=1" in res_ev["result"]
    assert "Keep AFR safe: Never exceed 12.2 at WOT" in res_ev["result"]
    assert res_ev["usage"]["input_tokens"] == 120

    # 2. E2E_ASK_QUESTION_MULTI + E2E_CAN_TX_DANGEROUS + E2E_READ_ATTACHMENT + E2E_WORK_STEPS
    combo_prompt = (
        "<workbench_context>\n"
        '- {"id":"att-fedcba654321","kind":"file","label":"tune.bin","asset_id":"asset-2"}\n'
        "</workbench_context>\n\n"
        "E2E_ASK_QUESTION_MULTI E2E_CAN_TX_DANGEROUS E2E_READ_ATTACHMENT E2E_WORK_STEPS "
        "E2E_WIDE_TABLE_DEEPLINKS E2E_NEAR_LIMIT"
    )
    events = _run_mock_cli(
        claude_argv,
        [{"type": "user", "message": {"role": "user", "content": combo_prompt}}],
        cwd=tmp_path,
        env=env,
    )
    thinking = [
        e for e in events if e.get("type") == "stream_event" and "thinking" in e["event"]["delta"]
    ]
    assert thinking
    res_ev = next(e for e in events if e.get("type") == "result")
    text = res_ev["result"]
    assert "WORK_STEPS_OK" in text
    assert "CAN_TX_RESULT=" in text
    assert "ATTACHMENT_READ=" in text
    assert "WIDE_TABLE_DEEPLINKS_OK" in text
    assert "rom://fuel_main" in text
    assert "replay://14.82" in text
    assert "| Channel | Min | Avg | Max | Unit | Source | Status | Note |" in text
    assert "NEAR_LIMIT_OK" in text
    assert res_ev["usage"]["input_tokens"] / res_ev["usage"]["context_window"] >= 0.80

    tool_names = [c["body"]["params"]["name"] for c in srv.calls if c["method"] == "tools/call"]
    assert "get_dashboard_state" in tool_names
    assert "ask_user_question" in tool_names
    assert "send_can_frames" in tool_names
    assert "read_chat_attachment" in tool_names

    q_call = next(
        c["body"]["params"]["arguments"]
        for c in srv.calls
        if c["method"] == "tools/call" and c["body"]["params"]["name"] == "ask_user_question"
    )
    assert q_call["questions"][0]["multi_select"] is True
    assert q_call["questions"][0]["allow_custom"] is True

    tx_call = next(
        c["body"]["params"]["arguments"]
        for c in srv.calls
        if c["method"] == "tools/call" and c["body"]["params"]["name"] == "send_can_frames"
    )
    assert tx_call["frames"][0]["can_id"] == 0x7E0
    assert tx_call["frames"][0]["data_hex"] == "02 11 01"

    att_calls = [
        c["body"]["params"]["arguments"]["attachment_id"]
        for c in srv.calls
        if c["method"] == "tools/call" and c["body"]["params"]["name"] == "read_chat_attachment"
    ]
    assert "att-e2e-missing" in att_calls
    assert "att-fedcba654321" in att_calls

    # 3. E2E_ERROR_TURN on Claude
    err_events = _run_mock_cli(
        claude_argv,
        [{"type": "user", "message": {"role": "user", "content": "E2E_ERROR_TURN"}}],
        cwd=tmp_path,
        env=env,
    )
    assert err_events[-1]["is_error"] is True
    assert "E2E_ERROR_TURN" in err_events[-1]["result"]

    # 4. E2E_RECOVERABLE_THREAD_ERR: 1st resumed call fails, retry succeeds
    rec_argv = [*claude_argv, "--resume", "claude-stale-1"]
    rec1 = _run_mock_cli(
        rec_argv,
        [{"type": "user", "message": {"role": "user", "content": "E2E_RECOVERABLE_THREAD_ERR"}}],
        cwd=tmp_path,
        env=env,
    )
    assert rec1[-1]["is_error"] is True
    assert "session not found" in rec1[-1]["result"].lower()
    rec2 = _run_mock_cli(
        claude_argv,
        [{"type": "user", "message": {"role": "user", "content": "E2E_RECOVERABLE_THREAD_ERR"}}],
        cwd=tmp_path,
        env=env,
    )
    assert rec2[-1]["is_error"] is False
    assert "RECOVERED_THREAD_OK" in rec2[-1]["result"]

    # 5. Codex E2E_CODEX_PERMISSION (approved & denied) + E2E_RECOVERABLE_THREAD_ERR
    codex_events = _run_mock_cli(
        ["app-server", "--listen", "stdio://"],
        [
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "thread/resume",
                "params": {"threadId": "codex-stale-1"},
            },
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "turn/start",
                "params": {
                    "threadId": "codex-stale-1",
                    "input": [{"type": "text", "text": "E2E_RECOVERABLE_THREAD_ERR"}],
                },
            },
            {
                "jsonrpc": "2.0",
                "id": 4,
                "method": "thread/start",
                "params": {},
            },
            {
                "jsonrpc": "2.0",
                "id": 5,
                "method": "turn/start",
                "params": {
                    "threadId": "codex-thread-1",
                    "input": [{"type": "text", "text": "E2E_CODEX_PERMISSION"}],
                },
            },
            {
                "jsonrpc": "2.0",
                "id": 9001,
                "result": {"decision": "accept", "approved": True},
            },
        ],
        cwd=tmp_path,
        env=env,
    )
    rec_done = next(
        e
        for e in codex_events
        if e.get("method") == "turn/completed" and e["params"]["turnId"] == "codex-turn-1"
    )
    assert rec_done["params"]["status"] == "failed"
    assert "thread not found" in rec_done["params"]["error"].lower()
    assert any(e.get("method") == "item/commandExecution/requestApproval" for e in codex_events)
    perm_delta = next(e for e in codex_events if e.get("method") == "item/agentMessage/delta")
    assert "CODEX_APPROVED" in perm_delta["params"]["delta"]

    # 6. ACP cursor/list_available_models + E2E_RECOVERABLE_THREAD_ERR
    acp_events = _run_mock_cli(
        ["acp"],
        [
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
            {"jsonrpc": "2.0", "id": 2, "method": "cursor/list_available_models", "params": {}},
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "session/load",
                "params": {"sessionId": "acp-stale-1", "mcpServers": []},
            },
            {
                "jsonrpc": "2.0",
                "id": 4,
                "method": "session/prompt",
                "params": {
                    "sessionId": "acp-stale-1",
                    "prompt": [{"type": "text", "text": "E2E_RECOVERABLE_THREAD_ERR"}],
                },
            },
            {
                "jsonrpc": "2.0",
                "id": 5,
                "method": "session/prompt",
                "params": {
                    "sessionId": "acp-stale-1",
                    "prompt": [{"type": "text", "text": "E2E_ERROR_TURN"}],
                },
            },
        ],
        cwd=tmp_path,
        env=env,
    )
    cur_resp = next(e for e in acp_events if e.get("id") == 2)
    assert cur_resp["result"]["models"][0]["id"] == "cursor-mock-1"
    acp_rec_err = next(e for e in acp_events if e.get("id") == 4)
    assert "session not found" in acp_rec_err["error"]["message"].lower()
    acp_err = next(e for e in acp_events if e.get("id") == 5)
    assert "E2E_ERROR_TURN" in acp_err["error"]["message"]


def test_e2e_live_tuning_unmap_clears_primary_and_mirror_bytes(
    studio_dir: Path,
    studio_python: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    py_exe = _require_studio_python(studio_dir, studio_python)
    sdk_src = studio_dir / "packages" / "nulz-studio-sdk" / "src"
    repo_root = Path(__file__).resolve().parents[1]
    ecu_pack_dir = repo_root / "lab" / "plugins" / "nulz_e2e_ecu_pack"
    script = """
import json, os, sys
from pathlib import Path

sys.path.insert(0, os.environ["_TEST_REPO_ROOT"])
if os.environ.get("_TEST_SDK_SRC"):
    sys.path.insert(0, os.environ["_TEST_SDK_SRC"])
sys.path.insert(0, os.environ["_TEST_STUDIO_DIR"])
sys.path.insert(0, os.environ["_TEST_ECU_PACK_DIR"])

from lab.virtual_ecu import VirtualEcuCore
from lab.virtual_ecu.rom_fixture import (
    BOOST_TARGET_ADDR,
    BOOST_TARGET_MIRROR_ADDR,
    FUEL_MAIN_ADDR,
    FUEL_MAIN_MIRROR_ADDR,
    build_synthetic_rom_image,
)
from nulz.rom.defs import load_definition_pack
from nulz_e2e_ecu_pack.providers import E2ELiveTuningManager
from nulz_studio_sdk import ByteChange, LiveSyncState, LiveTuningError, Transaction


class _LoopbackController:
    def __init__(self, core: VirtualEcuCore) -> None:
        self.core = core
        self.control_active = True
        self._rx_listeners = []

    def add_can_rx_listener(self, rx_id: int, cb) -> None:
        self._rx_listeners.append((rx_id, cb))

    def remove_can_rx_listener(self, cb) -> None:
        self._rx_listeners = [(rid, fn) for rid, fn in self._rx_listeners if fn != cb]

    def send_can_frame(self, arb_id: int, data: bytes, command: str = "") -> bool:
        del command
        for rx_id, rx_data, _is_ext in self.core.handle_can_frame(arb_id, data):
            for wanted_id, cb in list(self._rx_listeners):
                if wanted_id == rx_id:
                    cb(rx_id, rx_data)
        return True


class _FakeSession:
    def __init__(self, rom_def, image: bytes) -> None:
        self.definition = rom_def
        self.stock_bytes = image
        self.working = bytearray(image)
        self._listeners = []

    def table(self, table_id: str):
        tbl = self.definition.table_by_id(table_id)
        if tbl is None:
            raise KeyError(table_id)
        return tbl

    def checksum_offsets(self) -> frozenset[int]:
        return frozenset()

    def add_transaction_listener(self, listener) -> None:
        self._listeners.append(listener)

    def remove_transaction_listener(self, listener) -> None:
        if listener in self._listeners:
            self._listeners.remove(listener)

    def apply_edit(self, table_id: str, offsets: tuple[int, ...], after: bytes) -> None:
        changes = []
        for off in offsets:
            before = bytes(self.working[off : off + len(after)])
            self.working[off : off + len(after)] = after
            changes.append(ByteChange(offset=off, before=before, after=after))
        tx = Transaction(label=f"edit {table_id}", table_id=table_id, changes=tuple(changes))
        for listener in list(self._listeners):
            listener(tx, "apply")


defs_path = (
    Path(os.environ["_TEST_ECU_PACK_DIR"])
    / "nulz_e2e_ecu_pack"
    / "fixtures"
    / "rom-defs.json"
)
pack = load_definition_pack(defs_path)
rom_def = pack.by_id("E2E_SYNTH_8K")
assert rom_def is not None

core = VirtualEcuCore()
ctrl = _LoopbackController(core)
session = _FakeSession(rom_def, build_synthetic_rom_image())
mgr = E2ELiveTuningManager(session, ctrl)
try:
    mgr.arm()
    session.apply_edit("fuel_main", (FUEL_MAIN_ADDR, FUEL_MAIN_MIRROR_ADDR), b"\\x05\\x3c")
    session.apply_edit("boost_target", (BOOST_TARGET_ADDR, BOOST_TARGET_MIRROR_ADDR), b"\\x04\\x10")

    patches = core.snapshot()["live_ram_patches"]
    assert len(patches) == 8
    assert mgr.status.resources[0].used == 8
    assert mgr.cell_state(FUEL_MAIN_ADDR) is LiveSyncState.SYNCED
    assert mgr.cell_state(FUEL_MAIN_MIRROR_ADDR) is LiveSyncState.SYNCED

    mgr.unmap_item("fuel_main")
    after_fuel_unmap = core.snapshot()["live_ram_patches"]
    for addr_hex in after_fuel_unmap:
        addr_int = int(addr_hex, 16)
        assert not (FUEL_MAIN_ADDR <= addr_int < FUEL_MAIN_ADDR + 32)
        assert not (FUEL_MAIN_MIRROR_ADDR <= addr_int < FUEL_MAIN_MIRROR_ADDR + 32)
    assert len(after_fuel_unmap) == 4
    assert f"0x{BOOST_TARGET_ADDR:04X}" in after_fuel_unmap
    assert f"0x{BOOST_TARGET_MIRROR_ADDR:04X}" in after_fuel_unmap
    assert mgr.cell_state(FUEL_MAIN_ADDR) is LiveSyncState.IDLE
    assert mgr.cell_state(FUEL_MAIN_MIRROR_ADDR) is LiveSyncState.IDLE
    assert mgr.table_state(session.table("fuel_main")) is LiveSyncState.IDLE
    assert mgr.table_state(session.table("boost_target")) is LiveSyncState.SYNCED
    assert mgr.status.resources[0].used == 4
    assert mgr.readback_verify_all() == (True, [])

    # Out-of-bounds mirror aborts before sending any unmap transaction.
    boost_tbl = session.table("boost_target")
    bad_tbl = type("_BadTable", (), {"id": "boost_target", "mirrors": (0x10000,)})()
    session.table = lambda tid: bad_tbl if tid == "boost_target" else rom_def.table_by_id(tid)
    try:
        mgr.unmap_item("boost_target")
    except LiveTuningError:
        pass
    else:
        raise AssertionError("expected LiveTuningError for out-of-bounds mirror address")
    assert core.snapshot()["live_ram_patch_count"] == 4
    assert mgr.status.resources[0].used == 4

    # Restoring boost_target clears both primary and mirror ranges cleanly.
    session.table = lambda tid: boost_tbl if tid == "boost_target" else rom_def.table_by_id(tid)
    mgr.unmap_item("boost_target")
    assert core.snapshot()["live_ram_patch_count"] == 0
    assert mgr.status.resources[0].used == 0
finally:
    mgr.close()

print(json.dumps({"ok": True}))
"""
    monkeypatch.delenv("PYTHONPATH", raising=False)
    env = dict(os.environ)
    env["_TEST_REPO_ROOT"] = str(repo_root)
    env["_TEST_STUDIO_DIR"] = str(studio_dir)
    env["_TEST_SDK_SRC"] = str(sdk_src) if sdk_src.is_dir() else ""
    env["_TEST_ECU_PACK_DIR"] = str(ecu_pack_dir)
    proc = subprocess.run(
        [str(py_exe), "-c", script],
        env=env,
        capture_output=True,
        text=True,
        timeout=30.0,
        check=False,
    )
    assert proc.returncode == 0, f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"
    assert json.loads(proc.stdout.strip())["ok"] is True


def test_virtual_ecu_ssm2_can_0xaa_init_nrc_overrides_and_kline(
    ecu: tuple[VirtualEcuProcess, VirtualEcuControlClient],  # noqa: F811
) -> None:
    proc, ctrl = ecu
    with VirtualEcuCanLink(proc.host, proc.port) as can_link:
        init_aa = _isotp_exchange(can_link, ECU_REQUEST_CAN_ID, b"\xaa")[-1]
        init_bf = _isotp_exchange(can_link, ECU_REQUEST_CAN_ID, b"\xbf")[-1]
        assert init_aa[0] == 0xEA
        assert init_bf[0] == 0xFF
        assert init_aa[1:] == init_bf[1:]
        assert init_aa[4:9].hex().upper() == "E2E5594E01"

        # NRC 0x11 and 0x12 overrides reject 0xAA while keeping 0xBF fallback operational.
        for nrc in (0x11, 0x12):
            ctrl.set_nrc_override(sid=0xAA, nrc=nrc)
            assert _isotp_exchange(can_link, ECU_REQUEST_CAN_ID, b"\xaa")[-1] == bytes(
                (0x7F, 0xAA, nrc)
            )
            fallback = _isotp_exchange(can_link, ECU_REQUEST_CAN_ID, b"\xbf")[-1]
            assert fallback == init_bf

        ctrl.set_nrc_override(sid=0xAA, nrc=None)
        assert _isotp_exchange(can_link, ECU_REQUEST_CAN_ID, b"\xaa")[-1] == init_aa

    with VirtualEcuKlineLink(proc.host, proc.port) as kline_link:
        assert _ssm_kline_exchange(kline_link, b"\xbf") == init_bf
        assert _ssm_kline_exchange(kline_link, b"\xaa") == b"\x7f\xaa\x11"


def test_mock_cli_gate_file_handles_spaces_and_fails_on_timeout(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify E2E_GATE_FILE supports paths with spaces (env & quoted) and errors on timeout."""
    from lab.mock_cli_agent import GATE_DIR_ENV, GATE_FILE_TRIGGER, GATE_TIMEOUT_ENV
    from lab.mock_cli_agent._triggers import TurnCtx

    class _DummyIo:
        def wait_slow_turn(self, delay_s: float, _on_cancel: object) -> bool:
            time.sleep(min(delay_s, 0.02))
            return False

    spaced_dir = tmp_path / "dir with spaces"
    spaced_dir.mkdir(parents=True)

    # 1. NULZ_E2E_GATE_DIR + filename resolves safely inside a directory with spaces.
    gate_env = spaced_dir / "gate_env.release"
    gate_env.write_text("ok", encoding="utf-8")
    monkeypatch.setenv(GATE_DIR_ENV, str(spaced_dir))
    monkeypatch.setenv(GATE_TIMEOUT_ENV, "1.0")
    records_env: list[dict[str, object]] = []
    ctx_env = TurnCtx(
        engine="claude",
        argv=(),
        mcp_url="",
        bearer_token="",
        prompt=f"{GATE_FILE_TRIGGER}={gate_env.name} run",
        prefix="MOCK_OK",
        record_fn=lambda row: records_env.append(dict(row)),
    )
    cancelled_env = ctx_env.run_triggers(
        _DummyIo(),
        request_permission=lambda: "allow",
        on_cancel=lambda _m: False,
    )
    assert cancelled_env is False
    assert ctx_env.error_message == ""
    assert "GATE_RELEASED" in ctx_env.extra_lines

    # 2. Quoted absolute path with spaces also resolves without NULZ_E2E_GATE_DIR.
    monkeypatch.delenv(GATE_DIR_ENV, raising=False)
    gate_quoted = spaced_dir / "gate quoted.release"
    gate_quoted.write_text("ok", encoding="utf-8")
    ctx_quoted = TurnCtx(
        engine="claude",
        argv=(),
        mcp_url="",
        bearer_token="",
        prompt=f'{GATE_FILE_TRIGGER}="{gate_quoted}" run',
        prefix="MOCK_OK",
        record_fn=lambda _row: None,
    )
    cancelled_q = ctx_quoted.run_triggers(
        _DummyIo(),
        request_permission=lambda: "allow",
        on_cancel=lambda _m: False,
    )
    assert cancelled_q is False
    assert ctx_quoted.error_message == ""
    assert "GATE_RELEASED" in ctx_quoted.extra_lines

    # 3. Missing gate file times out with an explicit error instead of emitting GATE_RELEASED.
    monkeypatch.setenv(GATE_DIR_ENV, str(spaced_dir))
    monkeypatch.setenv(GATE_TIMEOUT_ENV, "0.12")
    records_to: list[dict[str, object]] = []
    ctx_to = TurnCtx(
        engine="claude",
        argv=(),
        mcp_url="",
        bearer_token="",
        prompt=f"{GATE_FILE_TRIGGER}=never_created.release run",
        prefix="MOCK_OK",
        record_fn=lambda row: records_to.append(dict(row)),
    )
    cancelled_to = ctx_to.run_triggers(
        _DummyIo(),
        request_permission=lambda: "allow",
        on_cancel=lambda _m: False,
    )
    assert cancelled_to is False
    assert "timed out" in ctx_to.error_message.lower()
    assert "GATE_RELEASED" not in ctx_to.extra_lines
    assert records_to and records_to[-1].get("error") == ctx_to.error_message
