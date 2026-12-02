"""Async UDP endpoint for ECHONET Lite v2 (IPv4; IPv6 arrives with the spec study).

Production usage binds UDP/3610 (the v2 LAN port) on 0.0.0.0, joins the
discovery multicast group 224.0.23.0 and keeps the socket open so that
device-originated frames (search announcements, Inf notifications,
device-originated requests) are observed continuously (design §5.1).
"""
from __future__ import annotations

import asyncio
import socket
import struct
from typing import Callable

from ..core.message import Message, ProtocolError

MessageHandler = Callable[[Message, tuple[str, int]], None]
RawHandler = Callable[[bytes, tuple[str, int]], None]

DEFAULT_PORT = 3610
MULTICAST_GROUP_V4 = "224.0.23.0"


class Endpoint:
    def __init__(self) -> None:
        self._msg_handlers: list[MessageHandler] = []
        self._raw_handlers: list[RawHandler] = []
        self._transport: asyncio.DatagramTransport | None = None
        self._sock: socket.socket | None = None
        self._tid = 0
        #: count of frames that were not decodable as v2 (e.g. legacy HEMS frames)
        self.raw_frames = 0

    # -- handlers -------------------------------------------------------
    def add_message_handler(self, handler: MessageHandler) -> None:
        self._msg_handlers.append(handler)

    def add_raw_handler(self, handler: RawHandler) -> None:
        self._raw_handlers.append(handler)

    # -- lifecycle ------------------------------------------------------
    async def start(
        self,
        port: int = DEFAULT_PORT,
        bind: str = "0.0.0.0",
        join_multicast: bool = True,
        multicast_group: str = MULTICAST_GROUP_V4,
        iface_ips: tuple[str, ...] = (),
        multicast_ttl: int = 5,
    ) -> None:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        except OSError:
            pass
        if multicast_ttl:
            try:
                sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, multicast_ttl)
            except OSError:
                pass
        sock.bind((bind, port))
        if join_multicast:
            for iface in (iface_ips or ("0.0.0.0",)):
                try:
                    sock.setsockopt(
                        socket.IPPROTO_IP,
                        socket.IP_ADD_MEMBERSHIP,
                        struct.pack(
                            "4s4s",
                            socket.inet_aton(multicast_group),
                            socket.inet_aton(iface),
                        ),
                    )
                except OSError:
                    # interface may not support multicast; keep trying others
                    continue
        self._sock = sock

        endpoint = self

        class _Proto(asyncio.DatagramProtocol):
            def datagram_received(self, data: bytes, addr: tuple[str, int]) -> None:
                try:
                    msg = Message.decode(data)
                except ProtocolError:
                    endpoint.raw_frames += 1
                    for h in list(endpoint._raw_handlers):
                        h(data, addr)
                    return
                for h in list(endpoint._msg_handlers):
                    h(msg, addr)

        self._transport, _ = await asyncio.get_running_loop().create_datagram_endpoint(
            lambda: _Proto(), sock=sock
        )

    async def aclose(self) -> None:
        if self._transport is not None:
            self._transport.close()
            self._transport = None
        self._sock = None

    # -- helpers --------------------------------------------------------
    @property
    def local_addr(self) -> tuple[str, int] | None:
        return self._sock.getsockname() if self._sock else None

    def next_tid(self) -> int:
        self._tid = (self._tid % 0xFFFF) + 1
        return self._tid

    def send(self, data: bytes, addr: tuple[str, int]) -> None:
        if self._transport is None:
            raise RuntimeError("endpoint not started")
        self._transport.sendto(data, addr)
