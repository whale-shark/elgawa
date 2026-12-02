"""Manual ECHONET GET probe against one device instance (diagnostic tool).

Protocol note (docs/architecture.md §5.1): many ECHONET Lite appliances process
requests ONLY when the SOURCE port is 3610 -- an ephemeral-source probe is
structurally blind (every GET times out, even for known-good control EPCs,
and a group search sent from an ephemeral socket gets zero replies).

So: probing a data EPC requires :3610, which the live bridge holds. Use
  * plain read-only run   -> ephemeral source (safe; shows the 3610 rule)
  * --take-3610           -> after STOPPING the bridge, sole :3610 owner
Usage:
  python tools/epc_probe.py <ip> <eojhex> [--take-3610] [EPC_HEX ...]
"""
import asyncio
import sys

from elgawa.net.endpoint import Endpoint
from elgawa.net.discovery import Client
from elgawa.core.message import Property, Eoj
from elgawa.core.esv import Esv

DEFAULT_EPCS = ["80", "81", "82", "8a"]  # generic MRA superClass EPCs


async def main() -> int:
    args = [a for a in sys.argv[1:]]
    take = "--take-3610" in args
    args = [a for a in args if a != "--take-3610"]
    if not args:
        print(__doc__)
        return 2
    ip, eoj_hex = args[0], args[1]
    epcs = args[2:] or DEFAULT_EPCS
    ep = Endpoint()
    await ep.start(port=3610 if take else 0, join_multicast=False)
    print(f"source port {ep.local_addr[1]} "
          f"({'sole :3610 -- bridge must be stopped!' if take else
             'ephemeral: devices here will NOT answer (3610-only rule)'})")
    cl = Client(ep, response_timeout=1.5, min_send_gap=0.1)
    eoj = Eoj.from_hex(eoj_hex)
    bad = 0
    for h in epcs:
        if h == "80map":  # Get property map of this instance
            props, tag = [Property(0x80)], "map-Get(0x80)"
        else:
            props, tag = [Property(int(h, 16))], f"0x{h}"
        res = await cl.request((ip, 3610), eoj, Esv.GET, props)
        if res is None:
            print(f"{tag}  TIMEOUT")
            bad += 1
            continue
        m, addr = res
        p = m.props[0] if m.props else None
        edt = (p.edt.hex() if p and p.edt is not None else "-")
        kind = "GET_RES" if m.esv == Esv.GET_RES else f"SNA esv=0x{m.esv:02x}"
        print(f"{tag}  {kind} (from {addr[0]}:{addr[1]}) edt={edt}")
        if m.esv != Esv.GET_RES:
            bad += 1
    nodes = await cl.scan([], rounds=1, multicast=("224.0.23.0", 3610))
    print(f"group-search: {len(nodes)} nodes {sorted(nodes)}")
    await ep.aclose()
    return 0 if bad < len(epcs) else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
