"""Core frame codec for ECHONET Lite Format 1 (EHD1=0x10, EHD2=0x81).

UDP frame layout (LAN, UDP port 3610, discovery multicast 224.0.23.0)::

    EHD1  1B = 0x10   (ECHONET Lite header 1: ECHONET Lite specification)
    EHD2  1B = 0x81   (ECHONET Lite header 2: Format 1)
    TID   2B (BE)     transaction id
    SEOJ  3B          source EOJ (class group, class, instance)
    DEOJ  3B          destination EOJ
    ESV   1B          service (see core.esv)
    OPC   1B          number of properties -> multi-EPC in ONE message is native
    for each property:
        EPC 1B, PDC 1B[, EDT (PDC bytes)]

PDC (property data counter): values < 0xC0 are the direct EDT length;
0xC0 = the following 1 byte is the length; 0xC1 = the following 2 bytes are
the length (needed for long property maps such as 0x9D/0x9E/0x9F).

Frame layout and constants follow the ECHONET Lite Specification Ver.1.14
Part 2 (ECHONET Lite Communication Middleware Specifications), Section 3.2.
"""
from __future__ import annotations

import struct
from dataclasses import dataclass, field

EHD1 = 0x10
EHD2 = 0x81
PDC_EXT_1 = 0xC0
PDC_EXT_2 = 0xC1
HEADER_LEN = 12

MAX_OPC = 0xFF


class ProtocolError(ValueError):
    """Raised when a buffer is not a valid ECHONET Lite v2 frame."""


@dataclass(frozen=True)
class Eoj:
    group: int    # class group code (EGC / X1)
    klass: int    # class code (EC / X2)
    instance: int # instance code (EI / X3)

    def __post_init__(self) -> None:
        for v in (self.group, self.klass, self.instance):
            if not 0 <= v <= 0xFF:
                raise ValueError("EOJ components must be a single byte")

    @classmethod
    def from_hex(cls, s: str) -> "Eoj":
        t = s.strip().lower()
        if t.startswith("0x"):
            t = t[2:]
        t = "".join(ch for ch in t if ch in "0123456789abcdef")
        if len(t) != 6:
            raise ValueError(f"invalid EOJ hex: {s!r}")
        return cls(int(t[0:2], 16), int(t[2:4], 16), int(t[4:6], 16))

    def hex(self) -> str:
        return f"{self.group:02x}{self.klass:02x}{self.instance:02x}"

    def __str__(self) -> str:
        return f"0x{self.hex().upper()}"


#: Node profile object (management object of every ECHONET Lite v2 node)
NODE_EOJ = Eoj(0x0E, 0xF0, 0x00)
#: Default source EOJ used by a controller/HEMS-like client
CONTROLLER_EOJ = Eoj(0x05, 0xFF, 0x01)
#: EPCs of the node profile used for discovery/interview
EPC_SELF_NODE_INSTANCE_LIST = 0xD6  # self node instance list S (list of EOJs on this node)
EPC_MAP_INF = 0x9D   # status change announcement property map
EPC_MAP_SET = 0x9E   # setting property map
EPC_MAP_GET = 0x9F   # getting property map


@dataclass
class Property:
    epc: int
    edt: bytes | None = None

    def __post_init__(self) -> None:
        if not 0 <= self.epc <= 0xFF:
            raise ValueError("EPC must be a single byte")

    @property
    def error_code(self) -> int | None:
        """ESVD-style error code carried by an SNA response property (1-2B)."""
        if self.edt is not None and 1 <= len(self.edt) <= 2:
            return int.from_bytes(self.edt, "big")
        return None


def _encode_prop(p: Property) -> bytes:
    out = bytearray([p.epc])
    if not p.edt:
        out.append(0x00)
        return bytes(out)
    n = len(p.edt)
    if n < PDC_EXT_1:
        out.append(n)
    elif n <= 0xFF:
        out += bytes([PDC_EXT_1, n])
    elif n <= 0xFFFF:
        out += bytes([PDC_EXT_2]) + struct.pack(">H", n)
    else:
        raise ValueError("EDT too long (>64KiB)")
    out += p.edt
    return bytes(out)


def _decode_props(buf: bytes, offset: int, opc: int) -> list[Property]:
    props: list[Property] = []
    for _ in range(opc):
        if offset + 2 > len(buf):
            raise ProtocolError("truncated property header (EPC/PDC)")
        epc = buf[offset]
        pdc = buf[offset + 1]
        offset += 2
        if pdc == PDC_EXT_1:
            if offset + 1 > len(buf):
                raise ProtocolError("truncated PDC extended length (1B)")
            length = buf[offset]
            offset += 1
        elif pdc == PDC_EXT_2:
            if offset + 2 > len(buf):
                raise ProtocolError("truncated PDC extended length (2B)")
            length = int.from_bytes(buf[offset:offset + 2], "big")
            offset += 2
        else:
            length = pdc
        if offset + length > len(buf):
            raise ProtocolError("truncated EDT")
        edt = buf[offset:offset + length] if length > 0 else None
        offset += length
        props.append(Property(epc, edt))
    return props


@dataclass
class Message:
    tid: int
    seoj: Eoj
    deoj: Eoj
    esv: int
    props: list[Property] = field(default_factory=list)

    def __post_init__(self) -> None:
        if not 0 <= self.tid <= 0xFFFF:
            raise ValueError("TID must be a 16-bit value")
        if not 0 <= self.esv <= 0xFF:
            raise ValueError("ESV must be a single byte")
        if len(self.props) > MAX_OPC:
            raise ValueError("too many properties for OPC")

    def encode(self) -> bytes:
        head = bytes([EHD1, EHD2])
        head += struct.pack(">H", self.tid)
        head += bytes([
            self.seoj.group, self.seoj.klass, self.seoj.instance,
            self.deoj.group, self.deoj.klass, self.deoj.instance,
            self.esv, len(self.props),
        ])
        body = b"".join(_encode_prop(p) for p in self.props)
        return head + body

    @classmethod
    def decode(cls, buf: bytes) -> "Message":
        if len(buf) < HEADER_LEN:
            raise ProtocolError(f"frame too short ({len(buf)}B)")
        if buf[0] != EHD1 or buf[1] != EHD2:
            raise ProtocolError(
                f"not an ECHONET Lite v2 frame (EHD={buf[0]:02x} {buf[1]:02x}; "
                "a legacy HEMS-edition frame on UDP/4050?)"
            )
        tid = int.from_bytes(buf[2:4], "big")
        seoj = Eoj(buf[4], buf[5], buf[6])
        deoj = Eoj(buf[7], buf[8], buf[9])
        esv = buf[10]
        opc = buf[11]
        props = _decode_props(buf, HEADER_LEN, opc)
        return cls(tid, seoj, deoj, esv, props)

    def hex(self) -> str:
        return self.encode().hex()
