"""Spec port discipline in Client.request (fix 2026-11-18).

Root cause of the "device ignores unicast" misclassification: commands
were routed to the port the node ANSWERED from. ECHONET Lite nodes listen
for requests on UDP 3610 (spec v1.14, Part II), but answer from their own
socket -- some firmwares reply from ephemeral ports (measured:
:50324, :49153) so sends to that remembered port
went nowhere and timed out. request() now falls back to 3610 and caches
the port that actually answers per IP.
"""
from __future__ import annotations

import unittest

from elgawa.core.esv import Esv
from elgawa.core.message import Eoj, Message, Property
from elgawa.net.discovery import Client

AC = Eoj(0x01, 0x30, 0x01)


class _FakeEp:
    """Endpoint stub: records sends; answers on the ports in ``listen``."""

    def __init__(self, listen: dict[str, int]) -> None:
        self.listen = listen
        self.sent: list[tuple[str, int]] = []
        self._handlers = []
        self._tid = 0
        self.local_addr = ("0.0.0.0", 3610)

    def add_message_handler(self, fn) -> None:
        self._handlers.append(fn)

    def next_tid(self) -> int:
        self._tid += 1
        return self._tid

    def send(self, data: bytes, addr: tuple[str, int]) -> None:
        self.sent.append(addr)
        if self.listen.get(addr[0]) != addr[1]:
            return
        req = Message.decode(data)
        resp = Message(tid=req.tid, seoj=AC, deoj=req.seoj,
                       esv=Esv.GET_RES, props=[Property(0x80, b"\x30")])
        for h in self._handlers:
            h(resp, addr)


class SpecPortRoutingTests(unittest.IsolatedAsyncioTestCase):
    async def test_answer_source_port_falls_back_to_spec_port(self) -> None:
        ep = _FakeEp({"10.0.0.5": 3610})
        c = Client(ep, response_timeout=0.15, min_send_gap=0.0)
        res = await c.request(("10.0.0.5", 50324), AC, Esv.GET, [Property(0x80)])
        self.assertIsNotNone(res)
        self.assertEqual(ep.sent, [("10.0.0.5", 50324), ("10.0.0.5", 3610)])

    async def test_working_port_cached_and_reused(self) -> None:
        ep = _FakeEp({"10.0.0.5": 3610})
        c = Client(ep, response_timeout=0.15, min_send_gap=0.0)
        await c.request(("10.0.0.5", 49153), AC, Esv.GET, [Property(0x80)])
        ep.sent.clear()
        res = await c.request(("10.0.0.5", 49153), AC, Esv.GET, [Property(0x80)])
        self.assertIsNotNone(res)
        self.assertEqual(ep.sent, [("10.0.0.5", 3610)])

    async def test_genuine_custom_listening_port_kept(self) -> None:
        # a node that really listens on its remembered port (a controller
        # gateway on 23610): first candidate answers, zero extra frames
        ep = _FakeEp({"10.0.0.6": 23610})
        c = Client(ep, response_timeout=0.15, min_send_gap=0.0)
        res = await c.request(("10.0.0.6", 23610), Eoj(0x05, 0xFF, 0x01),
                              Esv.GET, [Property(0xD6)])
        self.assertIsNotNone(res)
        self.assertEqual(ep.sent, [("10.0.0.6", 23610)])

    async def test_silent_device_tries_each_candidate_once(self) -> None:
        ep = _FakeEp({})
        c = Client(ep, response_timeout=0.1, min_send_gap=0.0)
        res = await c.request(("10.0.0.8", 49153), AC, Esv.GET, [Property(0x80)])
        self.assertIsNone(res)
        self.assertEqual(ep.sent, [("10.0.0.8", 49153), ("10.0.0.8", 3610)])
        self.assertNotIn("10.0.0.8", c._route)


if __name__ == "__main__":
    unittest.main()
