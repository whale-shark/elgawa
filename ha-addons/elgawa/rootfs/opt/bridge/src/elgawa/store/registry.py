"""SQLite-backed device registry for the ECHONET Lite 2 -> HA bridge.

Stores discovered nodes, per-EOJ device interviews (property maps, last
values, notes) and an audit log of Set commands.

Thread safety: a single ``sqlite3`` connection is shared across threads via
``check_same_thread=False`` and guarded by an internal ``threading.Lock``.
All public methods are synchronous and lock-guarded.

Timestamps: every mutating method (except ``forget``/``close``) takes an
explicit ``now: float`` so callers control the clock; ``audit_set`` defaults
``now`` to ``time.time()`` when omitted.

JSON column encodings:
- nodes.eojs:            json list[str]  e.g. ["0x013001"]
- devices.maps:          json {"inf":["80"],"set":["80"],"get":["80"]}
- devices.values:        json {"80":"30"}          epcHex -> edtHex
- devices.errors:        json {"fb":"msg"}         epcHex -> message
- devices.readable:      json ["80","81"]          list of epcHex
EPC hex keys are 2+ digit lowercase hex without the ``0x`` prefix; decoded
back to ints on read.

Optional-field semantics for upserts: a field left as ``None`` keeps the
previously stored value; an explicitly supplied empty container (e.g.
``values={}``) replaces the stored one. ``first_seen`` is never overwritten
by an update; ``last_seen`` always is.
"""
from __future__ import annotations

import json
import os
import sqlite3
import threading
import time

_SCHEMA = """
CREATE TABLE IF NOT EXISTS nodes (
    ip         TEXT PRIMARY KEY,
    port       INTEGER,
    transport  TEXT,
    eojs       TEXT,
    first_seen REAL,
    last_seen  REAL
);
CREATE TABLE IF NOT EXISTS devices (
    ip         TEXT,
    eoj        TEXT,
    class_code INTEGER,
    transport  TEXT,
    maps       TEXT,
    "values"   TEXT,
    errors     TEXT,
    readable   TEXT,
    probe_note TEXT,
    map_note   TEXT,
    first_seen REAL,
    last_seen  REAL,
    vendor_probe TEXT,
    PRIMARY KEY (ip, eoj)
);
CREATE TABLE IF NOT EXISTS audit (
    ts        REAL,
    source    TEXT,
    ip        TEXT,
    eoj       TEXT,
    epc       INTEGER,
    value_hex TEXT,
    result    TEXT
);
CREATE INDEX IF NOT EXISTS audit_ts_idx ON audit (ts);
"""


def _epc_hex(epc: int) -> str:
    """Serialize one EPC int to its lowercase hex key (0x80 -> "80")."""
    return format(int(epc), "02x")


def _dump(obj: object) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"))


def _load(text: str | None, default):
    if text is None or text == "":
        return default
    try:
        return json.loads(text)
    except (ValueError, TypeError):
        return default


def _encode_maps(maps: dict[str, list[int]]) -> str:
    return _dump({k: [_epc_hex(e) for e in v] for k, v in maps.items()})


def _encode_values(values: dict[int, bytes]) -> str:
    return _dump({_epc_hex(k): bytes(v).hex() for k, v in values.items()})


def _encode_errors(errors: dict[int, str]) -> str:
    return _dump({_epc_hex(k): str(v) for k, v in errors.items()})


def _encode_readable(readable: list[int]) -> str:
    return _dump([_epc_hex(e) for e in readable])


def _decode_maps(text: str | None) -> dict[str, list[int]]:
    data = _load(text, {})
    return {
        str(k): [int(x, 16) for x in v]
        for k, v in data.items()
        if isinstance(v, list)
    }


def _decode_values(text: str | None) -> dict[int, bytes]:
    data = _load(text, {})
    return {int(k, 16): bytes.fromhex(v) for k, v in data.items()}


def _decode_errors(text: str | None) -> dict[int, str]:
    data = _load(text, {})
    return {int(k, 16): str(v) for k, v in data.items()}


def _decode_readable(text: str | None) -> list[int]:
    data = _load(text, [])
    return [int(x, 16) for x in data if isinstance(x, (str, int))]


class Registry:
    """Synchronous, thread-safe SQLite store for nodes/devices/audit."""

    def __init__(self, path: str) -> None:
        self.path = path
        if path and path != ":memory:":
            parent = os.path.dirname(os.path.abspath(path))
            os.makedirs(parent, exist_ok=True)
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.executescript(_SCHEMA)
            # additive-column migration for pre-existing databases
            cols = {r[1] for r in self._conn.execute(
                "PRAGMA table_info(devices)")}
            if "vendor_probe" not in cols:
                self._conn.execute(
                    "ALTER TABLE devices ADD COLUMN vendor_probe TEXT")
            self._conn.commit()

    # ------------------------------------------------------------------ nodes

    def upsert_node(
        self,
        ip: str,
        port: int,
        eojs: list[str],
        transport: str | None,
        now: float,
    ) -> None:
        """Insert or update a node row (keeps first_seen).

        ``port`` and ``eojs``/``last_seen`` are always refreshed;
        ``transport`` is only overwritten when not ``None``.
        """
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO nodes (ip, port, transport, eojs, first_seen, last_seen)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT (ip) DO UPDATE SET
                    port      = excluded.port,
                    eojs      = excluded.eojs,
                    transport = COALESCE(excluded.transport, nodes.transport),
                    last_seen = excluded.last_seen
                """,
                (ip, int(port), transport, _dump(list(eojs)), now, now),
            )
            self._conn.commit()

    def get_node(self, ip: str) -> dict | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM nodes WHERE ip = ?", (ip,)
            ).fetchone()
        if row is None:
            return None
        return self._node_dict(row)

    def list_nodes(self) -> list[dict]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM nodes ORDER BY ip"
            ).fetchall()
        return [self._node_dict(r) for r in rows]

    @staticmethod
    def _node_dict(row: sqlite3.Row) -> dict:
        return {
            "ip": row["ip"],
            "port": row["port"],
            "transport": row["transport"],
            "eojs": _load(row["eojs"], []),
            "first_seen": row["first_seen"],
            "last_seen": row["last_seen"],
        }

    # ---------------------------------------------------------------- devices

    def upsert_device(
        self,
        ip: str,
        eoj: str,
        now: float,
        *,
        class_code: int | None = None,
        transport: str | None = None,
        maps: dict | None = None,
        values: dict[int, bytes] | None = None,
        errors: dict[int, str] | None = None,
        readable: list[int] | None = None,
        probe_note: str | None = None,
        map_note: str | None = None,
    ) -> None:
        """Insert or update a device row (keeps first_seen).

        Each optional field is applied only when not ``None``; supplying an
        empty container (``values={}``) replaces the stored value with an
        empty one, while omitting it (``None``) leaves the old value intact.
        ``last_seen`` is always refreshed.
        """
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO devices (
                    ip, eoj, class_code, transport, maps, "values", errors,
                    readable, probe_note, map_note, first_seen, last_seen
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT (ip, eoj) DO UPDATE SET
                    class_code = COALESCE(excluded.class_code, devices.class_code),
                    transport  = COALESCE(excluded.transport, devices.transport),
                    maps       = COALESCE(excluded.maps, devices.maps),
                    "values"   = COALESCE(excluded."values", devices."values"),
                    errors     = COALESCE(excluded.errors, devices.errors),
                    readable   = COALESCE(excluded.readable, devices.readable),
                    probe_note = COALESCE(excluded.probe_note, devices.probe_note),
                    map_note   = COALESCE(excluded.map_note, devices.map_note),
                    last_seen  = excluded.last_seen
                """,
                (
                    ip,
                    eoj,
                    None if class_code is None else int(class_code),
                    transport,
                    None if maps is None else _encode_maps(maps),
                    None if values is None else _encode_values(values),
                    None if errors is None else _encode_errors(errors),
                    None if readable is None else _encode_readable(readable),
                    probe_note,
                    map_note,
                    now,
                    now,
                ),
            )
            self._conn.commit()

    def get_device(self, ip: str, eoj: str) -> dict | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM devices WHERE ip = ? AND eoj = ?", (ip, eoj)
            ).fetchone()
        if row is None:
            return None
        return self._device_dict(row)

    def list_devices(self) -> list[dict]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM devices ORDER BY ip, eoj"
            ).fetchall()
        return [self._device_dict(r) for r in rows]

    @staticmethod
    def _device_dict(row: sqlite3.Row) -> dict:
        return {
            "ip": row["ip"],
            "eoj": row["eoj"],
            "class_code": row["class_code"],
            "transport": row["transport"],
            "maps": _decode_maps(row["maps"]),
            "values": _decode_values(row["values"]),
            "errors": _decode_errors(row["errors"]),
            "readable": _decode_readable(row["readable"]),
            "probe_note": row["probe_note"],
            "map_note": row["map_note"],
            "vendor_probe": row["vendor_probe"],
            "first_seen": row["first_seen"],
            "last_seen": row["last_seen"],
        }

    def set_vendor_probe(self, ip: str, eoj: str, state: str) -> None:
        """Record the one-time vendor-range sweep state ("done"/
        "tried"); NULL means never swept. Row need not exist yet (no-op)."""
        with self._lock:
            self._conn.execute(
                "UPDATE devices SET vendor_probe=? WHERE ip=? AND eoj=?",
                (state, ip, eoj))
            self._conn.commit()

    def touch_device(self, ip: str, eoj: str, now: float) -> None:
        """Refresh ``last_seen`` only; a no-op when the row does not exist."""
        with self._lock:
            self._conn.execute(
                "UPDATE devices SET last_seen = ? WHERE ip = ? AND eoj = ?",
                (now, ip, eoj),
            )
            self._conn.commit()

    def forget(self, ip: str, eoj: str) -> None:
        """Delete a device row (no-op when absent)."""
        with self._lock:
            self._conn.execute(
                "DELETE FROM devices WHERE ip = ? AND eoj = ?", (ip, eoj)
            )
            self._conn.commit()

    # ------------------------------------------------------------------ audit

    def audit_set(
        self,
        source: str,
        ip: str,
        eoj: str,
        epc: int,
        value_hex: str,
        result: str,
        now: float | None = None,
    ) -> None:
        """Append one Set-command audit entry (ts defaults to time.time())."""
        ts = time.time() if now is None else now
        with self._lock:
            self._conn.execute(
                "INSERT INTO audit (ts, source, ip, eoj, epc, value_hex, result)"
                " VALUES (?, ?, ?, ?, ?, ?, ?)",
                (ts, source, ip, eoj, int(epc), value_hex, result),
            )
            self._conn.commit()

    def recent_audit(self, limit: int = 50) -> list[dict]:
        """Most recent audit entries, newest first."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT ts, source, ip, eoj, epc, value_hex, result"
                " FROM audit ORDER BY ts DESC, rowid DESC LIMIT ?",
                (int(limit),),
            ).fetchall()
        return [dict(r) for r in rows]

    # ------------------------------------------------------------------ misc

    def counts(self) -> dict[str, int]:
        with self._lock:
            return {
                "nodes": self._conn.execute("SELECT COUNT(*) FROM nodes").fetchone()[0],
                "devices": self._conn.execute(
                    "SELECT COUNT(*) FROM devices"
                ).fetchone()[0],
                "audit": self._conn.execute("SELECT COUNT(*) FROM audit").fetchone()[0],
            }

    def close(self) -> None:
        with self._lock:
            if self._conn is not None:
                self._conn.close()
                self._conn = None
