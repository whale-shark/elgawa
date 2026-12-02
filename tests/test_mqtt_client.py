"""End-to-end client tests against an in-process mini MQTT broker.

The broker speaks the wire format with hand-written CONNACK/SUBACK frames
plus a few codec helpers, so a green run proves the client's encoders and
decoder agree with the spec on both sides. Each test owns one
``asyncio.run`` call; the module finishes in well under a second.
"""
import asyncio
import logging
import unittest

from elgawa.mqtt import MqttClient, MqttError
from elgawa.mqtt import codec
from elgawa.mqtt.codec import PacketReader


class MiniBroker:
    """Tiny MQTT 3.1.1 server: CONNACK, SUBACK, PUBACK, optional push."""

    def __init__(
        self,
        *,
        refuse_code: int | None = None,
        reject_subscribe: bool = False,
        mute_puback: bool = False,
        push_topic: str | None = "elgawa/test/cmd",
        push_payload: bytes = b'{"command":"on"}',
        push_qos: int = 1,
        push_packet_id: int = 7,
    ) -> None:
        self.refuse_code = refuse_code
        self.reject_subscribe = reject_subscribe
        self.mute_puback = mute_puback
        self.push_topic = push_topic
        self.push_payload = push_payload
        self.push_qos = push_qos
        self.push_packet_id = push_packet_id

        self.server: asyncio.Server | None = None
        self.port = 0
        self._pushed = False
        self._writer: asyncio.StreamWriter | None = None

        # observations
        self.connect_frame: bytes | None = None
        self.connect_flags: int | None = None
        self.connect_keepalive: int | None = None
        self.subscribes: list[list[tuple[str, int]]] = []
        self.publishes: list[tuple[str, bytes, int, bool]] = []
        self.pubacks: list[int] = []
        self.pingreqs = 0
        self.saw_disconnect = False

    # -- lifecycle ------------------------------------------------------
    async def start(self) -> int:
        self.server = await asyncio.start_server(self._handle, "127.0.0.1", 0)
        self.port = self.server.sockets[0].getsockname()[1]
        return self.port

    async def stop(self) -> None:
        self.hang_up()
        if self.server is not None:
            self.server.close()
            try:
                await asyncio.wait_for(self.server.wait_closed(), 1.0)
            except Exception:
                pass
            self.server = None

    def hang_up(self) -> None:
        """Drop the current client socket (simulates a broker crash)."""
        if self._writer is not None:
            try:
                self._writer.close()
            except Exception:
                pass

    # -- protocol -------------------------------------------------------
    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self._writer = writer
        framer = PacketReader()
        try:
            pkt = await self._next(reader, framer)
            if pkt is None or pkt.type != codec.CONNECT:
                return
            self.connect_frame = pkt.payload
            # CONNECT variable header: 0004 + "MQTT" (0..5), level (6),
            # session flags (7), keepalive (8..9)
            self.connect_flags = self.connect_frame[7]
            self.connect_keepalive = int.from_bytes(self.connect_frame[8:10], "big")
            if self.refuse_code is not None:
                writer.write(b"\x20\x02\x00" + bytes([self.refuse_code]))
                await writer.drain()
                return
            writer.write(b"\x20\x02\x00\x00")  # CONNACK: accepted, no session
            await writer.drain()

            while True:
                pkt = await self._next(reader, framer)
                if pkt is None:
                    return
                if pkt.type == codec.SUBSCRIBE:
                    _, filters = codec.parse_subscription_frame(pkt.payload)
                    self.subscribes.append(filters)
                    codes = [0x80] * len(filters) if self.reject_subscribe else \
                        [q for _, q in filters]
                    body = pkt.packet_id.to_bytes(2, "big") + bytes(codes)
                    writer.write(bytes([0x90, len(body)]) + body)  # SUBACK
                    await writer.drain()
                    if self.push_topic is not None and not self._pushed:
                        self._pushed = True
                        writer.write(
                            codec.encode_publish(
                                self.push_topic,
                                self.push_payload,
                                qos=self.push_qos,
                                packet_id=self.push_packet_id if self.push_qos else None,
                            )
                        )
                        await writer.drain()
                elif pkt.type == codec.PUBLISH:
                    self.publishes.append((pkt.topic, pkt.payload, pkt.qos, pkt.retain))
                    if pkt.qos == 1 and not self.mute_puback:
                        writer.write(codec.encode_ack(codec.PUBACK, pkt.packet_id))
                        await writer.drain()
                elif pkt.type == codec.PUBACK:
                    self.pubacks.append(pkt.packet_id)
                elif pkt.type == codec.PINGREQ:
                    self.pingreqs += 1
                    writer.write(b"\xd0\x00")  # PINGRESP
                    await writer.drain()
                elif pkt.type == codec.DISCONNECT:
                    self.saw_disconnect = True
                    return
        except (ConnectionError, asyncio.CancelledError):
            return
        finally:
            try:
                writer.close()
            except Exception:
                pass

    async def _next(self, reader: asyncio.StreamReader, framer: PacketReader):
        while True:
            pkt = framer.poll()
            if pkt is not None:
                return pkt
            data = await reader.read(4096)
            if not data:
                return None
            framer.feed(data)


class EofServer:
    """Accepts the TCP link, optionally writes junk, then hangs up."""

    def __init__(self, junk: bytes = b"") -> None:
        self.junk = junk
        self.server: asyncio.Server | None = None
        self.port = 0

    async def start(self) -> int:
        self.server = await asyncio.start_server(self._handle, "127.0.0.1", 0)
        self.port = self.server.sockets[0].getsockname()[1]
        return self.port

    async def _handle(self, reader, writer) -> None:
        if self.junk:
            writer.write(self.junk)
            await writer.drain()
        writer.close()

    async def stop(self) -> None:
        if self.server is not None:
            self.server.close()
            try:
                await asyncio.wait_for(self.server.wait_closed(), 1.0)
            except Exception:
                pass
            self.server = None


class TestMqttClient(unittest.TestCase):
    def setUp(self) -> None:
        # the reader task logs connection loss on purpose in some tests
        logging.getLogger("elgawa.mqtt").setLevel(logging.CRITICAL)

    # -- construction ---------------------------------------------------
    def test_default_client_id(self):
        a, b = MqttClient("127.0.0.1"), MqttClient("127.0.0.1", client_id="fixed")
        self.assertTrue(a.client_id.startswith("elgawa-"))
        self.assertRegex(a.client_id, r"^elgawa-[0-9a-f]{8}$")
        self.assertNotEqual(a.client_id, b.client_id)
        self.assertEqual(b.client_id, "fixed")
        self.assertFalse(a.connected)
        self.assertEqual(b.port, 1883)

    # -- happy path -----------------------------------------------------
    def test_full_flow(self):
        asyncio.run(self._full_flow())

    async def _full_flow(self) -> None:
        broker = MiniBroker()
        await broker.start()
        client = MqttClient(
            "127.0.0.1", broker.port, client_id="elgawa-test", keepalive=0,
            username="u1", password="pw",
        )
        received: list[tuple[str, bytes, bool]] = []
        got = asyncio.Event()

        def handler(topic: str, payload: bytes, retain: bool) -> None:
            received.append((topic, payload, retain))
            got.set()

        client.set_message_handler(handler)
        try:
            await client.connect(will=("elgawa/bridge/avail", b"offline", 1, True))
            self.assertTrue(client.connected)

            await client.subscribe([("elgawa/test/cmd", 1), ("elgawa/disc/#", 0)])
            await client.publish("elgawa/discovery/c1", '{"name":"c1"}', qos=0, retain=True)
            await client.publish("elgawa/test/state", b"on", qos=1)

            # broker -> client QoS 1 push; the client must answer with PUBACK
            await asyncio.wait_for(got.wait(), 3.0)

            await client.disconnect()
            self.assertFalse(client.connected)
            await client.disconnect()  # idempotent
            await asyncio.sleep(0.05)  # let the broker read the DISCONNECT
        finally:
            await broker.stop()

        # CONNECT carried the credentials and the retained QoS 1 will
        self.assertIsNotNone(broker.connect_frame)
        self.assertEqual(broker.connect_flags, 0x80 | 0x40 | 0x10 | 0x08 | 0x04 | 0x02)
        self.assertEqual(broker.connect_keepalive, 0)
        for needle in (b"elgawa-test", b"u1", b"pw", b"elgawa/bridge/avail", b"offline"):
            self.assertIn(needle, broker.connect_frame)
        # SUBSCRIBE arrived with the requested QoS per filter
        self.assertEqual(broker.subscribes, [[("elgawa/test/cmd", 1), ("elgawa/disc/#", 0)]])
        # QoS 0 retained and QoS 1 publishes arrived intact (str -> utf-8)
        self.assertEqual(
            broker.publishes,
            [
                ("elgawa/discovery/c1", b'{"name":"c1"}', 0, True),
                ("elgawa/test/state", b"on", 1, False),
            ],
        )
        # the incoming QoS 1 message was delivered once and auto-acked first
        self.assertEqual(received, [("elgawa/test/cmd", b'{"command":"on"}', False)])
        self.assertIn(7, broker.pubacks)
        # DISCONNECT reached the wire
        self.assertTrue(broker.saw_disconnect)

    def test_incoming_qos0_not_acked(self):
        asyncio.run(self._incoming_qos0())

    async def _incoming_qos0(self) -> None:
        broker = MiniBroker(push_qos=0, push_payload=b"plain")
        await broker.start()
        client = MqttClient("127.0.0.1", broker.port, keepalive=0)
        received: list[tuple[str, bytes, bool]] = []
        got = asyncio.Event()
        client.set_message_handler(
            lambda t, p, r: (received.append((t, p, r)), got.set())
        )
        try:
            await client.connect()
            await client.subscribe([("elgawa/test/cmd", 0)])
            await asyncio.wait_for(got.wait(), 3.0)
        finally:
            await client.disconnect()
            await broker.stop()
        self.assertEqual(received, [("elgawa/test/cmd", b"plain", False)])
        self.assertEqual(broker.pubacks, [])  # QoS 0 gets no PUBACK

    def test_keepalive_sends_pingreq(self):
        asyncio.run(self._keepalive())

    async def _keepalive(self) -> None:
        broker = MiniBroker(push_topic=None)
        await broker.start()
        client = MqttClient("127.0.0.1", broker.port, keepalive=60)
        client._keepalive_interval = 0.05  # test seam: ping without waiting 30 s
        try:
            await client.connect()
            await asyncio.sleep(0.3)
            self.assertTrue(client.connected)
            self.assertGreaterEqual(broker.pingreqs, 1)
            await client.disconnect()
        finally:
            await broker.stop()
        # disconnect() must have stopped the keepalive task
        self.assertIsNone(client._keepalive_task)

    # -- failure paths --------------------------------------------------
    def test_puback_timeout(self):
        asyncio.run(self._puback_timeout())

    async def _puback_timeout(self) -> None:
        broker = MiniBroker(mute_puback=True, push_topic=None)
        await broker.start()
        client = MqttClient("127.0.0.1", broker.port, keepalive=0)
        client._puback_timeout = 0.3
        try:
            await client.connect()
            with self.assertRaises(MqttError) as ctx:
                await client.publish("elgawa/x", b"y", qos=1)
            self.assertIn("PUBACK", str(ctx.exception))
            self.assertTrue(client.connected)  # the link survives the timeout
            self.assertEqual(len(broker.publishes), 1)
        finally:
            await client.disconnect()
            await broker.stop()

    def test_subscribe_rejected(self):
        asyncio.run(self._subscribe_rejected())

    async def _subscribe_rejected(self) -> None:
        broker = MiniBroker(reject_subscribe=True, push_topic=None)
        await broker.start()
        client = MqttClient("127.0.0.1", broker.port, keepalive=0)
        try:
            await client.connect()
            with self.assertRaises(MqttError) as ctx:
                await client.subscribe([("elgawa/test/cmd", 1)])
            self.assertIn("0x80", str(ctx.exception))
            self.assertTrue(client.connected)
        finally:
            await client.disconnect()
            await broker.stop()

    def test_connection_lost_fails_pending_publish(self):
        asyncio.run(self._lost_connection())

    async def _lost_connection(self) -> None:
        broker = MiniBroker(mute_puback=True, push_topic=None)
        await broker.start()
        client = MqttClient("127.0.0.1", broker.port, keepalive=0)
        client._puback_timeout = 5.0
        try:
            await client.connect()
            task = asyncio.create_task(client.publish("elgawa/x", b"y", qos=1))
            await asyncio.sleep(0.1)  # the publish is parked on its PUBACK
            broker.hang_up()          # broker "crashes"
            with self.assertRaises(MqttError):
                await asyncio.wait_for(task, 3.0)
            self.assertFalse(client.connected)
            with self.assertRaises(MqttError):
                await client.publish("elgawa/x", b"y")  # publish after loss
        finally:
            await client.disconnect()
            await broker.stop()

    def test_disconnect_from_handler_is_safe(self):
        asyncio.run(self._disconnect_in_handler())

    async def _disconnect_in_handler(self) -> None:
        """An async handler that shuts the client down must not deadlock.

        Also covers coroutine message handlers: the awaitable returned by the
        callback is awaited by the client before it keeps reading.
        """
        broker = MiniBroker()
        await broker.start()
        client = MqttClient("127.0.0.1", broker.port, keepalive=0)
        received: list[str] = []

        async def handler(topic: str, payload: bytes, retain: bool) -> None:
            received.append(topic)
            await client.disconnect()  # runs on the reader task itself

        client.set_message_handler(handler)
        try:
            await client.connect()
            await client.subscribe([("elgawa/test/cmd", 1)])
            await asyncio.sleep(0.4)
            self.assertFalse(client.connected)
        finally:
            await client.disconnect()  # second call stays quiet
            await broker.stop()
        self.assertEqual(received, ["elgawa/test/cmd"])

    def test_connect_refused(self):
        asyncio.run(self._connect_refused())

    async def _connect_refused(self) -> None:
        broker = MiniBroker(refuse_code=0x05, push_topic=None)
        await broker.start()
        client = MqttClient("127.0.0.1", broker.port, keepalive=0)
        try:
            with self.assertRaises(MqttError) as ctx:
                await client.connect()
            self.assertIn("0x05", str(ctx.exception))
            self.assertFalse(client.connected)
            with self.assertRaises(MqttError):
                await client.publish("a/b", b"c")
            await client.disconnect()  # must be safe after a failed connect
        finally:
            await broker.stop()

    def test_connect_broker_hangs_up(self):
        asyncio.run(self._connect_eof())

    async def _connect_eof(self) -> None:
        server = EofServer()
        await server.start()
        client = MqttClient("127.0.0.1", server.port, keepalive=0)
        try:
            with self.assertRaises(MqttError) as ctx:
                await client.connect()
            # the socket died mid-handshake: either the CONNECT write or the
            # CONNACK read can be the one that notices
            msg = str(ctx.exception)
            self.assertTrue("CONNACK" in msg or "CONNECT" in msg, msg)
            self.assertFalse(client.connected)
            await client.disconnect()  # idempotent, must not raise
        finally:
            await server.stop()

    def test_connect_unreachable_port(self):
        asyncio.run(self._connect_unreachable())

    async def _connect_unreachable(self) -> None:
        probe = EofServer()
        await probe.start()
        port = probe.port
        await probe.stop()  # nothing is listening any more
        client = MqttClient("127.0.0.1", port, keepalive=0)
        with self.assertRaises(MqttError):
            await client.connect()
        self.assertFalse(client.connected)

    def test_publish_rejects_unsupported_qos(self):
        client = MqttClient("127.0.0.1")
        with self.assertRaises(MqttError):
            asyncio.run(client.publish("a/b", b"c"))  # not connected
        self._check_qos_argument()

    def _check_qos_argument(self) -> None:
        async def run() -> None:
            broker = MiniBroker(push_topic=None)
            await broker.start()
            client = MqttClient("127.0.0.1", broker.port, keepalive=0)
            try:
                await client.connect()
                with self.assertRaises(ValueError):
                    await client.publish("a/b", b"c", qos=2)
            finally:
                await client.disconnect()
                await broker.stop()

        asyncio.run(run())


if __name__ == "__main__":
    unittest.main()
