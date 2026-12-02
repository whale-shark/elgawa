#!/usr/bin/env python
"""List registry devices: ip, EOJ, MRA class name, transport, and rows of
notable EPC values (names containing 積算/電力/温度) with render.

Usage (pwsh):
  $env:PYTHONPATH="src"; python tools/devices.py [--config config/config.toml]

Semantics note: devices.last_seen is refreshed by Registry.upsert_device,
which the bridge calls only when at least one EPC value *changed* (or at
first adoption). So an old last_seen = that device has been reporting
byte-identical data since then (no bridge bug involved).
"""
from __future__ import annotations

import argparse
import datetime
import json
import sqlite3

from elgawa.config import load_config as load_cfg
from elgawa.core.message import Eoj
from elgawa.mapping.entities import render_value
from elgawa.spec.mra import load as load_mra

KEYWORDS = ("積算", "電力", "電流", "電圧", "温度", "量")


def ts(t: float | None) -> str:
    return datetime.datetime.fromtimestamp(t).strftime("%m-%d %H:%M:%S") if t else "-"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", default="config/config.toml")
    ap.add_argument("--all", action="store_true", help="print every EPC, not just notable ones")
    args = ap.parse_args()
    cfg = load_cfg(args.config)
    mra = load_mra()
    con = sqlite3.connect(cfg.storage.db_path)
    rows = con.execute(
        'select ip, eoj, transport, "values", first_seen, last_seen '
        "from devices order by ip, eoj").fetchall()
    print(f"{len(rows)} devices (last_seen = moment any value last changed)")
    print("\n-- nodes (last_seen = last scan cycle that heard from the node) --")
    try:
        for ip, port, seen in con.execute(
                "select ip, port, last_seen from nodes order by ip"):
            print(f"   {ip}:{port} last_seen={ts(seen)}")
    except sqlite3.OperationalError as exc:
        print("   (nodes table:", exc, ")")
    for ip, eoj_hex, transport, values_json, first_seen, last_seen in rows:
        eoj = Eoj(int(eoj_hex[0:2], 16), int(eoj_hex[2:4], 16), int(eoj_hex[4:6], 16))
        cls = (mra.class_name(eoj) if mra else None) or "?"
        print(f"\n== {ip} 0x{eoj_hex} [{cls}] transport={transport} "
              f"adopted={ts(first_seen)} last-change={ts(last_seen)}")
        vals = {int(k, 16): bytes.fromhex(v) for k, v in json.loads(values_json or "{}").items()}
        for epc in sorted(vals):
            pname = mra.prop_name(eoj, epc) if mra else None
            notable = any(w in (pname or "") for w in KEYWORDS)
            if not (args.all or notable):
                continue
            print(f"   0x{epc:02x} {(pname or ''):<28} = {render_value(mra, eoj, epc, vals[epc])!r}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
