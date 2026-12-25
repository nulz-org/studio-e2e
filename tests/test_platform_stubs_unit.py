"""Standalone unit tests for Phase 5 J2534, USB, and external sensor stubs."""

from __future__ import annotations

import ctypes
import errno
import json
import select
import socket
import struct
import sys
import time
from contextlib import contextmanager
from typing import TYPE_CHECKING, Any, cast

import pytest

from lab.external_sensors import (
    PtySerialEmitter,
    UdpJsonSensorEmitter,
    encode_aem_uego_serial_line,
    encode_aem_xseries_can_frame,
    encode_innovate_mts_packet,
    encode_nmea_gga,
    encode_nmea_rmc,
)
from lab.j2534_mock import has_compiler
from lab.j2534_mock.build import MOCK_PASSTHRU_DEF, build_mock_passthru, read_pe_bitness
from lab.usb_stubs import VirtualGsUsbDevice, VirtualSm2UsbDevice
from lab.usb_stubs import gs_usb_stub as gs
from lab.usb_stubs import sm2_stub as sm2
from lab.virtual_ecu.client import VirtualEcuControlClient
from lab.virtual_ecu.protocol_ssm import (
    SSM_ECU_DST,
    SSM_TESTER_SRC,
    decode_ssm_kline_packet,
    encode_ssm_kline_packet,
)
from lab.virtual_ecu.protocol_state import DEFAULT_VIN
from lab.virtual_ecu.server import VirtualEcuServer

if TYPE_CHECKING:
    from collections.abc import Generator, Sequence
    from pathlib import Path

_EXPECTED_PASSTHRU_EXPORTS = [
    "PassThruOpen",
    "PassThruClose",
    "PassThruConnect",
    "PassThruDisconnect",
    "PassThruReadMsgs",
    "PassThruWriteMsgs",
    "PassThruStartMsgFilter",
    "PassThruStopMsgFilter",
    "PassThruIoctl",
    "PassThruGetLastError",
]

_PROTO_ISO9141, _PROTO_CAN, _PROTO_ISO15765 = 3, 5, 6
_FLAG_ISO15765_FRAME_PAD = 0x40
_FILTER_PASS, _FILTER_BLOCK, _FILTER_FLOW_CONTROL = 1, 2, 3
_IOCTL_GET_CONFIG, _IOCTL_SET_CONFIG, _IOCTL_READ_VBATT = 0x01, 0x02, 0x03
_IOCTL_FIVE_BAUD_INIT, _IOCTL_FAST_INIT = 0x04, 0x05
_CFG_DATA_RATE, _CFG_LOOPBACK, _CFG_P1_MAX, _CFG_P3_MIN, _CFG_P4_MIN = 0x01, 0x03, 0x07, 0x0A, 0x0C
_STATUS_NOERROR, _ERR_DEVICE_NOT_CONNECTED, _ERR_BUFFER_EMPTY = 0, 0x08, 0x10
_MAX_J2534_DATA_LEN = 4128
_EXPECTED_VIN_PDU = b"\x49\x02\x01" + DEFAULT_VIN.encode("ascii")


class _PassThruMsg(ctypes.Structure):
    _fields_ = [
        ("ProtocolID", ctypes.c_uint32),
        ("RxStatus", ctypes.c_uint32),
        ("TxFlags", ctypes.c_uint32),
        ("Timestamp", ctypes.c_uint32),
        ("DataSize", ctypes.c_uint32),
        ("ExtraDataIndex", ctypes.c_uint32),
        ("Data", ctypes.c_uint8 * _MAX_J2534_DATA_LEN),
    ]


class _SConfig(ctypes.Structure):
    _fields_ = [("Parameter", ctypes.c_uint32), ("Value", ctypes.c_uint32)]


class _SConfigList(ctypes.Structure):
    _fields_ = [("NumOfParams", ctypes.c_uint32), ("ConfigPtr", ctypes.POINTER(_SConfig))]


class _SByteArray(ctypes.Structure):
    _fields_ = [("NumOfBytes", ctypes.c_uint32), ("BytePtr", ctypes.POINTER(ctypes.c_uint8))]


@contextmanager
def _running_ecu() -> Generator[VirtualEcuServer]:
    ecu = VirtualEcuServer(host="127.0.0.1", port=0, broadcast_hz=0.0)
    ecu.start()
    try:
        yield ecu
    finally:
        ecu.stop()


def _make_pe_blob(machine: int, *, pe_offset: int = 0x40, pe_sig: bytes = b"PE\x00\x00") -> bytes:
    dos = bytearray(pe_offset)
    dos[0:2] = b"MZ"
    struct.pack_into("<I", dos, 0x3C, pe_offset)
    return bytes(dos) + pe_sig + struct.pack("<H", machine)


def _bind_passthru_library(lib_path: Path):
    lib = ctypes.WinDLL(str(lib_path)) if sys.platform == "win32" else ctypes.CDLL(str(lib_path))
    u32, u32p = ctypes.c_uint32, ctypes.POINTER(ctypes.c_uint32)
    msgp = ctypes.POINTER(_PassThruMsg)
    specs = {
        "PassThruOpen": [ctypes.c_void_p, u32p],
        "PassThruClose": [u32],
        "PassThruConnect": [u32, u32, u32, u32, u32p],
        "PassThruDisconnect": [u32],
        "PassThruReadMsgs": [u32, msgp, u32p, u32],
        "PassThruWriteMsgs": [u32, msgp, u32p, u32],
        "PassThruStartMsgFilter": [u32, u32, msgp, msgp, msgp, u32p],
        "PassThruStopMsgFilter": [u32, u32],
        "PassThruIoctl": [u32, u32, ctypes.c_void_p, ctypes.c_void_p],
        "PassThruGetLastError": [ctypes.c_char_p],
    }
    for name, argtypes in specs.items():
        fn = getattr(lib, name)
        fn.argtypes = argtypes
        fn.restype = ctypes.c_long
    return lib


def _pt_msg(proto: int, data: bytes, *, tx_flags: int = 0) -> _PassThruMsg:
    msg = _PassThruMsg()
    msg.ProtocolID, msg.TxFlags, msg.DataSize = proto, tx_flags, len(data)
    for idx, byte in enumerate(data):
        msg.Data[idx] = byte
    return msg


def _pt_can_msg(proto: int, can_id: int, payload: bytes = b"", *, tx_flags: int = 0):
    return _pt_msg(proto, struct.pack(">I", can_id) + payload, tx_flags=tx_flags)


def _gs_ctrl_in(dev: VirtualGsUsbDevice, b_req: int, length: int) -> bytes:
    res = dev.ctrl_transfer(gs._USB_REQ_VENDOR_IFACE_IN, b_req, 0, 0, length)
    assert not isinstance(res, int)
    return bytes(res)


def _gs_ctrl_out(dev: VirtualGsUsbDevice, b_req: int, payload: bytes) -> int:
    res = dev.ctrl_transfer(gs._USB_REQ_VENDOR_IFACE_OUT, b_req, 0, 0, payload)
    assert isinstance(res, int)
    return res


def _sm2_packet(code: int, payload: bytes = b"") -> bytes:
    length = len(payload)
    chk = (code + (length & 0xFF) + ((length >> 8) & 0xFF) + 0x55) & 0xFF
    return sm2._HEADER_STRUCT.pack(code, length, chk) + payload


def _sm2_exchange(dev: VirtualSm2UsbDevice, opcode: int, payload: bytes = b"") -> tuple[int, bytes]:
    tx = _sm2_packet(opcode, payload)
    assert dev.write(sm2.SM2_EP_OUT, tx) == len(tx)
    buf = bytearray()
    while len(buf) < sm2._HEADER_SIZE:
        buf.extend(dev.read(sm2.SM2_EP_IN, 64, timeout=1500))
    status, length, chk = sm2._HEADER_STRUCT.unpack_from(buf, 0)
    assert chk == sm2._header_checksum(status, length)
    while len(buf) < sm2._HEADER_SIZE + length:
        buf.extend(dev.read(sm2.SM2_EP_IN, 64, timeout=1500))
    return int(status), bytes(buf[sm2._HEADER_SIZE : sm2._HEADER_SIZE + length])


def _sm2_can_block(
    *, enabled: bool, filters: Sequence[tuple[int, int, int, int, int]] = ()
) -> bytes:
    hdr = sm2._CAN_HEADER_FIXED_STRUCT.pack(
        int(enabled), 2, 0, 0, 500_000, 0, len(filters), 0, 1000, 1000, 0, b"\x00" * 4
    )
    out = bytearray(hdr) + bytearray(sm2._CAN_PERIODIC_AREA_SIZE)
    for flt_type, mask_id, pattern_id, fc_id, pad_byte in filters:
        out.extend(
            sm2._CAN_FILTER_STRUCT.pack(
                mask_id, pattern_id, 0, 0, flt_type, 0, fc_id, *([0] * 15), pad_byte
            )
        )
    return bytes(out)


def _sm2_cfg0(*, vprog_mv: int = 0, vprog_mask: int = 0, suart_baud: int = 10400) -> bytes:
    prefix = bytearray(sm2._CFG0_GLOBAL_PREFIX_SIZE)
    prefix[1] = 0x01
    struct.pack_into("<HHH", prefix, 0x09, vprog_mv, vprog_mask, 0)
    struct.pack_into("<BI", prefix, sm2._CFG0_SUART_OFFSET, 1, suart_baud)
    return bytes(prefix) + _sm2_can_block(enabled=True)


def _verify_nmea_checksum(sentence: bytes) -> str:
    assert sentence.startswith(b"$") and sentence.endswith(b"\r\n")
    body, sep, hex_cs = sentence[1:-2].decode("ascii").partition("*")
    assert sep == "*"
    computed = 0
    for ch in body:
        computed ^= ord(ch)
    assert int(hex_cs, 16) == computed
    return body


def test_j2534_pe_bitness_reader_and_def_exports(tmp_path: Path):
    cases = {
        "m32.dll": (_make_pe_blob(0x014C), 32),
        "m64.dll": (_make_pe_blob(0x8664), 64),
        "marm64.dll": (_make_pe_blob(0xAA64), 64),
        "bad_dos.dll": (b"XX" + bytes(80), None),
        "bad_pe.dll": (_make_pe_blob(0x014C, pe_sig=b"PX\x00\x00"), None),
        "trunc.dll": (b"MZ\x00", None),
        "ia64.dll": (_make_pe_blob(0x0200), None),
    }
    for name, (blob, expected) in cases.items():
        path = tmp_path / name
        path.write_bytes(blob)
        assert read_pe_bitness(path) == expected
    assert read_pe_bitness(tmp_path / "missing.dll") is None

    lines = [line.strip() for line in MOCK_PASSTHRU_DEF.read_text(encoding="utf-8").splitlines()]
    exports = [line for line in lines[lines.index("EXPORTS") + 1 :] if line]
    assert exports == _EXPECTED_PASSTHRU_EXPORTS
    assert all("@" not in sym and not sym.startswith("_") for sym in exports)
    assert isinstance(has_compiler("auto"), bool)
    with pytest.raises(ValueError, match="Unsupported build target"):
        has_compiler(cast("Any", "invalid-target"))


def _exercise_j2534_can(lib, dev_id: int, ecu: VirtualEcuServer) -> None:
    ch = ctypes.c_uint32(0)
    assert lib.PassThruConnect(dev_id, _PROTO_CAN, 0, 500_000, ctypes.byref(ch)) == _STATUS_NOERROR
    try:
        flt_pass, flt_block = ctypes.c_uint32(0), ctypes.c_uint32(0)
        for ftype, mask_id, pat_id, out_flt in (
            (_FILTER_PASS, 0x7F0, 0x7E0, flt_pass),
            (_FILTER_BLOCK, 0x7FF, 0x7E9, flt_block),
        ):
            m_msg, p_msg = _pt_can_msg(_PROTO_CAN, mask_id), _pt_can_msg(_PROTO_CAN, pat_id)
            st = lib.PassThruStartMsgFilter(
                ch.value,
                ftype,
                ctypes.byref(m_msg),
                ctypes.byref(p_msg),
                None,
                ctypes.byref(out_flt),
            )
            assert st == _STATUS_NOERROR

        with VirtualEcuControlClient(ecu.host, ecu.port) as ctrl:
            ctrl.inject_frame(0x7E9, b"\x01\x02\x03\x04\x05\x06\x07\x08")
        req = _pt_can_msg(_PROTO_CAN, 0x7DF, b"\x02\x01\x0c\x00\x00\x00\x00\x00")
        n_tx = ctypes.c_uint32(1)
        assert lib.PassThruWriteMsgs(ch.value, ctypes.byref(req), ctypes.byref(n_tx), 1000) == 0
        assert n_tx.value == 1

        rx, n_rx = _PassThruMsg(), ctypes.c_uint32(1)
        assert lib.PassThruReadMsgs(ch.value, ctypes.byref(rx), ctypes.byref(n_rx), 1500) == 0
        assert n_rx.value == 1
        assert struct.unpack(">I", bytes(rx.Data[:4]))[0] == 0x7E8
        assert bytes(rx.Data[4:7]) == b"\x04\x41\x0c"

        n_rx = ctypes.c_uint32(1)
        st = lib.PassThruReadMsgs(ch.value, ctypes.byref(rx), ctypes.byref(n_rx), 80)
        assert st == _ERR_BUFFER_EMPTY and n_rx.value == 0
        assert lib.PassThruStopMsgFilter(ch.value, flt_block.value) == _STATUS_NOERROR
    finally:
        assert lib.PassThruDisconnect(ch.value) == _STATUS_NOERROR


def _exercise_j2534_isotp(lib, dev_id: int) -> None:
    ch = ctypes.c_uint32(0)
    st = lib.PassThruConnect(dev_id, _PROTO_ISO15765, 0, 500_000, ctypes.byref(ch))
    assert st == _STATUS_NOERROR
    try:
        flt_id = ctypes.c_uint32(0)
        mask, pat = _pt_can_msg(_PROTO_ISO15765, 0x7FF), _pt_can_msg(_PROTO_ISO15765, 0x7E8)
        fc = _pt_can_msg(_PROTO_ISO15765, 0x7E0)
        st = lib.PassThruStartMsgFilter(
            ch.value,
            _FILTER_FLOW_CONTROL,
            ctypes.byref(mask),
            ctypes.byref(pat),
            ctypes.byref(fc),
            ctypes.byref(flt_id),
        )
        assert st == _STATUS_NOERROR

        req = _pt_can_msg(_PROTO_ISO15765, 0x7E0, b"\x09\x02", tx_flags=_FLAG_ISO15765_FRAME_PAD)
        n_tx = ctypes.c_uint32(1)
        assert lib.PassThruWriteMsgs(ch.value, ctypes.byref(req), ctypes.byref(n_tx), 1000) == 0
        rx, n_rx = _PassThruMsg(), ctypes.c_uint32(1)
        assert lib.PassThruReadMsgs(ch.value, ctypes.byref(rx), ctypes.byref(n_rx), 1500) == 0
        assert n_rx.value == 1
        assert struct.unpack(">I", bytes(rx.Data[:4]))[0] == 0x7E8
        assert bytes(rx.Data[4 : rx.DataSize]) == _EXPECTED_VIN_PDU
    finally:
        assert lib.PassThruDisconnect(ch.value) == _STATUS_NOERROR


def _exercise_j2534_iso9141(lib, dev_id: int) -> None:
    ch = ctypes.c_uint32(0)
    st = lib.PassThruConnect(dev_id, _PROTO_ISO9141, 0, 10_400, ctypes.byref(ch))
    assert st == _STATUS_NOERROR
    try:
        expected = [
            (_CFG_DATA_RATE, 4800),
            (_CFG_LOOPBACK, 1),
            (_CFG_P1_MAX, 25),
            (_CFG_P3_MIN, 60),
            (_CFG_P4_MIN, 7),
        ]
        set_arr = (_SConfig * 5)(*(_SConfig(p, v) for p, v in expected))
        set_list = _SConfigList(5, set_arr)
        assert lib.PassThruIoctl(ch.value, _IOCTL_SET_CONFIG, ctypes.byref(set_list), None) == 0
        get_arr = (_SConfig * 5)(*(_SConfig(p, 0) for p, _ in expected))
        get_list = _SConfigList(5, get_arr)
        assert lib.PassThruIoctl(ch.value, _IOCTL_GET_CONFIG, ctypes.byref(get_list), None) == 0
        assert [(it.Parameter, it.Value) for it in get_arr] == expected

        key_buf = (ctypes.c_uint8 * 2)()
        key_arr = _SByteArray(2, key_buf)
        st = lib.PassThruIoctl(ch.value, _IOCTL_FIVE_BAUD_INIT, None, ctypes.byref(key_arr))
        assert st == _STATUS_NOERROR and bytes(key_buf[: key_arr.NumOfBytes]) == b"\x08\x08"

        fi_in, fi_out = _pt_msg(_PROTO_ISO9141, b"\x81\x10\xf0\x81"), _PassThruMsg()
        st = lib.PassThruIoctl(
            ch.value, _IOCTL_FAST_INIT, ctypes.byref(fi_in), ctypes.byref(fi_out)
        )
        assert st == _STATUS_NOERROR
        assert bytes(fi_out.Data[: fi_out.DataSize]) == b"\x83\xf0\x10\xc1\xe9\x8f"

        ssm_wire = encode_ssm_kline_packet(b"\xbf", dst=SSM_ECU_DST, src=SSM_TESTER_SRC)
        ssm_req, n_tx = _pt_msg(_PROTO_ISO9141, ssm_wire), ctypes.c_uint32(1)
        st = lib.PassThruWriteMsgs(ch.value, ctypes.byref(ssm_req), ctypes.byref(n_tx), 1000)
        assert st == _STATUS_NOERROR
        rx, n_rx = _PassThruMsg(), ctypes.c_uint32(1)
        assert lib.PassThruReadMsgs(ch.value, ctypes.byref(rx), ctypes.byref(n_rx), 1500) == 0
        dst, src, payload = decode_ssm_kline_packet(bytes(rx.Data[: rx.DataSize]))
        assert (dst, src) == (SSM_TESTER_SRC, SSM_ECU_DST) and payload[0] == 0xFF
    finally:
        assert lib.PassThruDisconnect(ch.value) == _STATUS_NOERROR


def _exercise_j2534_disconnect(lib) -> None:
    with _running_ecu() as ecu2:
        dev_id = ctypes.c_uint32(0)
        addr_bytes = f"{ecu2.host}:{ecu2.port}".encode("ascii")
        assert lib.PassThruOpen(addr_bytes, ctypes.byref(dev_id)) == _STATUS_NOERROR
        try:
            ch_can = ctypes.c_uint32(0)
            ch_kline = ctypes.c_uint32(0)
            assert (
                lib.PassThruConnect(dev_id.value, _PROTO_CAN, 0, 500_000, ctypes.byref(ch_can))
                == _STATUS_NOERROR
            )
            assert (
                lib.PassThruConnect(dev_id.value, _PROTO_ISO9141, 0, 10_400, ctypes.byref(ch_kline))
                == _STATUS_NOERROR
            )
            ecu2.stop()

            rx, n_rx = _PassThruMsg(), ctypes.c_uint32(1)
            st = lib.PassThruReadMsgs(ch_can.value, ctypes.byref(rx), ctypes.byref(n_rx), 1500)
            assert st == _ERR_DEVICE_NOT_CONNECTED and n_rx.value == 0

            rx, n_rx = _PassThruMsg(), ctypes.c_uint32(1)
            st = lib.PassThruReadMsgs(ch_kline.value, ctypes.byref(rx), ctypes.byref(n_rx), 1500)
            assert st == _ERR_DEVICE_NOT_CONNECTED and n_rx.value == 0
        finally:
            assert lib.PassThruClose(dev_id.value) == _STATUS_NOERROR


@pytest.mark.skipif(
    not has_compiler("auto"),
    reason="no C compiler available to build mock_passthru",
)
def test_j2534_mock_compiled_library_against_virtual_ecu(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    ext_map = {"win32": ".dll", "darwin": ".dylib"}
    lib_path = build_mock_passthru(
        tmp_path / f"mock_passthru{ext_map.get(sys.platform, '.so')}", target="auto"
    )
    if sys.platform == "win32" and struct.calcsize("P") * 8 != 32:
        assert read_pe_bitness(lib_path) == 32
        return
    lib = _bind_passthru_library(lib_path)

    monkeypatch.delenv("NULZ_E2E_VIRTUAL_ECU_ADDR", raising=False)
    dev_id = ctypes.c_uint32(0)
    assert lib.PassThruOpen(None, ctypes.byref(dev_id)) != _STATUS_NOERROR
    err_buf = ctypes.create_string_buffer(80)
    assert lib.PassThruGetLastError(err_buf) == _STATUS_NOERROR
    assert err_buf.value.decode("ascii").strip()

    with _running_ecu() as ecu:
        addr_bytes = f"{ecu.host}:{ecu.port}".encode("ascii")
        assert lib.PassThruOpen(addr_bytes, ctypes.byref(dev_id)) == _STATUS_NOERROR
        try:
            with VirtualEcuControlClient(ecu.host, ecu.port) as ctrl:
                ctrl.set_vbat(13.75)
            vbatt_mv = ctypes.c_uint32(0)
            st = lib.PassThruIoctl(dev_id.value, _IOCTL_READ_VBATT, None, ctypes.byref(vbatt_mv))
            assert st == _STATUS_NOERROR and vbatt_mv.value == 13750

            _exercise_j2534_can(lib, dev_id.value, ecu)
            _exercise_j2534_isotp(lib, dev_id.value)
            _exercise_j2534_iso9141(lib, dev_id.value)
        finally:
            assert lib.PassThruClose(dev_id.value) == _STATUS_NOERROR

    _exercise_j2534_disconnect(lib)


def test_virtual_gs_usb_device_wire_protocol_and_disconnect():
    obd_rpm = b"\x02\x01\x0c\x00\x00\x00\x00\x00"
    tx_20 = gs._FRAME_NO_TS_STRUCT.pack(7, 0x7DF, 8, 0, 0, 0, obd_rpm)
    with _running_ecu() as ecu, VirtualGsUsbDevice(host=ecu.host, port=ecu.port) as dev:
        bt_vals = gs._BT_CONST_STRUCT.unpack(_gs_ctrl_in(dev, gs._BREQ_BT_CONST, 40))
        assert bt_vals[0] & gs._GS_CAN_FEATURE_LISTEN_ONLY
        assert bt_vals[0] & gs._GS_CAN_FEATURE_HW_TIMESTAMP
        assert _gs_ctrl_out(dev, gs._BREQ_HOST_FORMAT, gs._HOST_FORMAT_STRUCT.pack(0xBEEF)) == 4
        bt_payload = gs._BITTIMING_STRUCT.pack(1, 12, 2, 2, 6)
        assert _gs_ctrl_out(dev, gs._BREQ_BITTIMING, bt_payload) == 20

        # Raw 20-byte CAN frame without HW timestamps.
        _gs_ctrl_out(dev, gs._BREQ_MODE, gs._MODE_STRUCT.pack(gs._GS_CAN_MODE_START, 0))
        assert dev.write(gs.GS_USB_EP_OUT, tx_20) == 20
        echo_20 = gs._FRAME_NO_TS_STRUCT.unpack(bytes(dev.read(gs.GS_USB_EP_IN, 64, timeout=1500)))
        rx_20 = gs._FRAME_NO_TS_STRUCT.unpack(bytes(dev.read(gs.GS_USB_EP_IN, 64, timeout=1500)))
        assert (echo_20[0], echo_20[1]) == (7, 0x7DF)
        assert (rx_20[0], rx_20[1]) == (gs._GS_USB_NONE_ECHO_ID, 0x7E8)
        assert rx_20[6][1:3] == b"\x41\x0c"

        # Raw 24-byte CAN frame with HW timestamps.
        _gs_ctrl_out(
            dev,
            gs._BREQ_MODE,
            gs._MODE_STRUCT.pack(gs._GS_CAN_MODE_START, gs._GS_CAN_FEATURE_HW_TIMESTAMP),
        )
        tx_24 = gs._FRAME_TS_STRUCT.pack(9, 0x7DF, 8, 0, 0, 0, obd_rpm, 0)
        assert dev.write(gs.GS_USB_EP_OUT, tx_24) == 24
        echo_24 = gs._FRAME_TS_STRUCT.unpack(bytes(dev.read(gs.GS_USB_EP_IN, 64, timeout=1500)))
        rx_24 = gs._FRAME_TS_STRUCT.unpack(bytes(dev.read(gs.GS_USB_EP_IN, 64, timeout=1500)))
        assert (echo_24[0], echo_24[1]) == (9, 0x7DF)
        assert (rx_24[0], rx_24[1]) == (gs._GS_USB_NONE_ECHO_ID, 0x7E8)
        assert rx_24[6][1:3] == b"\x41\x0c" and rx_24[7] >= echo_24[7]

        # RESET followed by START + HW ISO-TP multi-frame VIN and NRC 0x78 handling.
        _gs_ctrl_out(dev, gs._BREQ_MODE, gs._MODE_STRUCT.pack(gs._GS_CAN_MODE_RESET, 0))
        _gs_ctrl_out(dev, gs._BREQ_MODE, gs._MODE_STRUCT.pack(gs._GS_CAN_MODE_START, 0))
        info_before = gs._ISOTP_INFO_STRUCT.unpack(_gs_ctrl_in(dev, gs._BREQ_ISOTP_INFO, 16))
        assert info_before[0] == gs._GS_ISOTP_MAGIC
        assert info_before[1] == gs._GS_ISOTP_PROTOCOL_VER and info_before[4] == 0

        cfg_flags = (
            gs._GS_ISOTP_CFG_ENABLE | gs._GS_ISOTP_CFG_PAD_ENABLE | gs._GS_ISOTP_CFG_HANDLE_NRC78
        )
        cfg_on = gs._ISOTP_CONFIG_STRUCT.pack(
            0x7E0, 0x7E8, cfg_flags, 0, 0, 0, 10, 1000, 1000, 5000, 30000
        )
        _gs_ctrl_out(dev, gs._BREQ_ISOTP_CONFIG, cfg_on)
        assert dev.isotp_active is True
        assert gs._ISOTP_INFO_STRUCT.unpack(_gs_ctrl_in(dev, gs._BREQ_ISOTP_INFO, 16))[4] == 1

        req_vin = (
            gs._ISOTP_HDR_STRUCT.pack(gs._GS_ISOTP_PKT_MAGIC, 3, gs._CMD_REQUEST, 2, 2000)
            + b"\x09\x02"
        )
        dev.write(gs.GS_USB_EP_OUT, req_vin)
        raw_resp = bytes(dev.read(gs.GS_USB_EP_IN, 512, timeout=2000))
        hdr = gs._ISOTP_HDR_STRUCT.unpack_from(raw_resp, 0)
        assert hdr[:3] == (gs._GS_ISOTP_PKT_MAGIC, 3, gs._OK)
        assert raw_resp[8 : 8 + hdr[3]] == _EXPECTED_VIN_PDU

        with VirtualEcuControlClient(ecu.host, ecu.port) as ctrl:
            ctrl.set_fault(nrc78_sid=0x09, nrc78_count=2)
            dev.write(gs.GS_USB_EP_OUT, req_vin)
            raw_nrc = bytes(dev.read(gs.GS_USB_EP_IN, 512, timeout=2000))
            hdr_nrc = gs._ISOTP_HDR_STRUCT.unpack_from(raw_nrc, 0)
            assert hdr_nrc[:3] == (gs._GS_ISOTP_PKT_MAGIC, 3, gs._OK)
            assert raw_nrc[8 : 8 + hdr_nrc[3]] == _EXPECTED_VIN_PDU
            assert ctrl.get_stats()["stats"]["nrc78_emitted"] == 1

            cfg_no_nrc = gs._ISOTP_CONFIG_STRUCT.pack(
                0x7E0,
                0x7E8,
                gs._GS_ISOTP_CFG_ENABLE | gs._GS_ISOTP_CFG_PAD_ENABLE,
                0,
                0,
                0,
                10,
                1000,
                1000,
                5000,
                30000,
            )
            _gs_ctrl_out(dev, gs._BREQ_ISOTP_CONFIG, cfg_no_nrc)
            dev.write(gs.GS_USB_EP_OUT, req_vin)
            raw_78 = bytes(dev.read(gs.GS_USB_EP_IN, 512, timeout=2000))
            hdr_78 = gs._ISOTP_HDR_STRUCT.unpack_from(raw_78, 0)
            assert hdr_78[:3] == (gs._GS_ISOTP_PKT_MAGIC, 3, gs._OK)
            assert raw_78[8 : 8 + hdr_78[3]] == b"\x7f\x09\x78"
            assert ctrl.get_stats()["stats"]["nrc78_emitted"] == 2

        _gs_ctrl_out(dev, gs._BREQ_ISOTP_RESET, b"")
        cfg_off = gs._ISOTP_CONFIG_STRUCT.pack(0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0)
        _gs_ctrl_out(dev, gs._BREQ_ISOTP_CONFIG, cfg_off)
        assert dev.isotp_active is False

        # Listen-only mode rejects TX with EPERM, and switching back to normal mode keeps RX alive.
        _gs_ctrl_out(
            dev,
            gs._BREQ_MODE,
            gs._MODE_STRUCT.pack(gs._GS_CAN_MODE_START, gs._GS_CAN_FEATURE_LISTEN_ONLY),
        )
        assert dev.listen_only is True
        with pytest.raises(OSError) as perm_exc:
            dev.write(gs.GS_USB_EP_OUT, tx_20)
        assert perm_exc.value.errno == errno.EPERM

        _gs_ctrl_out(dev, gs._BREQ_MODE, gs._MODE_STRUCT.pack(gs._GS_CAN_MODE_START, 0))
        assert dev.listen_only is False
        assert dev.write(gs.GS_USB_EP_OUT, tx_20) == 20
        re_echo = gs._FRAME_NO_TS_STRUCT.unpack(bytes(dev.read(gs.GS_USB_EP_IN, 64, timeout=1500)))
        re_rx = gs._FRAME_NO_TS_STRUCT.unpack(bytes(dev.read(gs.GS_USB_EP_IN, 64, timeout=1500)))
        assert (re_echo[0], re_echo[1]) == (7, 0x7DF)
        assert (re_rx[0], re_rx[1]) == (gs._GS_USB_NONE_ECHO_ID, 0x7E8)

        dev.simulate_disconnect()
        for op in (
            lambda: dev.read(gs.GS_USB_EP_IN, 64, timeout=100),
            lambda: dev.write(gs.GS_USB_EP_OUT, tx_20),
            lambda: dev.ctrl_transfer(gs._USB_REQ_VENDOR_IFACE_IN, gs._BREQ_BT_CONST, 0, 0, 40),
        ):
            with pytest.raises(OSError) as disc_exc:
                op()
            assert disc_exc.value.errno == errno.ENODEV


def test_virtual_sm2_usb_device_wire_protocol_and_disconnect():
    with _running_ecu() as ecu, VirtualSm2UsbDevice(host=ecu.host, port=ecu.port) as dev:
        assert _sm2_exchange(dev, sm2._OP_INIT_APP) == (sm2._STATUS_SUCCESS, b"")

        st, info_raw = _sm2_exchange(dev, sm2._OP_GET_DEVICE_INFO)
        assert st == sm2._STATUS_SUCCESS
        serial_int, _hw, _sw, _fw, can_cnt, _res = sm2._DEVICE_INFO_STRUCT.unpack(info_raw)
        assert (serial_int, can_cnt) == (0xA70001E2, 2)
        assert _sm2_exchange(dev, sm2._OP_ECHO, b"nulz-echo") == (sm2._STATUS_SUCCESS, b"nulz-echo")

        cfg0 = _sm2_cfg0(vprog_mv=5000, vprog_mask=1)
        assert _sm2_exchange(dev, sm2._OP_SET_CONFIG_0, cfg0) == (sm2._STATUS_SUCCESS, b"")
        assert _sm2_exchange(dev, sm2._OP_SET_CONFIG_1, _sm2_can_block(enabled=False)) == (
            sm2._STATUS_SUCCESS,
            b"",
        )
        st, cfg2_raw = _sm2_exchange(dev, sm2._OP_SET_CONFIG_2, _sm2_can_block(enabled=False))
        assert st == sm2._STATUS_SUCCESS and len(cfg2_raw) == sm2._FIFO_STATUS_STRUCT.size

        clear_mask = struct.pack("<H", sm2._FIFO_CLEAR_CAN0_RX | sm2._FIFO_CLEAR_SUART_RX)
        st, clr_raw = _sm2_exchange(dev, sm2._OP_CLEAR_FIFO_V2, clear_mask)
        assert st == sm2._STATUS_SUCCESS and struct.unpack("<HH", clr_raw) == (128, 0)

        with VirtualEcuControlClient(ecu.host, ecu.port) as ctrl:
            ctrl.set_vbat(14.12)
        st, volt_raw = _sm2_exchange(dev, sm2._OP_READ_VOLTAGES)
        assert st == sm2._STATUS_SUCCESS and sm2._VOLTAGES_STRUCT.unpack(volt_raw) == (14120, 5000)

        # CAN_SHUTTLE (0x1C): transmit OBD-II 0x7DF and receive 0x7E8 response.
        tx_rec = sm2._encode_can_record(
            0x7DF, b"\x02\x01\x0c\x00\x00\x00\x00\x00", is_extended_id=False
        )
        st, _ = _sm2_exchange(dev, sm2._OP_CAN_SHUTTLE, struct.pack("<BH", 0, 8) + tx_rec)
        assert st == sm2._STATUS_SUCCESS
        deadline, rx_body = time.monotonic() + 2.0, b""
        while time.monotonic() < deadline:
            st, shuttle_raw = _sm2_exchange(dev, sm2._OP_CAN_SHUTTLE, struct.pack("<BH", 0, 8))
            assert st == sm2._STATUS_SUCCESS
            if tail := shuttle_raw[sm2._FIFO_STATUS_STRUCT.size :]:
                rx_body = tail
                break
            time.sleep(0.02)
        assert len(rx_body) >= 16
        dlc_word, wire_id = struct.unpack_from("<II", rx_body, 0)
        assert (dlc_word & 0xFF, wire_id) == (8, 0x7E8) and rx_body[8:11] == b"\x04\x41\x0c"

        # ISOTP_EXCHANGE (0x0B): multi-frame VIN.
        isotp_req = sm2._ISOTP_REQ_HEADER_STRUCT.pack(0x02, 0x7E0, 0, 0x7E8, 0, 0) + b"\x09\x02"
        st, isotp_raw = _sm2_exchange(dev, sm2._OP_ISOTP_EXCHANGE, isotp_req)
        assert st == sm2._STATUS_SUCCESS
        assert struct.unpack_from("<IB", isotp_raw, 0) == (0x7E8, 0)
        assert isotp_raw[5:] == _EXPECTED_VIN_PDU

        # K-Line init (0x04 / 0x08) and SUART_SHUTTLE (0x1D) SSM2 0xBF.
        st, five_baud = _sm2_exchange(dev, sm2._OP_KLINE_FIVE_BAUD_INIT)
        assert st == sm2._STATUS_SUCCESS and five_baud == dev.kline_five_baud_reply
        st, fast_init = _sm2_exchange(dev, sm2._OP_FAST_INIT)
        assert st == sm2._STATUS_SUCCESS and fast_init == dev.kline_fast_init_reply

        ssm_wire = encode_ssm_kline_packet(b"\xbf", dst=SSM_ECU_DST, src=SSM_TESTER_SRC)
        words_in = struct.pack(
            f"<{len(ssm_wire)}H", *(sm2._SUART_WORD_DATA_BYTE | b for b in ssm_wire)
        )
        st, suart_raw = _sm2_exchange(
            dev, sm2._OP_SUART_SHUTTLE, struct.pack("<BBH", 0, 0, 128) + words_in
        )
        assert st == sm2._STATUS_SUCCESS
        word_bytes = suart_raw[sm2._FIFO_STATUS_STRUCT.size :]
        words = struct.unpack(f"<{len(word_bytes) // 2}H", word_bytes)
        assert words[-1] == sm2._SUART_WORD_INTER_MSG_GAP
        ssm_resp = bytes(w & 0xFF for w in words if w & sm2._SUART_WORD_DATA_BYTE)
        dst, src, payload = decode_ssm_kline_packet(ssm_resp)
        assert (dst, src) == (SSM_TESTER_SRC, SSM_ECU_DST) and payload[0] == 0xFF

        dev.simulate_disconnect()
        with pytest.raises(OSError) as read_exc:
            dev.read(sm2.SM2_EP_IN, 64, timeout=100)
        assert read_exc.value.errno == errno.ENODEV
        with pytest.raises(OSError) as write_exc:
            dev.write(sm2.SM2_EP_OUT, _sm2_packet(sm2._OP_ECHO, b"x"))
        assert write_exc.value.errno == errno.ENODEV


def test_usb_stubs_disconnect_races_preserve_enodev(monkeypatch: pytest.MonkeyPatch):
    obd_rpm = b"\x02\x01\x0c\x00\x00\x00\x00\x00"
    tx_20 = gs._FRAME_NO_TS_STRUCT.pack(7, 0x7DF, 8, 0, 0, 0, obd_rpm)
    with _running_ecu() as ecu, VirtualGsUsbDevice(host=ecu.host, port=ecu.port) as dev:
        _gs_ctrl_out(dev, gs._BREQ_MODE, gs._MODE_STRUCT.pack(gs._GS_CAN_MODE_START, 0))
        assert dev._link is not None
        dev._link.close()
        with pytest.raises(OSError) as raw_exc:
            dev.write(gs.GS_USB_EP_OUT, tx_20)
        assert raw_exc.value.errno == errno.ENODEV
        with pytest.raises(OSError) as isotp_exc:
            dev._send_isotp_can(
                gs._IsoTpConfig(active=True, tx_id=0x7E0, rx_id=0x7E8), b"\x02\x09\x02"
            )
        assert isotp_exc.value.errno == errno.ENODEV

    tx_rec = sm2._encode_can_record(0x7DF, obd_rpm, is_extended_id=False)
    shuttle_tx = _sm2_packet(sm2._OP_CAN_SHUTTLE, struct.pack("<BH", 0, 8) + tx_rec)
    with _running_ecu() as ecu, VirtualSm2UsbDevice(host=ecu.host, port=ecu.port) as dev:
        assert dev._can_link is not None
        dev._can_link.close()
        with pytest.raises(OSError) as sm2_exc:
            dev.write(sm2.SM2_EP_OUT, shuttle_tx)
        assert sm2_exc.value.errno == errno.ENODEV

    with _running_ecu() as ecu, VirtualSm2UsbDevice(host=ecu.host, port=ecu.port) as dev:
        closed_clients: list[bool] = []

        class _RacyControlClient:
            def __init__(self, host: str, port: int, *, timeout_s: float = 5.0) -> None:
                del host, port, timeout_s
                dev.simulate_disconnect()

            def close(self) -> None:
                closed_clients.append(True)

        monkeypatch.setattr(sm2, "VirtualEcuControlClient", _RacyControlClient)
        with pytest.raises(OSError) as race_exc:
            dev._ensure_control()
        assert race_exc.value.errno == errno.ENODEV
        assert closed_clients == [True]
        assert dev._control is None

        with pytest.raises(OSError) as ensure_exc:
            dev._ensure_control()
        assert ensure_exc.value.errno == errno.ENODEV
        assert dev._control is None

        with pytest.raises(OSError) as volt_exc:
            dev._cmd_read_voltages(b"")
        assert volt_exc.value.errno == errno.ENODEV
        assert dev._control is None


def test_external_sensor_encoders_and_udp_emitter():
    can_id, valid_frame = encode_aem_xseries_can_frame(
        1.0123, o2_pct=-1.234, vbat_v=13.8, valid=True, fault=False, can_id=0x185
    )
    assert can_id == 0x185
    assert struct.unpack(">HhBBBB", valid_frame) == (10123, -1234, 138, 0x00, 0x80, 0x00)
    _, fault_frame = encode_aem_xseries_can_frame(0.85, valid=False, fault=True)
    assert fault_frame[6:8] == b"\x00\x40"
    assert encode_aem_uego_serial_line(14.7) == b"14.70\r\n"

    mts = encode_innovate_mts_packet(0.95, status=5, af_mult=14.7)
    assert len(mts) == 6 and mts[:2] == b"\xa2\x82"
    d0, d1, d2, d3 = mts[2], mts[3], mts[4], mts[5]
    assert d0 & 0xC2 == 0x42 and (d0 >> 2) & 0x07 == 5
    assert (((d0 & 0x01) << 7) | d1) == 147 and ((d2 << 7) | d3) == 450

    rmc_body = _verify_nmea_checksum(encode_nmea_rmc(37.7749, -122.4194, 52.3, 181.5, active=True))
    assert rmc_body.startswith("GPRMC,123519,A,3746.4940,N,12225.1640,W,52.30,181.50,")
    rmc_void = _verify_nmea_checksum(encode_nmea_rmc(-33.8688, 151.2093, 0.0, 0.0, active=False))
    assert rmc_void.startswith("GPRMC,123519,V,3352.1280,S,15112.5580,E,0.00,0.00,")
    gga_body = _verify_nmea_checksum(
        encode_nmea_gga(37.7749, -122.4194, 15.2, sats=11, fix_quality=2)
    )
    assert gga_body == "GPGGA,123519,3746.4940,N,12225.1640,W,2,11,0.9,15.2,M,0.0,M,,"

    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.bind(("127.0.0.1", 0))
        sock.settimeout(2.0)
        port = int(sock.getsockname()[1])

        wrapped = UdpJsonSensorEmitter("127.0.0.1", port, {"afr": 14.7}, payload_format="wrapped")
        wrapped.send_once()
        assert json.loads(sock.recvfrom(4096)[0].decode("utf-8")) == {"values": {"afr": 14.7}}

        flat = UdpJsonSensorEmitter("127.0.0.1", port, {"afr": 12.8}, payload_format="flat")
        flat.send_once()
        assert json.loads(sock.recvfrom(4096)[0].decode("utf-8")) == {"afr": 12.8}

        kv = UdpJsonSensorEmitter(
            "127.0.0.1", port, {"afr": 11.5, "map": 180.0}, payload_format="kv"
        )
        with kv:
            assert sock.recvfrom(4096)[0].decode("utf-8") == "afr=11.5,map=180.0"


def test_pty_serial_emitter_posix_or_win32_guard():
    if sys.platform == "win32":
        with pytest.raises(NotImplementedError):
            PtySerialEmitter(lambda: b"14.70\r\n")
        return

    import os

    sample = encode_aem_uego_serial_line(13.25)
    with PtySerialEmitter(lambda: sample, hz=50.0) as emitter:
        assert emitter.slave_path
        fd = os.open(emitter.slave_path, os.O_RDONLY | os.O_NOCTTY | os.O_NONBLOCK)
        try:
            buf = bytearray()
            deadline = time.monotonic() + 2.0
            while sample not in buf and time.monotonic() < deadline:
                ready, _, _ = select.select([fd], [], [], 0.1)
                if ready and (chunk := os.read(fd, 256)):
                    buf.extend(chunk)
            assert sample in buf
        finally:
            os.close(fd)
    assert emitter.slave_path == ""
