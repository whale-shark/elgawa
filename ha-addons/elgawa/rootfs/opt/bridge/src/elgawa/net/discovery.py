"""Discovery + interview client (docs/architecture.md §5.1/§5.2).

Key protocol design points:

* discovery is repeatable at any time (scan) and *passive*: unsolicited
  announcements (Inf of EPC 0xD5/0xD6) also register nodes.
* interview reads the whole EPC picture in ONE message per device:
  Get [0x9D, 0x9E, 0x9F] -> property maps; then values in batches of up to
  ``value_chunk`` EPCs in single Get messages (OPC multi-EPC is native).
* per-target rate limiting keeps device load bounded.
"""
from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass, field

from ..core.esv import Esv
from ..core.message import (
    CONTROLLER_EOJ,
    EPC_MAP_GET,
    EPC_MAP_INF,
    EPC_MAP_SET,
    EPC_SELF_NODE_INSTANCE_LIST,
    Eoj,
    Message,
    NODE_EOJ,
    Property,
)
from ..model.device import DeviceInfo
from ..net.endpoint import DEFAULT_PORT, MULTICAST_GROUP_V4, Endpoint
from ..spec.edt import decode_eoj_list, decode_map, decode_map_ex, flatten_map_blocks
from ..spec.mra import load as load_mra

_MAP_EPC_KIND = {EPC_MAP_INF: "inf", EPC_MAP_SET: "set", EPC_MAP_GET: "get"}

# Vendor implementation range (0xFF is reserved by spec); the boot
# setup sweep probes exactly these once per device unless already recorded
VENDOR_EPCS = tuple(range(0xF0, 0xFF))


@dataclass
class NodeEntry:
    ip: str
    port: int
    eojs: dict[str, Eoj] = field(default_factory=dict)

    def merge(self, eojs: list[Eoj]) -> None:
        for e in eojs:
            self.eojs[e.hex()] = e


class Client:
    def __init__(
        self,
        endpoint: Endpoint,
        *,
        response_timeout: float = 2.0,
        min_send_gap: float = 0.30,
        value_chunk: int = 40,
        probe_max: int = 64,
        spec_topup: bool = False,
        extra_probe: dict[int, tuple[int, ...]] | None = None,
    ) -> None:
        self._ep = endpoint
        self._timeout = response_timeout
        self._gap = min_send_gap
        self._value_chunk = value_chunk
        self._probe_max = probe_max
        self._spec_topup = spec_topup
        # Operator-listed vendor EPCs per EOJ class key (GGKK, same
        # notation as write_policy.allow_classes -- for vendor-range EPCs
        # omitted from a device's property maps)
        self._extra_probe = extra_probe or {}
        self._pending: dict[int, tuple[asyncio.Future, set[int]]] = {}
        self._scan_tids: set[int] = set()
        self._last_sent = 0.0
        # ip -> unicast port that actually answers (learned by request();
        # see the port discipline documented there)
        self._route: dict[str, int] = {}
        self.nodes: dict[str, NodeEntry] = {}
        endpoint.add_message_handler(self._on_message)

    def _extra_for(self, eoj: Eoj) -> tuple[int, ...]:
        return self._extra_probe.get((eoj.group << 8) | eoj.klass, ())

    # -- frame routing --------------------------------------------------
    @staticmethod
    def _expected_esvs(esv: int) -> set[int]:
        mapping = {
            Esv.GET: {Esv.GET_RES, Esv.GET_SNA},
            Esv.SET_C: {Esv.SET_C_RES, Esv.SET_C_SNA},
            Esv.INF_R: {Esv.INF, Esv.INF_SNA},
            Esv.SET_GET: {Esv.SET_GET_RES, Esv.SET_GET_SNA},
        }
        return mapping.get(esv, set())

    def _on_message(self, msg: Message, addr: tuple[str, int]) -> None:
        entry = self._pending.get(msg.tid)
        if entry is not None and msg.esv in entry[1]:
            src_ip = entry[2] if len(entry) > 2 else None
            if src_ip is None or addr[0] == src_ip:
                fut = entry[0]
                if not fut.done():
                    fut.set_result((msg, addr))
        # discovery responses for an active scan round
        if msg.tid in self._scan_tids:
            self._absorb_node(msg, addr)
            return
        # passive discovery: unsolicited node announcements (the node profile
        # announcing its instance list) -> register without any active scan
        if msg.esv in (Esv.INF, Esv.INF_C) and msg.seoj.klass == NODE_EOJ.klass:
            self._absorb_node(msg, addr)

    def _absorb_node(self, msg: Message, addr: tuple[str, int]) -> None:
        for p in msg.props:
            if p.epc == EPC_SELF_NODE_INSTANCE_LIST and p.edt:
                try:
                    eojs = decode_eoj_list(p.edt)
                except Exception:
                    continue
                if not eojs:
                    continue
                ip = addr[0]
                entry = self.nodes.get(ip)
                if entry is None:
                    # remember the port the node actually answers on
                    entry = NodeEntry(ip=ip, port=addr[1])
                    self.nodes[ip] = entry
                entry.merge(eojs)

    # -- low-level request ----------------------------------------------
    async def _ensure_gap(self) -> None:
        now = time.monotonic()
        wait = self._gap - (now - self._last_sent)
        if wait > 0:
            await asyncio.sleep(wait)
        self._last_sent = time.monotonic()

    async def request(
        self,
        addr: tuple[str, int],
        deoj: Eoj,
        esv: int,
        props: list[Property],
        seoj: Eoj = CONTROLLER_EOJ,
        timeout: float | None = None,
    ) -> tuple[Message, tuple[str, int]] | None:
        """Unicast request with the spec's port discipline.

        Spec v1.14 (Part II): every ECHONET Lite node receives requests on
        UDP port 3610. The port a node ANSWERS from is an implementation
        detail -- measured 2026-11-17/18: one AC replies
        from :50324 and another AC Wi-Fi module from :49153 while their
        command socket is 3610 (they received our port-3610 group frames
        fine). Routing unicast requests to that remembered answer port,
        and then classifying the device as "unicast-ignoring" because such
        a send timed out, was a bug: the fallback below tries the spec
        port and remembers the port that actually answers for this IP
        (custom-port answerers that DO listen there, e.g. a measured gateway
        on 23610, keep working on their first candidate).

        Budget: one frame per candidate port -- at most two frames total,
        the same per-request budget the single-port two-attempt policy
        spent; the second frame now targets the spec port instead of
        retransmitting into a remembered black-hole port. Flaky answerers
        that need a retransmission (gateways) are covered by the
        multicast path, which keeps its own retry.
        """
        cand = [addr[1]]
        if addr[1] != DEFAULT_PORT:
            cand.append(DEFAULT_PORT)
        route = self._route.get(addr[0])
        if route is not None:
            cand = [route] + [p for p in cand if p != route]
        for port in cand:
            res = await self._request1(
                (addr[0], port), deoj, esv, props, seoj, timeout)
            if res is not None:
                self._route[addr[0]] = port
                return res
        return None

    async def _request1(
        self,
        addr: tuple[str, int],
        deoj: Eoj,
        esv: int,
        props: list[Property],
        seoj: Eoj,
        timeout: float | None,
    ) -> tuple[Message, tuple[str, int]] | None:
        await self._ensure_gap()
        loop = asyncio.get_running_loop()
        expected = self._expected_esvs(esv)
        for _attempt in range(2):
            tid = self._ep.next_tid()
            if tid in self._pending:
                continue
            fut: asyncio.Future = loop.create_future()
            self._pending[tid] = (fut, expected)
            msg = Message(tid=tid, seoj=seoj, deoj=deoj, esv=esv, props=props)
            try:
                self._ep.send(msg.encode(), addr)
                return await asyncio.wait_for(fut, timeout or self._timeout)
            except asyncio.TimeoutError:
                return None
            finally:
                self._pending.pop(tid, None)
        return None

    async def request_multicast(
        self,
        deoj: Eoj,
        esv: int,
        props: list[Property],
        src_ip: str | None = None,
        seoj: Eoj = CONTROLLER_EOJ,
        timeout: float | None = None,
    ) -> tuple[Message, tuple[str, int]] | None:
        """Send via multicast group; accept responses only from ``src_ip``.

        Some software nodes (HEMS/energy gateways, emulators) bind their
        listener to the multicast group address and silently ignore all
        unicast frames. With several nodes sharing one EOJ on the LAN, the
        source-IP filter attributes the response to the intended node.
        """
        await self._ensure_gap()
        loop = asyncio.get_running_loop()
        expected = self._expected_esvs(esv)
        # same double-attempt policy as request(): some software gateways are
        # flaky on multicast and answer only the second retransmission
        for _attempt in range(2):
            tid = self._ep.next_tid()
            if tid in self._pending:
                continue
            fut: asyncio.Future = loop.create_future()
            self._pending[tid] = (fut, expected, src_ip)
            msg = Message(tid=tid, seoj=seoj, deoj=deoj, esv=esv, props=props)
            try:
                self._ep.send(msg.encode(), (MULTICAST_GROUP_V4, self._ep.local_addr[1]))
                return await asyncio.wait_for(fut, timeout or self._timeout)
            except asyncio.TimeoutError:
                continue
            finally:
                self._pending.pop(tid, None)
        return None

    # -- scan -------------------------------------------------------------
    async def scan(
        self,
        targets: list[tuple[str, int]],
        *,
        rounds: int = 3,
        round_gap: float = 1.0,
        settle: float = 1.5,
        multicast: tuple[str, int] | None = (MULTICAST_GROUP_V4, DEFAULT_PORT),
    ) -> dict[str, NodeEntry]:
        """(Re-)discover nodes. Callable at any time (R8), not only at boot."""
        msg_props = [Property(EPC_SELF_NODE_INSTANCE_LIST, None)]
        for _ in range(max(1, rounds)):
            tid = self._ep.next_tid()
            self._scan_tids.add(tid)
            msg = Message(tid=tid, seoj=CONTROLLER_EOJ, deoj=NODE_EOJ, esv=Esv.GET, props=list(msg_props))
            data = msg.encode()
            await self._ensure_gap()
            if multicast is not None:
                try:
                    self._ep.send(data, multicast)
                except OSError:
                    pass
            for t in targets:
                try:
                    self._ep.send(data, t)
                except OSError:
                    continue
            if rounds > 1:
                await asyncio.sleep(round_gap)
        if settle > 0:
            await asyncio.sleep(settle)
        self._scan_tids.clear()
        return self.nodes

    # -- interview -------------------------------------------------------
    def _candidates(self, eoj: Eoj, mra) -> list[int]:
        """probe candidates = MRA class list + operator extra_probe_epcs,
        deduped, MRA order first."""
        lst = list(mra.probe_candidates(eoj, limit=self._probe_max))
        for e in self._extra_for(eoj):
            if e not in lst:
                lst.append(e)
        return lst

    async def interview(self, addr: tuple[str, int], eoj: Eoj) -> DeviceInfo:
        info = DeviceInfo(eoj=eoj)
        maps_props = [Property(EPC_MAP_INF), Property(EPC_MAP_SET), Property(EPC_MAP_GET)]
        mode = "unicast"
        res = await self.request(addr, eoj, Esv.GET, maps_props)
        if res is None:
            # some software stacks ignore unicast entirely: retry via the
            # multicast group, attributing the response to this node's IP
            res = await self.request_multicast(eoj, Esv.GET, maps_props, src_ip=addr[0])
            if res is not None:
                mode = "multicast"
                info.probe_note = "unicast ignored; answered via multicast group"
        maps_sna_note: str | None = None
        if res is not None:
            msg = res[0]
            if msg.esv == Esv.GET_RES:
                for p in msg.props:
                    kind = _MAP_EPC_KIND.get(p.epc)
                    if kind is None or not p.edt:
                        continue
                    blocks, truncated = decode_map_ex(p.edt)
                    flat = flatten_map_blocks(blocks)
                    if not flat or any(e < 0x80 for e in flat):
                        # b7 must be set on every EPC (spec Fig. 3.7): the
                        # payload is garbage (observed on software gateways)
                        info.errors[p.epc] = f"map contents invalid hex={(p.edt or b'').hex()[:128]}"
                        continue
                    info.maps[kind] = flat
                    if truncated:
                        note = f"0x{p.epc:02x} map truncated"
                        info.map_note = f"{info.map_note}; {note}" if info.map_note else note
            else:
                ec = msg.props[0].error_code if msg.props else None
                maps_sna_note = f"maps SNA esv=0x{msg.esv:02x} esvd={ec}"
                info.errors[EPC_MAP_GET] = maps_sna_note
        else:
            info.errors[EPC_MAP_GET] = "maps no response"

        # readable EPCs: prefer getting map; else union of set/inf maps as
        # candidates (many devices allow reading what they set/notify);
        # else (map-less node) fall back to MRA spec candidates (probe).
        readable = info.maps.get("get", [])
        if not readable:
            cand: list[int] = []
            for kind in ("set", "inf"):
                cand.extend(info.maps.get(kind, []))
            seen: set[int] = set()
            readable = [e for e in cand if not (e in seen or seen.add(e))]
        probing = False
        if not readable:
            mra = load_mra()
            if mra is not None:
                readable = self._candidates(eoj, mra)
                probing = bool(readable)
                if probing:
                    note = f"map-less: probing {len(readable)} MRA spec candidates"
                    info.probe_note = f"{info.probe_note}; {note}" if info.probe_note else note
        if readable:
            mode = await self._read_epcs(addr, eoj, readable, info, probing, mode)
        # Map top-up (opt-in): the Get map is authoritative when the
        # gateway is honest, but some under-report — observed on a HEMS
        # gateway whose map omits the whole cumulative family
        # (0xE1/0xE3/0xA8...) it answers fine. Probe MRA spec candidates the
        # maps never listed, under the same spec-probe semantics (Get_SNA
        # PDC=0 rejects in one frame; a timeout aborts the probe). Opt-in:
        # for hardware with hang history (docs §5.4), the operator decides.
        if self._spec_topup and not probing and readable and info.values:
            mra = load_mra()
            if mra is not None:
                seen = set(readable)
                for lst in info.maps.values():
                    seen |= set(lst)
                seen |= set(info.values)
                seen -= {e for e, m in info.errors.items() if m.startswith("not accepted")}
                top = [e for e in self._candidates(eoj, mra)
                       if e not in seen]
                if top:
                    extra_n = len([e for e in self._extra_for(eoj)
                                   if e not in seen])
                    note = ("map top-up: probing " + str(len(top))
                            + " candidates (MRA spec"
                            + (f", incl. {extra_n} operator-listed vendor)"
                               if extra_n else ")"))
                    info.probe_note = (f"{info.probe_note}; {note}"
                                       if info.probe_note else note)
                    mode = await self._read_epcs(addr, eoj, top, info, True, mode)
        info.transport = mode
        return info

    # -- vendor-range sweep (boot setup) ----------------------------------
    async def probe_vendor(self, addr: tuple[str, int], eoj: Eoj,
                           mode: str = "unicast",
                           ) -> tuple[dict[int, bytes], dict[int, str], bool]:
        """One batched Get over the vendor implementation range 0xF0-0xFE
        (0xFF reserved) with probe semantics (Get_SNA per-EPC definitive,
        silence aborts the batch fast -- one-shot vendor visibility
        exactly once per device, persisted via the registry).

        Returns (values, errors, answered). answered=False ONLY when the
        device never answered (likely asleep) -- SNA answers are definite
        knowledge and count as answered."""
        info = DeviceInfo(eoj=eoj)
        await self._read_epcs(addr, eoj, list(VENDOR_EPCS), info,
                              True, mode)
        return dict(info.values), dict(info.errors), bool(
            info.values or info.errors)

    async def _read_epcs(
        self,
        addr: tuple[str, int],
        eoj: Eoj,
        epcls: list[int],
        info: DeviceInfo,
        probing: bool = False,
        mode: str = "unicast",
    ) -> str:
        """Batch-read EPCs, applying the spec's Get_SNA per-EPC semantics.

        Spec v1.14 §4.2.3.3: a Get_SNA (0x52) carries per-EPC results in ONE
        frame — EPCs with PDC>0 contain the read value, EPCs with PDC=0 were
        not accepted, and a reduced OPC means the request tail was never
        processed (requeue the tail). Binary halving remains as a fallback
        only for timeouts or non-spec responders; for spec probes a timeout
        means the node ignores unicast Gets, so that batch is retried once via
        the multicast group (mode switch) before aborting.
        """
        chunk = min(self._value_chunk, 16) if probing else self._value_chunk
        stack: list[list[int]] = [epcls[i:i + chunk] for i in range(0, len(epcls), chunk)]
        while stack:
            batch = stack.pop()
            props = [Property(e) for e in batch]
            if mode == "multicast":
                res = await self.request_multicast(eoj, Esv.GET, props, src_ip=addr[0])
            else:
                res = await self.request(addr, eoj, Esv.GET, props)
                if res is None and probing:
                    res = await self.request_multicast(
                        eoj, Esv.GET, props, src_ip=addr[0]
                    )
                    if res is not None:
                        mode = "multicast"
                        info.probe_note = (info.probe_note or "") + \
                            "; device ignores unicast, switched to multicast"
            if res is None:
                if probing:
                    stack.clear()
                    info.probe_note = (info.probe_note or "") + " — device ignored Get, probe aborted"
                    break
                if len(batch) == 1:
                    info.errors[batch[0]] = "no response"
                    continue
                mid = len(batch) // 2
                stack.append(batch[mid:])
                stack.append(batch[:mid])
                continue
            msg = res[0]
            is_sna = 0x50 <= msg.esv <= 0x5F
            if is_sna and len(msg.props) < len(batch):
                # OPC truncation: the tail was never processed — requeue it
                stack.append(batch[len(msg.props):])
            batch_set = set(batch)
            for p in msg.props[:len(batch)]:
                if p.epc not in batch_set:
                    continue
                if p.edt is not None:
                    # spec Get_SNA: EPCs with PDC>0 carry the accepted value;
                    # PDC=0 (no EDT) marks the rejected ones
                    info.values[p.epc] = p.edt
                elif is_sna:
                    info.errors[p.epc] = f"not accepted (Get_SNA PDC=0 esv=0x{msg.esv:02x})"
                else:
                    info.errors[p.epc] = "empty EDT in GetRes"
        return mode

    # -- direct ops -------------------------------------------------------
    async def get(self, addr: tuple[str, int], eoj: Eoj, epcls: list[int]) -> tuple[Message, tuple[str, int]] | None:
        return await self.request(addr, eoj, Esv.GET, [Property(e) for e in epcls])

    async def set_c(self, addr: tuple[str, int], eoj: Eoj, epc: int, value: bytes) -> tuple[Message, tuple[str, int]] | None:
        return await self.request(addr, eoj, Esv.SET_C, [Property(epc, value)])
