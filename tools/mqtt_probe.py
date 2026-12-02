#!/usr/bin/env python
"""Subscribe to the production broker and print what the bridge published.

Usage:
  PYTHONPATH=src python3 tools/mqtt_probe.py --host 192.0.2.10 \
      --filter "homeassistant/#" --filter "elgawa/#" --duration 15
Prints retained discovery configs, availability and state payloads received.
"""
from __future__ import annotations

import argparse
import asyncio
import os
import sys

from elgawa.mqtt import MqttClient


def _default_broker() -> tuple[str, int]:
    cfg_path = os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
        "config", "config.toml",
    )
    if os.path.exists(cfg_path):
        try:
            from elgawa.config import load_config
            cfg = load_config(cfg_path)
            return cfg.mqtt.host, cfg.mqtt.port
        except Exception:
            pass
    return "127.0.0.1", 1883


async def main() -> int:
    def_host, def_port = _default_broker()
    ap = argparse.ArgumentParser()
    ap.add_argument("--host", default=def_host)
    ap.add_argument("--port", type=int, default=def_port)
    ap.add_argument("--filter", dest="filters", action="append", default=[])
    ap.add_argument("--duration", type=float, default=10.0)
    ap.add_argument("--publish", dest="publishes", action="append", default=[],
                    metavar="TOPIC=PAYLOAD", help="publish after subscribing (repeatable)")
    args = ap.parse_args()

    got = 0

    def on_msg(topic: str, payload: bytes, retain: bool) -> None:
        nonlocal got
        got += 1
        text = payload.decode("utf-8", "replace")
        if len(text) > 2000:
            text = text[:1997] + "..."
        print(f"[{'R' if retain else ' '}] {topic}\n      {text}")

    c = MqttClient(args.host, args.port, client_id="elgawa-probe")
    c.set_message_handler(on_msg)
    await c.connect()
    await c.subscribe([(f, 0) for f in (args.filters or ["#"])])
    for spec in args.publishes:
        topic, _, payload = spec.partition("=")
        await c.publish(topic, payload, qos=1)
        print(f"published {topic} = {payload!r}", file=sys.stderr)
    await asyncio.sleep(args.duration)
    await c.disconnect()
    print(f"({got} messages)", file=sys.stderr)
    return 0 if got else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
