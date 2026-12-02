"""Codec unit tests with golden vectors for the v2 frame format."""
import unittest

from elgawa.core.esv import Esv, is_request, is_response, is_sna
from elgawa.core.message import (
    CONTROLLER_EOJ,
    NODE_EOJ,
    Eoj,
    Message,
    Property,
    ProtocolError,
)
from elgawa.spec.edt import decode_eoj_list, decode_map, flatten_map_blocks


class TestEoj(unittest.TestCase):
    def test_from_hex_variants(self):
        for s in ("0x0EF000", "0ef000", "0e f0 00", "0E.F0.00"):
            self.assertEqual(Eoj.from_hex(s), Eoj(0x0E, 0xF0, 0x00))

    def test_invalid(self):
        with self.assertRaises(ValueError):
            Eoj.from_hex("xyz")


class TestCodec(unittest.TestCase):
    def test_discovery_golden(self):
        """Node discovery Get (0xD6) golden vector, matching the layout in
        node-echonet-lite core.js (MIT ref impl)."""
        m = Message(tid=1, seoj=CONTROLLER_EOJ, deoj=NODE_EOJ, esv=Esv.GET,
                    props=[Property(0xD6)])
        self.assertEqual(m.hex(), "10810001" "05ff01" "0ef000" "62" "01" "d600")

    def test_roundtrip_multi_epc(self):
        m = Message(tid=0x1234, seoj=Eoj(0x05, 0xFF, 0x01), deoj=Eoj(0x01, 0x30, 0x01),
                    esv=Esv.GET_RES,
                    props=[Property(0x80, b"\x41"), Property(0x90, b"\x37")])
        buf = m.encode()
        back = Message.decode(buf)
        self.assertEqual(back.tid, 0x1234)
        self.assertEqual(back.esv, Esv.GET_RES)
        self.assertEqual([(p.epc, p.edt) for p in back.props],
                         [(0x80, b"\x41"), (0x90, b"\x37")])

    def test_pdc_escape_1b(self):
        edt = bytes(range(200))
        m = Message(tid=2, seoj=NODE_EOJ, deoj=CONTROLLER_EOJ, esv=Esv.GET_RES,
                    props=[Property(0x9F, edt)])
        buf = m.encode()
        self.assertEqual(buf[13], 0xC0)  # PDC escape, 1B length follows
        self.assertEqual(buf[14], 200)
        self.assertEqual(Message.decode(buf).props[0].edt, edt)

    def test_pdc_escape_2b(self):
        edt = b"\xAB" * 300
        m = Message(tid=3, seoj=NODE_EOJ, deoj=CONTROLLER_EOJ, esv=Esv.GET_RES,
                    props=[Property(0x9F, edt)])
        buf = m.encode()
        self.assertEqual(buf[13], 0xC1)
        self.assertEqual(int.from_bytes(buf[14:16], "big"), 300)
        self.assertEqual(Message.decode(buf).props[0].edt, edt)

    def test_sna_error(self):
        m = Message.decode(bytes.fromhex("10810004" "013001" "05ff01" "52" "01" "ee01" "01"))
        self.assertEqual(m.esv, Esv.GET_SNA)
        self.assertEqual(m.props[0].epc, 0xEE)
        self.assertEqual(m.props[0].error_code, 0x01)

    def test_reject_legacy_hems_frame(self):
        # old HEMS-edition style frame (4050) with enough bytes to hit the EHD check
        with self.assertRaises(ProtocolError) as cm:
            Message.decode(bytes.fromhex("b3880801") + b"\x00" * 8)
        self.assertIn("legacy", str(cm.exception))

    def test_truncated(self):
        with self.assertRaises(ProtocolError):
            Message.decode(bytes.fromhex("10810001" "05ff01" "0ef000" "62" "02" "d600"))
        with self.assertRaises(ProtocolError):
            Message.decode(bytes.fromhex("1081"))


class TestEsv(unittest.TestCase):
    def test_categories(self):
        self.assertTrue(is_request(Esv.GET))
        self.assertTrue(is_request(Esv.SET_C))
        self.assertTrue(is_response(Esv.GET_RES))
        self.assertTrue(is_response(Esv.INF))
        self.assertTrue(is_sna(Esv.GET_SNA))
        self.assertFalse(is_request(Esv.GET_RES))


class TestEdtSemantics(unittest.TestCase):
    def test_decode_map(self):
        blocks = decode_map(bytes([2, 0x80, 0x90, 1, 0x82]))
        self.assertEqual(blocks, [[0x80, 0x90], [0x82]])
        self.assertEqual(flatten_map_blocks(blocks), [0x80, 0x90, 0x82])

    def test_decode_map_malformed(self):
        with self.assertRaises(ProtocolError):
            decode_map(bytes([5, 0x80]))

    def test_decode_eoj_list(self):
        edt = bytes([2, 0x01, 0x30, 0x01, 0x02, 0x80, 0x01])
        self.assertEqual(decode_eoj_list(edt), [Eoj(0x01, 0x30, 0x01), Eoj(0x02, 0x80, 0x01)])

    def test_decode_eoj_list_malformed(self):
        with self.assertRaises(ProtocolError):
            decode_eoj_list(bytes([2, 0x01, 0x30, 0x01]))


if __name__ == "__main__":
    unittest.main()
