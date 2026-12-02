"""Unit tests for multicast request attribution (source-IP filter) using a
fake endpoint — no real sockets involved."""
from __future__ import annotations

import asyncio
import unittest

from elgawa.core.esv import Esv
from elgawa.core.message import Eoj, Message, Property
from elgawa.net.discovery import Client


class FakeEndpoint:
    local_addr = ("0.0.0.0", 3610)

    def __init__(self) -> None:
        self._tid = 0x100
        self.sent: list[tuple[bytes, tuple[str, int]]] = []
        self._handlers = []

    def add_message_handler(self, h) -> None:
        self._handlers.append(h)

    def next_tid(self) -> int:
        self._tid += 1
        return self._tid

    def send(self, data: bytes, addr: tuple[str, int]) -> None:
        self.sent.append((data, addr))


class MulticastAttributionTest(unittest.TestCase):
    def setUp(self) -> None:
        self.ep = FakeEndpoint()
        # generous margins: attempt1 expires at ~0.3s, attempt2 lives until
        # ~0.6s -- tight real-time windows flake under suite load
        self.client = Client(self.ep, response_timeout=0.3, min_send_gap=0.0)
        self.eoj = Eoj(0x01, 0x30, 0x01)

    def _deliver(self, req_bytes: bytes, src: tuple[str, int]) -> None:
        req = Message.decode(req_bytes)
        resp = Message(
            tid=req.tid,
            seoj=req.deoj,
            deoj=req.seoj,
            esv=Esv.GET_RES,
            props=[Property(0x80, b"\x30")],
        )
        for h in self.ep._handlers:
            h(resp, src)

    def test_resolves_from_expected_source(self) -> None:
        async def run():
            task = asyncio.create_task(
                self.client.request_multicast(self.eoj, Esv.GET, [Property(0x80)],
                                              src_ip="192.0.2.32")
            )
            await asyncio.sleep(0)
            data, dest = self.ep.sent[0]
            self.assertEqual(dest[0], "224.0.23.0")
            self._deliver(data, ("192.0.2.21", 3610))  # must be ignored
            await asyncio.sleep(0.35)  # 1st attempt times out, retransmit
            self.assertEqual(len(self.ep.sent), 2)
            self._deliver(self.ep.sent[1][0], ("192.0.2.32", 40312))  # expected node
            res = await asyncio.wait_for(task, timeout=0.5)
            self.assertIsNotNone(res)
            self.assertEqual(res[1], ("192.0.2.32", 40312))

        asyncio.run(run())

    def test_wrong_source_only_times_out(self) -> None:
        async def run():
            task = asyncio.create_task(
                self.client.request_multicast(self.eoj, Esv.GET, [Property(0x80)],
                                              src_ip="192.0.2.32")
            )
            await asyncio.sleep(0)
            data, _ = self.ep.sent[0]
            self._deliver(data, ("192.0.2.21", 3610))
            await asyncio.sleep(0.35)  # second attempt also unanswered
            res = await task  # both attempts expire -> None
            self.assertIsNone(res)
            self.assertEqual(len(self.ep.sent), 2)

        asyncio.run(run())


if __name__ == "__main__":
    unittest.main()
