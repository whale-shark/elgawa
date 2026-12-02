"""Read-only Home Assistant verification for elgawa (generic, dynamic).

GET (REST) + WebSocket command frames only; the WebSocket API is the ONLY
supported way to read recorder statistics (the legacy /api/recorder/* REST
endpoints no longer exist). The HA long-lived token comes from env
HA-API-KEY (or .env) and is NEVER printed anywhere.

All expectations are derived dynamically from config/config.toml,
var/registry.sqlite3, and data/mra/ -- zero site-specific values are
hardcoded here.

Usage (project root):
    PYTHONPATH=src python3 tools/ha_check.py [--url http://<ha-host>:8123]
Exit 0 = all checks passed.
"""
from __future__ import annotations

import argparse
import base64
import json
import os
import re
import socket
import sqlite3
import struct
import sys
import urllib.error
import urllib.request
from decimal import Decimal
from pathlib import Path
from urllib.parse import urlparse

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))


def _read_dotenv() -> dict[str, str]:
    out: dict[str, str] = {}
    env_path = ROOT / ".env"
    if env_path.exists():
        with open(env_path, encoding="utf-8-sig") as fh:
            for line in fh:
                s = line.strip()
                if not s or s.startswith("#") or "=" not in s:
                    continue
                k, v = s.split("=", 1)
                out[k.strip()] = v.strip().strip('"').strip("'")
    return out


def default_ha_url(config_path: str | os.PathLike | None = None) -> str:
    """Resolve HA base URL: env HA_URL -> .env HA_URL -> config mqtt.host -> localhost."""
    url = os.environ.get("HA_URL", "").strip()
    if url:
        return url.rstrip("/")
    env = _read_dotenv()
    if env.get("HA_URL"):
        return env["HA_URL"].rstrip("/")
    cfg_p = Path(config_path) if config_path else ROOT / "config" / "config.toml"
    if cfg_p.exists():
        try:
            from elgawa.config import load_config
            host = load_config(str(cfg_p)).mqtt.host
            if host:
                return f"http://{host}:8123"
        except Exception:
            pass
    return "http://127.0.0.1:8123"


def load_token() -> str:
    tok = os.environ.get("HA-API-KEY", "").strip()
    if tok:
        return tok
    env = _read_dotenv()
    if env.get("HA-API-KEY"):
        return env["HA-API-KEY"]
    raise SystemExit("HA-API-KEY not in environment and not found in .env")


def get_json(url: str, tok: str, timeout: float = 10.0):
    req = urllib.request.Request(url, headers={
        "Authorization": f"Bearer {tok}",
        "Accept": "application/json",
    })
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


# ---- minimal stdlib WebSocket client (RFC6455 subset) ----------------------

class HaWs:
    """connect, token-auth, send command frames, collect result frames."""

    def __init__(self, url: str, tok: str, timeout: float = 15.0) -> None:
        p = urlparse(url)
        host, port = p.hostname, p.port or 80
        self.sock = socket.create_connection((host, port), timeout=timeout)
        key = base64.b64encode(os.urandom(16)).decode()
        req = (f"GET /api/websocket HTTP/1.1\r\nHost: {host}:{port}\r\n"
               "Upgrade: websocket\r\nConnection: Upgrade\r\n"
               f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n")
        self.sock.sendall(req.encode())
        buf = b""
        while b"\r\n\r\n" not in buf:
            chunk = self.sock.recv(4096)
            if not chunk:
                raise RuntimeError("ws handshake closed")
            buf += chunk
        head, self._rest = buf.split(b"\r\n\r\n", 1)
        status = head.split(b"\r\n", 1)[0].decode(errors="replace")
        if " 101 " not in status + " ":
            raise RuntimeError(f"ws handshake failed: {status}")
        self._msg_id = 0
        self._recv_json()                      # auth_required
        self._send_json({"type": "auth", "access_token": tok})
        reply = self._recv_json()
        if reply.get("type") != "auth_ok":
            raise RuntimeError(f"HA ws auth failed: {reply.get('type')}")

    def _send_json(self, obj: dict) -> None:
        data = json.dumps(obj).encode("utf-8")
        mask = os.urandom(4)
        n = len(data)
        if n < 126:
            hdr = struct.pack("!BB", 0x81, 0x80 | n)
        elif n < 65536:
            hdr = struct.pack("!BBH", 0x81, 0x80 | 126, n)
        else:
            hdr = struct.pack("!BBQ", 0x81, 0x80 | 127, n)
        self.sock.sendall(hdr + mask + bytes(b ^ mask[i % 4]
                                             for i, b in enumerate(data)))

    def _recv_exact(self, n: int) -> bytes:
        out = bytearray(self._rest[:n])
        self._rest = self._rest[n:]
        while len(out) < n:
            chunk = self.sock.recv(n - len(out))
            if not chunk:
                raise RuntimeError("ws connection closed")
            out += chunk
        return bytes(out)

    def _recv_json(self) -> dict:
        while True:
            b0, b1 = self._recv_exact(2)
            opcode, masked, ln = b0 & 0x0F, b1 & 0x80, b1 & 0x7F
            if ln == 126:
                ln = struct.unpack("!H", self._recv_exact(2))[0]
            elif ln == 127:
                ln = struct.unpack("!Q", self._recv_exact(8))[0]
            if masked:
                mask = self._recv_exact(4)
                payload = bytes(b ^ mask[i % 4] for i, b in enumerate(self._recv_exact(ln)))
            else:
                payload = self._recv_exact(ln)
            if opcode == 0x9:                # ping -> pong
                pong = struct.pack("!BB", 0x8A, 0x80 | len(payload))
                m = os.urandom(4)
                self.sock.sendall(pong + m + bytes(b ^ m[i % 4]
                                                   for i, b in enumerate(payload)))
                continue
            if opcode == 0x8:
                raise RuntimeError("ws closed by server")
            if opcode in (0x1, 0x2):
                return json.loads(payload.decode("utf-8"))

    def command(self, cmd: dict):
        self._msg_id += 1
        cmd = dict(cmd, id=self._msg_id)
        self._send_json(cmd)
        while True:
            reply = self._recv_json()
            if reply.get("id") == self._msg_id:
                if not reply.get("success", True):
                    raise RuntimeError(f"ws cmd {cmd['type']} failed: {reply.get('error')}")
                return reply.get("result")


def registry_expected(db_path: str, eoj_hex: str, mepc: int,
                      cepc: int | None = None,
                      ip: str | None = None) -> str | None:
    """Recompute the scaled display value from the bridge registry using MRA."""
    try:
        from elgawa.core.message import Eoj
        from elgawa.spec.mra import load as load_mra
    except ImportError:
        return None
    mra = load_mra()
    if mra is None:
        return None
    con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=5)
    if ip:
        row = con.execute('select "values" from devices where ip=? and eoj=?',
                          (ip, eoj_hex)).fetchone()
    else:
        row = con.execute('select "values" from devices where eoj=?',
                          (eoj_hex,)).fetchone()
    con.close()
    if not row:
        return None
    vals = {int(k, 16): bytes.fromhex(v)
            for k, v in json.loads(row[0] or "{}").items()}
    if mepc not in vals:
        return None
    if cepc is not None:
        if cepc not in vals:
            return None
        enum = (getattr(mra.prop(Eoj.from_hex(eoj_hex), cepc), "data", None)
                or {}).get("enum") or []
        nv = None
        cval = int.from_bytes(vals[cepc], "big")
        for ent in enum:
            try:
                if int(str(ent.get("edt")), 16) == cval:
                    nv = ent.get("numericValue")
                    break
            except (TypeError, ValueError):
                continue
        if nv is None:
            return None
        q = Decimal(int.from_bytes(vals[mepc], "big")) * Decimal(str(nv))
    else:
        num = mra.numeric(mra.prop(Eoj.from_hex(eoj_hex), mepc)) \
            if hasattr(mra, "numeric") else None
        if num is None:
            return None
        _unit, scale, signed = num
        raw = int.from_bytes(vals[mepc], "big", signed=signed)
        q = Decimal(raw) * (scale if scale is not None else Decimal(1))
    s = format(q, "f")
    if "." in s:
        s = s.rstrip("0").rstrip(".")
    return s or "0"


def _ident_strs(d: dict) -> list[str]:
    out: list[str] = []
    for i in d.get("identifiers") or []:
        if isinstance(i, (list, tuple)):
            out.extend(str(x) for x in i)
        else:
            out.append(str(i))
    return out


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--config", default=str(ROOT / "config" / "config.toml"))
    ap.add_argument("--url", default=None)
    ap.add_argument("--registry", default=str(ROOT / "var" / "registry.sqlite3"))
    args = ap.parse_args()

    url = (args.url or default_ha_url(args.config)).rstrip("/")
    tok = load_token()
    failures: list[str] = []

    def ok(name: str, cond: bool, detail: str = "") -> None:
        mark = "PASS" if cond else "FAIL"
        print(f"  [{mark}] {name}{': ' + detail if detail else ''}")
        if not cond:
            failures.append(name)

    cfg = None
    if os.path.exists(args.config):
        from elgawa.config import load_config
        cfg = load_config(args.config)

    rcon = sqlite3.connect(f"file:{args.registry}?mode=ro", uri=True, timeout=5)
    expected_devices = rcon.execute("SELECT COUNT(*) FROM devices").fetchone()[0]
    rcon.close()

    # 1) REST + WS liveness
    hello = get_json(f"{url}/api/", tok)
    ws = HaWs(url, tok)
    user = ws.command({"type": "auth/current_user"}) or {}
    print(f"HA rest /api/ keys={sorted(hello)}  "
          f"api-user={user.get('name')} is_admin={user.get('is_admin')}")

    states = get_json(f"{url}/api/states", tok)
    st_by_id = {s["entity_id"]: s for s in states}

    # 2) Device & entity registry checks
    print("-- device & entity registry --")
    devs = ws.command({"type": "config/device_registry/list"}) or []
    ents = ws.command({"type": "config/entity_registry/list"}) or []
    print(f"   (registry rows: devices={len(devs)} entities={len(ents)})")

    by_ident: dict[str, dict] = {}
    for d in devs:
        for ident in _ident_strs(d):
            if ident.startswith("elgawa"):
                by_ident[ident] = d

    bridge_dev = by_ident.get("elgawa-bridge")
    per_eoj = {k: v for k, v in by_ident.items()
               if k.startswith("elgawa:") and not k.startswith("elgawa:node:")}
    node_idents = {k: v for k, v in by_ident.items()
                   if k.startswith("elgawa:node:")}

    ok("bridge device (elgawa-bridge) present", bridge_dev is not None)
    if cfg and cfg.discovery.group_by_node:
        ok("node-grouped devices present", bool(node_idents),
           f"nodes={len(node_idents)}")
    else:
        ok("per-EOJ devices == registry device count",
           len(per_eoj) == expected_devices,
           f"HA={len(per_eoj)} registry={expected_devices}")
        ok("no stale merged node rows", not node_idents,
           str(len(node_idents)))

    if bridge_dev:
        target_devs = node_idents if (cfg and cfg.discovery.group_by_node) else per_eoj
        chained = [k for k, d in target_devs.items()
                   if d.get("via_device_id") == bridge_dev["id"]]
        ok("every device chained under bridge (via_device)",
           len(chained) == len(target_devs), f"{len(chained)}/{len(target_devs)}")

    # Dynamic config override verification (model / name prefix)
    if cfg and cfg.discovery.device_overrides and per_eoj:
        bad_model: dict[str, str] = {}
        bad_name: dict[str, str] = {}
        for ident, d in per_eoj.items():
            parts = ident.split(":")
            if len(parts) < 3:
                continue
            ip, eoj_hex = parts[1], parts[2]
            ov = dict(cfg.discovery.device_overrides.get(ip) or {})
            ov.update(cfg.discovery.device_overrides.get(f"{ip}|{eoj_hex}") or {})
            if ov.get("model") and d.get("model") != ov["model"]:
                bad_model[ident] = f"{d.get('model')}!={ov['model']}"
            if ov.get("name") and not str(d.get("name") or "").startswith(ov["name"] + " "):
                bad_name[ident] = str(d.get("name"))
        ok("configured model overrides reflected in HA", not bad_model,
           f"bad={bad_model}" if bad_model else "all matched")
        ok("configured name overrides reflected in HA", not bad_name,
           f"bad={bad_name}" if bad_name else "all matched")

    elgawa_ids = {d["id"] for d in by_ident.values()}
    mine = [e for e in ents
            if str(e.get("unique_id") or "").startswith("elgawa-")]
    attached = [e for e in mine if e.get("device_id") in elgawa_ids]
    by_dom: dict[str, int] = {}
    for e in mine:
        dom = str(e.get("entity_id") or "").split(".")[0]
        by_dom[dom] = by_dom.get(dom, 0) + 1
    print(f"our entities in HA: {len(mine)}  {by_dom}")
    ok("every elgawa entity attached to a device/bridge",
       len(attached) == len(mine), f"{len(attached)}/{len(mine)}")

    # 3) Cross-domain ghost check
    uid_dom: dict[str, str] = {}
    ghosts_x: list[str] = []
    for e in mine:
        uid = str(e.get("unique_id") or "")
        dom = str(e.get("entity_id") or "").split(".")[0]
        prev = uid_dom.get(uid)
        if prev is not None and prev != dom:
            ghosts_x.append(f"{uid}:{prev}+{dom}")
        uid_dom[uid] = dom
    ok("no cross-domain ghost configs", not ghosts_x,
       f"ghosts={ghosts_x[:6]} uids={len(uid_dom)}")

    # 4) Climate & fan card vocabulary checks
    climate_ents = [e for e in mine if str(e.get("unique_id") or "").endswith("_climate")]
    if climate_ents:
        valid_hvac = {"off", "auto", "cool", "heat", "dry", "fan_only", "unavailable"}
        bad_cl = []
        for e in climate_ents:
            s = st_by_id.get(e["entity_id"])
            if s is None or s["state"] not in valid_hvac:
                bad_cl.append(f"{e['unique_id']}:{s['state'] if s else 'none'}")
        ok(f"climate card states valid ({len(climate_ents)})", not bad_cl,
           f"bad={bad_cl}" if bad_cl else "all valid")

    fan_ents = [e for e in mine if str(e.get("unique_id") or "").endswith("_fan")]
    if fan_ents:
        bad_fn = []
        for e in fan_ents:
            s = st_by_id.get(e["entity_id"])
            if s is None or s["state"] not in ("on", "off", "unavailable"):
                bad_fn.append(f"{e['unique_id']}:{s['state'] if s else 'none'}")
        ok(f"fan card states valid ({len(fan_ents)})", not bad_fn,
           f"bad={bad_fn}" if bad_fn else "all valid")

    # 5) Energy / water / gas recorder statistics check
    print("-- energy/water/gas recorder statistics --")
    all_stats = ws.command({"type": "recorder/list_statistic_ids"}) or []
    stat_ids = {
        str(i.get("statistic_id") or i.get("stat_id") or "")
        for i in all_stats
    }
    energy_ents = [
        st_by_id[e["entity_id"]] for e in mine
        if e["entity_id"].startswith("sensor.")
        and e["entity_id"] in st_by_id
        and st_by_id[e["entity_id"]]["attributes"].get("device_class")
        in ("energy", "water", "gas")
        and st_by_id[e["entity_id"]]["attributes"].get("state_class")
    ]
    if energy_ents:
        missing_stats = [
            s["entity_id"] for s in energy_ents
            if s["entity_id"] not in stat_ids
        ]
        ok(f"energy/water/gas sensors have recorder statistic_ids ({len(energy_ents)})",
           not missing_stats, f"missing={missing_stats[:6]}")

    # 6) MRA update entity
    print("-- MRA update entity --")
    from elgawa.spec.mra import release_ver
    unpacked = ROOT / "data" / "mra" / "unpacked"
    local_vers = sorted(
        (tuple(release_ver(p.name)) for p in unpacked.iterdir()
         if release_ver(p.name) and (p / "devices").is_dir())
    ) if unpacked.is_dir() else []
    mra_ent = next((e for e in mine if e.get("unique_id") == "elgawa-bridge-mra"), None)
    if mra_ent is None:
        ok("MRA update entity present", False, "elgawa-bridge-mra missing")
    else:
        s = st_by_id.get(mra_ent["entity_id"]) or {}
        at = s.get("attributes") or {}
        iv = str(at.get("installed_version") or "<none>")
        lv = str(at.get("latest_version") or "<none>")
        exp = ".".join(map(str, local_vers[-1])) if local_vers else iv
        bad_mra = []
        if iv != exp:
            bad_mra.append(f"installed={iv}(!={exp})")
        if not re.fullmatch(r"\d+(\.\d+)+", lv):
            bad_mra.append(f"latest={lv}")
        if not str(at.get("release_summary") or "").strip():
            bad_mra.append("no release_summary")
        ok("MRA update entity: installed/latest/summary", not bad_mra,
           f"installed={iv} latest={lv}" if not bad_mra else f"bad={bad_mra}")

    # 7) Manual refresh & utility buttons
    print("-- utility buttons --")
    per_dev_btns = [e for e in mine if str(e.get("unique_id") or "").endswith("_refresh")]
    ok("per-device refresh buttons == registry device count",
       len(per_dev_btns) == expected_devices, f"count={len(per_dev_btns)}")
    util_uids = {"elgawa-bridge-refresh", "elgawa-bridge-rescan"}
    have_util = {str(e.get("unique_id") or "") for e in mine} & util_uids
    ok("bridge utility buttons == 2", len(have_util) == 2,
       f"found={sorted(have_util)}")

    ws.sock.close()
    print("\n" + ("ALL CHECKS PASSED" if not failures
                  else "FAILURES: " + ", ".join(failures)))
    return 0 if not failures else 1


if __name__ == "__main__":
    try:
        sys.exit(main())
    except urllib.error.HTTPError as exc:
        print(f"HTTP {exc.code} {exc.reason} (token not printed)", file=sys.stderr)
        sys.exit(2)
    except RuntimeError as exc:
        print(f"WS error: {exc}", file=sys.stderr)
        sys.exit(2)
