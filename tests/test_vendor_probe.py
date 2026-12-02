"""Vendor-range sweep: registry column, Client.probe_vendor, config."""
from __future__ import annotations

import os
import sqlite3
import tempfile
import time
import unittest

from elgawa.config import ConfigError, load_config
from elgawa.core.esv import Esv
from elgawa.core.message import Eoj, Message, Property
from elgawa.net.discovery import VENDOR_EPCS, Client
from elgawa.store.registry import Registry

AC = Eoj(0x01, 0x30, 0x01)

# the sandbox blocks the system temp dir; every existing test writes its
# throwaway files under var/ -- same convention here
_VAR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "var")


class RegistryColumnTests(unittest.TestCase):
    def setUp(self) -> None:
        fd, self.path = tempfile.mkstemp(
            prefix="tmp_vendor_reg_", suffix=".sqlite3", dir=_VAR)
        os.close(fd)
        os.unlink(self.path)  # Registry must create the schema itself
        self._extra = []

    def tearDown(self) -> None:
        for suffix in ("", "-wal", "-shm", ".toml"):
            for p in (self.path, *self._extra):
                try:
                    os.remove(p + suffix)
                except (FileNotFoundError, OSError):
                    pass

    def test_fresh_db_has_column(self) -> None:
        reg = Registry(self.path)
        try:
            reg.upsert_device("1.2.3.4", "013001", time.time(),
                              readable=[0x80])
            self.assertIsNone(
                reg.get_device("1.2.3.4", "013001")["vendor_probe"])
            reg.set_vendor_probe("1.2.3.4", "013001", "done")
            self.assertEqual(
                reg.get_device("1.2.3.4", "013001")["vendor_probe"], "done")
            # no-op on a missing row must not raise
            reg.set_vendor_probe("9.9.9.9", "013001", "done")
        finally:
            reg.close()

    def test_old_db_migrates_additively(self) -> None:
        con = sqlite3.connect(self.path)
        con.executescript("""
        CREATE TABLE devices (
            ip TEXT, eoj TEXT, class_code INTEGER, transport TEXT,
            maps TEXT, "values" TEXT, errors TEXT, readable TEXT,
            probe_note TEXT, map_note TEXT, first_seen REAL, last_seen REAL,
            PRIMARY KEY (ip, eoj));
        INSERT INTO devices (ip, eoj, last_seen) VALUES ('1.2.3.4','013001',5.0);
        """)
        con.commit()
        con.close()
        reg = Registry(self.path)
        try:
            row = reg.get_device("1.2.3.4", "013001")
            self.assertIsNone(row["vendor_probe"])
            reg.set_vendor_probe("1.2.3.4", "013001", "tried")
            self.assertEqual(
                reg.get_device("1.2.3.4", "013001")["vendor_probe"], "tried")
        finally:
            reg.close()


class _EpSNA:
    """Answers every GET batch with per-EPC Get_SNA (PDC=0) entries."""

    def __init__(self) -> None:
        self._handlers = []
        self._tid = 0
        self.batches: list[list[int]] = []
        self.local_addr = ("0.0.0.0", 3610)

    def add_message_handler(self, fn) -> None:
        self._handlers.append(fn)

    def next_tid(self) -> int:
        self._tid += 1
        return self._tid

    def send(self, data: bytes, addr: tuple[str, int]) -> None:
        req = Message.decode(data)
        self.batches.append([p.epc for p in req.props])
        resp = Message(tid=req.tid, seoj=AC, deoj=req.seoj, esv=Esv.GET_SNA,
                       props=[Property(p.epc) for p in req.props])
        for h in self._handlers:
            h(resp, addr)


class _EpSilent(_EpSNA):
    def send(self, data: bytes, addr: tuple[str, int]) -> None:  # noqa: D401
        Message.decode(data)  # must be a valid frame; then just drop it


class ProbeVendorTests(unittest.IsolatedAsyncioTestCase):
    async def test_sna_answer_is_definitive(self) -> None:
        ep = _EpSNA()
        cl = Client(ep, response_timeout=0.3, min_send_gap=0.0)
        vals, errs, answered = await cl.probe_vendor(("1.2.3.4", 3610), AC)
        self.assertTrue(answered)
        self.assertEqual(vals, {})
        self.assertEqual(sorted(errs), list(VENDOR_EPCS))
        # one batched frame only (chunk 16 >= 15 EPCs in probe mode)
        self.assertEqual(ep.batches, [list(range(0xF0, 0xFF))])

    async def test_silence_is_inconclusive(self) -> None:
        ep = _EpSilent()
        cl = Client(ep, response_timeout=0.15, min_send_gap=0.0)
        vals, errs, answered = await cl.probe_vendor(("1.2.3.4", 3610), AC)
        self.assertFalse(answered)
        self.assertEqual((vals, errs), ({}, {}))
        # probe semantics: abort fast (unicast + multicast retry only)
        self.assertLessEqual(len(ep.batches), 2)


class ConfigFlagsTests(unittest.TestCase):
    def write_fixture(self, name: str, body: str) -> str:
        fd, path = tempfile.mkstemp(prefix=f"tmp_{name}_", suffix=".toml",
                                    dir=_VAR)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(body)
        self.addCleanup(lambda: os.path.exists(path) and os.remove(path))
        return path

    def test_defaults_on(self) -> None:
        path = self.write_fixture("vp", '[mqtt]\nhost = "h"\n')
        cfg = load_config(path)
        self.assertTrue(cfg.echonet.vendor_probe)
        self.assertFalse(cfg.echonet.vendor_probe_force)

    def test_flags_parse(self) -> None:
        path = self.write_fixture(
            "vp2",
            '[mqtt]\nhost = "h"\n\n[echonet]\n'
            'vendor_probe = false\nvendor_probe_force = true\n')
        cfg = load_config(path)
        self.assertFalse(cfg.echonet.vendor_probe)
        self.assertTrue(cfg.echonet.vendor_probe_force)

    def test_non_bool_rejected(self) -> None:
        path = self.write_fixture(
            "vp3", '[mqtt]\nhost = "h"\n\n[echonet]\nvendor_probe = "yes"\n')
        with self.assertRaises(ConfigError):
            load_config(path)


if __name__ == "__main__":
    unittest.main()
