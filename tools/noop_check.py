#!/usr/bin/env python3
"""noop_check.py -- no-op write-path verification (Phase B, 2026-11-19).

Republishes each settable entity's CURRENT HA state back to the bridge's
set topic ("write the current value back" = the safe primitive: the
appliance cannot change either way, but the full SetC -> SetCRes ->
read-back -> audit path runs against the real device). Raw-write sensors
(values too long for an HA text entity) take the
exact current hex from the registry instead.

Read-only until --send: without it this prints exactly what WOULD be sent.

Usage:
  python tools/noop_check.py            # dry run
  python tools/noop_check.py --send [--only 192.0.2.10]

SetCRes/audit results land in the bridge log and the registry audit
table; this script prints the audit tail after sending (drain included:
per-device SetC gap from [echonet] set_min_gap_s).
"""
import argparse
import asyncio
import json
import sqlite3
import sys
import time
import urllib.request
from datetime import datetime, timedelta, timezone
from urllib.parse import quote, urlencode

import os

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT + "/src")
sys.path.insert(0, ROOT + "/tools")
from elgawa.config import load_config  # noqa: E402
from elgawa.model.device import Eoj  # noqa: E402
from elgawa.mqtt.client import MqttClient  # noqa: E402
from elgawa.spec.mra import load as load_mra  # noqa: E402
from ha_check import HaWs, default_ha_url, load_token  # noqa: E402

JST = timezone(timedelta(hours=9))


def api(url: str, tok: str, path: str):
    req = urllib.request.Request(url + path,
                                 headers={"Authorization": f"Bearer {tok}"})
    return json.loads(urllib.request.urlopen(req, timeout=30).read())


def topic_for(uid: str, base: str) -> str:
    # uid = elgawa-<ip with underscores>_<eojhex6>_<epchex2>
    body = uid[len("elgawa-"):]
    ip, eoj_hex, epc_hex = body.rsplit("_", 2)
    return f"{base}/{ip.replace('_', '.')}/{eoj_hex}/{epc_hex}/set"


async def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--send", action="store_true",
                    help="actually publish (default: dry run)")
    ap.add_argument("--only", default=None, help="restrict to one IP")
    ap.add_argument("--url", default=None)
    a = ap.parse_args()

    cfg = load_config(ROOT + "/config/config.toml")
    url = (a.url or default_ha_url(ROOT + "/config/config.toml")).rstrip("/")
    a.url = url
    base = cfg.mqtt.base_topic
    gap = cfg.echonet.set_min_gap_s
    pol = cfg.write_policy
    mra = load_mra()
    tok = load_token()
    if not tok:
        print("no HA-API-KEY (env or .env)", file=sys.stderr)
        return 2

    # 1) every settable-kind HA entity of ours
    domains = ("switch", "select", "number", "text")
    uid2eid = {}
    ws = HaWs(a.url.replace("http", "ws", 1) + "/api/websocket", tok)
    for e in ws.command({"type": "config/entity_registry/list"}) or []:
        u = e.get("unique_id") or ""
        eid = str(e.get("entity_id") or "")
        if u.startswith("elgawa-") and eid.split(".", 1)[0] in domains:
            uid2eid[u] = eid
    ws.sock.close()
    if a.only:
        needle = "elgawa-" + a.only.replace(".", "_") + "_"
        uid2eid = {u: e for u, e in uid2eid.items() if u.startswith(needle)}

    items = []
    for uid, eid in sorted(uid2eid.items()):
        ip = uid[len("elgawa-"):].rsplit("_", 2)[0].replace("_", ".")
        if a.only and ip != a.only:
            continue
        st = api(a.url, tok, "/api/states/" + eid)
        s = st.get("state")
        if s in (None, "unavailable", "unknown"):
            print(f"SKIP {uid}: HA state {s!r} (skip; entity not current)")
            continue
        items.append((uid, topic_for(uid, base), s, "entity"))

    # 2) raw_write sensors: policy-allowed AND in the device's own Set map
    #    AND no settable HA entity was found for that uid (long values)
    con = sqlite3.connect(ROOT + "/var/registry.sqlite3")
    for ip, eoj_hex, maps, vals in con.execute(
            'SELECT ip, eoj, maps, "values" FROM devices'):
        if a.only and ip != a.only:
            continue
        eoj = Eoj(int(eoj_hex[0:2], 16), int(eoj_hex[2:4], 16),
                  int(eoj_hex[4:6], 16))
        smap = set((json.loads(maps or "{}")).get("set") or [])
        v = json.loads(vals or "{}")
        for epc_hex in sorted(smap):
            epc = int(epc_hex, 16)
            uid = f"elgawa-{ip.replace('.', '_')}_{eoj_hex}_{epc_hex}"
            if uid in uid2eid or not pol.allowed(eoj.group, eoj.klass, epc):
                continue
            hv = v.get(epc_hex)
            if not hv or len(hv) // 2 < 50:
                # no entity and NOT long -> not a raw_write surface
                # (short map-only EPCs like 0x81/0x93 have no path here)
                continue
            items.append((uid, f"{base}/{ip}/{eoj_hex}/{epc_hex}/set",
                          "0x" + hv, "raw"))
    con.close()

    if not items:
        print("nothing settable matched")
        return 0
    for uid, topic, payload, kind in items:
        p = payload if len(payload) < 40 else payload[:37] + "..."
        print(f"{'SEND' if a.send else 'DRY '} {kind:6s} {topic} = {p}")
    if not a.send:
        print(f"({len(items)} would be sent; add --send to run)")
        return 0

    t0 = time.time()
    c = MqttClient(cfg.mqtt.host, cfg.mqtt.port, client_id="elgawa-noop-check",
                   username=cfg.mqtt.username, password=cfg.mqtt.password)
    await c.connect()
    for _uid, topic, payload, _kind in items:
        await c.publish(topic, payload, qos=1)
        await asyncio.sleep(0.2)
    # drain: worst case per device = n_pending * gap; add slack
    per_dev = {}
    for _uid, topic, _p, _k in items:
        per_dev[topic.split("/")[1]] = per_dev.get(topic.split("/")[1], 0) + 1
    drain = max(per_dev.values()) * max(gap, 1.0) + 8
    print(f"sent {len(items)} -- waiting {drain:.0f}s for gated drain")
    await asyncio.sleep(drain)
    await c.disconnect()

    con = sqlite3.connect(ROOT + "/var/registry.sqlite3")
    rows = list(reversed(con.execute(
        "SELECT ts, ip, eoj, epc, value_hex, result FROM audit "
        "ORDER BY rowid DESC LIMIT ?", (len(items) + 6,)).fetchall()))
    print("audit tail:")
    for ts, ip, eoj_hex, epc_dec, vh, res in rows:
        t = datetime.fromtimestamp(float(ts), JST).strftime("%H:%M:%S")
        if float(ts) < t0 - 1:
            continue
        d = (vh or "")
        d = d if len(d) < 24 else d[:21] + "..."
        print(f"  {t} {ip} {eoj_hex} epc={int(epc_dec):#04x} {d} -> {res}")
    con.close()
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
