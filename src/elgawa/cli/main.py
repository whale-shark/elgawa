"""CLI entry point: scan / watch / get / set / serve / audit / addon-config.

Produces for every node on the LAN { EOJ list, property maps, current values }
as JSON, and records raw frames so version/reachability facts can be verified
against real devices.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
import time
from datetime import datetime

from .. import __version__
from ..core.esv import Esv, esv_name
from ..core.message import (
    Eoj,
    Message,
    NODE_EOJ,
    Property,
)
from ..model.device import DeviceInfo, NodeReport
from ..net.discovery import Client
from ..net.endpoint import DEFAULT_PORT, MULTICAST_GROUP_V4, Endpoint
from ..spec.edt import edt_describe
from ..spec.mra import load as load_mra
from ..spec.names import class_group_name, class_name, epc_name


def parse_target(s: str, default_port: int) -> tuple[str, int]:
    if ":" in s:
        ip, port = s.rsplit(":", 1)
        return ip, int(port)
    return s, default_port


def parse_epcs(s: str) -> list[int]:
    out = []
    for tok in s.replace(",", " ").split():
        t = tok.lower().removeprefix("0x")
        try:
            v = int(t, 16)
        except ValueError as e:
            raise SystemExit(
                f"invalid EPC token {tok!r}: EPCs are hex (0x80 ..). "
                "Note: in PowerShell, quote comma lists like \"0x80,0x90\" "
                "(unquoted 0x.. lists get rewritten to decimals)."
            ) from e
        if not 0 <= v <= 0xFF:
            raise SystemExit(
                f"EPC {tok!r} parsed as {v} (>255). If your shell rewrote "
                "0x80,0x82 into 128,130, quote the argument."
            )
        out.append(v)
    return out


def parse_value(s: str) -> bytes:
    low = s.strip().lower()
    if low == "on":
        return b"\x41"   # NOTE: class-dependent; convenience only
    if low == "off":
        return b"\x42"
    if low.startswith("0x"):
        h = low[2:]
        if len(h) % 2:
            h = "0" + h
        return bytes.fromhex(h)
    if low.isdigit():
        v = int(low)
        if not 0 <= v <= 255:
            raise ValueError("int value must be 0..255 (use 0x... for multi-byte)")
        return bytes([v])
    if low and len(low) % 2 == 0 and all(c in "0123456789abcdef" for c in low):
        return bytes.fromhex(low)
    raise ValueError(f"cannot parse value: {s!r}")


def fmt_prop_line(p: Property, eoj: Eoj | None = None) -> str:
    mra = load_mra()
    name = (mra.prop_name(eoj, p.epc) if (mra and eoj) else None) or epc_name(p.epc)
    label = mra.describe(eoj, p.epc, p.edt) if (mra and eoj) else None
    d = edt_describe(p.epc, p.edt)
    extra = ""
    if "int" in d:
        extra = f" ({d['int']})"
    elif "int_be" in d:
        extra = f" ({d['int_be']})"
    if "blocks" in d:
        extra = " " + " | ".join(",".join(b) for b in d["blocks"])
    if "eojs" in d:
        extra = " " + ",".join(d["eojs"])
    if label:
        extra += f" -> {label}"
    return f"0x{p.epc:02x} {name} = [{d['hex']}]{extra}"


def fmt_msg(msg: Message, addr: tuple[str, int]) -> str:
    props = " ; ".join(fmt_prop_line(p) for p in msg.props)
    return (f"{addr[0]}:{addr[1]} {esv_name(msg.esv)} tid={msg.tid} "
            f"seoj=0x{msg.seoj.hex().upper()} deoj=0x{msg.deoj.hex().upper()} props: {props}")


def print_device_human(dev: DeviceInfo) -> None:
    mra = load_mra()
    cls = (mra.class_name(dev.eoj) if mra else None) or class_name(
        dev.eoj.group, dev.eoj.klass
    )
    maps = " ".join(f"{k}:[{','.join(f'0x{e:02x}' for e in v)}]" for k, v in dev.maps.items())
    print(f"  0x{dev.eoj.hex().upper()}  {class_group_name(dev.eoj.group)} / {cls}  {maps}")
    if dev.transport == "multicast":
        print("    transport: multicast (node ignores unicast frames)")
    if dev.probe_note:
        print(f"    note: {dev.probe_note}")
    for epc, val in sorted(dev.values.items()):
        print("    " + fmt_prop_line(Property(epc, val), eoj=dev.eoj))
    for epc, note in sorted(dev.errors.items()):
        print(f"    0x{epc:02x} !! {note}")


async def start_endpoint(args: argparse.Namespace) -> Endpoint:
    ep = Endpoint()
    await ep.start(
        port=args.port,
        bind=args.bind,
        join_multicast=not args.no_multicast,
        iface_ips=tuple(args.if_ or ()),
    )
    return ep


async def cmd_scan(args: argparse.Namespace) -> int:
    ep = await start_endpoint(args)
    client = Client(ep, response_timeout=args.timeout, min_send_gap=args.gap)
    targets = [parse_target(t, args.dest_port) for t in (args.target or [])]
    multicast = None if args.no_multicast else (MULTICAST_GROUP_V4, args.dest_port)
    print(f"scan: rounds={args.rounds} targets={targets or '[]'} "
          f"multicast={multicast} local={ep.local_addr}", file=sys.stderr)
    mra = load_mra()
    if mra:
        print(f"spec: MRA dataVersion={mra.meta.get('dataVersion', '?')} "
              f"({mra.meta.get('date', '?')}) — names/enum labels/spec-probe active",
              file=sys.stderr)
    else:
        print("spec: MRA dataset absent (run tools/fetch_mra.py) — seed names only, "
              "no probe for map-less nodes", file=sys.stderr)
    nodes = await client.scan(targets, rounds=args.rounds, round_gap=args.round_gap,
                              settle=args.settle, multicast=multicast)
    reports: list[NodeReport] = []
    for entry in sorted(nodes.values(), key=lambda n: n.ip):
        addr = (entry.ip, entry.port)
        nr = NodeReport(ip=entry.ip, port=entry.port, eojs=list(entry.eojs.values()))
        if not args.no_interview:
            for eoj in entry.eojs.values():
                if eoj.klass == NODE_EOJ.klass:
                    continue  # node profile itself: skip value interview
                if eoj.group == 0x05 and eoj.klass == 0xFF:
                    continue  # controller (client) object: not a controllable device
                nr.devices.append(await client.interview(addr, eoj))
        reports.append(nr)
    if args.json:
        print(json.dumps({"nodes": [r.to_json() for r in reports]}, ensure_ascii=False, indent=2))
    else:
        for r in reports:
            print(f"node {r.ip}:{r.port}  eojs={', '.join(str(e) for e in r.eojs)}")
            for d in r.devices:
                print_device_human(d)
    if args.out:
        import os
        os.makedirs(os.path.dirname(args.out) or ".", exist_ok=True)
        with open(args.out, "w", encoding="utf-8") as f:
            json.dump({"ts": datetime.now().isoformat(timespec="seconds"),
                       "nodes": [r.to_json() for r in reports]}, f, ensure_ascii=False, indent=2)
        print(f"wrote {args.out}", file=sys.stderr)
    if ep.raw_frames:
        print(f"note: {ep.raw_frames} non-v2 frames seen (legacy HEMS or noise) — "
              "run watch to inspect", file=sys.stderr)
    await ep.aclose()
    return 0 if reports else 1


async def cmd_watch(args: argparse.Namespace) -> int:
    ep = await start_endpoint(args)

    ep.add_message_handler(lambda m, a: print(f"[{datetime.now():%H:%M:%S}] {fmt_msg(m, a)}"))
    ep.add_raw_handler(lambda d, a: print(f"[{datetime.now():%H:%M:%S}] RAW from {a[0]}:{a[1]}: {d.hex()}"))
    print(f"watching UDP/{args.port} (local {ep.local_addr}); Ctrl-C or --duration to stop", file=sys.stderr)
    try:
        if args.duration > 0:
            await asyncio.sleep(args.duration)
        else:
            await asyncio.Event().wait()
    except asyncio.CancelledError:
        pass
    except KeyboardInterrupt:
        pass
    finally:
        await ep.aclose()
    return 0


async def cmd_get(args: argparse.Namespace) -> int:
    ep = await start_endpoint(args)
    client = Client(ep, response_timeout=args.timeout, min_send_gap=args.gap)
    addr = parse_target(args.target, args.dest_port)
    eoj = Eoj.from_hex(args.eoj)
    res = await client.get(addr, eoj, parse_epcs(args.epc))
    await ep.aclose()
    if res is None:
        print("no response", file=sys.stderr)
        return 1
    msg, _ = res
    print(fmt_msg(msg, addr))
    return 0 if msg.esv == Esv.GET_RES else 2


async def cmd_set(args: argparse.Namespace) -> int:
    ep = await start_endpoint(args)
    client = Client(ep, response_timeout=args.timeout, min_send_gap=args.gap)
    addr = parse_target(args.target, args.dest_port)
    eoj = Eoj.from_hex(args.eoj)
    value = parse_value(args.value)
    res = await client.set_c(addr, eoj, int(args.epc.lower().removeprefix("0x"), 16), value)
    await ep.aclose()
    if res is None:
        print("no response", file=sys.stderr)
        return 1
    msg, _ = res
    print(fmt_msg(msg, addr))
    return 0 if msg.esv == Esv.SET_C_RES else 2


async def cmd_serve(args: argparse.Namespace) -> int:
    from ..app.bridge import BridgeApp
    from ..config import ConfigError, load_config
    try:
        cfg = load_config(args.config)
    except ConfigError as exc:
        print(f"config error: {exc}", file=sys.stderr)
        return 2
    app = BridgeApp(cfg)
    # console logging FIRST: the web RingSink attaches to the root logger
    # below, and basicConfig-style setup is a no-op once any handler exists
    # (this regression hid every serve log on 2026-11-25)
    from ..app.bridge import ensure_console_logging
    ensure_console_logging(cfg.logging.level)
    # built-in elgawa web console ([web] enabled = true only)
    web = None
    if cfg.web.enabled:
        from ..web import start_web
        try:
            web = start_web(app, cfg)
        except OSError as exc:
            print(f"web console could not bind {cfg.web.host}:{cfg.web.port}: {exc}",
                  file=sys.stderr)
            return 1
    loop = asyncio.get_running_loop()
    for sig in (getattr(__import__("signal"), "SIGINT", None),
                getattr(__import__("signal"), "SIGTERM", None)):
        if sig is not None:
            try:
                loop.add_signal_handler(sig, app.stop)
            except (NotImplementedError, RuntimeError):
                pass  # Windows: KeyboardInterrupt below
    try:
        await app.run(duration=args.oneshot or None)
    except KeyboardInterrupt:
        app.stop()
    finally:
        if web is not None:
            web.shutdown()
    return 0


async def cmd_audit(args: argparse.Namespace) -> int:
    from ..config import load_config
    from ..store import Registry
    cfg = load_config(args.config)
    reg = Registry(args.db or cfg.storage.db_path)
    rows = reg.recent_audit(limit=args.limit)
    reg.close()
    for r in reversed(rows):
        ts = datetime.fromtimestamp(r["ts"]).strftime("%Y-%m-%d %H:%M:%S")
        print(f"{ts}  {r['source']:<8} {r['ip']} {r['eoj']} "
              f"epc=0x{r['epc']:02x} {r['value_hex']:<6} -> {r['result']}")
    if not rows:
        print("(no audit entries)", file=sys.stderr)
    return 0


def add_endpoint_opts(sp: argparse.ArgumentParser) -> None:
    sp.add_argument("--port", type=int, default=DEFAULT_PORT, help="local bind port (default 3610)")
    sp.add_argument("--bind", default="0.0.0.0")
    sp.add_argument("--dest-port", type=int, default=DEFAULT_PORT, help="device port (default 3610)")
    sp.add_argument("--no-multicast", action="store_true", help="disable multicast join/send")
    sp.add_argument("--if", dest="if_", action="append", metavar="IP",
                    help="multicast interface IPv4 (repeatable)")
    sp.add_argument("--timeout", type=float, default=2.0)
    sp.add_argument("--gap", type=float, default=0.30, help="min send gap seconds per target")


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="elgawa", description="ECHONET Lite v2 CLI and bridge")
    ap.add_argument("-V", "--version", action="version", version=f"%(prog)s {__version__}")
    sub = ap.add_subparsers(dest="cmd", required=True)

    sp = sub.add_parser("scan", help="discover nodes and (optionally) interview devices")
    add_endpoint_opts(sp)
    sp.add_argument("--target", action="append", metavar="IP[:PORT]",
                    help="explicit unicast target (repeatable)")
    sp.add_argument("--rounds", type=int, default=2)
    sp.add_argument("--round-gap", type=float, default=1.0)
    sp.add_argument("--settle", type=float, default=1.5)
    sp.add_argument("--no-interview", action="store_true")
    sp.add_argument("--json", action="store_true")
    sp.add_argument("--out", metavar="FILE", help="write JSON report to file")
    sp.set_defaults(func=cmd_scan)

    sp = sub.add_parser("watch", help="print all v2 frames (and raw non-v2 frames)")
    add_endpoint_opts(sp)
    sp.add_argument("--duration", type=float, default=0.0, help="stop after N seconds")
    sp.set_defaults(func=cmd_watch)

    sp = sub.add_parser("get", help="read EPC values from one device")
    add_endpoint_opts(sp)
    sp.add_argument("--target", required=True, metavar="IP[:PORT]")
    sp.add_argument("--eoj", required=True, metavar="X1X2X3", help="EOJ hex, e.g. 013001")
    sp.add_argument("--epc", required=True, help="comma-separated EPC hex list")
    sp.set_defaults(func=cmd_get)

    sp = sub.add_parser("set", help="write one EPC value (SetC)")
    add_endpoint_opts(sp)
    sp.add_argument("--target", required=True, metavar="IP[:PORT]")
    sp.add_argument("--eoj", required=True, metavar="X1X2X3")
    sp.add_argument("--epc", required=True, help="EPC hex, e.g. 80")
    sp.add_argument("--value", required=True, help="0x31 | 31 | on/off (class-dependent)")
    sp.set_defaults(func=cmd_set)

    sp = sub.add_parser("serve", help="run the resident ECHONET -> MQTT/HA bridge")
    sp.add_argument("--config", metavar="FILE", help="TOML config (see config/config.example.toml)")
    sp.add_argument("--oneshot", type=float, default=0.0,
                    help="stop after N seconds (integration testing)")
    sp.set_defaults(func=cmd_serve)

    sp = sub.add_parser("audit", help="show recent SetC audit entries from the registry")
    sp.add_argument("--config", metavar="FILE")
    sp.add_argument("--db", metavar="FILE", help="registry sqlite path (overrides config)")
    sp.add_argument("--limit", type=int, default=30)
    sp.set_defaults(func=cmd_audit)

    from .addon import cmd_addon_config
    sp = sub.add_parser("addon-config",
                        help="render HAOS add-on options.json (or standalone "
                             "config.toml via --config-in) into a runtime "
                             "config.toml")
    sp.add_argument("--options", metavar="FILE", default="/data/options.json")
    sp.add_argument("--config-in", metavar="FILE", default="",
                    help="read standalone TOML config directly instead of options.json")
    sp.add_argument("--out", metavar="FILE", default="",
                    help="write to this path (default: stdout)")
    sp.set_defaults(func=cmd_addon_config)
    return ap


def main(argv: list[str] | None = None) -> None:
    args = build_parser().parse_args(argv)
    try:
        rc = asyncio.run(args.func(args))
    except KeyboardInterrupt:
        rc = 130
    sys.exit(rc)
