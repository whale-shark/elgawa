"""Pure MQTT 3.1.1 packet codec (ISO/IEC 20922; stdlib only, no I/O).

Wire format of every control packet::

    byte 0        high nibble = packet type, low nibble = flags
    byte 1..n     remaining length: up to 4 continuation-coded bytes
    ...           variable header + payload (``remaining length`` bytes)

This module only turns bytes into packets and packets into bytes; the
transport lives in :mod:`elgawa.mqtt.client`.

Notes for the Home Assistant bridge use case:
* discovery publishing is QoS 0 retained, command publishing is QoS 1
  (PUBACK), command subscribing is QoS 0/1;
* encoders are strict (they raise :class:`CodecError` on invalid input)
  while the decoder is forgiving: unrecognised packet types are surfaced
  as a :class:`Packet` carrying the raw frame bytes.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Sequence

# -- control packet types (fixed header, high nibble) --------------------
CONNECT = 1
CONNACK = 2
PUBLISH = 3
PUBACK = 4
PUBREC = 5
PUBREL = 6
PUBCOMP = 7
SUBSCRIBE = 8
SUBACK = 9
UNSUBSCRIBE = 10
UNSUBACK = 11
PINGREQ = 12
PINGRESP = 13
DISCONNECT = 14
RESERVED = 15

#: packet types whose variable header is exactly a packet id
_ACK_TYPES = (PUBACK, PUBREC, PUBREL, PUBCOMP)

PROTOCOL_NAME = b"MQTT"
PROTOCOL_LEVEL = 4  # "level 4" == MQTT 3.1.1

#: largest addressable remaining length: 4 bytes * 7 bits == 0x0FFFFFFF
MAX_REMAINING_LENGTH = 0x0FFF_FFFF  # 268_435_455 == 256MB - 1
MAX_STRING_LENGTH = 0xFFFF

# CONNECT flag bits (ISO/IEC 20922 3.1.2.3)
FLAG_USERNAME = 0x80
FLAG_PASSWORD = 0x40
FLAG_WILL_QOS_MASK = 0x30
FLAG_WILL_RETAIN = 0x08
FLAG_WILL = 0x04
FLAG_CLEAN_SESSION = 0x02

# PUBLISH flag bits
FLAG_DUP = 0x08
FLAG_PUBLISH_QOS_MASK = 0x06
FLAG_RETAIN = 0x01

#: reserved bits of SUBSCRIBE/UNSUBSCRIBE must be 0b0010
_RESERVED_BITS_0010 = 0x02


class CodecError(ValueError):
    """Raised for malformed packets or invalid encoder arguments."""


# -- remaining length (variable integer) ---------------------------------
def encode_remaining_length(value: int) -> bytes:
    """Encode a remaining length as 1..4 continuation-coded bytes.

    >>> encode_remaining_length(0), encode_remaining_length(128)
    (b'\\x00', b'\\x80\\x01')
    """
    if not isinstance(value, int) or isinstance(value, bool):
        raise CodecError("remaining length must be an int")
    if not 0 <= value <= MAX_REMAINING_LENGTH:
        raise CodecError(f"remaining length out of range: {value}")
    out = bytearray()
    while True:
        byte = value % 128
        value //= 128
        if value:
            byte |= 0x80
        out.append(byte)
        if not value:
            return bytes(out)


def _scan_remaining_length(data: bytes | bytearray, offset: int) -> tuple[int, int] | None:
    """Return ``(value, bytes_used)`` at ``offset`` or ``None`` if incomplete.

    Raises :class:`CodecError` when the encoding is invalid (more than four
    continuation bytes, i.e. a length above the 256MB protocol limit).
    """
    multiplier = 1
    value = 0
    idx = offset
    while True:
        if idx >= len(data):
            return None  # need more bytes
        byte = data[idx]
        value += (byte & 0x7F) * multiplier
        idx += 1
        if not byte & 0x80:
            break
        multiplier *= 128
        if multiplier > 128 ** 3:  # a 5th continuation byte is illegal
            raise CodecError("malformed remaining length (more than 4 bytes)")
    if value > MAX_REMAINING_LENGTH:
        raise CodecError(f"remaining length exceeds protocol limit: {value}")
    return value, idx - offset


def decode_remaining_length(data: bytes | bytearray, offset: int = 0) -> tuple[int, int]:
    """Decode a remaining length at ``offset``.

    Returns ``(value, encoded_length)``. Raises :class:`CodecError` when the
    bytes at ``offset`` are truncated or longer than the 4-byte protocol cap.
    """
    scanned = _scan_remaining_length(data, offset)
    if scanned is None:
        raise CodecError("truncated remaining length")
    return scanned


# -- length-prefixed fields ----------------------------------------------
def _encode_string(text: str) -> bytes:
    if not isinstance(text, str):
        raise CodecError("expected str")
    raw = text.encode("utf-8")
    if len(raw) > MAX_STRING_LENGTH:
        raise CodecError(f"string too long: {len(raw)} bytes")
    if "\x00" in text:
        raise CodecError("NUL character is not allowed in MQTT strings")
    return len(raw).to_bytes(2, "big") + raw


def _encode_bytes(raw: bytes | str) -> bytes:
    """Length-prefix a binary field; a ``str`` is UTF-8 encoded first."""
    if isinstance(raw, str):
        raw = raw.encode("utf-8")
    if not isinstance(raw, (bytes, bytearray, memoryview)):
        raise CodecError("expected bytes")
    raw = bytes(raw)
    if len(raw) > MAX_STRING_LENGTH:
        raise CodecError(f"binary field too long: {len(raw)} bytes")
    return len(raw).to_bytes(2, "big") + raw


def _encode_u16(value: int) -> bytes:
    if not isinstance(value, int) or isinstance(value, bool) or not 0 <= value <= 0xFFFF:
        raise CodecError(f"expected 16-bit unsigned int, got {value!r}")
    return value.to_bytes(2, "big")


def _read_u16(frame: bytes, offset: int) -> int:
    if offset + 2 > len(frame):
        raise CodecError("truncated 16-bit field")
    return int.from_bytes(frame[offset:offset + 2], "big")


def _read_string(frame: bytes, offset: int) -> tuple[str, int]:
    """Decode a length-prefixed UTF-8 string; returns ``(value, next_offset)``."""
    length = _read_u16(frame, offset)
    start = offset + 2
    end = start + length
    if end > len(frame):
        raise CodecError("truncated string field")
    raw = frame[start:end]
    if b"\x00" in raw:
        raise CodecError("NUL character is not allowed in MQTT strings")
    try:
        return raw.decode("utf-8"), end
    except UnicodeDecodeError as exc:
        raise CodecError(f"invalid UTF-8 in packet: {exc}") from exc


def _frame(first_byte: int, body: bytes | bytearray) -> bytes:
    head = bytes([first_byte & 0xFF]) + encode_remaining_length(len(body))
    return head + bytes(body)


# -- encoders -------------------------------------------------------------
def encode_connect(
    client_id: str,
    keepalive: int = 60,
    clean_session: bool = True,
    username: str | None = None,
    password: str | bytes | None = None,
    will_topic: str | None = None,
    will_payload: bytes = b"",
    will_qos: int = 0,
    will_retain: bool = False,
) -> bytes:
    """CONNECT (type 1), protocol name "MQTT", level 4.

    Payload order is fixed by the spec: client id, will topic, will message,
    user name, password. A ``will_topic`` of ``None`` means "no will".
    """
    if not 0 <= keepalive <= 0xFFFF:
        raise CodecError(f"keepalive out of range: {keepalive}")
    if will_qos not in (0, 1, 2):
        raise CodecError(f"will QoS must be 0, 1 or 2, got {will_qos}")
    if will_qos and will_topic is None:
        raise CodecError("will QoS requires a will topic")
    if password is not None and username is None:
        raise CodecError("a password requires a username")

    flags = 0
    if clean_session:
        flags |= FLAG_CLEAN_SESSION

    body = bytearray(_encode_string(client_id or ""))
    if will_topic is not None:
        if not will_topic:
            raise CodecError("will topic must not be empty")
        flags |= FLAG_WILL
        flags |= (will_qos & 0x03) << 4
        if will_retain:
            flags |= FLAG_WILL_RETAIN
        body += _encode_string(will_topic)
        body += _encode_bytes(will_payload or b"")
    if username is not None:
        flags |= FLAG_USERNAME
        body += _encode_string(username)
    if password is not None:
        flags |= FLAG_PASSWORD
        body += _encode_bytes(password)

    # variable header: length-prefixed name (2B), level, flags, keepalive
    variable = len(PROTOCOL_NAME).to_bytes(2, "big") + PROTOCOL_NAME
    variable += bytes([PROTOCOL_LEVEL, flags]) + _encode_u16(keepalive)
    return _frame(CONNECT << 4, variable + bytes(body))


def encode_publish(
    topic: str,
    payload: bytes = b"",
    qos: int = 0,
    retain: bool = False,
    dup: bool = False,
    packet_id: int | None = None,
) -> bytes:
    """PUBLISH (type 3). A packet id is present if and only if ``qos > 0``."""
    if qos not in (0, 1, 2):
        raise CodecError(f"QoS must be 0, 1 or 2, got {qos}")
    if not topic:
        raise CodecError("topic must not be empty")
    if qos == 0:
        if packet_id is not None:
            raise CodecError("packet id is only valid for QoS > 0")
    else:
        if packet_id is None:
            raise CodecError("packet id is required for QoS > 0")
        if not 1 <= packet_id <= 0xFFFF:
            raise CodecError(f"packet id must be in 1..65535, got {packet_id!r}")

    flags = PUBLISH << 4
    if dup:
        flags |= FLAG_DUP
    flags |= (qos & 0x03) << 1
    if retain:
        flags |= FLAG_RETAIN

    if not isinstance(payload, (bytes, bytearray, memoryview)):
        raise CodecError("payload must be bytes")
    raw_payload = bytes(payload)

    body = bytearray(_encode_string(topic))
    if qos:
        body += _encode_u16(packet_id)
    body += raw_payload
    return _frame(flags, body)


def encode_subscribe(subscriptions: Sequence[tuple[str, int]], packet_id: int) -> bytes:
    """SUBSCRIBE (type 8): packet id, then (topic filter, requested QoS) pairs."""
    subs = list(subscriptions)
    if not subs:
        raise CodecError("at least one subscription is required")
    body = bytearray(_encode_u16(packet_id))
    for item in subs:
        topic, qos = item
        if qos not in (0, 1, 2):
            raise CodecError(f"requested QoS must be 0, 1 or 2, got {qos}")
        if not topic:
            raise CodecError("topic filter must not be empty")
        body += _encode_string(topic)
        body += bytes([qos & 0x03])
    return _frame((SUBSCRIBE << 4) | _RESERVED_BITS_0010, body)


def encode_unsubscribe(topics: Sequence[str], packet_id: int) -> bytes:
    """UNSUBSCRIBE (type 10): packet id, then topic filters."""
    names = list(topics)
    if not names:
        raise CodecError("at least one topic filter is required")
    body = bytearray(_encode_u16(packet_id))
    for topic in names:
        if not topic:
            raise CodecError("topic filter must not be empty")
        body += _encode_string(topic)
    return _frame((UNSUBSCRIBE << 4) | _RESERVED_BITS_0010, body)


def encode_ack(type: int, packet_id: int) -> bytes:
    """PUBACK/PUBREC/PUBREL/PUBCOMP: variable header is just the packet id."""
    if type not in _ACK_TYPES:
        raise CodecError(f"not an acknowledgement type: {type!r}")
    if not 1 <= packet_id <= 0xFFFF:
        raise CodecError(f"packet id must be in 1..65535, got {packet_id!r}")
    flags = type << 4
    if type == PUBREL:
        flags |= _RESERVED_BITS_0010  # PUBREL reserves 0b0010
    return _frame(flags, _encode_u16(packet_id))


def encode_pingreq() -> bytes:
    return bytes((PINGREQ << 4, 0x00))


def encode_disconnect() -> bytes:
    return bytes((DISCONNECT << 4, 0x00))


# -- decoders for server-side bodies (used by tests / broker experiments) --
def parse_subscription_frame(frame: bytes) -> tuple[int, list[tuple[str, int]]]:
    """Split a SUBSCRIBE body (``Packet.payload``) into packet id + filters."""
    packet_id = _read_u16(frame, 0)
    offset = 2
    subs: list[tuple[str, int]] = []
    while offset < len(frame):
        topic, offset = _read_string(frame, offset)
        if offset >= len(frame):
            raise CodecError("SUBSCRIBE filter is missing its QoS byte")
        qos = frame[offset] & 0x03
        offset += 1
        subs.append((topic, qos))
    if not subs:
        raise CodecError("SUBSCRIBE without filters")
    return packet_id, subs


def parse_unsubscribe_frame(frame: bytes) -> tuple[int, list[str]]:
    """Split an UNSUBSCRIBE body (``Packet.payload``) into packet id + filters."""
    packet_id = _read_u16(frame, 0)
    offset = 2
    topics: list[str] = []
    while offset < len(frame):
        topic, offset = _read_string(frame, offset)
        topics.append(topic)
    if not topics:
        raise CodecError("UNSUBSCRIBE without filters")
    return packet_id, topics


# -- packets --------------------------------------------------------------
@dataclass
class Packet:
    """One decoded control packet (unparsed bodies stay in ``payload``)."""

    type: int
    flags: int = 0
    dup: bool = False
    qos: int = 0
    retain: bool = False
    packet_id: int | None = None
    topic: str | None = None
    payload: bytes | None = None
    connack_session_present: bool | None = None
    connack_code: int | None = None
    suback_codes: list[int] | None = None


def _decode_frame(first_byte: int, frame: bytes) -> Packet:
    ptype = (first_byte >> 4) & 0x0F
    flags = first_byte & 0x0F
    pkt = Packet(type=ptype, flags=flags)

    if ptype == CONNACK:
        if len(frame) != 2:
            raise CodecError(f"CONNACK must have 2 bytes, got {len(frame)}")
        pkt.connack_session_present = bool(frame[0] & 0x01)
        pkt.connack_code = frame[1]
        return pkt

    if ptype == PUBLISH:
        pkt.dup = bool(flags & FLAG_DUP)
        pkt.qos = (flags & FLAG_PUBLISH_QOS_MASK) >> 1
        pkt.retain = bool(flags & FLAG_RETAIN)
        if pkt.qos == 3:
            raise CodecError("PUBLISH QoS 3 is not valid")
        pkt.topic, offset = _read_string(frame, 0)
        if not pkt.topic:
            raise CodecError("PUBLISH topic must not be empty")
        if pkt.qos:
            pkt.packet_id = _read_u16(frame, offset)
            offset += 2
            if not pkt.packet_id:
                raise CodecError("packet id 0 is reserved")
        pkt.payload = frame[offset:]
        return pkt

    if ptype in _ACK_TYPES or ptype == UNSUBACK:
        if len(frame) < 2:
            raise CodecError("acknowledgement is missing its packet id")
        pkt.packet_id = _read_u16(frame, 0)
        if len(frame) > 2:  # tolerate trailing bytes instead of dropping them
            pkt.payload = frame[2:]
        return pkt

    if ptype == SUBACK:
        if len(frame) < 2:
            raise CodecError("SUBACK is missing its packet id")
        pkt.packet_id = _read_u16(frame, 0)
        pkt.suback_codes = list(frame[2:])
        return pkt

    if ptype in (SUBSCRIBE, UNSUBSCRIBE):
        # client-side we should never receive these; decode enough to log them
        pkt.packet_id = _read_u16(frame, 0)
        try:
            pkt.topic, _ = _read_string(frame, 2)
        except CodecError:
            pkt.topic = None
        pkt.payload = frame
        return pkt

    if ptype == CONNECT:
        # servers only: keep the raw body, the client never decodes CONNECT
        pkt.payload = frame
        return pkt

    if ptype in (PINGREQ, PINGRESP, DISCONNECT):
        if frame:
            pkt.payload = frame
        return pkt

    # unknown / reserved type: hand back type + flags with the raw frame
    pkt.payload = frame
    return pkt


class PacketReader:
    """Incremental frame splitter: :meth:`feed` bytes, :meth:`poll` packets.

    Partial frames stay buffered until their remaining length is satisfied,
    so arbitrary chunk boundaries (including byte-at-a-time feeding) are fine.
    """

    def __init__(self, max_packet_size: int = MAX_REMAINING_LENGTH + 2) -> None:
        self._buf = bytearray()
        self._max = max_packet_size

    def feed(self, data: bytes | bytearray | memoryview) -> None:
        if data:
            self._buf += data

    @property
    def buffered(self) -> int:
        """Bytes currently held (a partial frame, or an undrained full one)."""
        return len(self._buf)

    def clear(self) -> None:
        self._buf.clear()

    def poll(self) -> Packet | None:
        """Return the next complete packet, or ``None`` if more input is needed.

        Raises :class:`CodecError` on a malformed header, a remaining length
        above the protocol limit, or a packet larger than ``max_packet_size``.
        """
        if not self._buf:
            return None
        first_byte = self._buf[0]
        scanned = _scan_remaining_length(self._buf, 1)
        if scanned is None:
            return None  # header not complete yet
        remaining, used = scanned
        total = 1 + used + remaining
        if total > self._max:
            self._buf.clear()
            raise CodecError(f"packet of {remaining} bytes exceeds limit {self._max - 2}")
        if len(self._buf) < total:
            return None  # body not complete yet
        frame = bytes(self._buf[1 + used:total])
        del self._buf[:total]
        return _decode_frame(first_byte, frame)

    def drain(self) -> list[Packet]:
        """All packets currently decodable from the buffer."""
        out: list[Packet] = []
        while True:
            pkt = self.poll()
            if pkt is None:
                return out
            out.append(pkt)
