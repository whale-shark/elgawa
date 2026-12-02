"""Standalone simulator entry: python -m elgawa.sim --port 3610 [--bind 0.0.0.0]"""
from __future__ import annotations

import argparse
import asyncio

from .simulator import Simulator


async def _run(port: int, bind: str) -> None:
    sim = Simulator(bind=bind, port=port).with_default_devices()
    await sim.start()
    print(f"ECHONET Lite v2 simulator on {bind}:{port} (EOJs: "
          + ", ".join(f"0x{d.upper()}" for d in sim.devices) + "; Ctrl-C to stop)")
    try:
        await asyncio.Event().wait()
    except KeyboardInterrupt:
        pass
    finally:
        await sim.stop()


def main() -> None:
    ap = argparse.ArgumentParser(description="ECHONET Lite v2 node simulator")
    ap.add_argument("--port", type=int, default=3610)
    ap.add_argument("--bind", default="127.0.0.1")
    args = ap.parse_args()
    try:
        asyncio.run(_run(args.port, args.bind))
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
