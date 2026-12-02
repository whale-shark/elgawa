#!/usr/bin/env python3
"""Vendor EPC block analyzer: byte-level behaviour from HA history.

The bridge exposes vendor-defined EPCs (not defined in MRA) as raw hex
entities. This tool reads their change history from the HA recorder and
classifies every byte offset by behaviour -- constant, monotonic, or
varying -- which is all a log can actually prove. Meaning (unit,
semantics) is deliberately NOT guessed here: that needs a correlation
experiment (user-operated, consented) or vendor documentation.

GET-only against HA; no writes anywhere.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "tools"))
from ha_check import default_ha_url  # noqa: E402

DEFAULT_URL = default_ha_url()


def load_env() -> dict[str, str]:
    env: dict[str, str] = {}
    if os.path.exists(".env"):
        for line in open(".env", encoding="utf-8"):
            if "=" in line:
                k, v = line.split("=", 1)
                env[k.strip()] = v.strip()
    return env


def api(url: str, tok: str, path: str):
    req = urllib.request.Request(
        url + "/api" + path, headers={"Authorization": "Bearer " + tok})
    return json.load(urllib.request.urlopen(req, timeout=30))


def find_raw_entities(url: str, tok: str, ip: str) -> list[tuple[str, str]]:
    """(epc, entity_id) for this device's raw EPC entities.

    Raw entity friendly_names end with "EPC 0x<epc>" and carry the ip in
    parentheses -- the same naming the bridge's discovery payloads use.
    """
    needle = f"({ip}) EPC 0x"
    out: list[tuple[str, str]] = []
    for s in api(url, tok, "/states"):
        fn = s["attributes"].get("friendly_name", "")
        if needle in fn:
            out.append((fn.split(needle, 1)[1].strip(), s["entity_id"]))
    return sorted(out)


def classify(vals: list[bytes]) -> list[tuple[int, str]]:
    n = len(vals[0])
    rows: list[tuple[int, str]] = []
    for i in range(n):
        col = [v[i] for v in vals]
        uniq = sorted(set(col))
        if len(uniq) == 1:
            kind = f"const {uniq[0]:02x}"
        elif all(col[j] <= col[j + 1] for j in range(len(col) - 1)):
            kind = f"monotonic+ {col[0]:02x} -> {col[-1]:02x}"
        elif all(col[j] >= col[j + 1] for j in range(len(col) - 1)):
            kind = f"monotonic- {col[0]:02x} -> {col[-1]:02x}"
        else:
            kind = (f"varies [{uniq[0]:02x}..{uniq[-1]:02x}] "
                    f"n={len(uniq)}")
        rows.append((i, kind))
    return rows


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--ip", required=True, help="device ip as in friendly_name")
    ap.add_argument("--epc", nargs="*", default=None,
                    help="restrict to these epc hexes (default: all raw)")
    ap.add_argument("--days", type=float, default=1.0,
                    help="history window (default 1 day)")
    ap.add_argument("--url", default=DEFAULT_URL)
    args = ap.parse_args()

    env = load_env()
    tok = env.get("HA-API-KEY") or os.environ.get("HA-API-KEY")
    if not tok:
        sys.exit("HA-API-KEY not found (.env or environment)")

    ents = find_raw_entities(args.url, tok, args.ip)
    if args.epc:
        want = {x.lower().removeprefix("0x") for x in args.epc}
        ents = [e for e in ents if e[0].lower() in want]
    if not ents:
        sys.exit(f"no raw EPC entities found for {args.ip}")

    now = datetime.now(timezone.utc)
    start = now - timedelta(days=args.days)
    for epc, eid in ents:
        q = urllib.parse.urlencode(
            {"filter_entity_id": eid, "end_time": now.isoformat()})
        hist = api(args.url, tok, f"/history/period/{start.isoformat()}?{q}")
        vals: list[bytes] = []
        prev = None
        for r in (hist[0] if hist else []):
            s = r.get("state") or ""
            if s.startswith("0x") and s != prev:
                vals.append(bytes.fromhex(s[2:]))
                prev = s
        if not vals:
            print(f"== {epc}: no hex samples in window")
            continue
        lens = {len(v) for v in vals}
        if len(lens) > 1:
            # length drift = device firmware/format change; keep the newest
            print(f"== {epc}: NOTE length drift {sorted(lens)}")
            vals = [v for v in vals if len(v) == max(lens)]
        print(f"== {epc}: {len(vals)} samples, {len(vals[0])} bytes")
        for i, kind in classify(vals):
            print(f"  byte{i:02d}: {kind}")
    print("\nNote: behaviour only -- units/meaning require a correlation")
    print("experiment (user-operated, consented) or vendor documentation.")


if __name__ == "__main__":
    main()
