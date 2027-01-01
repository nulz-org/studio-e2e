"""Unit and contract tests for Batch 2 bridge extensions, K-Line protocol, and VQ chassis sim."""

from __future__ import annotations

import json
import os
import struct
import subprocess
import time
from typing import TYPE_CHECKING, Any

from harness.app_launcher import BRIDGE_PLUGIN_DIR, REPO_ROOT
from harness.bridge_client import BridgeClient
from lab.virtual_ecu.protocol import VirtualEcuCore
from plugin_suites.vq.virtual_hitachi_chassis import (
    ABS_KLINE_TARGET_ADDR,
    AWD_KLINE_TARGET_ADDR,
)
from plugin_suites.vq.virtual_hitachi_ecu import (
    ABS_RX_CAN_ID,
    ABS_TX_CAN_ID,
    AWD_RX_CAN_ID,
    AWD_TX_CAN_ID,
    EPS_RX_CAN_ID,
    EPS_TX_CAN_ID,
    FOUR_WAS_MAIN_RX_CAN_ID,
    FOUR_WAS_MAIN_TX_CAN_ID,
    TCM_TX_CAN_ID,
    VQ_CTRL_TX_CAN_ID,
    VirtualHitachiVqCore,
)
from plugin_suites.vq.virtual_hitachi_ncs import STREAM_OPCODE_AUTOSTART, STREAM_OPCODE_START
from plugin_suites.vq.virtual_hitachi_ramtune import crc16_ccitt_false
from plugin_suites.vq.virtual_hitachi_watch import decode_kwp_frame, encode_kwp_frame

if TYPE_CHECKING:
    from pathlib import Path


def _build_6ff_cmd(opcode: int, arg0: int = 0) -> bytes:
    head = bytes((opcode & 0xFF, arg0 & 0xFF, 0, 0, 0, 0))
    return head + crc16_ccitt_false(head).to_bytes(2, "big")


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


def test_bridge_client_wait_for_dialog_and_wheel_phase_params() -> None:
    client = BridgeClient("127.0.0.1", 1, "tok")
    states = [
        {"active_modal": None, "open_dialogs": []},
        {
            "active_modal": None,
            "open_dialogs": [
                {"ui_id": "dialog.settings", "class": "SettingsDialog", "modal": False}
            ],
        },
        {"active_modal": None, "open_dialogs": []},
    ]
    calls: list[tuple[str, dict[str, Any]]] = []

    def _fake_call(
        method: str,
        params: dict[str, Any] | None = None,
        *,
        async_dispatch: bool = False,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        del async_dispatch, timeout
        calls.append((method, dict(params or {})))
        if method == "get_state":
            return states.pop(0) if states else {"active_modal": None, "open_dialogs": []}
        return {"ok": True}

    client.call = _fake_call  # type: ignore[method-assign]

    dlg = client.wait_for_dialog(ui_id="dialog.settings", modal=False, timeout=1.0)
    assert dlg["ui_id"] == "dialog.settings"
    assert dlg["modal"] is False
    client.wait_for_dialog_closed(ui_id="dialog.settings", timeout=1.0)

    # dismiss_all_dialogs uses dialog_action('reject_all') without requiring ui_id.
    states.extend(
        [
            {
                "active_modal": None,
                "open_dialogs": [{"ui_id": "", "class": "QDialog", "modal": False}],
            },
            {"active_modal": None, "open_dialogs": []},
        ]
    )
    client.dismiss_all_dialogs(timeout=1.0)
    assert any(m == "dialog_action" and p.get("action") == "reject_all" for m, p in calls)

    client.wheel(
        {"ui_id": "card.note"},
        angle_delta_y=-120,
        pixel_delta_y=-40,
        phase="begin",
    )
    wheel_method, wheel_params = calls[-1]
    assert wheel_method == "wheel"
    assert wheel_params["phase"] == "begin"
    assert wheel_params["pixel_delta_y"] == -40
    assert "pixel_delta_x" not in wheel_params


def test_virtual_ecu_iso14230_and_iso9141_kline_frames() -> None:
    core = VirtualEcuCore()
    core.state.rpm = 2400.0

    # ISO 14230 short-header Fast-Init 0x81 -> 0xC1 0xEF 0x8F.
    body_81 = bytes((0x81, 0x10, 0xF1, 0x81))
    req_81 = body_81 + bytes((sum(body_81) & 0xFF,))
    resp_81 = core.handle_kline_bytes(req_81)
    assert resp_81[:3] == bytes((0x83, 0xF1, 0x10))
    assert resp_81[3:6] == b"\xc1\xef\x8f"

    # ISO 14230 short-header ReadEcuId 0x1A 0x81 and sensitive SID 0x27 0x01.
    body_1a = bytes((0x82, 0x10, 0xF1, 0x1A, 0x81))
    resp_1a = core.handle_kline_bytes(body_1a + bytes((sum(body_1a) & 0xFF,)))
    assert resp_1a[3:5] == b"\x5a\x81"

    body_27 = bytes((0x82, 0x10, 0xF1, 0x27, 0x01))
    resp_27 = core.handle_kline_bytes(body_27 + bytes((sum(body_27) & 0xFF,)))
    assert resp_27[3:7] == b"\x67\x01\x11\x22"

    # ISO 9141 OBD-II RPM PID 01 0C.
    body_9141 = bytes((0x68, 0x6A, 0xF1, 0x01, 0x0C))
    resp_9141 = core.handle_kline_bytes(body_9141 + bytes((sum(body_9141) & 0xFF,)))
    assert resp_9141[:5] == b"\x48\x6b\x10\x41\x0c"
    assert struct.unpack(">H", resp_9141[5:7])[0] == round(2400.0 * 4.0)


def test_virtual_hitachi_stream_session_override_and_delayed_commands() -> None:
    core = VirtualHitachiVqCore()
    core.handle_control(
        "set_stream_state",
        {
            "vq_stream_enabled": True,
            "vq_autostart_enabled": True,
            "vq_autostart_auto_save": False,
            "vq_session_override": 0,
        },
    )
    # Sending AUTOSTART_OFF under session_override == 0 immediately stops streaming.
    core.handle_can_frame(VQ_CTRL_TX_CAN_ID, _build_6ff_cmd(STREAM_OPCODE_AUTOSTART, 0x00))
    assert core.state.vq_stream_enabled is False
    assert core.state.vq_autostart_enabled is False
    assert core.state.vq_autostart_saved is False

    # Delayed START stays off until delay elapses, then activates on broadcast_frames().
    core.handle_control("set_stream_state", {"vq_stream_cmd_delay_s": 0.05})
    core.handle_can_frame(VQ_CTRL_TX_CAN_ID, _build_6ff_cmd(STREAM_OPCODE_START))
    assert core.state.vq_stream_enabled is False
    time.sleep(0.06)
    frames = core.broadcast_frames()
    assert core.state.vq_stream_enabled is True
    assert any(cid == 0x6F8 for cid, _ in frames)


def test_virtual_hitachi_chassis_can_and_kline_modules() -> None:
    core = VirtualHitachiVqCore()

    # CAN AWD DID + bitmap + IO control + absent fail-fast.
    awd_bm = core.modules["awd"].handle_pdu(b"\x22\x11\x00", lambda: None)
    assert awd_bm is not None and awd_bm[:3] == b"\x62\x11\x00"
    awd_io = core.modules["awd"].handle_pdu(b"\x30\x00", lambda: None)
    assert awd_io is not None and awd_io[0] == 0x70 and (awd_io[2] & 0x80) != 0
    core.handle_control("set_chassis_state", {"module": "nissan.vq.awd", "absent": True})
    assert core.handle_can_frame(AWD_TX_CAN_ID, bytes((0x02, 0x10, 0xC0, 0, 0, 0, 0, 0))) == []
    core.handle_control("set_chassis_state", {"module": "nissan.vq.awd", "absent": False})

    # CAN ABS bank 0x20 routine 0x23 and EPS SpecB vs SpecA switching.
    abs_bm0 = core.modules["abs"].handle_pdu(b"\x31\x00", lambda: None)
    assert abs_bm0 is not None and (abs_bm0[5] & 0x01) == 0x01  # has_next bit set for RID 0x23
    eps_specb = core.modules["eps"].handle_pdu(b"\x30\x00", lambda: None)
    assert eps_specb is not None and eps_specb[2:6] != b"\x00\x00\x00\x00"
    core.handle_control("set_chassis_state", {"module": "nissan.vq.eps", "eps_spec_mode": "spec_a"})
    eps_30 = core.modules["eps"].handle_pdu(b"\x30\x00", lambda: None)
    eps_31 = core.modules["eps"].handle_pdu(b"\x31\x00", lambda: None)
    assert eps_30 is not None and eps_30[2:6] == b"\x00\x00\x00\x00"
    assert eps_31 is not None and (eps_31[2] & 0x80) != 0
    assert (ABS_RX_CAN_ID, AWD_RX_CAN_ID, EPS_RX_CAN_ID, FOUR_WAS_MAIN_RX_CAN_ID) == (
        0x760,
        0x768,
        0x762,
        0x773,
    )
    assert (ABS_TX_CAN_ID, EPS_TX_CAN_ID, FOUR_WAS_MAIN_TX_CAN_ID) == (0x740, 0x742, 0x753)

    # K-Line AWD 0x22 and ABS 0x28: Fast-Init, SID 0xA3 DTC, 0xAC batch + drop_0xac fallback.
    core.handle_control(
        "set_chassis_state",
        {"module": "nissan.vq.awd_kline", "dtcs": [[0x5802, 0x60]]},
    )
    req_81 = encode_kwp_frame(b"\x81", target=AWD_KLINE_TARGET_ADDR, source=0xF1)
    parsed_81 = decode_kwp_frame(core.handle_kline_bytes(req_81))
    assert parsed_81 is not None and parsed_81[2] == b"\xc1\xef\x8f"

    req_a3 = encode_kwp_frame(b"\xa3", target=AWD_KLINE_TARGET_ADDR, source=0xF1)
    parsed_a3 = decode_kwp_frame(core.handle_kline_bytes(req_a3))
    assert parsed_a3 is not None and parsed_a3[2] == b"\xe3\x01\x58\x02\x60"

    req_ac = encode_kwp_frame(b"\xac\x81\x02\x11\x10", target=AWD_KLINE_TARGET_ADDR, source=0xF1)
    parsed_ac = decode_kwp_frame(core.handle_kline_bytes(req_ac))
    assert parsed_ac is not None and parsed_ac[2] == b"\xec\x81"
    req_21 = encode_kwp_frame(b"\x21\x81\x04\x01", target=AWD_KLINE_TARGET_ADDR, source=0xF1)
    parsed_21 = decode_kwp_frame(core.handle_kline_bytes(req_21))
    assert parsed_21 is not None and parsed_21[2] == b"\x61\x81\x2d"

    core.handle_control("set_chassis_state", {"module": "nissan.vq.abs_kline", "absent": True})
    req_abs = encode_kwp_frame(b"\x81", target=ABS_KLINE_TARGET_ADDR, source=0xF1)
    assert core.handle_kline_bytes(req_abs) == b""

    # Absent TCM CAN must not emit ISO-TP Flow Control (0x30) on a First Frame (0x10 ...).
    core.handle_control("set_chassis_state", {"module": "nissan.vq.tcm_can", "absent": True})
    assert core.handle_can_frame(TCM_TX_CAN_ID, bytes((0x10, 0x0A, 0x22, 0x11, 0, 0, 0, 0))) == []
    core.handle_control("set_chassis_state", {"module": "nissan.vq.tcm_can", "absent": False})

    # set_module_dtcs clear_reject_pdus/clear_logs and snapshot() cover kline_chassis & tcm_can.
    core.handle_control(
        "set_module_dtcs",
        {
            "module": "nissan.vq.awd_kline",
            "dtcs": [[0x5802, 0x60]],
            "clear_reject_pdus": {"14FF00": 0x12},
            "clear_logs": True,
        },
    )
    req_clr_reject = encode_kwp_frame(b"\x14\xff\x00", target=AWD_KLINE_TARGET_ADDR, source=0xF1)
    parsed_clr = decode_kwp_frame(core.handle_kline_bytes(req_clr_reject))
    assert parsed_clr is not None and parsed_clr[2] == b"\x7f\x14\x12"
    clear_logs = core.snapshot()["module_clear_pdu_logs"]
    assert "tcm_can" in clear_logs and "awd_kline" in clear_logs
    assert clear_logs["awd_kline"] == ["14FF00"]


def test_bridge_open_dialogs_tabbar_window_and_wheel_phase_contract(
    studio_dir: Path,
    studio_python: Path,
) -> None:
    plugin_root = BRIDGE_PLUGIN_DIR / "nulz_e2e_bridge"
    script = r"""
import json, os
os.environ["QT_QPA_PLATFORM"] = "offscreen"

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication, QDialog, QMainWindow, QPushButton, QTabBar

from nulz_e2e_bridge.actions import dispatch_action


class _ElidedBtn(QPushButton):
    def displayed_text(self) -> str:
        return "Sho..."

    def is_elided(self) -> bool:
        return True


def main() -> None:
    app = QApplication.instance() or QApplication([])
    win = QMainWindow()
    win.resize(640, 480)
    tb = QTabBar(win)
    tb.setProperty("ui_id", "test.tabbar")
    for idx in range(5):
        tb.addTab(f"Tab {idx}")
    tb.resize(120, 28)
    btn = _ElidedBtn("Long Button Label", win)
    btn.setProperty("ui_id", "test.elided_btn")
    win.show()
    app.processEvents()

    dlg = QDialog(win)
    dlg.setProperty("ui_id", "test.modeless_dlg")
    dlg.setModal(False)
    dlg.setMinimumWidth(420)
    dlg.resize(440, 300)
    dlg.show()
    app.processEvents()

    state = dispatch_action("get_state", win, {})
    tb_info = dispatch_action("get_widget_info", win, {"locator": {"ui_id": "test.tabbar"}})
    btn_info = dispatch_action("get_widget_info", win, {"locator": {"ui_id": "test.elided_btn"}})
    wheel_res = dispatch_action(
        "wheel",
        win,
        {
            "locator": {"ui_id": "test.tabbar"},
            "angle_delta_y": -120,
            "pixel_delta_y": -30,
            "phase": "begin",
        },
    )
    bad_phase_err = ""
    try:
        dispatch_action(
            "wheel",
            win,
            {"locator": {"ui_id": "test.tabbar"}, "phase": "bogus_phase"},
        )
    except Exception as exc:
        bad_phase_err = str(exc)

    untagged_dlg = QDialog(win)
    untagged_dlg.setModal(False)
    untagged_dlg.show()
    app.processEvents()
    reject_all_res = dispatch_action("dialog_action", win, {"action": "reject_all"})
    state_after_reject = dispatch_action("get_state", win, {})
    win.close()
    print(json.dumps({
        "active_modal": state["active_modal"],
        "open_dialogs": state["open_dialogs"],
        "tb_texts": tb_info["tab_texts"],
        "tb_rects_len": len(tb_info["tab_rects"]),
        "btn_elided": btn_info["is_elided"],
        "btn_displayed": btn_info["displayed_text"],
        "wheel_phase": wheel_res["phase"],
        "wheel_py": wheel_res["pixel_delta_y"],
        "bad_phase_err": bad_phase_err,
        "reject_all_closed": reject_all_res["closed"],
        "open_after_reject": state_after_reject["open_dialogs"],
    }))


if __name__ == "__main__":
    main()
"""
    env = dict(os.environ)
    existing_py = env.get("PYTHONPATH", "")
    parts = [p for p in existing_py.split(os.pathsep) if p] if existing_py else []
    env["PYTHONPATH"] = os.pathsep.join([str(REPO_ROOT), str(plugin_root), str(studio_dir), *parts])
    env["QT_QPA_PLATFORM"] = "offscreen"
    proc = subprocess.run(
        [str(studio_python), "-c", script],
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert proc.returncode == 0, f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"
    data = json.loads(proc.stdout.strip().splitlines()[-1])
    assert data["active_modal"] is None
    assert len(data["open_dialogs"]) == 1
    dlg = data["open_dialogs"][0]
    assert dlg["ui_id"] == "test.modeless_dlg"
    assert dlg["modal"] is False
    assert dlg["minimum_width"] == 420
    assert "frame_geometry" in dlg and "screen_available_geometry" in dlg
    assert data["tb_texts"] == [f"Tab {i}" for i in range(5)]
    assert data["tb_rects_len"] == 5
    assert data["btn_elided"] is True and data["btn_displayed"] == "Sho..."
    assert data["wheel_phase"] == "begin" and data["wheel_py"] == -30
    assert "unknown wheel phase" in data["bad_phase_err"].lower()
    assert data["reject_all_closed"] >= 2
    assert data["open_after_reject"] == []
