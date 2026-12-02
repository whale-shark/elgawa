"""Codec tests with hand-computed golden vectors for MQTT 3.1.1 frames.

Every expected byte sequence below was derived by hand from the packet
layout documented in :mod:`elgawa.mqtt.codec` (fixed header,
variable integer, length-prefixed strings), not from the implementation.
"""
import unittest

from elgawa.mqtt import codec
from elgawa.mqtt.codec import CodecError, PacketReader


class TestRemainingLength(unittest.TestCase):
    VECTORS = [
        (0, b"\x00"),
        (1, b"\x01"),
        (127, b"\x7f"),
        (128, b"\x80\x01"),
        (16_383, b"\xff\x7f"),
        (16_384, b"\x80\x80\x01"),
        (2_097_151, b"\xff\xff\x7f"),
        (2_097_152, b"\x80\x80\x80\x01"),
        (268_435_455, b"\xff\xff\xff\x7f"),  # 256MB - 1: the protocol ceiling
    ]

    def test_encode(self):
        for value, expected in self.VECTORS:
            self.assertEqual(codec.encode_remaining_length(value), expected, hex(value))

    def test_roundtrip(self):
        for value, expected in self.VECTORS:
            self.assertEqual(codec.decode_remaining_length(expected), (value, len(expected)))

    def test_decode_at_offset(self):
        buf = b"\x30" + b"\x82\x01" + b"\x00" * 130
        self.assertEqual(codec.decode_remaining_length(buf, 1), (130, 2))

    def test_reject_above_256mb(self):
        with self.assertRaises(CodecError):
            codec.encode_remaining_length(268_435_456)
        with self.assertRaises(CodecError):
            codec.encode_remaining_length(-1)
        # five continuation bytes cannot be encoded by the spec
        with self.assertRaises(CodecError):
            codec.decode_remaining_length(b"\xff\xff\xff\xff\x7f")

    def test_reject_truncated(self):
        with self.assertRaises(CodecError):
            codec.decode_remaining_length(b"\x80")
        with self.assertRaises(CodecError):
            codec.decode_remaining_length(b"")


class TestConnect(unittest.TestCase):
    def test_golden_connect_with_will(self):
        """CONNECT with a QoS 1 will: 47 bytes of body, computed by hand.

        10  var header: 0004 "MQTT", level 04, flags 0x16, keepalive 003c
            flags = will(0x04) | will QoS 1 in bits 5..4 (0x10) | clean session(0x02)
        13  client id  "elgawa-test"   -> 000b + 11 bytes
        15  will topic "elgawa/status" -> 000d + 13 bytes
         9  will msg   "offline"       -> 0007 + 7 bytes
        remaining length = 47 = 0x2f
        """
        buf = codec.encode_connect(
            client_id="elgawa-test",
            keepalive=60,
            clean_session=True,
            will_topic="elgawa/status",
            will_payload=b"offline",
            will_qos=1,
            will_retain=False,
        )
        self.assertEqual(
            buf.hex(),
            "102f"                                  # CONNECT, remaining length 47
            "00044d515454"                          # "MQTT"
            "04"                                    # protocol level 4
            "16"                                    # will | will QoS 1 | clean session
            "003c"                                  # keepalive 60
            "000b" + "656c676177612d74657374"       # elgawa-test
            "000d" + "656c676177612f737461747573"   # elgawa/status
            "0007" + "6f66666c696e65",              # offline
        )
        self.assertEqual(len(buf), 2 + 47)

    def test_golden_connect_plain(self):
        # 10B var header + 3B client id ("x") = 13 = 0x0d; flags: no clean session
        buf = codec.encode_connect(client_id="x", keepalive=30, clean_session=False)
        self.assertEqual(
            buf.hex(),
            "100d" + "00044d515454" + "04" + "00" + "001e" + "000178",
        )

    def test_golden_connect_auth_and_retained_will(self):
        buf = codec.encode_connect(
            client_id="elgawa-0f",
            keepalive=0,
            clean_session=True,
            username="u",
            password="p",
            will_topic="w/t",
            will_payload=b"\x00\x01",
            will_qos=2,
            will_retain=True,
        )
        # flags: username 0x80 | password 0x40 | will QoS 2 (0x20) | will retain 0x08
        #        | will 0x04 | clean session 0x02 = 0xEE
        # remaining = 10 var + 11 cid + 5 will topic + 4 will msg + 3 user + 3 pass = 36
        self.assertEqual(
            buf.hex(),
            "1024"
            + "00044d515454"
            + "04ee0000"
            + "0009" + "656c676177612d3066"      # elgawa-0f
            + "0003" + "772f74"                # w/t
            + "0002" + "0001"                  # will payload bytes
            + "0001" + "75"                    # u
            + "0001" + "70",                   # p
        )

    def test_password_requires_username(self):
        with self.assertRaises(CodecError):
            codec.encode_connect("c", password="secret")


class TestPublishSubscribe(unittest.TestCase):
    def test_publish_qos0_retain_roundtrip(self):
        payload = b'{"value": 42}'
        buf = codec.encode_publish("elgawa/humid/01", payload, qos=0, retain=True)
        self.assertEqual(buf[0], 0x31)          # 3<<4 | retain
        r = PacketReader()
        r.feed(buf)
        pkt = r.poll()
        self.assertIsNotNone(pkt)
        self.assertEqual(pkt.type, codec.PUBLISH)
        self.assertEqual(pkt.flags, 0x01)
        self.assertEqual((pkt.qos, pkt.retain, pkt.dup), (0, True, False))
        self.assertEqual(pkt.topic, "elgawa/humid/01")
        self.assertEqual(pkt.payload, payload)
        self.assertIsNone(pkt.packet_id)
        self.assertIsNone(r.poll())

    def test_publish_qos1_dup_roundtrip(self):
        buf = codec.encode_publish(
            "a/b", b"x", qos=1, retain=False, dup=True, packet_id=0x0102
        )
        self.assertEqual(buf[0], 0x3A)          # 3<<4 | dup 0x08 | qos1 0x02
        r = PacketReader()
        r.feed(buf)
        pkt = r.poll()
        self.assertEqual((pkt.dup, pkt.qos, pkt.retain), (True, 1, False))
        self.assertEqual(pkt.packet_id, 0x0102)
        self.assertEqual(pkt.topic, "a/b")
        self.assertEqual(pkt.payload, b"x")

    def test_publish_empty_payload(self):
        pkt = _one(codec.encode_publish("t", b""))
        self.assertEqual(pkt.payload, b"")

    def test_packet_id_required_iff_qos(self):
        with self.assertRaises(CodecError):
            codec.encode_publish("t", b"p", qos=1)
        with self.assertRaises(CodecError):
            codec.encode_publish("t", b"p", qos=0, packet_id=1)
        with self.assertRaises(CodecError):
            codec.encode_publish("t", b"p", qos=1, packet_id=0)
        with self.assertRaises(CodecError):
            codec.encode_publish("", b"p")
        with self.assertRaises(CodecError):
            codec.encode_publish("t", b"p", qos=3)

    def test_subscribe_golden(self):
        buf = codec.encode_subscribe([("a/b", 1), ("c/#", 0)], packet_id=1)
        # 2B pid + (2+3+1) + (2+3+1) = 14 ; first byte = 8<<4 | 0b0010
        self.assertEqual(
            buf.hex(),
            "820e"
            + "0001"
            + "0003" + "612f62" + "01"
            + "0003" + "632f23" + "00",
        )
        pkt = _one(buf)
        self.assertEqual(pkt.type, codec.SUBSCRIBE)
        self.assertEqual(pkt.flags, 0x02)       # reserved bits 0b0010
        pid, filters = codec.parse_subscription_frame(pkt.payload)
        self.assertEqual(pid, 1)
        self.assertEqual(filters, [("a/b", 1), ("c/#", 0)])

    def test_unsubscribe_golden(self):
        # first byte = 10<<4 | reserved 0b0010 = 0xa2; remaining = 2B pid + (2+3) = 7
        buf = codec.encode_unsubscribe(["x/y"], packet_id=0x1234)
        self.assertEqual(buf.hex(), "a207" + "1234" + "0003" + "782f79")
        pkt = _one(buf)
        self.assertEqual(pkt.type, codec.UNSUBSCRIBE)
        self.assertEqual(pkt.flags, 0x02)
        pid, topics = codec.parse_unsubscribe_frame(pkt.payload)
        self.assertEqual((pid, topics), (0x1234, ["x/y"]))

    def test_pingreq_disconnect(self):
        self.assertEqual(codec.encode_pingreq(), b"\xc0\x00")
        self.assertEqual(codec.encode_disconnect(), b"\xe0\x00")
        self.assertEqual(_one(codec.encode_pingreq()).type, codec.PINGREQ)
        self.assertEqual(_one(codec.encode_disconnect()).type, codec.DISCONNECT)


class TestAck(unittest.TestCase):
    def test_puback_golden(self):
        buf = codec.encode_ack(codec.PUBACK, 510)
        self.assertEqual(buf, b"\x40\x02\x01\xfe")
        pkt = _one(buf)
        self.assertEqual(pkt.type, codec.PUBACK)
        self.assertEqual(pkt.flags, 0)
        self.assertEqual(pkt.packet_id, 510)

    def test_pubrel_reserved_bits(self):
        self.assertEqual(codec.encode_ack(codec.PUBREL, 3), b"\x62\x02\x00\x03")
        self.assertEqual(codec.encode_ack(codec.PUBREC, 3), b"\x50\x02\x00\x03")
        self.assertEqual(codec.encode_ack(codec.PUBCOMP, 3), b"\x70\x02\x00\x03")
        self.assertEqual(_one(codec.encode_ack(codec.PUBREL, 3)).packet_id, 3)

    def test_ack_rejects_bad_type(self):
        with self.assertRaises(CodecError):
            codec.encode_ack(codec.PUBLISH, 1)
        with self.assertRaises(CodecError):
            codec.encode_ack(codec.PUBACK, 0)


class TestReaderFraming(unittest.TestCase):
    def test_byte_at_a_time_multi_packet(self):
        """PUBLISH(qos1) + PINGRESP + SUBACK fed one byte at a time."""
        stream = (
            codec.encode_publish("elgawa/humid/01", b'{"value":42}', qos=1, packet_id=3)
            + b"\xd0\x00"                                       # PINGRESP
            + b"\x90\x05\x00\x02\x00\x01\x80"                   # SUBACK pid 2, 3 codes
        )
        r = PacketReader()
        packets = []
        for i, byte in enumerate(stream):
            r.feed(bytes([byte]))
            while True:
                pkt = r.poll()
                if pkt is None:
                    break
                packets.append(pkt)
        self.assertEqual(len(packets), 3, f"got {[p.type for p in packets]}")
        pub, ping, sub = packets
        self.assertEqual(pub.type, codec.PUBLISH)
        self.assertEqual((pub.qos, pub.packet_id, pub.topic), (1, 3, "elgawa/humid/01"))
        self.assertEqual(pub.payload, b'{"value":42}')
        self.assertEqual(ping.type, codec.PINGRESP)
        self.assertIsNone(ping.payload)
        self.assertEqual(sub.type, codec.SUBACK)
        self.assertEqual(sub.packet_id, 2)
        self.assertEqual(sub.suback_codes, [0x00, 0x01, 0x80])
        self.assertEqual(r.buffered, 0)

    def test_partial_frame_stays_buffered(self):
        buf = codec.encode_publish("a/b/c", b"\x00" * 200, qos=0, retain=True)
        r = PacketReader()
        r.feed(buf[:1])
        self.assertIsNone(r.poll())
        r.feed(buf[1:3])
        self.assertIsNone(r.poll())
        self.assertEqual(r.buffered, 3)
        r.feed(buf[3:40])
        self.assertIsNone(r.poll())
        r.feed(buf[40:])
        pkt = r.poll()
        self.assertEqual(pkt.topic, "a/b/c")
        self.assertEqual(len(pkt.payload), 200)
        self.assertIsNone(r.poll())

    def test_connack_decode(self):
        ack = _one(bytes.fromhex("20020100"))
        self.assertEqual(ack.type, codec.CONNACK)
        self.assertTrue(ack.connack_session_present)
        self.assertEqual(ack.connack_code, 0)
        nack = _one(bytes.fromhex("20020086"))
        self.assertFalse(nack.connack_session_present)
        self.assertEqual(nack.connack_code, 0x86)

    def test_unknown_type_tolerated(self):
        pkt = _one(b"\xf0\x02\xab\xcd")
        self.assertEqual(pkt.type, 15)
        self.assertEqual(pkt.flags, 0)
        self.assertEqual(pkt.payload, b"\xab\xcd")

    def test_rejects_oversized_declared_length(self):
        r = PacketReader(max_packet_size=64)
        r.feed(b"\x30\x80\x80\x01")   # declares 16384 bytes of payload
        with self.assertRaises(CodecError):
            r.poll()

    def test_rejects_qos3_publish(self):
        r = PacketReader()
        r.feed(b"\x3e\x03\x00\x01\x41")  # flags 0b1110 -> QoS 3
        with self.assertRaises(CodecError):
            r.poll()


def _one(buf: bytes):
    r = PacketReader()
    r.feed(buf)
    pkt = r.poll()
    assert pkt is not None, "packet did not decode"
    return pkt


if __name__ == "__main__":
    unittest.main()
