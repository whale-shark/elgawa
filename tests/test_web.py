"""Web console tests: loopback simulator + in-process HTTP, zero physical
devices, zero network. The HTTP handler bridges back onto THIS event loop
(run_coroutine_threadsafe), so the test must not block the loop: every
urllib call runs via asyncio.to_thread."""
from __future__ import annotations

import asyncio
import http.client
import json
import logging
import os
import time
import unittest
import urllib.error
import urllib.request

from elgawa.app.bridge import BridgeApp
from elgawa.config import (
    Config, ConfigError, EchonetConfig, MqttConfig, StorageConfig, WebConfig,
    WritePolicy, load_config,
)
from elgawa.core.message import Eoj
from elgawa.net.discovery import Client
from elgawa.net.endpoint import Endpoint
from elgawa.sim.simulator import Simulator
from elgawa.spec import mra_update as mu
from elgawa.web import start_web

SIM_PORT = 14075
DB = "var/tmp_web_test.sqlite3"
KEY = "127.0.0.1|029001"


class WebConsoleTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        for suffix in ("", "-wal", "-shm"):
            try:
                os.remove(DB + suffix)
            except FileNotFoundError:
                pass
        self.sim = Simulator(bind="127.0.0.1", port=SIM_PORT)
        self.sim.with_default_devices()
        await self.sim.start()
        self.cfg = Config(
            mqtt=MqttConfig(host="127.0.0.1"),
            echonet=EchonetConfig(vendor_probe=False),
            storage=StorageConfig(db_path=DB),
            write_policy=WritePolicy(default="deny",
                                     allow_classes={"0x0290": [0x80]}),
            web=WebConfig(enabled=True, host="127.0.0.1", port=0),
        )
        self.app = BridgeApp(self.cfg)

        async def cap(topic, payload, *, retain=False, qos=0):
            pass

        self.app._safe_pub = cap
        self.ep = Endpoint()
        await self.ep.start(port=0, bind="127.0.0.1", join_multicast=False)
        self.client = Client(self.ep, response_timeout=2.0, min_send_gap=0.0)
        self.app.client = self.client
        self.app._loop = asyncio.get_running_loop()
        eoj = Eoj.from_hex("029001")  # 一般家用照明: 0x80 switch, 0x41=ON
        info = await self.client.interview(("127.0.0.1", SIM_PORT), eoj)
        await self.app._adopt("127.0.0.1", SIM_PORT, eoj, info, time.time())
        self.web = start_web(self.app, self.cfg)
        # no basicConfig here (app.run is not called): let INFO records reach
        # the ring by lowering the root logger level for this test process.
        logging.getLogger().setLevel(logging.INFO)

    async def asyncTearDown(self) -> None:
        self.web.shutdown()
        await self.ep.aclose()
        await self.sim.stop()
        self.app.registry.close()
        for suffix in ("", "-wal", "-shm"):
            try:
                os.remove(DB + suffix)
            except FileNotFoundError:
                pass

    # ------------------------------------------------------------ helpers
    def _url(self, path: str) -> str:
        return f"http://127.0.0.1:{self.web.port}{path}"

    def _get(self, path: str):
        try:
            with urllib.request.urlopen(self._url(path), timeout=10) as r:
                body = r.read().decode("utf-8")
                if "json" in (r.headers.get("Content-Type") or ""):
                    return r.status, json.loads(body)
                return r.status, body
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode("utf-8")
            try:
                return exc.code, json.loads(raw)
            except ValueError:
                return exc.code, raw

    def _post(self, path: str, obj: dict | None = None):
        data = json.dumps(obj or {}).encode("utf-8")
        req = urllib.request.Request(
            self._url(path), data=data, method="POST",
            headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                return r.status, json.loads(r.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode("utf-8")
            try:
                return exc.code, json.loads(raw)
            except ValueError:
                return exc.code, {}

    # ------------------------------------------------------------- tests
    async def test_index_page_served(self):
        status, body = await asyncio.to_thread(self._get, "/")
        self.assertEqual(status, 200)
        self.assertIn("elgawa", body)
        self.assertIn("縁側コンソール", body)
        self.assertIn('id="hver"', body)

    async def test_summary_and_device_rows(self):
        from elgawa import __version__
        status, s = await asyncio.to_thread(self._get, "/api/summary")
        self.assertEqual(status, 200)
        self.assertEqual(s["name"], "elgawa")
        self.assertEqual(s["version"], __version__)
        self.assertGreaterEqual(s["devices_total"], 1)
        self.assertGreaterEqual(s["devices_online"], 1)
        self.assertFalse(s["mqtt_connected"])  # never connected in this test
        status, d = await asyncio.to_thread(self._get, "/api/devices")
        keys = [row["key"] for row in d["devices"]]
        self.assertIn(KEY, keys)
        row = next(r for r in d["devices"] if r["key"] == KEY)
        self.assertTrue(row["name"])
        self.assertEqual(row["eoj"], "029001")
        self.assertEqual(row["room"], "")

    async def test_device_room_exposed_with_ip_and_eoj_precedence(self):
        self.cfg.discovery.device_overrides["127.0.0.1"] = {"room": "Room A"}
        status, d = await asyncio.to_thread(self._get, "/api/devices")
        self.assertEqual(status, 200)
        row = next(r for r in d["devices"] if r["key"] == KEY)
        self.assertEqual(row["room"], "Room A")
        status, one = await asyncio.to_thread(
            self._get, f"/api/device?key={KEY}")
        self.assertEqual(status, 200)
        self.assertEqual(one["room"], "Room A")

        # ip|EOJ overrides the IP-level room
        self.cfg.discovery.device_overrides[KEY] = {"room": "Room B"}
        status, one2 = await asyncio.to_thread(
            self._get, f"/api/device?key={KEY}")
        self.assertEqual(status, 200)
        self.assertEqual(one2["room"], "Room B")

    async def test_device_detail_epc_table(self):
        status, d = await asyncio.to_thread(
            self._get, f"/api/device?key={KEY}")
        self.assertEqual(status, 200)
        by_epc = {e["epc"]: e for e in d["epcs"]}
        self.assertIn("0x80", by_epc)
        sw = by_epc["0x80"]
        self.assertEqual(sw["kind"], "switch")
        self.assertTrue(sw["writable"])          # class 0x0290 0x80 allowed
        self.assertIn("ON", sw["options"])
        self.assertIn("OFF", sw["options"])
        self.assertIsNotNone(sw["value"])       # adopted value renders
        self.assertEqual(sw["raw"], "0x42")     # sim light starts OFF

    async def test_set_rides_the_same_gate_and_audits_web(self):
        # SET from the console: the switch's ON code is whatever MRA defines
        # for THIS class (0x0290: 0x30), never a guessed byte -- and the sim
        # confirms that exact code arrived, through the same gate as HA.
        status, r = await asyncio.to_thread(
            self._post, "/api/set",
            {"key": KEY, "epc": "0x80", "value": "ON"})
        self.assertEqual(status, 200)
        self.assertIsNotNone(r["audit"])
        self.assertEqual(r["audit"]["result"], "ok")
        self.assertEqual(r["audit"]["source"], "web")
        spec = next(s for s in self.app.devices[KEY]["entities"] if s.epc == 0x80)
        self.assertEqual(spec.kind, "switch")
        self.assertEqual(bytes(self.sim.devices["029001"].values[0x80]),
                         bytes(spec.on_code))

    async def test_set_denied_by_policy_is_honest_error(self):
        status, r = await asyncio.to_thread(
            self._post, "/api/set",
            {"key": KEY, "epc": "0x81", "value": "ON"})
        self.assertEqual(status, 200)
        # 0x81 is not even in the sim's surface -> no-settable-entity audit
        self.assertIsNotNone(r["audit"])
        self.assertNotEqual(r["audit"]["result"], "ok")

    async def test_log_ring_and_sse_backlog(self):
        marker = "web-test-marker-42"
        logging.getLogger("elgawa.test").info(marker)
        status, b = await asyncio.to_thread(self._get, "/api/log?limit=50")
        self.assertEqual(status, 200)
        self.assertTrue(any(marker in e["msg"] for e in b["entries"]))

        def sse_read() -> str:
            conn = http.client.HTTPConnection("127.0.0.1", self.web.port,
                                             timeout=10)
            conn.request("GET", "/api/events")
            sock = conn.sock
            sock.settimeout(10)
            buf = b""
            while marker.encode() not in buf and len(buf) < 100_000:
                chunk = sock.recv(4096)
                if not chunk:
                    break
                buf += chunk
            conn.close()
            return buf.decode("utf-8", "replace")

        body = await asyncio.to_thread(sse_read)
        self.assertIn("200 OK", body)
        self.assertIn("event: log", body)
        self.assertIn(marker, body)

    async def test_scan_and_refresh_endpoints_respond(self):
        status, r = await asyncio.to_thread(self._post, "/api/scan")
        self.assertEqual(status, 200)
        self.assertTrue(r["requested"])
        status, r = await asyncio.to_thread(self._post, "/api/refresh",
                                           {"key": KEY})
        self.assertEqual(status, 200)
        self.assertTrue(r["requested"])

    async def test_mra_check_survives_offline_and_shows_state(self):
        orig = mu.fetch_latest
        mu.fetch_latest = lambda *a, **k: (_ for _ in ()).throw(
            ConnectionError("offline-test"))
        try:
            status, r = await asyncio.to_thread(self._post, "/api/mra/check")
            self.assertEqual(status, 200)
            for _ in range(50):
                if not self.app.mra_check_in_progress:
                    break
                await asyncio.sleep(0.1)
            self.assertIn("check failed", self.app.mra_summary)
            status, m = await asyncio.to_thread(self._get, "/api/mra")
            self.assertEqual(status, 200)
            self.assertEqual(m["installed_version"], self.app.mra_installed)
            self.assertEqual(m["latest_version"], self.app.mra_installed)
            self.assertIn("check failed", m["release_summary"])
        finally:
            mu.fetch_latest = orig

    async def test_error_paths(self):
        status, _ = await asyncio.to_thread(
            self._get, "/api/device?key=nope|013001")
        self.assertEqual(status, 404)
        status, _ = await asyncio.to_thread(
            self._post, "/api/set", {"key": KEY, "epc": "0x80", "value": "  "})
        self.assertEqual(status, 400)
        status, _ = await asyncio.to_thread(self._get, "/api/nonexistent")
        self.assertEqual(status, 404)


class WebConfigSectionTests(unittest.TestCase):
    def _load(self, extra: str, tmp: str = "var/tmp_web_cfg.toml"):
        os.makedirs(os.path.dirname(tmp), exist_ok=True)
        with open(tmp, "w", encoding="utf-8") as fh:
            fh.write('[mqtt]\nhost = "127.0.0.1"\n' + extra)
        return load_config(tmp)

    def test_defaults_off(self):
        cfg = self._load("")
        self.assertFalse(cfg.web.enabled)
        self.assertEqual(cfg.web.host, "127.0.0.1")
        self.assertEqual(cfg.web.port, 8080)
        self.assertEqual(cfg.web.ring, 800)

    def test_values(self):
        cfg = self._load('[web]\nenabled = true\nhost = "0.0.0.0"\n'
                         'port = 9090\nring = 1200\n')
        self.assertTrue(cfg.web.enabled)
        self.assertEqual(cfg.web.host, "0.0.0.0")
        self.assertEqual(cfg.web.port, 9090)
        self.assertEqual(cfg.web.ring, 1200)

    def test_bad_values_rejected(self):
        with self.assertRaises(ConfigError):
            self._load('[web]\nport = 0\n')
        with self.assertRaises(ConfigError):
            self._load('[web]\nport = 70000\n')
        with self.assertRaises(ConfigError):
            self._load('[web]\nring = 10\n')


class ConsoleLoggingRegressionTests(unittest.TestCase):
    """2026-11-25 regression: the web RingSink attaches to the root logger
    BEFORE run(); basicConfig-style setup then no-ops and every serve log
    silently vanishes. ensure_console_logging must guarantee a stderr
    StreamHandler regardless of handler order, and must not duplicate."""

    def test_console_survives_ring_handler(self):
        import contextlib
        import io

        from elgawa.app.bridge import ensure_console_logging
        from elgawa.web.logsink import RingSink

        root = logging.getLogger()
        saved_handlers, saved_level = root.handlers[:], root.level
        ring = RingSink(50)
        try:
            root.handlers.clear()
            root.addHandler(ring)  # non-stream handler attached FIRST (web)
            buf = io.StringIO()
            with contextlib.redirect_stderr(buf):
                ensure_console_logging("INFO")
                logging.getLogger("elgawa.test.regress").info("console-sees-me")
            self.assertIn("console-sees-me", buf.getvalue())
            count = lambda: sum(  # noqa: E731
                1 for h in root.handlers if isinstance(h, logging.StreamHandler))
            self.assertEqual(count(), 1)
            ensure_console_logging("INFO")  # idempotent
            self.assertEqual(count(), 1)
            # the ring still receives records too (both sinks coexist)
            self.assertTrue(any("console-sees-me" in e["msg"]
                                for e in ring.since(0, 10)))
        finally:
            root.handlers.clear()
            root.handlers.extend(saved_handlers)
            root.setLevel(saved_level)


if __name__ == "__main__":
    unittest.main()
