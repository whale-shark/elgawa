"""Embedded MQTT 3.1.1 client (stdlib asyncio only) for the HA bridge."""
from __future__ import annotations

from .client import MqttClient, MqttError

__all__ = ["MqttClient", "MqttError"]
