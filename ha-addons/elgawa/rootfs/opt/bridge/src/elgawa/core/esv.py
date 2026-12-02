"""ECHONET Lite v2 service codes (ESV).

Values/semantics taken from the MIT-licensed reference implementation
node-echonet-lite v0.6.0 (github.com/futomi/node-echonet-lite, lib/core/core.js
esv_keyword_map), which implements the ECHONET Lite v2 ("ECHONET Lite 2")
message format.
"""
from __future__ import annotations

from enum import IntEnum


class Esv(IntEnum):
    # Requests
    SET_I = 0x60        # set, no response required (setting request: response unnecessary)
    SET_C = 0x61        # set, completion response required (setting request: response necessary)
    GET = 0x62          # property value read
    INF_R = 0x63        # information request (read state of currently changed values)
    SET_GET = 0x6E      # set/get in one message
    # Responses / notifications
    SET_C_RES = 0x71    # set completion response
    GET_RES = 0x72      # get response
    INF = 0x73          # information (unsolicited notification)
    INF_C = 0x74        # completion notification
    INF_C_RES = 0x7A    # completion notification response
    SET_GET_RES = 0x7E  # set/get response
    # Error (SNA) responses
    SET_I_SNA = 0x50
    SET_C_SNA = 0x51
    GET_SNA = 0x52
    INF_SNA = 0x53
    SET_GET_SNA = 0x5E  # spec v1.14 Table 3.11 (0x54-0x5D reserved, 0x5F reserved)


ESV_NAME: dict[int, str] = {
    Esv.SET_I: "SetI (setting, no response)",
    Esv.SET_C: "SetC (setting, response required)",
    Esv.GET: "Get (read)",
    Esv.INF_R: "InfR (information request)",
    Esv.SET_GET: "SetGet",
    Esv.SET_C_RES: "SetCRes (setting response)",
    Esv.GET_RES: "GetRes (read response)",
    Esv.INF: "Inf (notification)",
    Esv.INF_C: "InfC (completion notification)",
    Esv.INF_C_RES: "InfCRes",
    Esv.SET_GET_RES: "SetGetRes",
    Esv.SET_I_SNA: "SetI-SNA (error)",
    Esv.SET_C_SNA: "SetC-SNA (error)",
    Esv.GET_SNA: "Get-SNA (error)",
    Esv.INF_SNA: "Inf-SNA (error)",
    Esv.SET_GET_SNA: "SetGet-SNA (error)",
}


def esv_name(v: int) -> str:
    try:
        return ESV_NAME[Esv(v)]
    except (ValueError, KeyError):
        return f"ESV(0x{v:02x})"


def is_request(v: int) -> bool:
    return 0x60 <= v <= 0x6F


def is_sna(v: int) -> bool:
    return 0x50 <= v <= 0x5F


def is_response(v: int) -> bool:
    return is_sna(v) or v in (0x71, 0x72, 0x73, 0x74, 0x7A, 0x7E)
