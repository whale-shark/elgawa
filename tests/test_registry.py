"""Tests for the SQLite device registry (src/elgawa/store).

Uses a db file under the repo's var/ directory (sandbox-writable) and deletes
it at test end instead of relying on the system temp dir.
"""
from __future__ import annotations

import sqlite3
import threading
import time
import unittest
import uuid
from pathlib import Path

from elgawa.store import Registry

REPO_ROOT = Path(__file__).resolve().parent.parent


def _fresh_db_path() -> Path:
    return REPO_ROOT / "var" / f"test-registry-{uuid.uuid4().hex[:12]}.sqlite3"


class _RegistryCase(unittest.TestCase):
    """Base: fresh db file per test, cleanup (incl. WAL sidecars) after."""

    def setUp(self) -> None:
        self.db_path = _fresh_db_path()
        self._open_registries: list[Registry] = []
        self.reg = self._open(self.db_path)

    def tearDown(self) -> None:
        for reg in self._open_registries:
            try:
                reg.close()
            except Exception:
                pass
        for suffix in ("", "-wal", "-shm"):
            p = Path(str(self.db_path) + suffix)
            try:
                p.unlink(missing_ok=True)
            except OSError:
                pass
        try:
            self.db_path.parent.rmdir()  # only if we left it empty
        except OSError:
            pass

    def _open(self, path: Path) -> Registry:
        reg = Registry(str(path))
        self._open_registries.append(reg)
        return reg


class TestNodes(_RegistryCase):
    def test_upsert_get_and_list(self) -> None:
        self.reg.upsert_node("10.0.0.5", 3610, ["0x013001"], "unicast", 100.0)
        node = self.reg.get_node("10.0.0.5")
        assert node is not None
        self.assertEqual(node["ip"], "10.0.0.5")
        self.assertEqual(node["port"], 3610)
        self.assertEqual(node["transport"], "unicast")
        self.assertEqual(node["eojs"], ["0x013001"])  # decoded to list
        self.assertEqual(node["first_seen"], 100.0)
        self.assertEqual(node["last_seen"], 100.0)

        self.assertIsNone(self.reg.get_node("10.0.0.99"))

        self.reg.upsert_node("10.0.0.6", 3610, [], None, 110.0)
        nodes = self.reg.list_nodes()
        self.assertEqual([n["ip"] for n in nodes], ["10.0.0.5", "10.0.0.6"])
        self.assertIsInstance(nodes[1]["eojs"], list)

    def test_update_refreshes_port_eojs_last_seen_keeps_first_seen(self) -> None:
        self.reg.upsert_node("10.0.0.5", 3610, ["0x013001"], "unicast", 100.0)
        self.reg.upsert_node(
            "10.0.0.5", 3611, ["0x013001", "0x029001"], "multicast", 250.0
        )
        node = self.reg.get_node("10.0.0.5")
        assert node is not None
        self.assertEqual(self.reg.counts()["nodes"], 1)  # no duplicate row
        self.assertEqual(node["port"], 3611)
        self.assertEqual(node["eojs"], ["0x013001", "0x029001"])
        self.assertEqual(node["transport"], "multicast")
        self.assertEqual(node["first_seen"], 100.0)  # preserved
        self.assertEqual(node["last_seen"], 250.0)  # refreshed

    def test_transport_updated_only_when_not_none(self) -> None:
        self.reg.upsert_node("10.0.0.5", 3610, ["0x013001"], "unicast", 100.0)
        # transport=None must keep the previous value
        self.reg.upsert_node("10.0.0.5", 3611, ["0x013001"], None, 200.0)
        node = self.reg.get_node("10.0.0.5")
        assert node is not None
        self.assertEqual(node["transport"], "unicast")
        self.assertEqual(node["port"], 3611)
        self.assertEqual(node["last_seen"], 200.0)
        # a new node with transport=None stores None
        self.reg.upsert_node("10.0.0.8", 3610, ["0x013001"], None, 200.0)
        self.assertIsNone(self.reg.get_node("10.0.0.8")["transport"])


class TestDevices(_RegistryCase):
    def test_roundtrip_encodings(self) -> None:
        now = 1000.0
        self.reg.upsert_device(
            "192.0.2.50",
            "0x013001",
            now,
            class_code=0x0130,
            transport="unicast",
            maps={"inf": [0x80], "set": [0x80, 0x81], "get": [0x80, 0x81]},
            values={0x80: b"\x30", 0xF4: b"\x00\x11"},
            errors={0xFB: "not accepted"},
            readable=[0x80],
            probe_note="probe ok",
            map_note="truncated EDT",
        )
        dev = self.reg.get_device("192.0.2.50", "0x013001")
        assert dev is not None
        self.assertEqual(dev["ip"], "192.0.2.50")
        self.assertEqual(dev["eoj"], "0x013001")
        self.assertEqual(dev["class_code"], 0x0130)
        self.assertEqual(dev["transport"], "unicast")
        # maps -> dict[str, list[int]]
        self.assertEqual(
            dev["maps"], {"inf": [0x80], "set": [0x80, 0x81], "get": [0x80, 0x81]}
        )
        # values -> dict[int, bytes]
        self.assertEqual(dev["values"], {0x80: b"\x30", 0xF4: b"\x00\x11"})
        self.assertIsInstance(dev["values"][0x80], bytes)
        self.assertIsInstance(dev["values"][0xF4], bytes)
        # errors -> dict[int, str]
        self.assertEqual(dev["errors"], {0xFB: "not accepted"})
        # readable -> list[int]
        self.assertEqual(dev["readable"], [0x80])
        self.assertEqual(dev["probe_note"], "probe ok")
        self.assertEqual(dev["map_note"], "truncated EDT")
        self.assertEqual(dev["first_seen"], now)
        self.assertEqual(dev["last_seen"], now)

        self.assertIsNone(self.reg.get_device("192.0.2.50", "0x029001"))
        self.assertIsNone(self.reg.get_device("10.0.0.1", "0x013001"))

    def test_raw_json_column_shapes(self) -> None:
        """Stored JSON matches the documented on-disk shapes."""
        self.reg.upsert_device(
            "192.0.2.50",
            "0x013001",
            10.0,
            class_code=0x0130,
            transport=None,
            maps={"inf": [0x80]},
            values={0x80: b"\x30", 0xF4: b"\x00\x11"},
            errors={0xFB: "not accepted"},
            readable=[0x80],
        )
        self.reg.close()  # flush WAL sidecars into the main db
        conn = sqlite3.connect(self.db_path)
        try:
            row = conn.execute(
                'SELECT maps, "values", errors, readable, class_code'
                " FROM devices WHERE ip=? AND eoj=?",
                ("192.0.2.50", "0x013001"),
            ).fetchone()
        finally:
            conn.close()
        maps, values, errors, readable, class_code = row
        self.assertEqual(maps, '{"inf":["80"]}')
        self.assertEqual(values, '{"80":"30","f4":"0011"}')
        self.assertEqual(errors, '{"fb":"not accepted"}')
        self.assertEqual(readable, '["80"]')
        self.assertEqual(class_code, 0x0130)
        # reopen so tearDown sees a live registry list entry; already closed ok
        self.reg = self._open(self.db_path)

    def test_upsert_twice_optional_field_semantics(self) -> None:
        self.reg.upsert_device(
            "10.0.0.1",
            "0x013001",
            100.0,
            class_code=0x0130,
            transport="unicast",
            maps={"inf": [0x80]},
            values={0x80: b"\x30"},
            errors={0xFB: "err"},
            readable=[0x80],
            probe_note="p",
            map_note="m",
        )
        # Second upsert: only timestamps + transport provided.
        # None fields keep old values; first_seen preserved; last_seen updated.
        self.reg.upsert_device("10.0.0.1", "0x013001", 200.0, transport="multicast")
        dev = self.reg.get_device("10.0.0.1", "0x013001")
        assert dev is not None
        self.assertEqual(self.reg.counts()["devices"], 1)
        self.assertEqual(dev["first_seen"], 100.0)
        self.assertEqual(dev["last_seen"], 200.0)
        self.assertEqual(dev["transport"], "multicast")
        self.assertEqual(dev["class_code"], 0x0130)
        self.assertEqual(dev["maps"], {"inf": [0x80]})
        self.assertEqual(dev["values"], {0x80: b"\x30"})
        self.assertEqual(dev["errors"], {0xFB: "err"})
        self.assertEqual(dev["readable"], [0x80])
        self.assertEqual(dev["probe_note"], "p")
        self.assertEqual(dev["map_note"], "m")

        # Third upsert: explicit empty containers REPLACE (documented behavior).
        self.reg.upsert_device(
            "10.0.0.1", "0x013001", 300.0, values={}, maps={}, errors={}, readable=[]
        )
        dev = self.reg.get_device("10.0.0.1", "0x013001")
        assert dev is not None
        self.assertEqual(dev["values"], {})
        self.assertEqual(dev["maps"], {})
        self.assertEqual(dev["errors"], {})
        self.assertEqual(dev["readable"], [])
        self.assertEqual(dev["first_seen"], 100.0)
        self.assertEqual(dev["last_seen"], 300.0)
        self.assertEqual(dev["probe_note"], "p")  # still untouched

    def test_list_devices_decoding(self) -> None:
        self.reg.upsert_device(
            "10.0.0.2", "0x029001", 1.0, values={0xE0: b"\x30"}
        )
        self.reg.upsert_device(
            "10.0.0.1", "0x013001", 2.0, values={0x80: b"\x41"}
        )
        devices = self.reg.list_devices()
        self.assertEqual([d["ip"] for d in devices], ["10.0.0.1", "10.0.0.2"])
        self.assertEqual(devices[0]["values"], {0x80: b"\x41"})
        self.assertEqual(devices[1]["values"], {0xE0: b"\x30"})
        self.assertEqual(devices[0]["readable"], [])  # never set -> empty list
        self.assertEqual(devices[0]["maps"], {})

    def test_touch_device(self) -> None:
        # no-op on missing row
        self.reg.touch_device("10.0.0.1", "0x013001", 500.0)
        self.assertIsNone(self.reg.get_device("10.0.0.1", "0x013001"))
        self.assertEqual(self.reg.counts()["devices"], 0)

        self.reg.upsert_device(
            "10.0.0.1", "0x013001", 100.0, values={0x80: b"\x30"}
        )
        self.reg.touch_device("10.0.0.1", "0x013001", 500.0)
        dev = self.reg.get_device("10.0.0.1", "0x013001")
        assert dev is not None
        self.assertEqual(dev["last_seen"], 500.0)
        self.assertEqual(dev["first_seen"], 100.0)
        self.assertEqual(dev["values"], {0x80: b"\x30"})  # other fields intact

    def test_forget(self) -> None:
        self.reg.upsert_device("10.0.0.1", "0x013001", 1.0)
        self.reg.upsert_device("10.0.0.1", "0x029001", 1.0)
        self.reg.forget("10.0.0.1", "0x013001")
        self.reg.forget("10.0.0.1", "0x999999")  # no-op
        self.assertEqual(self.reg.counts()["devices"], 1)
        self.assertIsNone(self.reg.get_device("10.0.0.1", "0x013001"))
        self.assertIsNotNone(self.reg.get_device("10.0.0.1", "0x029001"))


class TestAuditCountsPersistence(_RegistryCase):
    def test_audit_ordering_and_fields(self) -> None:
        self.reg.audit_set("cli", "10.0.0.1", "0x013001", 0x80, "30", "ok", now=100.0)
        self.reg.audit_set(
            "mqtt", "10.0.0.1", "0x013001", 0x81, "31", "reject", now=200.0
        )
        t0 = time.time()
        # now defaults to time.time() when omitted
        self.reg.audit_set("ha", "10.0.0.1", "0x013001", 0x80, "30", "ok")
        t1 = time.time()

        rows = self.reg.recent_audit()
        self.assertEqual(len(rows), 3)
        # newest first: default-ts entry (real epoch) > 200 > 100
        self.assertEqual([r["ts"] for r in rows], sorted(
            (r["ts"] for r in rows), reverse=True
        ))
        self.assertTrue(t0 <= rows[0]["ts"] <= t1)
        self.assertEqual(rows[0]["source"], "ha")
        self.assertEqual(rows[1]["ts"], 200.0)
        self.assertEqual(rows[1]["epc"], 0x81)  # stored as int
        self.assertEqual(rows[1]["value_hex"], "31")
        self.assertEqual(rows[1]["result"], "reject")
        self.assertEqual(rows[2]["ts"], 100.0)

        # limit=2 -> the two newest: the real-epoch default entry, then ts=200
        limited = self.reg.recent_audit(limit=2)
        self.assertEqual(len(limited), 2)
        self.assertEqual(limited[0]["source"], "ha")
        self.assertEqual(limited[1]["ts"], 200.0)
        self.assertEqual(limited[1]["source"], "mqtt")

    def test_counts(self) -> None:
        self.assertEqual(
            self.reg.counts(), {"nodes": 0, "devices": 0, "audit": 0}
        )
        self.reg.upsert_node("10.0.0.1", 3610, ["0x013001"], None, 1.0)
        self.reg.upsert_device("10.0.0.1", "0x013001", 1.0)
        self.reg.upsert_device("10.0.0.1", "0x029001", 1.0)
        self.reg.audit_set("cli", "10.0.0.1", "0x013001", 0x80, "30", "ok", now=1.0)
        self.reg.audit_set("cli", "10.0.0.1", "0x013001", 0x80, "31", "ok", now=2.0)
        self.assertEqual(
            self.reg.counts(), {"nodes": 1, "devices": 2, "audit": 2}
        )

    def test_reopen_same_path_persists(self) -> None:
        self.reg.upsert_node("10.0.0.1", 3610, ["0x013001", "0x029001"], "unicast", 100.0)
        self.reg.upsert_device(
            "10.0.0.1",
            "0x013001",
            100.0,
            class_code=0x0130,
            transport="unicast",
            maps={"set": [0x80, 0x81]},
            values={0x80: b"\x30", 0xF4: b"\x00\x11"},
            errors={0xFB: "not accepted"},
            readable=[0x80],
            probe_note="pnote",
            map_note="mnote",
        )
        self.reg.audit_set("cli", "10.0.0.1", "0x013001", 0x80, "30", "ok", now=100.0)
        expected_counts = self.reg.counts()
        expected_dev = self.reg.get_device("10.0.0.1", "0x013001")
        expected_node = self.reg.get_node("10.0.0.1")
        self.reg.close()

        # brand-new instance on the same file sees everything
        reg2 = self._open(self.db_path)
        self.assertEqual(reg2.counts(), expected_counts)
        node = reg2.get_node("10.0.0.1")
        self.assertEqual(node, expected_node)
        dev = reg2.get_device("10.0.0.1", "0x013001")
        self.assertEqual(dev, expected_dev)
        assert dev is not None
        self.assertEqual(dev["values"], {0x80: b"\x30", 0xF4: b"\x00\x11"})
        self.assertEqual(dev["values"][0xF4], b"\x00\x11")
        self.assertEqual(dev["maps"], {"set": [0x80, 0x81]})
        self.assertEqual(
            [r["result"] for r in reg2.recent_audit()], ["ok"]
        )

    def test_close_is_idempotent(self) -> None:
        self.reg.close()
        self.reg.close()

    def test_threaded_writes(self) -> None:
        """Lock-guarded connection survives concurrent writers."""
        errors: list[BaseException] = []

        def worker(n: int) -> None:
            try:
                for i in range(20):
                    self.reg.upsert_node(f"10.9.{n}.{i}", 3610, ["0x013001"], None, 1.0)
                    self.reg.upsert_device(
                        f"10.9.{n}.{i}", "0x013001", 1.0, values={0x80: bytes([i])}
                    )
                    self.reg.audit_set("t", f"10.9.{n}.{i}", "0x013001", 0x80, "30", "ok", now=1.0)
            except BaseException as exc:  # pragma: no cover - failure path
                errors.append(exc)

        threads = [threading.Thread(target=worker, args=(n,)) for n in range(6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(errors, [])
        self.assertEqual(
            self.reg.counts(), {"nodes": 120, "devices": 120, "audit": 120}
        )


if __name__ == "__main__":
    unittest.main()
