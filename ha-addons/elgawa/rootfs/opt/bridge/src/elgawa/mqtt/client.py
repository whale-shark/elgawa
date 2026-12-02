"""Asyncio MQTT 3.1.1 client for the Home Assistant discovery bridge.

Scope (and it is deliberate): publish QoS 0 retained + QoS 1 (PUBACK) and
subscribe to command topics. QoS 2 is not implemented. There is no
auto-reconnect: :meth:`MqttClient.disconnect` tears the connection down and
the caller (``bridge`` supervisor) decides when to reconnect.

Single event loop, no locks: everything here is meant to run on one loop.
"""
from __future__ import annotations

import asyncio
import logging
import secrets
from typing import Callable, Sequence

from . import codec
from .codec import Packet, PacketReader

LOG = logging.getLogger("elgawa.mqtt")

DEFAULT_PORT = 1883
CONNECT_TIMEOUT = 5.0     # TCP connect
CONNACK_TIMEOUT = 5.0     # CONNACK after CONNECT
SUBACK_TIMEOUT = 5.0      # SUBACK after SUBSCRIBE
PUBACK_TIMEOUT = 10.0     # PUBACK after a QoS 1 PUBLISH
READ_CHUNK = 4096

#: incoming-PUBLISH callback; may be sync or an async function (an awaitable
#: return value is awaited before the reader continues)
MessageHandler = Callable[[str, bytes, bool], object]


class MqttError(Exception):
    """Connection-level failure: refused, EOF, protocol error or timeout."""


class MqttClient:
    """Minimal MQTT 3.1.1 client (publisher + subscriber)."""

    def __init__(
        self,
        host: str,
        port: int = DEFAULT_PORT,
        client_id: str | None = None,
        keepalive: int = 60,
        username: str | None = None,
        password: str | bytes | None = None,
    ) -> None:
        self.host = host
        self.port = int(port)
        self.client_id = client_id or f"elgawa-{secrets.token_hex(4)}"
        self.keepalive = int(keepalive)
        self.username = username
        self.password = password

        self._reader: asyncio.StreamReader | None = None
        self._writer: asyncio.StreamWriter | None = None
        self._framer: PacketReader | None = None
        self._reader_task: asyncio.Task | None = None
        self._keepalive_task: asyncio.Task | None = None
        self._pending: dict[int, asyncio.Future] = {}
        self._handler: MessageHandler | None = None
        self._packet_id = 0
        self._connected = False

        # test seam: instance-level overrides of the module timeouts
        self._connack_timeout = CONNACK_TIMEOUT
        self._suback_timeout = SUBACK_TIMEOUT
        self._puback_timeout = PUBACK_TIMEOUT
        self._keepalive_interval = max(1.0, self.keepalive / 2.0)

    # -- state ----------------------------------------------------------
    @property
    def connected(self) -> bool:
        return self._connected

    def set_message_handler(self, cb: MessageHandler | None) -> None:
        """``cb(topic, payload, retain)`` for every incoming PUBLISH.

        For incoming QoS 1 the client sends its PUBACK *before* invoking
        ``cb``, so a slow handler never makes the broker re-send the message.
        ``cb`` may be a coroutine function; its awaitable is awaited (and its
        exceptions are logged, never allowed to kill the reader task).
        """
        self._handler = cb

    # -- lifecycle ------------------------------------------------------
    async def connect(self, will: tuple[str, bytes, int, bool] | None = None) -> None:
        """Open the TCP link, send CONNECT, wait for CONNACK.

        ``will`` is ``(topic, payload, qos, retain)`` and registers the
        MQTT last-will message (used for the bridge availability topic).
        Raises :class:`MqttError` on a refused CONNECT, EOF or timeout; the
        socket is closed again in every failure path.
        """
        if self._connected:
            raise MqttError("already connected")

        loop = asyncio.get_running_loop()
        try:
            reader, writer = await asyncio.wait_for(
                asyncio.open_connection(self.host, self.port), CONNECT_TIMEOUT
            )
        except (asyncio.TimeoutError, OSError) as exc:
            raise MqttError(f"cannot reach broker {self.host}:{self.port}: {exc}") from exc

        self._reader, self._writer = reader, writer
        self._framer = PacketReader()
        self._packet_id = 0
        try:
            if will is not None:
                will_topic, will_payload, will_qos, will_retain = will
            else:
                will_topic, will_payload, will_qos, will_retain = None, b"", 0, False
            await self._write(
                codec.encode_connect(
                    self.client_id,
                    keepalive=self.keepalive,
                    clean_session=True,
                    username=self.username,
                    password=self.password,
                    will_topic=will_topic,
                    will_payload=will_payload,
                    will_qos=will_qos,
                    will_retain=will_retain,
                )
            )
            pkt = await asyncio.wait_for(
                self._await_connack(reader), self._connack_timeout
            )
        except asyncio.TimeoutError:
            await self._hard_close()
            raise MqttError(
                f"timed out waiting for CONNACK from {self.host}:{self.port}"
            ) from None
        except MqttError:
            await self._hard_close()
            raise
        except (OSError, codec.CodecError) as exc:
            await self._hard_close()
            raise MqttError(f"CONNECT failed: {exc}") from exc

        self._connected = True
        LOG.info(
            "connected to mqtt broker %s:%s as %s (session present=%s)",
            self.host, self.port, self.client_id, pkt.connack_session_present,
        )
        self._reader_task = loop.create_task(self._read_loop(), name="elgawa-mqtt-reader")
        if self.keepalive > 0:
            self._keepalive_task = loop.create_task(
                self._keepalive_loop(), name="elgawa-mqtt-keepalive"
            )

    async def _await_connack(self, reader: asyncio.StreamReader) -> Packet:
        framer = self._framer
        assert framer is not None
        while True:
            pkt = framer.poll()
            if pkt is not None:
                if pkt.type == codec.CONNACK:
                    if pkt.connack_code:
                        raise MqttError(
                            f"broker refused CONNECT (return code {pkt.connack_code:#04x})"
                        )
                    return pkt
                LOG.warning("ignoring %s before CONNACK", pkt.type)
            data = await reader.read(READ_CHUNK)
            if not data:
                raise MqttError("broker closed the connection before CONNACK")
            framer.feed(data)

    async def subscribe(self, subscriptions: list[tuple[str, int]]) -> None:
        """SUBSCRIBE and wait for SUBACK.

        Raises :class:`MqttError` if the broker rejects any filter (return
        code >= 0x80) or does not answer in time.
        """
        self._require_connected()
        if not subscriptions:
            raise ValueError("subscriptions must not be empty")
        pid = self._next_packet_id()
        fut = self._register(pid)
        try:
            await self._write(codec.encode_subscribe(subscriptions, pid))
            pkt = await asyncio.wait_for(fut, self._suback_timeout)
        except asyncio.TimeoutError:
            raise MqttError(f"timed out waiting for SUBACK (packet id {pid})") from None
        finally:
            self._pending.pop(pid, None)
        codes = pkt.suback_codes or []
        rejected = [c for c in codes if c >= 0x80]
        if rejected:
            raise MqttError(
                f"subscribe rejected: {len(rejected)} of {len(codes)} filters refused "
                f"(codes {[f'{c:#04x}' for c in codes]}, first failed {rejected[0]:#04x})"
            )
        LOG.info("subscribed to %d topic filter(s) %s", len(subscriptions), codes)

    async def publish(
        self,
        topic: str,
        payload: str | bytes,
        qos: int = 0,
        retain: bool = False,
    ) -> None:
        """PUBLISH. QoS 0 returns once written; QoS 1 waits for the PUBACK."""
        self._require_connected()
        if qos not in (0, 1):
            raise ValueError(f"this client only publishes QoS 0/1, got {qos}")
        raw = payload.encode("utf-8") if isinstance(payload, str) else bytes(payload)
        if qos == 0:
            await self._write(codec.encode_publish(topic, raw, qos=0, retain=retain))
            return

        pid = self._next_packet_id()
        fut = self._register(pid)
        try:
            await self._write(
                codec.encode_publish(topic, raw, qos=1, retain=retain, packet_id=pid)
            )
            await asyncio.wait_for(fut, self._puback_timeout)
        except asyncio.TimeoutError:
            raise MqttError(f"timed out waiting for PUBACK (packet id {pid})") from None
        finally:
            self._pending.pop(pid, None)

    async def unsubscribe(self, topics: Sequence[str]) -> None:
        """UNSUBSCRIBE (fire and forget; MQTT 3.1.1 UNSUBACK is ignored)."""
        self._require_connected()
        pid = self._next_packet_id()
        await self._write(codec.encode_unsubscribe(list(topics), pid))

    async def disconnect(self) -> None:
        """Send DISCONNECT, stop the tasks, close the transport (idempotent)."""
        writer, self._writer = self._writer, None
        reader_task, self._reader_task = self._reader_task, None
        keepalive_task, self._keepalive_task = self._keepalive_task, None
        framer, self._framer = self._framer, None
        self._connected = False
        if framer is not None:
            framer.clear()

        if writer is not None:
            try:
                writer.write(codec.encode_disconnect())
                await asyncio.wait_for(writer.drain(), 1.0)
            except Exception:  # broker already gone: still tear everything down
                LOG.debug("DISCONNECT could not be flushed", exc_info=True)

        # never await/cancel the task we are running on (a handler that calls
        # disconnect() must not deadlock the reader loop)
        current = asyncio.current_task()
        for task in (reader_task, keepalive_task):
            if task is not None and task is not current and not task.done():
                task.cancel()
        for task in (reader_task, keepalive_task):
            if task is not None and task is not current:
                try:
                    await task
                except (asyncio.CancelledError, Exception):
                    pass

        if writer is not None:
            try:
                writer.close()
                await asyncio.wait_for(writer.wait_closed(), 1.0)
            except Exception:
                LOG.debug("transport close raised", exc_info=True)

        self._fail_pending(MqttError("client disconnected"))
        LOG.info("disconnected from %s:%s", self.host, self.port)

    # -- reader / keepalive tasks ---------------------------------------
    async def _read_loop(self) -> None:
        framer = self._framer
        reader = self._reader
        reason = "connection lost"
        try:
            while framer is not None and reader is not None:
                while True:
                    pkt = framer.poll()
                    if pkt is None:
                        break
                    await self._dispatch(pkt)
                data = await reader.read(READ_CHUNK)
                if not data:
                    reason = "broker closed the connection"
                    break
                framer.feed(data)
        except asyncio.CancelledError:
            raise
        except codec.CodecError as exc:
            reason = f"protocol error: {exc}"
        except (OSError, MqttError) as exc:
            reason = str(exc) or exc.__class__.__name__
        except Exception as exc:  # pragma: no cover - defensive
            LOG.exception("unexpected mqtt reader failure")
            reason = f"unexpected error: {exc}"
        if self._connected:
            LOG.warning("mqtt %s", reason)
        self._connected = False
        self._fail_pending(MqttError(reason))
        keepalive = self._keepalive_task
        if keepalive is not None and not keepalive.done():
            keepalive.cancel()

    async def _dispatch(self, pkt: Packet) -> None:
        if pkt.type == codec.PUBLISH:
            if pkt.qos == 2:
                LOG.warning(
                    "dropping QoS 2 PUBLISH on %r (this client implements QoS 0/1 only)",
                    pkt.topic,
                )
                return
            if pkt.qos == 1 and pkt.packet_id:
                await self._write(codec.encode_ack(codec.PUBACK, pkt.packet_id))
            handler = self._handler
            if handler is None:
                LOG.debug("no message handler; dropping PUBLISH on %r", pkt.topic)
                return
            topic = pkt.topic or ""
            payload = pkt.payload or b""
            try:
                result = handler(topic, payload, pkt.retain)
                if asyncio.iscoroutine(result):
                    await result
            except Exception:
                LOG.exception("message handler failed for topic %r", topic)
        elif pkt.type == codec.PUBACK:
            self._resolve(pkt.packet_id, pkt, "PUBACK")
        elif pkt.type == codec.SUBACK:
            self._resolve(pkt.packet_id, pkt, "SUBACK")
        elif pkt.type == codec.PINGRESP:
            LOG.debug("PINGRESP")
        elif pkt.type == codec.PINGREQ:
            # a broker should never ping us, but answer anyway (PINGRESP)
            await self._write(b"\xd0\x00")
        else:
            LOG.debug("ignoring packet type %s flags %s", pkt.type, pkt.flags)

    def _resolve(self, pid: int | None, pkt: Packet, label: str) -> None:
        fut = self._pending.pop(pid, None) if pid is not None else None
        if fut is None or fut.done():
            LOG.debug("unexpected %s (packet id %s)", label, pid)
            return
        fut.set_result(pkt)

    async def _keepalive_loop(self) -> None:
        interval = self._keepalive_interval
        try:
            while self._connected:
                await asyncio.sleep(interval)
                if not self._connected:
                    return
                await self._write(codec.encode_pingreq())
                LOG.debug("PINGREQ sent")
        except asyncio.CancelledError:
            raise
        except (MqttError, OSError) as exc:
            LOG.warning("keepalive failed (%s); closing the reader", exc)
            task = self._reader_task
            if task is not None and not task.done():
                task.cancel()

    # -- small helpers --------------------------------------------------
    def _require_connected(self) -> None:
        if not self._connected:
            raise MqttError("not connected")

    def _next_packet_id(self) -> int:
        self._packet_id = (self._packet_id % 0xFFFF) + 1
        return self._packet_id

    def _register(self, pid: int) -> asyncio.Future:
        fut = asyncio.get_running_loop().create_future()
        self._pending[pid] = fut
        return fut

    async def _write(self, data: bytes) -> None:
        writer = self._writer
        if writer is None:
            raise MqttError("not connected")
        writer.write(data)
        try:
            await writer.drain()
        except (OSError, RuntimeError) as exc:
            raise MqttError(f"write failed: {exc}") from exc

    def _fail_pending(self, exc: Exception) -> None:
        pending, self._pending = self._pending, {}
        for fut in pending.values():
            if not fut.done():
                fut.set_exception(exc)

    async def _hard_close(self) -> None:
        """Close the transport used by a failed connect attempt."""
        self._connected = False
        self._fail_pending(MqttError("connection closed"))
        writer, self._writer = self._writer, None
        self._reader, self._framer = None, None
        if writer is not None:
            try:
                writer.close()
                await asyncio.wait_for(writer.wait_closed(), 1.0)
            except Exception:
                LOG.debug("transport close raised", exc_info=True)
