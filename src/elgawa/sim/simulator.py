"""In-process / standalone ECHONET Lite v2 node simulator.

Used for unit tests and for the CLI demo. It models one node profile
(EOJ 0x0EF000) hosting device objects, and answers the discovery/interview
flow exactly as designed:

  Get 0xD6 (node)            -> GetRes with EOJ list
  Get 0x9D/0x9E/0x9F (device)-> GetRes with property maps
  Get <value epc>            -> GetRes (whole-batch; unknown EPC -> whole-frame SNA)
  SetC <epc>                 -> SetCRes + scheduled Inf notification
  InfR <...>                 -> Inf with current inf-map values

NOTE: SNA/ESVD error-code widths are provisional (1B, value 0x?? / 0x00 OK)
and must be verified against real devices (design open question).
"""
from __future__ import annotations

import asyncio
import socket
from dataclasses import dataclass, field

from ..core.esv import Esv
from ..core.message import (
    EPC_MAP_GET,
    EPC_MAP_INF,
    EPC_MAP_SET,
    EPC_SELF_NODE_INSTANCE_LIST,
    Eoj,
    Message,
    NODE_EOJ,
    Property,
    ProtocolError,
)

ESVD_OK = b"\x00"
ESVD_UNKNOWN_EPC = b"\x01"  # provisional; verify against real devices


@dataclass
class SimDevice:
    eoj: Eoj
    values: dict[int, bytearray] = field(default_factory=dict)
    get_map: list[int] = field(default_factory=list)
    set_map: list[int] = field(default_factory=list)
    inf_map: list[int] = field(default_factory=list)

    def encode_map(self, epc: int) -> Property | None:
        if epc == EPC_MAP_GET:
            blocks = [self.get_map]
        elif epc == EPC_MAP_SET:
            blocks = [self.set_map]
        elif epc == EPC_MAP_INF:
            blocks = [self.inf_map]
        else:
            return None
        edt = bytearray()
        for b in blocks:
            edt.append(len(b))
            edt += bytes(b)
        return Property(epc, bytes(edt))


class Simulator:
    def __init__(self, bind: str = "127.0.0.1", port: int = 3610) -> None:
        self.bind = bind
        self.port = port
        self.node_eoj = Eoj(NODE_EOJ.group, NODE_EOJ.klass, NODE_EOJ.instance)
        self.devices: dict[str, SimDevice] = {}
        self._transport = None
        self._sock: socket.socket | None = None
        self._tid = 0x8000  # device-side counter: keep away from client tids
        self._tasks: set[asyncio.Task] = set()

    def add_device(self, dev: SimDevice) -> SimDevice:
        self.devices[dev.eoj.hex()] = dev
        return dev

    def with_default_devices(self) -> "Simulator":
        # EOJs follow the verified ECHONET Lite class table (names.py):
        #   lighting (general) = 0x02 90, home aircon = 0x01 30
        light = SimDevice(
            eoj=Eoj(0x02, 0x90, 0x01),
            values={0x80: bytearray(b"\x42"), 0x90: bytearray(b"\x37")},
            get_map=[0x80, 0x90],
            set_map=[0x80],
            inf_map=[0x80],
        )
        aircon = SimDevice(
            eoj=Eoj(0x01, 0x30, 0x01),
            values={
                0x80: bytearray(b"\x41"),
                0x82: bytearray(b"\x1a"),
                0x90: bytearray(b"\x01\x13"),  # room temp 27.5 (0.1deg units)
            },
            get_map=[0x80, 0x82, 0x90],
            set_map=[0x80, 0x82],
            inf_map=[0x80, 0x90],
        )
        self.add_device(light)
        self.add_device(aircon)
        return self

    # -- lifecycle --------------------------------------------------------
    async def start(self) -> None:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind((self.bind, self.port))
        self._sock = sock
        sim = self

        class _Proto(asyncio.DatagramProtocol):
            def datagram_received(self, data: bytes, addr: tuple[str, int]) -> None:
                sim._handle(data, addr)

        self._transport, _ = await asyncio.get_running_loop().create_datagram_endpoint(
            lambda: _Proto(), sock=sock
        )

    async def stop(self) -> None:
        for t in list(self._tasks):
            t.cancel()
        if self._transport is not None:
            self._transport.close()
            self._transport = None
        self._sock = None

    def _next_tid(self) -> int:
        self._tid = (self._tid % 0xFFFF) + 1
        return self._tid

    def _send(self, msg: Message, addr: tuple[str, int]) -> None:
        if self._transport is not None:
            self._transport.sendto(msg.encode(), addr)

    # -- protocol handling -------------------------------------------------
    def _handle(self, data: bytes, addr: tuple[str, int]) -> None:
        try:
            req = Message.decode(data)
        except ProtocolError:
            return
        if req.esv == Esv.GET:
            self._on_get(req, addr)
        elif req.esv in (Esv.SET_C, Esv.SET_I):
            self._on_set(req, addr)
        elif req.esv == Esv.INF_R:
            self._on_inf_r(req, addr)

    def _reply(self, req: Message, addr: tuple[str, int], esv: int, seoj: Eoj, props: list[Property]) -> None:
        self._send(Message(tid=req.tid, seoj=seoj, deoj=req.seoj, esv=esv, props=props), addr)

    def _on_get(self, req: Message, addr: tuple[str, int]) -> None:
        # node profile: answer the self-node instance list
        if req.deoj.klass == self.node_eoj.klass:
            props: list[Property] = []
            unknown: list[Property] = []
            for p in req.props:
                if p.epc == EPC_SELF_NODE_INSTANCE_LIST:
                    eojs = [self.node_eoj] + [d.eoj for d in self.devices.values()]
                    edt = bytearray([len(eojs)])
                    for e in eojs:
                        edt += bytes([e.group, e.klass, e.instance])
                    props.append(Property(EPC_SELF_NODE_INSTANCE_LIST, bytes(edt)))
                else:
                    unknown.append(p)
            if props:
                self._reply(req, addr, Esv.GET_RES, self.node_eoj, props)
            if unknown:
                self._reply(req, addr, Esv.GET_SNA, self.node_eoj,
                            [Property(unknown[0].epc, ESVD_UNKNOWN_EPC)])
            return
        dev = self.devices.get(req.deoj.hex())
        if dev is None:
            return
        props, unknown = [], []
        for p in req.props:
            if p.epc in (EPC_MAP_GET, EPC_MAP_SET, EPC_MAP_INF):
                props.append(dev.encode_map(p.epc) or Property(p.epc, b""))
            elif p.epc in dev.values and p.epc in dev.get_map:
                props.append(Property(p.epc, bytes(dev.values[p.epc])))
            else:
                unknown.append(p)
        if props and not unknown:
            self._reply(req, addr, Esv.GET_RES, dev.eoj, props)
        elif unknown:
            # whole-frame SNA for any unknown EPC (bridge will split)
            self._reply(req, addr, Esv.GET_SNA, dev.eoj,
                        [Property(unknown[0].epc, ESVD_UNKNOWN_EPC)])

    def _on_set(self, req: Message, addr: tuple[str, int]) -> None:
        dev = self.devices.get(req.deoj.hex())
        if dev is None:
            return
        results: list[Property] = []
        changed: list[Property] = []
        for p in req.props:
            if p.epc in dev.set_map and p.edt is not None:
                dev.values[p.epc] = bytearray(p.edt)
                changed.append(Property(p.epc, p.edt))
                results.append(Property(p.epc, ESVD_OK))
            else:
                results.append(Property(p.epc, ESVD_UNKNOWN_EPC))
        if req.esv == Esv.SET_C:
            esv = Esv.SET_C_RES if all(r.edt == ESVD_OK for r in results) else Esv.SET_C_SNA
            self._reply(req, addr, esv, dev.eoj, results)
        # completion notification of the new value (like real devices push Inf)
        if changed:
            task = asyncio.get_running_loop().create_task(self._notify(dev, req.seoj, addr, changed))
            self._tasks.add(task)
            task.add_done_callback(self._tasks.discard)

    async def _notify(self, dev: SimDevice, dest_seoj: Eoj, addr: tuple[str, int], props: list[Property]) -> None:
        await asyncio.sleep(0.05)
        self._send(Message(tid=self._next_tid(), seoj=dev.eoj, deoj=dest_seoj, esv=Esv.INF, props=props), addr)

    def _on_inf_r(self, req: Message, addr: tuple[str, int]) -> None:
        dev = self.devices.get(req.deoj.hex())
        if dev is None:
            return
        props = [Property(e, bytes(dev.values[e])) for e in dev.inf_map if e in dev.values]
        if props:
            self._send(Message(tid=req.tid, seoj=dev.eoj, deoj=req.seoj, esv=Esv.INF, props=props), addr)


def build_default_sim(bind: str = "127.0.0.1", port: int = 3610) -> Simulator:
    return Simulator(bind=bind, port=port).with_default_devices()
