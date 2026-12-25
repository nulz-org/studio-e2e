"""Pure-Python ISO 15765-2 (ISO-TP) ECU-side framing and reassembly state machine."""

from __future__ import annotations

_PCI_SF = 0x0
_PCI_FF = 0x1
_PCI_CF = 0x2
_PCI_FC = 0x3

_FS_CTS = 0x0
_FS_WAIT = 0x1
_FS_OVERFLOW = 0x2

_MAX_PAYLOAD = 4095
_FLOW_CONTROL_CTS = b"\x30\x00\x00\x00\x00\x00\x00\x00"


def _pad8(frame: bytes) -> bytes:
    if len(frame) >= 8:
        return frame[:8]
    return frame + bytes(8 - len(frame))


def segment_isotp_payload(payload: bytes) -> list[bytes]:
    """Segment a 1..4095-byte ISO-TP payload into 8-byte Classic CAN frames."""
    raw = bytes(payload)
    total = len(raw)
    if total == 0 or total > _MAX_PAYLOAD:
        raise ValueError(f"ISO-TP payload length {total} outside 1..{_MAX_PAYLOAD}")
    if total <= 7:
        return [_pad8(bytes(((_PCI_SF << 4) | total,)) + raw)]

    frames: list[bytes] = [
        bytes(((_PCI_FF << 4) | ((total >> 8) & 0x0F), total & 0xFF)) + raw[:6],
    ]
    offset = 6
    seq = 1
    while offset < total:
        chunk = raw[offset : offset + 7]
        offset += len(chunk)
        frames.append(_pad8(bytes(((_PCI_CF << 4) | (seq & 0x0F),)) + chunk))
        seq = (seq + 1) & 0x0F
    return frames


class IsoTpEcuLink:
    """ECU-side ISO 15765-2 state machine for multi-frame RX and segmented TX."""

    def __init__(self) -> None:
        self._rx_expected: int | None = None
        self._rx_buf = bytearray()
        self._rx_next_seq = 1
        self._tx_frames: list[bytes] = []
        self._tx_index = 0
        self._tx_waiting_fc = False
        self._tx_block_remaining: int | None = None

    def reset(self) -> None:
        """Clear active RX and TX multi-frame state."""
        self._rx_expected = None
        self._rx_buf.clear()
        self._rx_next_seq = 1
        self._tx_frames.clear()
        self._tx_index = 0
        self._tx_waiting_fc = False
        self._tx_block_remaining = None

    def start_response(self, payload: bytes) -> list[bytes]:
        """Begin transmitting a response payload and return frames ready to emit immediately."""
        frames = segment_isotp_payload(payload)
        if len(frames) == 1:
            return frames
        self._tx_frames = frames
        self._tx_index = 1
        self._tx_waiting_fc = True
        self._tx_block_remaining = None
        return [frames[0]]

    def _drain_tx_block(self) -> list[bytes]:
        out: list[bytes] = []
        while self._tx_index < len(self._tx_frames) and not self._tx_waiting_fc:
            out.append(self._tx_frames[self._tx_index])
            self._tx_index += 1
            if self._tx_index >= len(self._tx_frames):
                self._tx_frames.clear()
                self._tx_index = 0
                self._tx_block_remaining = None
                break
            if self._tx_block_remaining is not None:
                self._tx_block_remaining -= 1
                if self._tx_block_remaining <= 0:
                    self._tx_waiting_fc = True
                    break
        return out

    def _handle_sf(self, data: bytes) -> tuple[list[bytes], bytes | None]:
        sf_len = data[0] & 0x0F
        if not (1 <= sf_len <= 7) or sf_len > len(data) - 1:
            return [], None
        self._rx_expected = None
        self._rx_buf.clear()
        self._rx_next_seq = 1
        return [], bytes(data[1 : 1 + sf_len])

    def _handle_ff(self, data: bytes) -> tuple[list[bytes], bytes | None]:
        if len(data) < 8:
            return [], None
        ff_len = ((data[0] & 0x0F) << 8) | data[1]
        if ff_len < 8 or ff_len > _MAX_PAYLOAD:
            return [], None
        self._rx_expected = ff_len
        self._rx_buf = bytearray(data[2:8])
        self._rx_next_seq = 1
        return [_FLOW_CONTROL_CTS], None

    def _handle_cf(self, data: bytes) -> tuple[list[bytes], bytes | None]:
        if self._rx_expected is None:
            return [], None
        seq = data[0] & 0x0F
        if seq != self._rx_next_seq:
            self._rx_expected = None
            self._rx_buf.clear()
            self._rx_next_seq = 1
            return [], None
        remaining = self._rx_expected - len(self._rx_buf)
        take = min(remaining, len(data) - 1, 7)
        self._rx_buf.extend(data[1 : 1 + take])
        self._rx_next_seq = (self._rx_next_seq + 1) & 0x0F
        if len(self._rx_buf) >= self._rx_expected:
            payload = bytes(self._rx_buf[: self._rx_expected])
            self._rx_expected = None
            self._rx_buf.clear()
            self._rx_next_seq = 1
            return [], payload
        return [], None

    def _handle_fc(self, data: bytes) -> tuple[list[bytes], bytes | None]:
        if not self._tx_waiting_fc or len(data) < 3:
            return [], None
        status = data[0] & 0x0F
        if status == _FS_WAIT:
            return [], None
        if status == _FS_OVERFLOW:
            self._tx_frames.clear()
            self._tx_index = 0
            self._tx_waiting_fc = False
            self._tx_block_remaining = None
            return [], None
        if status != _FS_CTS:
            return [], None
        block_size = data[1]
        self._tx_block_remaining = block_size if block_size > 0 else None
        self._tx_waiting_fc = False
        return self._drain_tx_block(), None

    def feed_can_frame(self, data: bytes) -> tuple[list[bytes], bytes | None]:
        """Process one incoming CAN frame.

        Returns ``(frames_to_emit_now, completed_request_payload_or_none)``.
        """
        if not data:
            return [], None
        pci = (data[0] >> 4) & 0x0F
        if pci == _PCI_SF:
            return self._handle_sf(data)
        if pci == _PCI_FF:
            return self._handle_ff(data)
        if pci == _PCI_CF:
            return self._handle_cf(data)
        if pci == _PCI_FC:
            return self._handle_fc(data)
        return [], None
