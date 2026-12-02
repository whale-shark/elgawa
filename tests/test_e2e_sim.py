"""End-to-end tests against the in-process simulator (loopback UDP).

Covers the three behaviors the user asked for:
* repeatable scan + passive announcement registration
* interview via property maps (0x9D/0x9E/0x9F) -> bulk value read
* SetC + Inf notification
"""
import asyncio
import unittest

from elgawa.core.esv import Esv
from elgawa.core.message import (
    CONTROLLER_EOJ,
    EPC_SELF_NODE_INSTANCE_LIST,
    Eoj,
    Message,
    NODE_EOJ,
    Property,
)
from elgawa.net.discovery import Client
from elgawa.net.endpoint import Endpoint
from elgawa.sim.simulator import Simulator

SIM_PORT = 14051


class SimTestCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.sim = Simulator(bind="127.0.0.1", port=SIM_PORT).with_default_devices()
        await self.sim.start()

    async def asyncTearDown(self):
        await self.sim.stop()

    async def _client(self) -> tuple[Endpoint, Client]:
        ep = Endpoint()
        await ep.start(port=0, bind="127.0.0.1", join_multicast=False)
        client = Client(ep, response_timeout=1.0, min_send_gap=0.02, value_chunk=2)
        return ep, client

    async def test_scan_and_interview(self):
        ep, client = await self._client()
        try:
            nodes = await client.scan(
                [("127.0.0.1", SIM_PORT)], rounds=1, round_gap=0, settle=0.3,
                multicast=None,
            )
            self.assertIn("127.0.0.1", nodes)
            eojs = nodes["127.0.0.1"].eojs
            self.assertIn("029001", eojs)   # lighting (general)
            self.assertIn("013001", eojs)   # home aircon

            info = await client.interview(("127.0.0.1", SIM_PORT), Eoj.from_hex("013001"))
            self.assertEqual(info.maps.get("get"), [0x80, 0x82, 0x90])
            self.assertEqual(info.maps.get("set"), [0x80, 0x82])
            self.assertEqual(info.values.get(0x80), b"\x41")
            self.assertEqual(info.values.get(0x90), b"\x01\x13")
            self.assertEqual(info.errors, {})
        finally:
            await ep.aclose()

    async def test_batch_get_with_unknown_epc_sna(self):
        ep, client = await self._client()
        try:
            res = await client.get(("127.0.0.1", SIM_PORT), Eoj.from_hex("029001"), [0x80, 0xEE])
            self.assertIsNotNone(res)
            self.assertEqual(res[0].esv, Esv.GET_SNA)
        finally:
            await ep.aclose()

    async def test_set_and_notification(self):
        ep, client = await self._client()
        notes: list[Message] = []
        ep.add_message_handler(lambda m, a: notes.append(m) if m.esv == Esv.INF else None)
        try:
            res = await client.set_c(("127.0.0.1", SIM_PORT), Eoj.from_hex("029001"), 0x80, b"\x41")
            self.assertIsNotNone(res)
            self.assertEqual(res[0].esv, Esv.SET_C_RES)
            await asyncio.sleep(0.3)
            infs = [m for m in notes if any(p.epc == 0x80 and p.edt == b"\x41" for p in m.props)]
            self.assertTrue(infs, "expected Inf notification after SetC")
            dev = self.sim.devices["029001"]
            self.assertEqual(bytes(dev.values[0x80]), b"\x41")
        finally:
            await ep.aclose()

    async def test_passive_announcement_registers_node(self):
        ep, client = await self._client()
        try:
            edt = bytes([2, 0x02, 0x90, 0x01, 0x01, 0x30, 0x01])
            ann = Message(tid=0x0F0F, seoj=NODE_EOJ, deoj=CONTROLLER_EOJ,
                          esv=Esv.INF, props=[Property(EPC_SELF_NODE_INSTANCE_LIST, edt)])
            ep.send(ann.encode(), ep.local_addr)
            await asyncio.sleep(0.2)
            self.assertIn("127.0.0.1", client.nodes)
            self.assertIn("013001", client.nodes["127.0.0.1"].eojs)
        finally:
            await ep.aclose()


if __name__ == "__main__":
    unittest.main()
