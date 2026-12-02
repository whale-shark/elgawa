"""Spec-verified pipeline tests (ECHONET Lite v1.14):

- decode_map_ex: count vs legacy-plain forms, truncation tolerance.
- Get_SNA per-EPC semantics (§4.2.3.3): accepted EPCs keep values, PDC=0
  marks rejected, reduced OPC requeues the unprocessed tail (no halving).
- SetGet_SNA enum = 0x5E (Table 3.11).
"""
from __future__ import annotations

import unittest

from elgawa.core.esv import Esv
from elgawa.core.message import Eoj, Message, Property
from elgawa.model.device import DeviceInfo
from elgawa.net.discovery import Client
from elgawa.spec.edt import decode_map_ex


class DecodeMapExTest(unittest.TestCase):
    def test_count_form(self) -> None:
        blocks, trunc = decode_map_ex(b"\x03\x80\x81\x88")
        self.assertEqual(blocks, [[0x80, 0x81, 0x88]])
        self.assertFalse(trunc)

    def test_truncated_count_form_tolerated(self) -> None:
        # observed on real devices: declared 0x14=20 but only 16 bytes present
        edt = bytes([0x14]) + bytes([0x81] * 16)
        blocks, trunc = decode_map_ex(edt)
        self.assertTrue(trunc)
        self.assertEqual(blocks[0], [0x81] * 16)

    def test_legacy_plain_list_form(self) -> None:
        # spec body table form: plain EPC list, no count byte
        blocks, trunc = decode_map_ex(b"\x80\x81\x86\x88")
        self.assertEqual(blocks, [[0x80, 0x81, 0x86, 0x88]])
        self.assertFalse(trunc)

    def test_empty(self) -> None:
        self.assertEqual(decode_map_ex(b""), ([], False))


class EsvTableTest(unittest.TestCase):
    def test_set_get_sna_is_0x5e(self) -> None:
        self.assertEqual(int(Esv.SET_GET_SNA), 0x5E)


class FakeEndpoint:
    local_addr = ("0.0.0.0", 3610)

    def __init__(self) -> None:
        self._tid = 0x200
        self._handlers = []
        self.script: list[Message] = []
        self.sends = 0

    def add_message_handler(self, h) -> None:
        self._handlers.append(h)

    def next_tid(self) -> int:
        self._tid += 1
        return self._tid

    def send(self, data: bytes, addr) -> None:
        req = Message.decode(data)
        self.sends += 1
        if self.sends <= len(self.script):
            resp = self.script[self.sends - 1]
            resp.tid = req.tid
            for h in self._handlers:
                h(resp, ("192.0.2.21", 3610))


class GetSnaSemanticsTest(unittest.TestCase):
    def setUp(self) -> None:
        self.ep = FakeEndpoint()
        self.client = Client(self.ep, response_timeout=0.5, min_send_gap=0.0)
        self.eoj = Eoj(0x01, 0x30, 0x01)
        self.addr = ("192.0.2.21", 3610)

    def test_partial_sna_keeps_values_and_requeues_tail(self) -> None:
        # Get_SNA (0x52): 0x80 accepted (value), 0x81 PDC=0 rejected,
        # OPC=2 < batch of 3 -> the untouched tail (0x88) must be re-queried.
        sna = Message(tid=0, seoj=self.eoj, deoj=Eoj(0x05, 0xFF, 0x01),
                      esv=Esv.GET_SNA,
                      props=[Property(0x80, b"\x30"), Property(0x81, None)])
        rest = Message(tid=0, seoj=self.eoj, deoj=Eoj(0x05, 0xFF, 0x01),
                       esv=Esv.GET_RES, props=[Property(0x88, b"\x42")])
        self.ep.script = [sna, rest]
        info = DeviceInfo(eoj=self.eoj)
        import asyncio
        asyncio.run(self.client._read_epcs(self.addr, self.eoj, [0x80, 0x81, 0x88], info))
        self.assertEqual(info.values[0x80], b"\x30")
        self.assertEqual(info.values[0x88], b"\x42")
        self.assertIn("not accepted", info.errors[0x81])
        self.assertEqual(self.ep.sends, 2)  # no halving explosion

    def test_probe_sna_definitive_errors_no_retry(self) -> None:
        sna = Message(tid=0, seoj=self.eoj, deoj=Eoj(0x05, 0xFF, 0x01),
                      esv=Esv.GET_SNA,
                      props=[Property(0x80, b"\x30"), Property(0xB3, None)])
        self.ep.script = [sna]
        info = DeviceInfo(eoj=self.eoj)
        import asyncio
        asyncio.run(self.client._read_epcs(
            self.addr, self.eoj, [0x80, 0xB3], info, probing=True))
        self.assertEqual(info.values[0x80], b"\x30")
        self.assertIn("PDC=0", info.errors[0xB3])
        self.assertEqual(self.ep.sends, 1)  # candidates not retried via halving


class TopupMra:
    def __init__(self, cands: list[int]) -> None:
        self._c = cands

    def probe_candidates(self, eoj, limit: int = 64) -> list[int]:
        return list(self._c)


class MapTopupTest(unittest.TestCase):
    """Honest Get map but incomplete (observed on a multi-EOJ energy
    gateway): spec_topup probes the MRA candidates the map omitted, under
    normal probe semantics (Get_SNA PDC=0 per EPC, no halving)."""

    def setUp(self) -> None:
        import elgawa.net.discovery as disc
        self.disc = disc
        self._real_load = disc.load_mra
        self.eoj = Eoj(0x02, 0x79, 0x01)

    def tearDown(self) -> None:
        self.disc.load_mra = self._real_load

    def _interview(self, spec_topup: bool):
        import asyncio
        ep = FakeEndpoint()
        client = Client(ep, response_timeout=0.5, min_send_gap=0.0,
                        spec_topup=spec_topup)
        # send 1: property maps -- Get map lists ONLY 0xE0 (incomplete)
        maps = Message(tid=0, seoj=self.eoj, deoj=Eoj(0x05, 0xFF, 0x01),
                       esv=Esv.GET_RES,
                       props=[Property(0x9D, b"\xE0"), Property(0x9E, b""),
                              Property(0x9F, b"")])
        # send 2: the map-listed value
        vals = Message(tid=0, seoj=self.eoj, deoj=Eoj(0x05, 0xFF, 0x01),
                       esv=Esv.GET_RES, props=[Property(0xE0, b"\x00\x13\x88")])
        # send 3 (top-up): cumulative E1 accepted, the rest rejected in-frame
        topup = Message(tid=0, seoj=self.eoj, deoj=Eoj(0x05, 0xFF, 0x01),
                        esv=Esv.GET_SNA,
                        props=[Property(0x80, None),
                               Property(0xE1, b"\x00\xAB\x55\xA1"),
                               Property(0xB3, None)])
        ep.script = [maps, vals, topup]
        self.disc.load_mra = lambda: TopupMra([0x80, 0xE1, 0xB3])
        info = asyncio.run(client.interview(("192.0.2.32", 3610), self.eoj))
        return ep, info

    def test_topup_probes_missing_candidates_once(self) -> None:
        ep, info = self._interview(spec_topup=True)
        self.assertEqual(ep.sends, 3)
        self.assertIn(0xE1, info.values)
        self.assertEqual(info.values[0xE1], b"\x00\xAB\x55\xA1")
        self.assertIn("PDC=0", info.errors[0x80])
        self.assertIn("PDC=0", info.errors[0xB3])
        self.assertIn("map top-up", info.probe_note or "")

    def test_off_by_default_no_extra_frames(self) -> None:
        ep, info = self._interview(spec_topup=False)
        self.assertEqual(ep.sends, 2)
        self.assertNotIn(0xE1, info.values)


if __name__ == "__main__":
    unittest.main()
