"""Tests for the official MRA dataset loader (skipped without the dataset).

Fetch the dataset first:  python tools/fetch_mra.py
"""
from __future__ import annotations

import unittest

from elgawa.core.message import Eoj
from elgawa.spec.mra import DEFAULT_DIR, load

HAS_MRA = (DEFAULT_DIR / "devices").is_dir()


@unittest.skipUnless(HAS_MRA, "MRA dataset absent (run tools/fetch_mra.py)")
class MraLoaderTest(unittest.TestCase):
    def setUp(self) -> None:
        self.mra = load()
        self.assertIsNotNone(self.mra)
        self.ac = Eoj(0x01, 0x30, 0x01)  # home air conditioner
        self.light = Eoj(0x02, 0x90, 0x01)  # general lighting
        self.meter = Eoj(0x02, 0x80, 0x01)  # watt-hour meter

    def test_class_names(self) -> None:
        self.assertEqual(self.mra.class_name(self.ac), "家庭用エアコン")
        self.assertEqual(self.mra.class_name(self.meter), "電力量メータ")
        self.assertIsNone(self.mra.class_name(Eoj(0x0F, 0x02, 0x01)))

    def test_property_names_device_then_superclass(self) -> None:
        self.assertEqual(self.mra.prop_name(self.ac, 0x80), "動作状態")
        # 0xB3 is AC-specific (temperature setting), absent from superclass
        self.assertEqual(self.mra.prop_name(self.ac, 0xB3), "温度設定値")
        # 0x81 installation location comes from the superclass
        self.assertEqual(self.mra.prop_name(self.ac, 0x81), "設置場所")

    def test_latest_release_entry_preferred(self) -> None:
        # 0x90 on the AC is "ONタイマ予約設定" in the current spec, not the
        # old temperature setting; entries keep only current semantics.
        name = self.mra.prop_name(self.ac, 0x90)
        self.assertIsNotNone(name)
        self.assertNotEqual(name, "空調設定値")

    def test_enum_labels(self) -> None:
        # home air conditioner 0x80 uses the 0x30/0x31 encoding (spec):
        # 0x30=ON, 0x31=OFF — validated against a real air conditioner.
        self.assertEqual(self.mra.describe(self.ac, 0x80, b"\x30"), "ON")
        self.assertEqual(self.mra.describe(self.ac, 0x80, b"\x31"), "OFF")
        # swing setting enum inside oneOf-style property
        self.assertEqual(self.mra.describe(self.ac, 0xA3, b"\x31"), "OFF")
        self.assertEqual(self.mra.describe(self.ac, 0xA3, b"\x41"), "上下")
        # unknown value -> no label
        self.assertIsNone(self.mra.describe(self.ac, 0x80, b"\x77"))

    def test_probe_candidates(self) -> None:
        cands = self.mra.probe_candidates(self.meter)
        self.assertTrue(cands)
        self.assertIn(0x80, cands)  # operation status (required get)
        self.assertNotIn(0x9D, cands)  # map EPCs never probed
        # unknown classes (e.g. HEMS gateway, absent from the MRA device
        # set) still get the superclass common-EPC candidates
        unknown = self.mra.probe_candidates(Eoj(0x0F, 0x02, 0x01))
        self.assertIn(0x80, unknown)
        self.assertNotIn(0xB3, unknown)  # AC-specific, not superclass


if __name__ == "__main__":
    unittest.main()
