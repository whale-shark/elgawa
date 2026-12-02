"""Semantic decoding of EDT payloads for discovery/interview EPCs."""
from __future__ import annotations

from ..core.message import (
    EPC_MAP_GET,
    EPC_MAP_INF,
    EPC_MAP_SET,
    EPC_SELF_NODE_INSTANCE_LIST,
    Eoj,
    ProtocolError,
)

MAP_EPCS = {EPC_MAP_INF, EPC_MAP_SET, EPC_MAP_GET}
EOJ_LIST_EPCS = {EPC_SELF_NODE_INSTANCE_LIST}


def decode_map_ex(edt: bytes) -> tuple[list[list[int]], bool]:
    """Tolerant, spec-aware property-map decoder.

    Two legal encodings are auto-detected (spec v1.14 body table uses a plain
    EPC list, MAX 17; APPENDIX Supplement 1 / MRA use ``[count][EPC*count]``
    blocks). EPC codes have b7 set (Fig. 3.7), so a leading byte < 0x80 means
    the count-block form. Returns (blocks, truncated); truncated is set when a
    declared count exceeds the remaining bytes (observed on real devices).
    Callers should additionally reject maps containing any b7=0 byte.
    """
    if not edt:
        return [], False
    if all(b >= 0x80 for b in edt):
        return [list(edt)], False
    blocks: list[list[int]] = []
    i = 0
    truncated = False
    while i < len(edt):
        n = edt[i]
        i += 1
        avail = len(edt) - i
        if n > avail:
            n = avail
            truncated = True
        if n <= 0:
            if i < len(edt):
                truncated = True
            break
        blocks.append(list(edt[i:i + n]))
        i += n
    return blocks, truncated


def decode_map(edt: bytes) -> list[list[int]]:
    """Decode a property-map EDT: repeated blocks of [count][EPC*count].

    Block semantics (per class/spec): e.g. getting map = [Get EPCs][Set/Get
    EPCs]; setting map = [SetC EPCs][SetI EPCs] ... The generic decoder just
    returns the ordered blocks; callers classify if needed.
    """
    blocks: list[list[int]] = []
    i = 0
    while i < len(edt):
        n = edt[i]
        i += 1
        if i + n > len(edt):
            raise ProtocolError("malformed property map EDT")
        blocks.append(list(edt[i:i + n]))
        i += n
    return blocks


def decode_eoj_list(edt: bytes) -> list[Eoj]:
    if not edt:
        return []
    n = edt[0]
    if len(edt) < 1 + 3 * n:
        raise ProtocolError("malformed EOJ list EDT")
    out: list[Eoj] = []
    for k in range(n):
        o = 1 + 3 * k
        out.append(Eoj(edt[o], edt[o + 1], edt[o + 2]))
    return out


def flatten_map_blocks(blocks: list[list[int]]) -> list[int]:
    seen: set[int] = set()
    out: list[int] = []
    for b in blocks:
        for epc in b:
            if epc not in seen:
                seen.add(epc)
                out.append(epc)
    return out


def edt_describe(epc: int, edt: bytes | None) -> dict:
    """JSON-friendly description of a property payload."""
    if edt is None:
        return {"len": 0, "hex": ""}
    out: dict = {"len": len(edt), "hex": edt.hex()}
    if len(edt) == 1:
        out["int"] = edt[0]
    elif len(edt) == 2:
        out["int_be"] = int.from_bytes(edt, "big")
    if epc in MAP_EPCS:
        try:
            blocks = decode_map(edt)
            out["blocks"] = [[f"0x{e:02x}" for e in b] for b in blocks]
        except ProtocolError:
            out["map_error"] = True
    elif epc in EOJ_LIST_EPCS:
        try:
            out["eojs"] = [str(e) for e in decode_eoj_list(edt)]
        except ProtocolError:
            out["eoj_list_error"] = True
    return out
