"""Standalone virtual Hitachi SH7058/SH7059 ECM + RE5R05A MPC555 TCM simulator.

Provides VQ CAN v3 broadcast telemetry (``0x6F0..0x6F9``), all 23 stock Nissan CAN IDs,
``vq.ramtune_v1`` (``0x6FF``/``0x6FE``), ``vq.watch_v3`` (``0x6FF``/``0x6F9``), Nissan NCS
(``0x10``/``0x21``/``0x22``/``0x23``/``0x2C``/``0x30``/``0x3B``/``0xAC``), Hitachi bootloader
and opt-in ``10 FA`` ST M95320 EEPROM RAM-kernel (``0x7E0``/``0x7E8``), ABS/Meter/BCM/IPDM
diagnostics, TCM CAN (``0x7E1``/``0x7E9``), and TCM K-Line KWP2000 (``0x18``/``0xF1``).
"""

from __future__ import annotations

import hashlib
import struct
import time
from dataclasses import dataclass, field
from typing import Any

from lab.virtual_ecu.isotp import IsoTpEcuLink

from .virtual_hitachi_chassis import (
    ABS_KLINE_TARGET_ADDR,
    AWD_KLINE_TARGET_ADDR,
    AWD_RX_CAN_ID,
    AWD_TX_CAN_ID,
    EPS_RX_CAN_ID,
    EPS_TX_CAN_ID,
    FOUR_WAS_FRONT_RX_CAN_ID,
    FOUR_WAS_FRONT_TX_CAN_ID,
    FOUR_WAS_MAIN_RX_CAN_ID,
    FOUR_WAS_MAIN_TX_CAN_ID,
    build_kline_chassis_modules,
    handle_can_chassis_extension,
)
from .virtual_hitachi_eep import (
    RAM_KERNEL_MAX_SIZE,
    VirtualEepKernel,
    apply_tcm_kline_state_patch,
    build_ecm_21_response,
    build_ecm_did_payload,
    build_initial_eeprom,
    build_initial_tcm_kline_sram,
    dispatch_tcm_kline_pdu,
    handle_bl_download,
    handle_bl_routine,
    handle_bl_security,
    handle_bl_session,
    handle_ecm_23_read,
    patch_flash_bytes,
)
from .virtual_hitachi_ncs import (
    STREAM_OPCODE_AUTOSTART,
    STREAM_OPCODE_START,
    apply_ncs_state_patch,
    apply_stream_state_patch,
    build_vin_record_19,
    handle_ecm_service_bitmap,
    handle_stream_control_6ff,
)
from .virtual_hitachi_ramtune import (
    OP_HELLO,
    OP_MAX_NAMESPACE,
    RAMTUNE_CONTROL_OFFSET,
    RAMTUNE_RESPONSE_OFFSET,
    VirtualHitachiRamTune,
)
from .virtual_hitachi_tcm_bl import TCM_KLINE_INIT_BAUDRATE, VirtualTcmBootloaderState
from .virtual_hitachi_watch import (
    EXTRA_DIAG_MODULES,
    MODULE_ALIASES,
    NCS_DYNAMIC_LID_MAX,
    NCS_DYNAMIC_LID_MIN,
    VQ_STOCK_CAN_IDS,
    WATCH_FRAME_OFFSET,
    WATCH_OPCODE_CLEAR,
    WATCH_OPCODE_COMMIT,
    VirtualDiagModule,
    VirtualNcsDynamicLid,
    VirtualWatchV3,
    apply_vq_state_patch,
    decode_kwp_frame,
    encode_kwp_dtcs,
    encode_kwp_frame,
    encode_stock_can_frames,
    encode_vq_v3_frames,
    normalize_dtcs,
)
from .vq_rom_fixture import (
    CODE_START,
    EMBEDDED_ROM_ID_START,
    MPC555_BOOT_END,
    TAIL_MAGIC_FROM_END,
    VQ_CHECKSUM_LAYOUTS,
    build_tcm_mpc555_synthetic_rom,
    build_vq_synthetic_rom,
    has_valid_boot_header_flags,
    has_valid_tail_magic,
)

ECM_TX_CAN_ID, ECM_RX_CAN_ID = 0x7E0, 0x7E8
TCM_TX_CAN_ID, TCM_RX_CAN_ID = 0x7E1, 0x7E9
ABS_TX_CAN_ID, ABS_RX_CAN_ID = 0x740, 0x760
METER_TX_CAN_ID, METER_RX_CAN_ID = 0x743, 0x763
BCM_TX_CAN_ID, BCM_RX_CAN_ID = 0x745, 0x765
IPDM_TX_CAN_ID, IPDM_RX_CAN_ID = 0x74D, 0x76D
VQ_TELEMETRY_BASE_CAN_ID = 0x6F0
VQ_WATCH_RX_CAN_ID = VQ_TELEMETRY_BASE_CAN_ID + WATCH_FRAME_OFFSET
VQ_RAMTUNE_RX_CAN_ID = VQ_TELEMETRY_BASE_CAN_ID + RAMTUNE_RESPONSE_OFFSET
VQ_CTRL_TX_CAN_ID = VQ_TELEMETRY_BASE_CAN_ID + RAMTUNE_CONTROL_OFFSET
VQ_TELEMETRY_PROTOCOL_VERSION = 3
VQ_TELEMETRY_SCHEMA_CRC16 = 0x94E7
TCM_KLINE_TARGET_ADDR, TCM_KLINE_SOURCE_ADDR = 0x18, 0xF1
_DEFAULT_SEED, _DEFAULT_VIN, _DEFAULT_TCM_PART = (
    b"\x58\xf6\x05\x8c",
    b"JN1CV64E88M000001",
    b"31036JK00A",
)
_FAULT_FLAGS: frozenset[str] = frozenset(
    {
        "fail_crc_once",
        "fail_verify",
        "fail_verify_once",
        "drop_74_02_once",
        "reject_10_fa",
        "reject_27_preconditions",
        "reject_0x2c_with_nrc22",
        "nats_locked",
        "enforce_c0_nrc80",
    }
)


def _build_cal_id_record(cal_id: str) -> bytes:
    case_id = VQ_CHECKSUM_LAYOUTS[cal_id.strip().upper()].case_id.ljust(9, b"\x00")[:9]
    return bytes.fromhex("313233343501410604") + case_id + bytes.fromhex("000000000080")


def _new_stats() -> dict[str, int]:
    return {
        "can_rx_frames": 0,
        "can_tx_frames": 0,
        "kline_requests": 0,
        "broadcast_ticks": 0,
        "blocks_programmed": 0,
        "wdt_resets": 0,
        "dtc_clears": 0,
        "nrc_emitted": 0,
    }


def _new_modules() -> dict[str, VirtualDiagModule]:
    return {
        name: VirtualDiagModule(name=name, tx_id=tx_id, rx_id=rx_id, part_number=part)
        for name, (tx_id, rx_id, part) in EXTRA_DIAG_MODULES.items()
    }


@dataclass
class VirtualHitachiVqState:
    """Mutable telemetry, diagnostic, security, and memory state for VQ simulation."""

    cal_id: str = "JK08A"
    rom: bytearray = field(default_factory=lambda: bytearray(build_vq_synthetic_rom("JK08A")))
    eeprom: bytearray = field(default_factory=build_initial_eeprom)
    tcm_rom: bytearray = field(default_factory=lambda: bytearray(build_tcm_mpc555_synthetic_rom()))
    ram_mem: dict[int, int] = field(default_factory=dict)
    ram_kernel: bytearray = field(default_factory=lambda: bytearray(RAM_KERNEL_MAX_SIZE))
    vin: bytes = _DEFAULT_VIN
    vin_record_19: bytearray = field(default_factory=lambda: build_vin_record_19(_DEFAULT_VIN))
    tcm_part_number: bytes = _DEFAULT_TCM_PART
    seed_fixed: bytes = _DEFAULT_SEED
    enable_10fa: bool = False
    vq_stream_enabled: bool = True
    vq_autostart_enabled: bool = False
    vq_autostart_saved: bool = False
    vq_autostart_auto_save: bool = True
    vq_session_override: int = 1
    vq_stream_cmd_delay_s: float = 0.0
    vq_stream_pending_enabled: bool | None = None
    vq_stream_pending_at: float = 0.0
    stream_cmd_log: list[dict[str, Any]] = field(default_factory=list)
    nats_locked: bool = False
    enforce_c0_nrc80: bool = False
    jdm_unadvertised_dids: bool = True
    ltv_af_adj_b1: float = 0.0
    ltv_af_adj_b2: float = 0.0
    ws_ign_timing_offset: int = 0
    ws_idle_rpm_offset: float = 0.0
    seq8: int = 0
    rpm: float = 850.0
    vbat_v: float = 13.8
    coolant_c: float = 86.0
    iat_c: float = 28.0
    vehicle_speed_kmh: float = 0.0
    maf_total_gs: float = 4.2
    bfs_ms: float = 2.4
    load_pct: float = 28.0
    throttle_pct: float = 6.0
    final_timing_deg: float = 15.0
    afr_b1: float = 14.7
    afr_b2: float = 14.7
    stft_b1: float = 0.0
    stft_b2: float = 0.0
    ltft_b1: float = 0.0
    ltft_b2: float = 0.0
    exhaust_cvtc_b1: float = 0.0
    exhaust_cvtc_b2: float = 0.0
    exhaust_cvtc_target: float = 0.0
    exhaust_vtc_duty_b1: float = 0.0
    exhaust_vtc_duty_b2: float = 0.0
    alpha_n_flow: int = 32
    request_flow: int = 4096
    active_map_index: int = 0
    knock_count: int = 0
    knock_retard_deg: float = 0.0
    knock_high_det: bool = False
    launch_phase: int = 0
    gear_raw: int = 4
    at_check_lamp: bool = False
    atf_warn_lamp: bool = False
    od_off_lamp: bool = False
    steering_angle_deg: float = 0.0
    steering_rate_raw: int = 0
    can_limited_request: float = 0.0
    can_parallel_torque: float = 0.0
    wot_160: bool | None = None
    app_fault_160: bool = False
    closed_throttle_160: bool | None = None
    app_160_status_b4: int = 0
    torque_cut_enable_160: bool = True
    ecm_160_status_b6: int = 0
    tcm_word_a: float | None = 0.0
    tcm_word_b: float = 0.0
    tcm_target_gear: int | None = None
    tcm_gear: int | None = None
    tcm_status: int = 0
    tcm_174_alive: int = 0
    tcm_drive_load: int = 2
    tcm_output_speed: int = 0
    tcm_turbine_speed: int = 0
    tcm_176_alive: int = 0
    tcm_gear_phase: int = 0
    tcm_reduction: int = 0
    tcm_shift_flag: bool = False
    tcm_shift_raw: int = 0
    can_actual_torque: float = 0.0
    can_request: float = 0.0
    ecm_180_torque_ctrl_status: int = 2
    ecm_182_engine_running: bool = True
    throttle_monitor_182: int = 0
    ecm_182_shift_tcc_inhibit: bool = False
    cold_fast_idle_garage_gate: bool = False
    awd_clutch_cmd_raw: int = 0
    attesa_snow_lock: bool = False
    ecm_1f9_status: bool = False
    ascd_button: int = 32
    tcs_gear_keep: bool = False
    vdc_tcs_active_b3: bool = False
    vdc_tcs_active_b5: bool = False
    tcs_signal_1: bool = False
    tcs_signal_2: bool = False
    wheel_speed_fl_kmh: float | None = None
    wheel_speed_fr_kmh: float | None = None
    wheel_speed_rl_kmh: float | None = None
    wheel_speed_rr_kmh: float | None = None
    lateral_g: float = 0.0
    yaw_rate_deg_s: float = 0.0
    brake_pressure_raw: int = 0
    manual_mode_sw: bool = False
    non_manual_mode_sw: bool | None = None
    lever_upshift_sw: bool = False
    lever_downshift_sw: bool = False
    paddle_upshift_sw: bool = False
    paddle_downshift_sw: bool = False
    powershift_sw: bool = False
    od_cancel_sw: bool = False
    first_pos_sw: bool = False
    vdc_status_raw: int = 0
    abs_active: bool = False
    brake_switch: bool = False
    bcm_brake_switch: bool | None = None
    mil_on_551: bool | None = None
    dashboard_state: int = 0x02
    atf_temp_c: float = 80.0
    tcm_diag_mux_tag: int = 0x10
    tcm_diag_mux_data: int = ord("R")
    parking_brake: bool = False
    odometer_km: int = 128450
    ecm_dtcs: list[tuple[int, int]] = field(default_factory=list)
    tcm_can_dtcs: list[tuple[int, int]] = field(default_factory=list)
    tcm_kline_dtcs: list[tuple[int, int]] = field(default_factory=list)
    active_tests: list[dict[str, Any]] = field(default_factory=list)
    work_support: dict[int, tuple[int, int]] = field(default_factory=dict)
    require_fb_for_clear: bool = False
    fail_crc_once: bool = False
    fail_verify: bool = False
    fail_verify_once: bool = False
    drop_74_02_once: bool = False
    reject_10_fa: bool = False
    reject_27_preconditions: bool = False
    reject_0x2c_with_nrc22: bool = False
    eeprom_nrc23_polls: int = 0
    _eeprom_pending_polls: dict[int, int] = field(default_factory=dict)
    ecm_session: int = 0x81
    in_bootloader: bool = False
    sec_unlocked_ners: bool = False
    sec_unlocked_fa: bool = False
    pending_seed_sub: int | None = None
    erase_mode: int | None = None
    erase_complete_mask: int = 0
    last_write_addr: int | None = None
    sum16_verified: bool = False
    sum16_status: int = 0x00
    ram_kernel_status: int = 0x00
    launched_ram_kernel_entry: int | None = None
    history_writes: list[bytes] = field(default_factory=list)
    tcm_can_session: int = 0x81
    tcm_kline_session: int = 0x81
    tcm_kline_hw_id: str = "JK04C"
    tcm_kline_cal_id: str = "RX2339"
    tcm_kline_sram: dict[int, int] = field(default_factory=build_initial_tcm_kline_sram)
    tcm_kline_monitor_entries: list[tuple[str, int]] = field(default_factory=list)
    tcm_kline_dynamic_2c_spans: list[tuple[int, int]] = field(default_factory=list)
    tcm_kline_allow_0xa2: bool = True
    tcm_kline_allow_0xac: bool = True
    tcm_kline_allow_0x2c: bool = True
    tcm_kline_allow_0x12: bool = True
    tcm_kline_drop_0xac: bool = False
    tcm_kline_allow_0x3e: bool = True
    tcm_kline_sid14_levels: list[int] = field(default_factory=list)
    tcm_kline_pdu_log: list[str] = field(default_factory=list)
    tcm_bl: VirtualTcmBootloaderState = field(default_factory=VirtualTcmBootloaderState)
    stats: dict[str, int] = field(default_factory=_new_stats)


class VirtualHitachiVqCore:
    """Toolkit-free, stdlib-only simulator core for VQ ECM, chassis ECUs, and TCM."""

    default_kline_baudrate: int = TCM_KLINE_INIT_BAUDRATE

    def __init__(self, *, cal_id: str = "JK08A", enable_10fa: bool = False) -> None:
        self._default_cal_id = cal_id.strip().upper()
        if self._default_cal_id not in VQ_CHECKSUM_LAYOUTS:
            supported = ", ".join(sorted(VQ_CHECKSUM_LAYOUTS))
            raise ValueError(f"unsupported cal_id {cal_id!r}; expected one of: {supported}")
        self._default_enable_10fa = bool(enable_10fa)
        self._ecm_isotp = IsoTpEcuLink()
        self._tcm_isotp = IsoTpEcuLink()
        self.state = VirtualHitachiVqState(
            cal_id=self._default_cal_id,
            rom=bytearray(build_vq_synthetic_rom(self._default_cal_id)),
            enable_10fa=self._default_enable_10fa,
        )
        self.ramtune = VirtualHitachiRamTune(self._default_cal_id, self.state.rom)
        self.watch = VirtualWatchV3()
        self.ncs_dyn_lid = VirtualNcsDynamicLid()
        self.eep_kernel = VirtualEepKernel(self.state.eeprom, self.state.rom)
        self._eep_kernel_active = False
        self.modules = _new_modules()
        self._modules_by_tx = {mod.tx_id: mod for mod in self.modules.values()}
        self.tcm_can_module = VirtualDiagModule(
            name="tcm_can",
            tx_id=TCM_TX_CAN_ID,
            rx_id=TCM_RX_CAN_ID,
            part_number=_DEFAULT_TCM_PART,
        )
        self.kline_chassis = build_kline_chassis_modules()
        self._kline_chassis_by_addr = {mod.target_addr: mod for mod in self.kline_chassis.values()}

    @property
    def vbat_v(self) -> float:
        return self.state.vbat_v

    @vbat_v.setter
    def vbat_v(self, value: float) -> None:
        self.state.vbat_v = float(value)

    def reset(self) -> None:
        """Reset ECM/TCM ROM, EEPROM, RAM, DTCs, faults, and protocol sub-engines."""
        self.state = VirtualHitachiVqState(
            cal_id=self._default_cal_id,
            rom=bytearray(build_vq_synthetic_rom(self._default_cal_id)),
            enable_10fa=self._default_enable_10fa,
        )
        self._ecm_isotp.reset()
        self._tcm_isotp.reset()
        self.ramtune.attach_rom(self.state.rom)
        self.watch.clear()
        self.watch.cmd_status = 0
        self.watch.cmd_log.clear()
        self.ncs_dyn_lid.clear()
        self.eep_kernel = VirtualEepKernel(self.state.eeprom, self.state.rom)
        self._eep_kernel_active = False
        for mod in self.modules.values():
            mod.reset()
        self.tcm_can_module.reset()
        for kmod in self.kline_chassis.values():
            kmod.reset()

    def _power_on_reset(self, *, clear_ram_mem: bool = False) -> None:
        st = self.state
        st.stats["wdt_resets"] += 1
        st.ecm_session, st.sec_unlocked_ners, st.sec_unlocked_fa = 0x81, False, False
        st.pending_seed_sub, st.erase_mode, st.erase_complete_mask = None, None, 0
        st.last_write_addr, st.sum16_verified, st.sum16_status = None, False, 0x00
        st.ram_kernel_status, st.launched_ram_kernel_entry = 0x00, None
        self._eep_kernel_active = False
        self.eep_kernel.reset_session()
        self._ecm_isotp.reset()
        self.ramtune.reset_ram()
        self.watch.clear()
        self.ncs_dyn_lid.clear()
        if clear_ram_mem:
            st.ram_mem.clear()
        boot_ok = has_valid_boot_header_flags(st.rom)
        tail_ok = has_valid_tail_magic(st.rom)
        tail_erased = (st.rom[len(st.rom) - 0x80] & 1) != 0
        st.in_bootloader = not (boot_ok and (tail_ok or not tail_erased))

    def emit_stock_can_frames(self) -> list[tuple[int, bytes]]:
        """Emit valid frames for all 23 ``VQ_STOCK_CAN_IDS`` from current state."""
        return encode_stock_can_frames(self.state)

    def broadcast_frames(self) -> list[tuple[int, bytes]]:
        """Return VQ CAN v3 (``0x6F0..0x6F9``) and all 23 stock Nissan CAN frames."""
        st = self.state
        if st.vq_stream_pending_enabled is not None and time.monotonic() >= st.vq_stream_pending_at:
            st.vq_stream_enabled = st.vq_stream_pending_enabled
            st.vq_stream_pending_enabled = None
        st.stats["broadcast_ticks"] += 1
        return encode_vq_v3_frames(
            st,
            self.watch,
            base_can_id=VQ_TELEMETRY_BASE_CAN_ID,
            protocol_version=VQ_TELEMETRY_PROTOCOL_VERSION,
            schema_crc16=VQ_TELEMETRY_SCHEMA_CRC16,
        )

    def _nrc(self, sid: int, nrc: int) -> bytes:
        self.state.stats["nrc_emitted"] += 1
        return bytes((0x7F, sid & 0xFF, nrc & 0xFF))

    @staticmethod
    def _tester_present(pdu: bytes) -> bytes | None:
        return (
            None
            if len(pdu) >= 2 and pdu[1] == 0x02
            else bytes((0x7E, pdu[1] if len(pdu) >= 2 else 0x01))
        )

    def _read_dtcs(self, dtcs: list[tuple[int, int]], pdu: bytes, min_len: int) -> bytes:
        valid = len(pdu) == 3 if min_len == 3 else len(pdu) >= min_len
        return bytes((pdu[0] + 0x40,)) + encode_kwp_dtcs(dtcs) if valid else self._nrc(pdu[0], 0x11)

    def _clear_dtcs(self, dtcs: list[tuple[int, int]], pdu: bytes) -> bytes:
        if len(pdu) not in (3, 4):
            return self._nrc(0x14, 0x11)
        dtcs.clear()
        self.state.stats["dtc_clears"] += 1
        return b"\x54" + pdu[1:]

    def _handle_ctrl_6ff(self, data: bytes) -> list[tuple[int, bytes]]:
        if not data:
            return []
        op = data[0]
        if STREAM_OPCODE_START <= op <= STREAM_OPCODE_AUTOSTART:
            handle_stream_control_6ff(self.state, self.watch, data)
            return []
        if WATCH_OPCODE_CLEAR <= op <= WATCH_OPCODE_COMMIT:
            self.watch.handle_control_frame(data)
            return []
        if OP_HELLO <= op <= OP_MAX_NAMESPACE:
            return [(VQ_RAMTUNE_RX_CAN_ID, self.ramtune.handle_frame(data))]
        return []

    def handle_can_frame(
        self,
        can_id: int,
        data: bytes,
        *,
        is_extended_id: bool = False,
        is_remote_frame: bool = False,
    ) -> list[tuple[int, bytes]]:
        """Handle one tester CAN frame for ECM, chassis modules, TCM, or ``0x6FF``."""
        self.state.stats["can_rx_frames"] += 1
        if is_extended_id or is_remote_frame:
            return []
        out: list[tuple[int, bytes]] = []
        if can_id == VQ_CTRL_TX_CAN_ID:
            out = self._handle_ctrl_6ff(data)
        elif can_id == ECM_TX_CAN_ID and self._eep_kernel_active:
            out = self.eep_kernel.handle_can_frame(data, ECM_RX_CAN_ID)
            if self.eep_kernel.rebooted:
                self._power_on_reset()
        elif can_id in self._modules_by_tx:
            mod = self._modules_by_tx[can_id]
            if not mod.absent:
                emit_now, completed = mod.link.feed_can_frame(data)
                out.extend((mod.rx_id, frame) for frame in emit_now)
                if completed is not None:
                    resp = mod.handle_pdu(completed, lambda: self._inc_stat("dtc_clears"))
                    if resp is not None:
                        out.extend((mod.rx_id, frame) for frame in mod.link.start_response(resp))
        else:
            route = {
                ECM_TX_CAN_ID: (self._ecm_isotp, ECM_RX_CAN_ID, self._dispatch_ecm_pdu),
                TCM_TX_CAN_ID: (self._tcm_isotp, TCM_RX_CAN_ID, self._dispatch_tcm_can_pdu),
            }.get(can_id)
            if route is not None and not (can_id == TCM_TX_CAN_ID and self.tcm_can_module.absent):
                link, resp_id, dispatcher = route
                emit_now, completed = link.feed_can_frame(data)
                out.extend((resp_id, frame) for frame in emit_now)
                if completed is not None:
                    resp_pdu = dispatcher(completed)
                    if resp_pdu is not None:
                        out.extend((resp_id, frame) for frame in link.start_response(resp_pdu))
        self.state.stats["can_tx_frames"] += len(out)
        return out

    def _inc_stat(self, key: str) -> None:
        self.state.stats[key] = self.state.stats.get(key, 0) + 1

    def _dispatch_ecm_pdu(self, pdu: bytes) -> bytes | None:
        if not pdu:
            return None
        return (
            self._dispatch_ecm_bl(pdu) if self.state.in_bootloader else self._dispatch_ecm_app(pdu)
        )

    def _dispatch_ecm_app(self, pdu: bytes) -> bytes | None:
        sid, st = pdu[0], self.state
        if st.enforce_c0_nrc80 and st.ecm_session not in (0xC0, 0xFB):
            if sid in (0x22, 0x2C, 0x30, 0x31, 0x32, 0x3B, 0x3E):
                return self._nrc(sid, 0x80)
            if (
                sid == 0x21
                and len(pdu) >= 2
                and (pdu[1] in (0x10, 0x81) or NCS_DYNAMIC_LID_MIN <= pdu[1] <= NCS_DYNAMIC_LID_MAX)
            ):
                return self._nrc(0x21, 0x80)
        resp: bytes | None = None
        if sid == 0x10 and len(pdu) == 2:
            resp = self._handle_ecm_app_session(pdu[1])
        elif sid == 0x3E:
            return self._tester_present(pdu)
        elif sid == 0x21 and len(pdu) in (2, 4):
            resp = self._handle_ecm_21(pdu[1])
        elif sid == 0x22 and len(pdu) == 3:
            resp = self._handle_ecm_22((pdu[1] << 8) | pdu[2])
        elif sid == 0x23 and len(pdu) == 7:
            resp = self._handle_ecm_23(pdu)
        elif sid == 0x27 and len(pdu) == 2:
            resp = self._handle_ecm_app_27(pdu[1])
        elif sid == 0x2C:
            resp = self._handle_ecm_2c(pdu)
        elif sid == 0x30:
            resp = self._handle_ecm_30(pdu)
        elif sid in (0x31, 0x32):
            resp = self._handle_ecm_31_32(sid, pdu)
        elif sid == 0x3B:
            resp = self._handle_ecm_3b(pdu)
        elif sid == 0xAC:
            resp = self._handle_ecm_ac(pdu)
        elif sid in (0x17, 0x18):
            resp = self._read_dtcs(st.ecm_dtcs, pdu, 3 if sid == 0x17 else 4)
        elif sid == 0x14 and len(pdu) in (3, 4):
            resp = (
                self._nrc(0x14, 0x22)
                if (st.require_fb_for_clear or st.nats_locked) and st.ecm_session != 0xFB
                else self._clear_dtcs(st.ecm_dtcs, pdu)
            )
        return self._nrc(sid, 0x11) if resp is None else resp

    def _dispatch_ecm_bl(self, pdu: bytes) -> bytes | None:
        sid = pdu[0]
        resp: bytes | None = None
        if sid == 0x10 and len(pdu) == 2:
            resp = handle_bl_session(self, pdu[1])
        elif sid == 0x3E:
            return self._tester_present(pdu)
        elif sid == 0x21 and len(pdu) == 2 and pdu[1] in (0xF1, 0xFF):
            resp = bytes((0x61, pdu[1])) + bytes(self.state.rom[0x6F18 : 0x6F18 + 24])
        elif sid == 0x27:
            resp = handle_bl_security(self.state, pdu)
        elif sid == 0x31 and len(pdu) >= 3:
            resp = handle_bl_routine(self, pdu)
        elif sid == 0x34 and len(pdu) >= 8:
            return handle_bl_download(self.state, pdu)
        return self._nrc(sid, 0x11) if resp is None else resp

    def _handle_ecm_app_session(self, sub: int) -> bytes:
        st = self.state
        if sub == 0xFA:
            if not st.enable_10fa:
                return self._nrc(0x10, 0x11)
            if st.reject_10_fa:
                return self._nrc(0x10, 0x12)
            st.ecm_session = 0xFA
            return b"\x50\xfa"
        if sub == 0x85:
            st.ecm_session, st.in_bootloader = 0x85, True
            st.sec_unlocked_ners, st.sec_unlocked_fa, st.pending_seed_sub = False, False, None
            st.erase_mode, st.erase_complete_mask = None, 0
            st.last_write_addr, st.sum16_verified = None, False
            return b"\x50\x85"
        if sub in (0x81, 0xC0, 0xFB):
            if sub != st.ecm_session:
                self.ncs_dyn_lid.clear()
            st.ecm_session = sub
            return bytes((0x50, sub))
        return self._nrc(0x10, 0x12)

    def _handle_ecm_app_27(self, sub: int) -> bytes:
        st = self.state
        if (sub == 0xFA and st.ecm_session == 0xFA and st.enable_10fa) or (
            sub == 0x81 and st.ecm_session == 0x85
        ):
            if st.reject_27_preconditions:
                return self._nrc(0x27, 0x22)
            st.in_bootloader = True
            st.pending_seed_sub = sub
            return bytes((0x67, sub)) + st.seed_fixed
        return self._nrc(0x27, 0x12)

    def _active_ecu_part_and_cal_id(self) -> tuple[bytes, str]:
        embedded = bytes(self.state.rom[EMBEDDED_ROM_ID_START : EMBEDDED_ROM_ID_START + 6])
        for cal_id, layout in VQ_CHECKSUM_LAYOUTS.items():
            if embedded == layout.ecu_id:
                return layout.ecu_id + b"00000", cal_id
        layout = VQ_CHECKSUM_LAYOUTS[self.state.cal_id.strip().upper()]
        return layout.ecu_id + b"00000", self.state.cal_id

    def _did_payload(self, did: int) -> bytes | None:
        part, active_cal = self._active_ecu_part_and_cal_id()
        return build_ecm_did_payload(self.state, part, active_cal, did)

    def _handle_ecm_21(self, lid: int) -> bytes:
        if NCS_DYNAMIC_LID_MIN <= lid <= NCS_DYNAMIC_LID_MAX or self.ncs_dyn_lid.has_lid(lid):
            raw = self.ncs_dyn_lid.read_lid(lid, self.state.ram_mem, self._did_payload)
            return bytes((0x61, lid)) + raw if raw is not None else self._nrc(0x21, 0x12)
        part, active_cal = self._active_ecu_part_and_cal_id()
        return build_ecm_21_response(self.state, lid, part, _build_cal_id_record(active_cal))

    def _handle_ecm_22(self, did: int) -> bytes:
        payload = self._did_payload(did)
        return self._nrc(0x22, 0x31) if payload is None else struct.pack(">BH", 0x62, did) + payload

    def _handle_ecm_23(self, pdu: bytes) -> bytes:
        return handle_ecm_23_read(self.state, pdu)

    def _handle_ecm_2c(self, pdu: bytes) -> bytes:
        if (
            self.state.ecm_session not in (0xC0, 0xFB)
            or self.state.reject_0x2c_with_nrc22
            or self.state.nats_locked
        ):
            return self._nrc(0x2C, 0x22)
        return self.ncs_dyn_lid.handle_0x2c(pdu)

    def _handle_ecm_ac(self, pdu: bytes) -> bytes:
        if self.state.ecm_session not in (0xC0, 0xFB):
            return self._nrc(0xAC, 0x22)
        return self.ncs_dyn_lid.handle_0xac(pdu)

    def _handle_ecm_30(self, pdu: bytes) -> bytes:
        if self.state.ecm_session not in (0xC0, 0xFB) or self.state.nats_locked:
            return self._nrc(0x30, 0x22)
        bm = handle_ecm_service_bitmap(self.state, 0x30, pdu)
        if bm is not None:
            return bm
        if len(pdu) < 3:
            return self._nrc(0x30, 0x12)
        self.state.active_tests.append(
            {"lid": pdu[1], "control": pdu[2], "state_hex": pdu[3:].hex().upper()}
        )
        return b"\x70" + pdu[1:]

    def _handle_ecm_31_32(self, sid: int, pdu: bytes) -> bytes:
        if self.state.ecm_session not in (0xC0, 0xFB) or self.state.nats_locked:
            return self._nrc(sid, 0x22)
        bm = handle_ecm_service_bitmap(self.state, sid, pdu)
        return self._nrc(sid, 0x12) if bm is None else bm

    def _handle_ecm_3b(self, pdu: bytes) -> bytes:
        if self.state.ecm_session not in (0xC0, 0xFB) or self.state.nats_locked:
            return self._nrc(0x3B, 0x22)
        bm = handle_ecm_service_bitmap(self.state, 0x3B, pdu)
        if bm is not None:
            return bm
        if len(pdu) == 4 and pdu[3] in (0x00, 0x55, 0xFF):
            self.state.work_support[pdu[1]] = (pdu[2], pdu[3])
            return b"\x7b" + pdu[1:]
        return self._nrc(0x3B, 0x12)

    def _dispatch_tcm_can_pdu(self, pdu: bytes) -> bytes | None:
        if self.tcm_can_module.absent or not pdu:
            return None
        self.tcm_can_module.pdu_log.append(pdu.hex().upper())
        sid, st = pdu[0], self.state
        resp: bytes | None = None
        if sid == 0x10 and len(pdu) == 2 and pdu[1] in (0x81, 0xC0, 0xFB):
            st.tcm_can_session = pdu[1]
            resp = bytes((0x50, pdu[1]))
        elif sid == 0x3E:
            return self._tester_present(pdu)
        elif sid == 0x21 and pdu == b"\x21\x10":
            resp = b"\x61\x10" + st.tcm_part_number
        elif sid in (0x17, 0x18):
            resp = self._read_dtcs(st.tcm_can_dtcs, pdu, 3 if sid == 0x17 else 4)
        elif sid == 0x14:
            self.tcm_can_module.clear_pdu_log.append(pdu.hex().upper())
            resp = self._clear_dtcs(st.tcm_can_dtcs, pdu)
        else:
            resp = handle_can_chassis_extension(self.tcm_can_module, pdu)
        return self._nrc(sid, 0x11) if resp is None else resp

    def handle_kline_set_baudrate(self, baudrate: int) -> None:
        """Update the simulated K-Line host UART baud rate for baud-mismatch enforcement."""
        self.state.tcm_bl.host_baudrate = int(baudrate)

    def handle_kline_bytes(self, raw: bytes) -> bytes:
        """Decode one KWP2000 K-Line request for TCM ``0x18``, AWD ``0x22``, or ABS ``0x28``."""
        self.state.stats["kline_requests"] += 1
        parsed = decode_kwp_frame(bytes(raw))
        if parsed is None:
            return b""
        dst_addr, src_addr, pdu = parsed
        reply_dst = TCM_KLINE_SOURCE_ADDR if src_addr is None else src_addr
        if dst_addr in self._kline_chassis_by_addr:
            kmod = self._kline_chassis_by_addr[dst_addr]
            resp_pdu = kmod.handle_pdu(pdu, lambda: self._inc_stat("dtc_clears"))
            return (
                b""
                if resp_pdu is None
                else encode_kwp_frame(resp_pdu, target=reply_dst, source=kmod.target_addr)
            )
        if dst_addr is not None and dst_addr != TCM_KLINE_TARGET_ADDR:
            return b""
        resp_pdu = self._dispatch_tcm_kline_pdu(pdu)
        return (
            b""
            if resp_pdu is None
            else encode_kwp_frame(resp_pdu, target=reply_dst, source=TCM_KLINE_TARGET_ADDR)
        )

    def _dispatch_tcm_kline_pdu(self, pdu: bytes) -> bytes | None:
        return dispatch_tcm_kline_pdu(self.state, pdu)

    def handle_control(self, cmd: str, msg: dict[str, Any]) -> dict[str, Any] | None:
        """Apply VQ-specific control commands; return ``None`` if unrecognized."""
        handlers = {
            "set_vq_state": self._cmd_set_vq_state,
            "set_stream_state": self._cmd_set_stream_state,
            "set_ncs_state": self._cmd_set_ncs_state,
            "simulate_s3_timeout": self._cmd_simulate_s3_timeout,
            "clear_ncs_dyn_lids": self._cmd_clear_ncs_dyn_lids,
            "set_tcm_kline_state": self._cmd_set_tcm_kline_state,
            "set_vbat": self._cmd_set_vbat,
            "set_dtcs": self._cmd_set_dtcs,
            "set_module_dtcs": self._cmd_set_module_dtcs,
            "set_chassis_state": self._cmd_set_chassis_state,
            "set_fault": self._cmd_set_fault,
            "set_10fa_enabled": self._cmd_set_10fa_enabled,
            "set_ram_bytes": self._cmd_set_ram_bytes,
            "read_ram_bytes": self._cmd_read_ram_bytes,
            "set_eeprom_bytes": self._cmd_set_eeprom_bytes,
            "read_eeprom_slice": self._cmd_read_eeprom_slice,
            "set_ramtune_state": self._cmd_set_ramtune_state,
            "simulate_ecu_reset": self._cmd_simulate_ecu_reset,
            "reset_ram_pool": self._cmd_simulate_ecu_reset,
            "emit_stock_can_frames": self._cmd_emit_stock_can_frames,
            "read_flash_slice": self._cmd_read_flash_slice,
            "read_tcm_flash_slice": self._cmd_read_tcm_flash_slice,
            "patch_flash_bytes": self._cmd_patch_flash_bytes,
            "set_bootloader_mode": self._cmd_set_bootloader_mode,
            "get_stats": lambda _m: {"ok": True, **self.snapshot()},
        }
        handler = handlers.get(cmd.strip().lower())
        return None if handler is None else handler(msg)

    def _cmd_set_vq_state(self, msg: dict[str, Any]) -> dict[str, Any]:
        apply_vq_state_patch(self.state, msg)
        return {"ok": True, "cmd": "set_vq_state"}

    def _cmd_set_stream_state(self, msg: dict[str, Any]) -> dict[str, Any]:
        return apply_stream_state_patch(self.state, msg)

    def _cmd_set_ncs_state(self, msg: dict[str, Any]) -> dict[str, Any]:
        return apply_ncs_state_patch(self.state, msg)

    def _cmd_simulate_s3_timeout(self, _msg: dict[str, Any]) -> dict[str, Any]:
        self.state.ecm_session = 0x81
        self.state.enforce_c0_nrc80 = True
        self.ncs_dyn_lid.clear()
        return {"ok": True, "session": self.state.ecm_session, "enforce_c0_nrc80": True}

    def _cmd_clear_ncs_dyn_lids(self, _msg: dict[str, Any]) -> dict[str, Any]:
        self.ncs_dyn_lid.clear()
        return {"ok": True, "ncs_dyn_lid_active": False}

    def _cmd_set_tcm_kline_state(self, msg: dict[str, Any]) -> dict[str, Any]:
        return apply_tcm_kline_state_patch(self.state, msg)

    def _cmd_set_vbat(self, msg: dict[str, Any]) -> dict[str, Any]:
        self.state.vbat_v = float(msg["voltage"] if "voltage" in msg else msg["vbat_v"])
        return {"ok": True, "vbat_v": self.state.vbat_v}

    def _cmd_set_dtcs(self, msg: dict[str, Any]) -> dict[str, Any]:
        for key in ("ecm_dtcs", "tcm_can_dtcs", "tcm_kline_dtcs"):
            if msg.get(key) is not None:
                setattr(self.state, key, normalize_dtcs(msg[key]))
        for name, mod in self.modules.items():
            if msg.get(f"{name}_dtcs") is not None:
                mod.dtcs = normalize_dtcs(msg[f"{name}_dtcs"])
        if msg.get("require_fb_for_clear") is not None:
            self.state.require_fb_for_clear = bool(msg["require_fb_for_clear"])
        return {"ok": True, "cmd": "set_dtcs"}

    def _cmd_set_module_dtcs(self, msg: dict[str, Any]) -> dict[str, Any]:
        raw_name = str(msg["module"]).strip().lower()
        name = MODULE_ALIASES.get(raw_name)
        if name is None:
            raise ValueError(f"unknown diagnostic module {raw_name!r}")
        dtcs = normalize_dtcs(msg.get("dtcs", []))
        if name == "ecm":
            self.state.ecm_dtcs = dtcs
        elif name in ("tcm_can", "tcm_kline"):
            setattr(self.state, f"{name}_dtcs", dtcs)
        elif name in self.kline_chassis:
            kl_mod = self.kline_chassis[name]
            kl_mod.dtcs = dtcs
            if isinstance(msg.get("clear_reject_pdus"), dict):
                kl_mod.clear_reject_pdus = {
                    bytes.fromhex(str(k)): int(v, 0) if isinstance(v, str) else int(v)
                    for k, v in msg["clear_reject_pdus"].items()
                }
            if msg.get("clear_logs"):
                kl_mod.clear_pdu_log.clear()
        else:
            mod = self.modules[name]
            mod.dtcs = dtcs
            if isinstance(msg.get("freeze_frame"), dict):
                mod.freeze_frame = {
                    int(k, 0) if isinstance(k, str) else int(k): bytes.fromhex(str(v))
                    for k, v in msg["freeze_frame"].items()
                }
            if isinstance(msg.get("clear_reject_pdus"), dict):
                mod.clear_reject_pdus = {
                    bytes.fromhex(str(k)): int(v, 0) if isinstance(v, str) else int(v)
                    for k, v in msg["clear_reject_pdus"].items()
                }
            if msg.get("clear_logs"):
                mod.clear_pdu_log.clear()
        return {"ok": True, "module": name, "dtc_count": len(dtcs)}

    def _cmd_set_chassis_state(self, msg: dict[str, Any]) -> dict[str, Any]:
        raw_name = str(msg["module"]).strip().lower()
        name = MODULE_ALIASES.get(raw_name)
        if name is None:
            raise ValueError(f"unknown chassis module {raw_name!r}")
        target: Any = (
            self.tcm_can_module
            if name == "tcm_can"
            else self.kline_chassis.get(name, self.modules.get(name))
        )
        if target is None:
            raise ValueError(f"module {raw_name!r} does not support set_chassis_state")
        if msg.get("absent") is not None:
            target.absent = bool(msg["absent"])
        if msg.get("uds_only") is not None and hasattr(target, "uds_only"):
            target.uds_only = bool(msg["uds_only"])
        if msg.get("reject_bitmap_bank0") is not None:
            target.reject_bitmap_bank0 = bool(msg["reject_bitmap_bank0"])
        if msg.get("disabled_lids") is not None:
            target.disabled_lids = {int(v) for v in msg["disabled_lids"]}
        if msg.get("disabled_rids") is not None and hasattr(target, "disabled_rids"):
            target.disabled_rids = {int(v) for v in msg["disabled_rids"]}
        if msg.get("disabled_ws_lids") is not None and hasattr(target, "disabled_ws_lids"):
            target.disabled_ws_lids = {int(v) for v in msg["disabled_ws_lids"]}
        if msg.get("disabled_read_lids") is not None and hasattr(target, "disabled_read_lids"):
            target.disabled_read_lids = {int(v) for v in msg["disabled_read_lids"]}
        if msg.get("omit_dids") is not None:
            target.omit_dids = {int(v) for v in msg["omit_dids"]}
        if msg.get("eps_spec_mode") is not None and hasattr(target, "eps_spec_mode"):
            target.eps_spec_mode = str(msg["eps_spec_mode"])
        if msg.get("spec_mode") is not None and hasattr(target, "spec_mode"):
            target.spec_mode = str(msg["spec_mode"])
        if msg.get("bcm_ipdm_profile") is not None and hasattr(target, "bcm_ipdm_profile"):
            target.bcm_ipdm_profile = str(msg["bcm_ipdm_profile"])
        if msg.get("stop_dialect") is not None and hasattr(target, "stop_dialect"):
            target.stop_dialect = str(msg["stop_dialect"])
        if msg.get("reject_stop_trailer") is not None and hasattr(target, "reject_stop_trailer"):
            target.reject_stop_trailer = bool(msg["reject_stop_trailer"])
        if msg.get("s3_nrc80_once") is not None and hasattr(target, "s3_nrc80_once"):
            target.s3_nrc80_once = bool(msg["s3_nrc80_once"])
        if msg.get("enforce_c0_nrc80") is not None and hasattr(target, "enforce_c0_nrc80"):
            target.enforce_c0_nrc80 = bool(msg["enforce_c0_nrc80"])
        if msg.get("force_bitmap_continuation") is not None and hasattr(
            target, "force_bitmap_continuation"
        ):
            target.force_bitmap_continuation = bool(msg["force_bitmap_continuation"])
        if msg.get("ecu_id_2183_hex") is not None and hasattr(target, "ecu_id_2183"):
            target.ecu_id_2183 = bytes.fromhex(str(msg["ecu_id_2183_hex"]))
        if msg.get("drop_0xac") is not None and hasattr(target, "drop_0xac"):
            target.drop_0xac = bool(msg["drop_0xac"])
        if isinstance(msg.get("clear_reject_pdus"), dict):
            target.clear_reject_pdus = {
                bytes.fromhex(str(k)): int(v, 0) if isinstance(v, str) else int(v)
                for k, v in msg["clear_reject_pdus"].items()
            }
        if msg.get("dtcs") is not None:
            dtcs = normalize_dtcs(msg["dtcs"])
            if name == "tcm_can":
                self.state.tcm_can_dtcs = dtcs
            else:
                target.dtcs = dtcs
        if msg.get("clear_logs"):
            target.pdu_log.clear()
            target.clear_pdu_log.clear()
        return {"ok": True, "module": name, "absent": bool(target.absent)}

    def _cmd_set_fault(self, msg: dict[str, Any]) -> dict[str, Any]:
        for flag in _FAULT_FLAGS:
            if msg.get(flag) is not None:
                setattr(self.state, flag, bool(msg[flag]))
        if msg.get("eeprom_nrc23_polls") is not None:
            self.state.eeprom_nrc23_polls = max(0, int(msg["eeprom_nrc23_polls"]))
        for k_attr in ("drop_next_read", "drop_next_mem_read"):
            if msg.get(f"eep_{k_attr}") is not None:
                setattr(self.eep_kernel, k_attr, max(0, int(msg[f"eep_{k_attr}"])))
        for k_attr in ("corrupt_next_crc", "corrupt_next_mem_crc", "advertise_mem_read_mf"):
            if msg.get(f"eep_{k_attr}") is not None:
                setattr(self.eep_kernel, k_attr, bool(msg[f"eep_{k_attr}"]))
        if "eep_fail_commit_at" in msg:
            raw = msg["eep_fail_commit_at"]
            self.eep_kernel.fail_commit_at = None if raw is None else int(raw)
        return {"ok": True, "cmd": "set_fault"}

    def _cmd_set_10fa_enabled(self, msg: dict[str, Any]) -> dict[str, Any]:
        self.state.enable_10fa = bool(msg.get("enabled", True))
        return {"ok": True, "enable_10fa": self.state.enable_10fa}

    def _cmd_set_ram_bytes(self, msg: dict[str, Any]) -> dict[str, Any]:
        addr, data = int(msg["addr"]), bytes.fromhex(str(msg["data_hex"]))
        for i, byte in enumerate(data):
            self.state.ram_mem[addr + i] = byte
        return {"ok": True, "addr": addr, "size": len(data)}

    def _cmd_read_ram_bytes(self, msg: dict[str, Any]) -> dict[str, Any]:
        addr, size = int(msg["addr"]), int(msg["size"])
        chunk = bytes(self.state.ram_mem.get(addr + i, 0) & 0xFF for i in range(size))
        return {"ok": True, "addr": addr, "size": size, "data_hex": chunk.hex().upper()}

    def _cmd_set_eeprom_bytes(self, msg: dict[str, Any]) -> dict[str, Any]:
        addr, data = int(msg["addr"]), bytes.fromhex(str(msg["data_hex"]))
        if addr < 0 or addr + len(data) > len(self.state.eeprom):
            raise ValueError(f"EEPROM write [0x{addr:X}, 0x{addr + len(data):X}) out of bounds")
        self.state.eeprom[addr : addr + len(data)] = data
        return {"ok": True, "addr": addr, "size": len(data)}

    def _cmd_read_eeprom_slice(self, msg: dict[str, Any]) -> dict[str, Any]:
        addr, size = int(msg["addr"]), int(msg["size"])
        if addr < 0 or size < 0 or addr + size > len(self.state.eeprom):
            raise ValueError(f"EEPROM slice [0x{addr:X}, 0x{addr + size:X}) out of bounds")
        return {
            "ok": True,
            "addr": addr,
            "size": size,
            "data_hex": bytes(self.state.eeprom[addr : addr + size]).hex().upper(),
        }

    def _cmd_set_ramtune_state(self, msg: dict[str, Any]) -> dict[str, Any]:
        self.ramtune.configure(msg)
        return {
            "ok": True,
            "ramtune_locked": self.ramtune.locked,
            "ramtune_active_slots": self.ramtune.active_count,
            "ramtune_pool_bytes_used": self.ramtune.pool_bytes_used,
        }

    def _cmd_simulate_ecu_reset(self, msg: dict[str, Any]) -> dict[str, Any]:
        self._power_on_reset(clear_ram_mem=bool(msg.get("clear_ram_mem", False)))
        return {"ok": True, "reboot_count": self.state.stats["wdt_resets"]}

    def _cmd_emit_stock_can_frames(self, _msg: dict[str, Any]) -> dict[str, Any]:
        return {
            "ok": True,
            "frames": [
                {"can_id": c, "data_hex": p.hex().upper()} for c, p in self.emit_stock_can_frames()
            ],
        }

    def _cmd_read_flash_slice(self, msg: dict[str, Any]) -> dict[str, Any]:
        addr, size = int(msg["addr"]), int(msg["size"])
        if addr < 0 or size < 0 or addr + size > len(self.state.rom):
            raise ValueError(f"flash slice [0x{addr:X}, 0x{addr + size:X}) out of bounds")
        return {
            "ok": True,
            "addr": addr,
            "size": size,
            "data_hex": bytes(self.state.rom[addr : addr + size]).hex().upper(),
        }

    def _cmd_read_tcm_flash_slice(self, msg: dict[str, Any]) -> dict[str, Any]:
        addr, size = int(msg["addr"]), int(msg["size"])
        if addr < 0 or size < 0 or addr + size > len(self.state.tcm_rom):
            raise ValueError(f"TCM flash slice [0x{addr:X}, 0x{addr + size:X}) out of bounds")
        return {
            "ok": True,
            "addr": addr,
            "size": size,
            "data_hex": bytes(self.state.tcm_rom[addr : addr + size]).hex().upper(),
        }

    def _cmd_patch_flash_bytes(self, msg: dict[str, Any]) -> dict[str, Any]:
        return patch_flash_bytes(self.state.rom, msg, CODE_START)

    def _cmd_set_bootloader_mode(self, msg: dict[str, Any]) -> dict[str, Any]:
        st = self.state
        if bool(msg.get("in_bootloader", True)):
            tail_off = len(st.rom) - TAIL_MAGIC_FROM_END
            st.rom[tail_off : tail_off + 4] = b"\xff\xff\xff\xff"
            st.rom[len(st.rom) - 0x80] = 0xFF
            self._power_on_reset()
        else:
            st.in_bootloader = False
        return {"ok": True, "in_bootloader": st.in_bootloader}

    def snapshot(self) -> dict[str, Any]:
        """Return diagnostic summary of the simulated ECM, chassis ECUs, and TCM state."""
        st = self.state
        return {
            "vbat_v": st.vbat_v,
            "cal_id": st.cal_id,
            "session": st.ecm_session,
            "bootloader_mode": st.in_bootloader,
            "rom_size": len(st.rom),
            "eeprom_size": len(st.eeprom),
            "reboot_count": st.stats["wdt_resets"],
            "enable_10fa": st.enable_10fa,
            "eep_kernel_active": self._eep_kernel_active,
            "eep_commits": len(self.eep_kernel.commits),
            "ramtune_ops": self.ramtune.ops_count,
            "ramtune_locked": self.ramtune.locked,
            "ramtune_active_slots": self.ramtune.active_count,
            "ramtune_pool_bytes_used": self.ramtune.pool_bytes_used,
            "watch_active": self.watch.active,
            "watch_generation": self.watch.generation,
            "watch_group_count": self.watch.group_count,
            "watch_cmd_log": list(self.watch.cmd_log),
            "vq_stream_enabled": st.vq_stream_enabled,
            "vq_autostart_enabled": st.vq_autostart_enabled,
            "vq_autostart_saved": st.vq_autostart_saved,
            "stream_cmd_log": list(st.stream_cmd_log),
            "nats_locked": st.nats_locked,
            "ncs_dyn_lid_active": bool(self.ncs_dyn_lid._defs),
            "ecm_dtc_count": len(st.ecm_dtcs),
            "tcm_can_dtc_count": len(st.tcm_can_dtcs),
            "tcm_kline_dtc_count": len(st.tcm_kline_dtcs),
            "tcm_kline_sid14_levels": list(st.tcm_kline_sid14_levels),
            "tcm_kline_pdu_log": list(st.tcm_kline_pdu_log),
            "tcm_in_bootloader": st.tcm_bl.in_bootloader,
            "tcm_ecu_baudrate": st.tcm_bl.ecu_baudrate,
            "tcm_host_baudrate": st.tcm_bl.host_baudrate,
            "tcm_baud_history": list(st.tcm_bl.baud_history),
            "tcm_erase_history": [list(item) for item in st.tcm_bl.erase_history],
            "tcm_download_history": [list(item) for item in st.tcm_bl.download_history],
            "tcm_flash_read_count": st.tcm_bl.flash_read_count,
            "tcm_rom_sha256": hashlib.sha256(st.tcm_rom).hexdigest(),
            "tcm_boot_sha256": hashlib.sha256(st.tcm_rom[:MPC555_BOOT_END]).hexdigest(),
            "module_dtc_counts": {name: len(mod.dtcs) for name, mod in self.modules.items()},
            "module_clear_pdu_logs": {
                "tcm_can": list(self.tcm_can_module.clear_pdu_log),
                **{name: list(mod.clear_pdu_log) for name, mod in self.modules.items()},
                **{name: list(mod.clear_pdu_log) for name, mod in self.kline_chassis.items()},
            },
            "chassis_pdu_logs": {
                "tcm_can": list(self.tcm_can_module.pdu_log),
                **{name: list(mod.pdu_log) for name, mod in self.modules.items()},
                **{name: list(mod.pdu_log) for name, mod in self.kline_chassis.items()},
            },
            "kline_chassis_dtc_counts": {
                name: len(mod.dtcs) for name, mod in self.kline_chassis.items()
            },
            "active_tests_count": len(st.active_tests),
            "work_support_count": len(st.work_support),
            "stats": dict(st.stats),
        }


__all__ = [
    "ABS_KLINE_TARGET_ADDR",
    "ABS_RX_CAN_ID",
    "ABS_TX_CAN_ID",
    "AWD_KLINE_TARGET_ADDR",
    "AWD_RX_CAN_ID",
    "AWD_TX_CAN_ID",
    "BCM_RX_CAN_ID",
    "BCM_TX_CAN_ID",
    "ECM_RX_CAN_ID",
    "ECM_TX_CAN_ID",
    "EPS_RX_CAN_ID",
    "EPS_TX_CAN_ID",
    "FOUR_WAS_FRONT_RX_CAN_ID",
    "FOUR_WAS_FRONT_TX_CAN_ID",
    "FOUR_WAS_MAIN_RX_CAN_ID",
    "FOUR_WAS_MAIN_TX_CAN_ID",
    "IPDM_RX_CAN_ID",
    "IPDM_TX_CAN_ID",
    "METER_RX_CAN_ID",
    "METER_TX_CAN_ID",
    "TCM_KLINE_SOURCE_ADDR",
    "TCM_KLINE_TARGET_ADDR",
    "TCM_RX_CAN_ID",
    "TCM_TX_CAN_ID",
    "VQ_CTRL_TX_CAN_ID",
    "VQ_RAMTUNE_RX_CAN_ID",
    "VQ_STOCK_CAN_IDS",
    "VQ_TELEMETRY_BASE_CAN_ID",
    "VQ_TELEMETRY_PROTOCOL_VERSION",
    "VQ_TELEMETRY_SCHEMA_CRC16",
    "VQ_WATCH_RX_CAN_ID",
    "VirtualHitachiVqCore",
    "VirtualHitachiVqState",
]
