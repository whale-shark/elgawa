"""Full-class-expansion boot verification (sim, loopback only).

Boots the interview+adopt+discovery-build pipeline over EVERY class in the
loaded MRA dataset (the 55 device definition files that ship in data/) plus
two classes the dataset does NOT define: 0x0110 (家庭用照明, present in the
built-in names table but absent from MRA v1.4.0) and 0x0AFF (fully unknown
EOJ). Acceptance per the roadmap: every class adopts, unknown/undefined
surfaces stay visible as plain sensors, fallback names appear where no
official label exists, and no mapping path crashes.

Physical impact: none -- loopback UDP against the simulator only, no SET is
ever sent (write_policy stays default-deny for this test).
"""
from __future__ import annotations

import json
import os
import time
import unittest
from pathlib import Path

from elgawa.app.bridge import BridgeApp
from elgawa.config import (
    Config, DiscoveryConfig, EchonetConfig, MqttConfig, StorageConfig,
    WritePolicy,
)
from elgawa.core.message import Eoj
from elgawa.net.discovery import Client
from elgawa.net.endpoint import Endpoint
from elgawa.sim.simulator import SimDevice, Simulator

SIM_PORT = 14060
DB = "var/tmp_e2e_classes_test.sqlite3"
MRA_DEV_DIR = (Path(__file__).resolve().parents[1]
               / "data/mra/unpacked/MRA_v1.4.0/devices")

# generic property surface every sim EOJ answers: superclass-defined common
# EPCs (0x80 動作状態 / 0x84 測定値), a vendor-range EPC (0xF1), and an EPC
# no official table defines anywhere (0xA7) -> fallback-name sensor.
GENERIC_GET = [0x80, 0x84, 0xA7, 0xF1]
GENERIC_VALUES = {0x80: bytearray(b"\x30"), 0x84: bytearray(b"\x1a"),
                  0xA7: bytearray(b"\x05"), 0xF1: bytearray(b"\x02")}


class FullClassExpansionTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        for suffix in ("", "-wal", "-shm"):
            try:
                os.remove(DB + suffix)
            except FileNotFoundError:
                pass
        self.sim = Simulator(bind="127.0.0.1", port=SIM_PORT)
        self.class_codes = sorted(
            p.stem.removeprefix("0x").lower() + "01"
            for p in MRA_DEV_DIR.glob("0x*.json")
        )
        self.extra = ["011001", "0aff01"]  # absent from the MRA dataset
        for eojhex in self.class_codes + self.extra:
            self.sim.add_device(SimDevice(
                eoj=Eoj.from_hex(eojhex),
                values={k: bytearray(v) for k, v in GENERIC_VALUES.items()},
                get_map=list(GENERIC_GET),
                set_map=[0x80],
                inf_map=[0x80],
            ))
        await self.sim.start()

    async def asyncTearDown(self) -> None:
        await self.sim.stop()
        if getattr(self, "app", None) is not None:
            self.app.registry.close()
        for suffix in ("", "-wal", "-shm"):
            try:
                os.remove(DB + suffix)
            except FileNotFoundError:
                pass

    async def test_every_class_adopts_and_unknowns_stay_sensors(self) -> None:
        cfg = Config(
            mqtt=MqttConfig(host="127.0.0.1"),
            echonet=EchonetConfig(vendor_probe=False),
            discovery=DiscoveryConfig(),
            storage=StorageConfig(db_path=DB),
            write_policy=WritePolicy(default="deny"),
        )
        self.app = BridgeApp(cfg)
        pubs: list[tuple[str, str]] = []

        async def cap(topic, payload, *, retain=False, qos=0):
            pubs.append((topic, payload))

        self.app._safe_pub = cap
        ep = Endpoint()
        await ep.start(port=0, bind="127.0.0.1", join_multicast=False)
        client = Client(ep, response_timeout=2.0, min_send_gap=0.0)
        try:
            now = time.time()
            for eojhex in self.class_codes + self.extra:
                eoj = Eoj.from_hex(eojhex)
                info = await client.interview(("127.0.0.1", SIM_PORT), eoj)
                self.assertTrue(info.values,
                                f"{eojhex}: sim interview got no values")
                await self.app._adopt("127.0.0.1", SIM_PORT, eoj, info, now)
            expected = len(self.class_codes) + len(self.extra)
            self.assertEqual(expected, 57)  # 55 dataset + 2 out-of-dataset
            self.assertEqual(len(self.app.devices), expected)

            for key, d in self.app.devices.items():
                specs = {s.epc: s for s in d["entities"]}
                # every EPC the device answers stays visible
                self.assertEqual(set(specs), set(GENERIC_GET),
                                 f"{key}: entity set drift")
                for epc, s in specs.items():
                    self.assertIsInstance(s.name, str)
                    self.assertTrue(s.name, f"{key} epc 0x{epc:02x} no name")
                    # read-only under default-deny: nothing settable
                    self.assertNotIn(s.kind, ("switch", "select", "number"),
                                     f"{key} epc 0x{epc:02x} writable?")

            # official common labels resolve for EVERY class (class file
            # first, superclass fallback -- measured: 0x0002 redefines 0x84
            # as 瞬時消費電力計測値, so equality per-label is class-specific;
            # the invariant is "official label, never the fallback name")
            for key, d in self.app.devices.items():
                for epc in (0x80, 0x84):
                    s = next(x for x in d["entities"] if x.epc == epc)
                    self.assertTrue(s.name and not s.name.startswith("EPC "),
                                    f"{key} 0x{epc:02x}: {s.name!r} not "
                                    "official")

            # the officially-undefined EPC keeps the honest fallback name
            # and a sensor config reaches discovery for it
            for key in ("127.0.0.1|0aff01", "127.0.0.1|011001"):
                d = self.app.devices[key]
                sa7 = next(s for s in d["entities"] if s.epc == 0xA7)
                self.assertEqual(sa7.name, "EPC 0xa7")
                self.assertEqual(sa7.kind, "sensor")
                uid = f"elgawa-127_0_0_1_{key.split('|')[1]}_a7"
                # non-empty payloads only: the cross-domain ghost guard
                # also pushes empty (retained-clear) configs for sibling
                # domain variants of the same uid
                cfgs = [p for p in pubs
                        if p[0].endswith(f"/{uid}/config") and p[1]]
                self.assertTrue(cfgs, f"{key}: no discovery config for 0xA7")
                payload = json.loads(cfgs[-1][1])
                self.assertIn("EPC 0xa7", payload.get("name", ""))

            # discovery configs published for every entity of every class
            for eojhex in self.class_codes + self.extra:
                uid_part = f"elgawa-127_0_0_1_{eojhex}_"
                got = [p for p in pubs
                       if p[0].startswith("homeassistant/")
                       and f"/{uid_part}" in p[0] and p[0].endswith("/config")]
                self.assertGreaterEqual(len(got), 4,
                                        f"{eojhex}: discovery configs {len(got)}")
        finally:
            await ep.aclose()


if __name__ == "__main__":
    unittest.main()
