#!/usr/bin/env python3
"""vendor_watch.py -- change observation for vendor-range (EPC >= 0xF0) entities.

Lists every elgawa sensor/text whose unique_id
ends in an F-range EPC, then pulls its state history from HA's recorder and
reports how many real value transitions happened in the window. This is the
read-only evidence line for "does this vendor EPC hold live status or static
config data" -- it deliberately says NOTHING about meaning (no invented
labels; interpretation needs operator-supplied context).

Read-only: hits HA REST + WS only (token via .env like ha_check), never the
ECHONET side, so it cannot touch appliances.

Usage:
  python tools/vendor_watch.py [--start 2026-11-19T11:00:00+09:00] [--tail 4]
"""
import argparse
import json
import os
import re
import sys
import urllib.request
from datetime import datetime, timedelta, timezone
from urllib.parse import quote, urlencode

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "tools"))
from ha_check import HaWs, default_ha_url, load_token  # noqa: E402

DEFAULT_URL = default_ha_url()
JST = timezone(timedelta(hours=9))
UID_F = re.compile(r"^elgawa-.+_(f[0-9a-f])$")


def api(url: str, tok: str, path: str):
    req = urllib.request.Request(url + path,
                                 headers={"Authorization": f"Bearer {tok}"})
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(r.read().decode("utf-8"))


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--url", default=DEFAULT_URL)
    ap.add_argument("--start", default=None,
                    help="ISO window start (default: today 00:00 JST)")
    ap.add_argument("--tail", type=int, default=4,
                    help="max transitions to print per entity")
    a = ap.parse_args()
    tok = load_token()
    if not tok:
        print("no HA-API-KEY (env or .env)", file=sys.stderr)
        return 2
    start = (a.start or datetime.now(JST).strftime("%Y-%m-%dT00:00:00+09:00"))

    uid2eid, friendly = {}, {}
    ws = HaWs(a.url.replace("http", "ws", 1) + "/api/websocket", tok)
    try:
        for e in ws.command({"type": "config/entity_registry/list"}) or []:
            uid = e.get("unique_id") or ""
            m = UID_F.match(uid)
            if m:
                uid2eid[uid] = e["entity_id"]
    finally:
        ws.sock.close()

    print(f"vendor-range entities: {len(uid2eid)}  window start {start}")
    print(f"{'unique_id':36s} {'chg':>3s}  current (len) @last_changed")
    for uid in sorted(uid2eid):
        eid = uid2eid[uid]
        p = ("/api/history/period/"
             + quote(datetime.fromisoformat(start).astimezone(
                 timezone.utc).isoformat(), safe="")
             + "?" + urlencode([("filter_entity_id", eid)]))
        rows = []
        for lst in api(a.url, tok, p):
            rows.extend(lst)
        real = [s for s in rows if s["state"] not in ("unavailable",
                                                      "unknown")]
        trans = []
        prev = None
        for s in real:
            if prev is not None and s["state"] != prev[0]:
                trans.append((s["last_changed"], prev[0], s["state"]))
            prev = (s["state"], s["last_changed"])
        cur = api(a.url, tok, "/api/states/" + eid)
        state = cur.get("state", "?")
        lc = cur.get("last_changed")
        if lc:
            lc = datetime.fromisoformat(lc).astimezone(JST).strftime("%H:%M:%S")
        print(f"{uid:36s} {len(trans):3d}  {state[:30]} (len {len(state)})"
              f" @{lc}")
        for t in trans[-a.tail:]:
            tc = datetime.fromisoformat(t[0]).astimezone(JST).strftime("%H:%M:%S")
            print(f"    @{tc} {t[1][:26]} -> {t[2][:26]}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
