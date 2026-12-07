"""Unit tests for entity mapping and HA discovery payload builders."""
from __future__ import annotations

import json
import os
import asyncio
import time
import unittest
from decimal import Decimal

from elgawa.app.bridge import BridgeApp
from elgawa.config import (
    Config, DiscoveryConfig, EchonetConfig, MqttConfig, StorageConfig,
    WritePolicy,
)
from elgawa.core.esv import Esv
from elgawa.core.message import Eoj
from elgawa.ha.payloads import (
    bridge_button_config, climate_config, discovery_config, fan_config,
    refresh_button_config, topic_climate, topic_state,
)
from elgawa.mapping.entities import (
    climate_spec, EntitySpec, entities_for_device, fan_spec, poll_tiers,
    render_value, scaled_sensor_value, vendor_field_specs,
)
from elgawa.spec.mra import load as load_mra
from elgawa.spec.names import class_name


class FakeMra:
    """duck-typed MRA covering the calls entities_for_device/render_value make"""

    def __init__(self, on_off: dict[int, tuple[bytes, bytes]] | None = None,
                 enums: dict[int, list[tuple[bytes, str]]] | None = None,
                 numbers: dict[int, dict] | None = None,
                 settable: set[int] | None = None) -> None:
        self._on_off = on_off or {}
        self._enums = enums or {}
        self._numbers = numbers or {}
        self._settable = settable  # None = every EPC settable (legacy)

    def prop_name(self, eoj, epc):
        return "動作状態" if epc == 0x80 else None

    def class_name(self, eoj):
        return "空気清浄機"

    def encode_label(self, eoj, epc, label):
        pair = self._on_off.get(epc)
        if pair:
            return pair[0] if label.upper() == "ON" else pair[1]
        for code, lbl in self._enums.get(epc, []):
            if lbl == label:
                return code
        return None

    def describe(self, eoj, epc, edt):
        pair = self._on_off.get(epc)
        if pair and len(edt) == 1:
            if edt == pair[0]:
                return "ON"
            if edt == pair[1]:
                return "OFF"
        for code, lbl in self._enums.get(epc, []):
            if code == edt:
                return lbl
        return None

    # -- actionable-entity surface (mirrors real Mra method shapes) ---------
    def settable(self, eoj, epc):
        return True if self._settable is None else epc in self._settable

    def enum_table(self, eoj, epc):
        return self._enums.get(epc) or None

    def number_table(self, eoj, epc):
        return self._numbers.get(epc) or None

    def prop(self, eoj, epc):
        return None  # FakeMra carries no full props; real-MRA tests use load()

    def data_shape(self, eoj, epc):
        return None


class MappingTests(unittest.TestCase):
    def setUp(self) -> None:
        self.eoj = Eoj(0x01, 0x35, 0x01)
        self.policy = WritePolicy(default="deny", allow_classes={"0x0135": [0x80]})

    def test_allowed_boolean_epc_becomes_switch(self) -> None:
        mra = FakeMra({0x80: (b"\x30", b"\x31")})
        ents = entities_for_device("192.0.2.2", self.eoj, [0x80, 0x81, 0x9D, 0xB0],
                                   self.policy, mra)
        kinds = {e.epc: e.kind for e in ents}
        self.assertEqual(kinds.get(0x80), "switch")
        self.assertEqual(kinds.get(0x81), "sensor")
        self.assertNotIn(0x9D, kinds)  # map EPC never surfaces as entity
        sw = next(e for e in ents if e.epc == 0x80)
        self.assertEqual((sw.on_code, sw.off_code), (b"\x30", b"\x31"))
        self.assertEqual(sw.name, "動作状態")

    def test_denied_epc_stays_sensor_even_with_on_off(self) -> None:
        mra = FakeMra({0x80: (b"\x30", b"\x31")})
        ents = entities_for_device("10.0.0.1", self.eoj, [0x80],
                                   WritePolicy(default="deny"), mra)
        self.assertEqual(ents[0].kind, "sensor")

    def test_allowed_without_boolean_codes_stays_sensor(self) -> None:
        mra = FakeMra()  # no ON/OFF enum for 0xBB
        ents = entities_for_device("10.0.0.1", self.eoj, [0xBB],
                                   WritePolicy(default="allow"), mra)
        self.assertEqual(ents[0].kind, "sensor")
        self.assertEqual(ents[0].name, "EPC 0xbb")

    def test_render_value(self) -> None:
        mra = FakeMra({0x80: (b"\x30", b"\x31")})
        self.assertEqual(render_value(mra, self.eoj, 0x80, b"\x31"), "OFF")
        self.assertEqual(render_value(None, self.eoj, 0xE0, b"\x00\x01\x86\xa0"),
                         "100000")
        self.assertEqual(render_value(None, self.eoj, 0xF0, b"\xde\xad\xbe\xef\x01"),
                         "0xdeadbeef01")
        self.assertIsNone(render_value(mra, self.eoj, 0x80, b""))
        # 0x8A member id -> official 6-hex table form; 0x8C/0x8D are MRA
        # ASCII descriptors -> printed as text when printable (measured
        # model-number strings); non-printable falls back to hex
        self.assertEqual(render_value(None, self.eoj, 0x8A, b"\x00\x00\xaa"),
                         "0000AA")
        self.assertEqual(
            render_value(None, self.eoj, 0x8C, b"MODEL01\x00\x00\x00\x00\x00"),
            "MODEL01")
        self.assertEqual(
            render_value(None, self.eoj, 0x8D, b"\xde\xad\xbe\xef"),
            "0xdeadbeef")


class SettableEntityTests(unittest.TestCase):
    """Policy-allowed EPCs become actionable select/number entities
    when MRA (or the device Set map) says they can be written."""

    def setUp(self) -> None:
        self.eoj = Eoj(0x01, 0x30, 0x01)
        self.policy = WritePolicy(default="deny", allow_classes={
            "0x0130": [0x80, 0x8F, 0xA0, 0xB0, 0xB3, 0xBB]})
        self.mra = FakeMra(
            on_off={0x80: (b"\x30", b"\x31")},
            enums={0x8F: [(b"\x41", "節電動作中"), (b"\x42", "通常動作中")],
                   0xB0: [(b"\x41", "自動"), (b"\x42", "冷房"),
                          (b"\x43", "暖房")],
                   0xA0: [(b"\x41", "風量自動設定"), (b"\x31", "レベル1"),
                          (b"\x32", "レベル2")],
                   0xBB: [(b"\x41", "同じ"), (b"\x42", "同じ")]},
            numbers={0xB3: {"min": 0, "max": 50, "unit": "Celsius",
                            "scale": 1, "signed": False, "byte_len": 1}})

    def _kinds(self, supported, set_epcs=None):
        ents = entities_for_device("192.0.2.21", self.eoj, supported,
                                   self.policy, self.mra, set_epcs)
        return {e.epc: e for e in ents}

    def test_allowed_enum_epc_becomes_select(self) -> None:
        specs = self._kinds([0x8F, 0xB0, 0xB3, 0xA0])
        self.assertEqual(specs[0xB0].kind, "select")
        self.assertEqual(specs[0xB0].codes,
                         {b"\x41": "自動", b"\x42": "冷房", b"\x43": "暖房"})
        # mixed enum+level schema (風量設定) also lands as select
        self.assertEqual(specs[0xA0].kind, "select")
        self.assertIn(b"\x41", specs[0xA0].codes)
        self.assertIn(b"\x31", specs[0xA0].codes)  # mechanical レベル1 row

    def test_allowed_numeric_epc_becomes_number(self) -> None:
        specs = self._kinds([0xB3])
        sp = specs[0xB3]
        self.assertEqual(sp.kind, "number")
        self.assertEqual((sp.num_min, sp.num_max, sp.num_len), (0, 50, 1))
        self.assertEqual(sp.unit, "°C")
        self.assertEqual(sp.device_class, "temperature")

    def test_device_set_map_gates_interactivity(self) -> None:
        # device answered the Set map: only its listed EPCs go actionable
        specs = self._kinds([0x8F, 0xB0, 0xB3], set_epcs={0x80, 0xB0})
        self.assertEqual(specs[0xB0].kind, "select")
        self.assertEqual(specs[0x8F].kind, "sensor")
        self.assertEqual(specs[0xB3].kind, "sensor")

    def test_mra_settable_false_stays_sensor(self) -> None:
        mra = FakeMra(enums={0xB0: [(b"\x41", "自動"), (b"\x42", "冷房")]},
                      settable=set())
        ents = entities_for_device("10.0.0.1", self.eoj, [0xB0],
                                   self.policy, mra, None)
        self.assertEqual(ents[0].kind, "sensor")

    def test_policy_denied_stays_sensor(self) -> None:
        ents = entities_for_device("10.0.0.1", self.eoj, [0xB0],
                                   WritePolicy(default="deny"), self.mra, None)
        self.assertEqual(ents[0].kind, "sensor")

    def test_duplicate_labels_stay_sensor(self) -> None:
        # an option list whose labels are not unique cannot mirror the
        # state payload -- keep the read-only sensor instead (never guess)
        specs = self._kinds([0xBB])
        self.assertEqual(specs[0xBB].kind, "sensor")

    def test_switch_beats_select_on_80(self) -> None:
        specs = self._kinds([0x80])
        self.assertEqual(specs[0x80].kind, "switch")

    # -- 2026-11-20 "*" wildcard (user: expose everything the device's
    #    Options say Set-able; the device's own Set map is the authority) --
    def test_star_map_membership_makes_actionable_without_explicit_epc(self) -> None:
        mra = FakeMra(enums={0xE4: [(b"\x41", "入"), (b"\x42", "切")]})
        policy = WritePolicy(default="deny",
                             allow_classes={"0x0130": [-1]})  # parsed "*"
        ents = entities_for_device("10.0.0.1", self.eoj, [0xE4], policy,
                                   mra, set_epcs={0xE4})
        self.assertEqual(ents[0].kind, "select")
        self.assertEqual(ents[0].codes, {b"\x41": "入", b"\x42": "切"})

    def test_star_requires_map_membership(self) -> None:
        mra = FakeMra(enums={0xBB: [(b"\x41", "x"), (b"\x42", "y")]})
        policy = WritePolicy(default="deny",
                             allow_classes={"0x0130": [-1]})
        ents = entities_for_device("10.0.0.1", self.eoj, [0xBB], policy,
                                   mra, set_epcs={0x80})
        self.assertEqual(ents[0].kind, "sensor")  # map does not list 0xBB

    def test_star_map_authority_beats_mra_settable(self) -> None:
        # Device Set map lists an EPC while the class
        # accessRule is silent -- map wins, labels still come from MRA only
        mra = FakeMra(enums={0xE3: [(b"\x41", "自動入"), (b"\x42", "自動切")]},
                      settable=set())
        policy = WritePolicy(default="deny",
                             allow_classes={"0x0130": [-1]})
        ents = entities_for_device("10.0.0.1", self.eoj, [0xE3], policy,
                                   mra, set_epcs={0xE3})
        self.assertEqual(ents[0].kind, "select")

    def test_set_only_epc_gets_select_without_value(self) -> None:
        # V2H 0xD7-style: listed in the Set map, never readable (no value)
        # -> options-only select, state unknown until/unless ever read
        mra = FakeMra(enums={0xD7: [(b"\x41", "実行"), (b"\x42", "取りやめ")]})
        policy = WritePolicy(default="deny",
                             allow_classes={"0x0130": [-1]})
        ents = entities_for_device("10.0.0.1", self.eoj, [], policy, mra,
                                   set_epcs={0xD7}, values={})
        self.assertEqual(ents[0].epc, 0xD7)
        self.assertEqual(ents[0].kind, "select")

    def test_single_option_enum_becomes_one_entry_select(self) -> None:
        # 2026-11-20 11:5x user: single-option faces must show as a
        # 1-entry list, not a hex box (0xD7/0xD9 reset, 0xD0 buzzer)
        mra = FakeMra(enums={0xD0: [(b"\x41", "ブザー音発生")]})
        policy = WritePolicy(default="deny",
                             allow_classes={"0x0130": [-1]})
        ents = entities_for_device("192.0.2.22", self.eoj, [0xD0], policy,
                                   mra, set_epcs={0xD0},
                                   values={0xD0: b"\x00"})
        sp = ents[0]
        self.assertEqual(sp.kind, "select")
        self.assertEqual(sp.codes, {b"\x41": "ブザー音発生"})
        # idle value 0x00 carries no official label -> unknown state is
        # the honest outcome (no invented "切" label)
        self.assertNotIn(b"\x00", sp.codes)

    def test_star_vendor_set_only_unknown_width_is_placeholder(self) -> None:
        # Set-map-listed vendor EPC with no read
        # value -> shown, but NO blind write (raw_write stays False)
        policy = WritePolicy(default="deny",
                             allow_classes={"0x0130": [-1]})
        ents = entities_for_device("10.0.0.1", self.eoj, [0xFA], policy,
                                   None, set_epcs={0xFA}, values={})
        self.assertEqual(ents[0].kind, "sensor")
        self.assertFalse(ents[0].raw_write)

    def test_star_mapless_mra_settable_gets_spec_pinned_text(self) -> None:
        # A measured map-less AC never answered a Set map: MRA accessRule is the
        # authority; 0x92 (time_2_255) has no enum/number branch so it
        # lands as text with width pinned from the SPEC size (never
        # guessed): values stay empty here on purpose.
        from elgawa.spec.mra import load as load_mra
        mra = load_mra()
        if mra is None:
            self.skipTest("MRA dataset not installed")
        policy = WritePolicy(default="deny",
                             allow_classes={"0x0130": [-1]})
        ents = entities_for_device("192.0.2.20", self.eoj, [0x92], policy,
                                   mra, set_epcs=None, values={})
        self.assertEqual(ents[0].kind, "text")
        self.assertEqual(ents[0].hex_len, 2)

    def test_select_state_is_the_option_label(self) -> None:
        specs = self._kinds([0xB0])
        sp = specs[0xB0]
        # state map == option table: the label published as state is always
        # one of the options (what HA select requires)
        self.assertEqual(sp.codes[b"\x42"], "冷房")
        self.assertIn(sp.codes[b"\x42"], list(sp.codes.values()))


class RealMraSettableTests(unittest.TestCase):
    """Option/bound tables come out of the REAL MRA 1.4 dataset:
    official labels only, 0x40 その他 / 0xFD 不明 excluded, level ranges
    labeled mechanically, and the device's own Set map respected."""

    @classmethod
    def setUpClass(cls) -> None:
        from elgawa.spec.mra import load as load_mra
        cls.mra = load_mra()
        if cls.mra is None:
            raise unittest.SkipTest("MRA dataset not installed")
        cls.ac = Eoj(0x01, 0x30, 0x01)

    def test_enum_table_official_labels_only(self) -> None:
        table = dict(self.mra.enum_table(self.ac, 0xB0))
        self.assertEqual(table[bytes.fromhex("41")], "自動")
        self.assertEqual(table[bytes.fromhex("42")], "冷房")
        self.assertNotIn(bytes.fromhex("40"), table)  # 'other' is a read state

    def test_level_schema_mechanically_labeled(self) -> None:
        table = dict(self.mra.enum_table(self.ac, 0xA0))
        self.assertEqual(table[bytes.fromhex("41")], "風量自動設定")
        self.assertEqual(table[bytes.fromhex("31")], "レベル1")
        self.assertEqual(table[bytes.fromhex("38")], "レベル8")
        self.assertNotIn(bytes.fromhex("30"), table)

    def test_number_bounds_from_definition(self) -> None:
        num = self.mra.number_table(self.ac, 0xB3)
        self.assertEqual((num["min"], num["max"], num["byte_len"]),
                         (0, 50, 1))
        self.assertEqual(num["unit"], "Celsius")

    def test_device_map_intersection_kinds(self) -> None:
        # readable EPCs + the device's own Set map
        readable = [0x80, 0x81, 0x88, 0x8f, 0x93, 0xa0, 0xa3, 0xb0, 0xb3]
        set_map = {0x80, 0x81, 0x8f, 0x93, 0xa0, 0xa3, 0xb0, 0xb3}
        policy = WritePolicy(default="deny", allow_classes={
            "0x0130": [0x80, 0x8f, 0xa0, 0xa1, 0xa3, 0xa4, 0xa5, 0xb0, 0xb3]})
        specs = {e.epc: e for e in entities_for_device(
            "192.0.2.21", self.ac, readable, policy, self.mra, set_map)}
        self.assertEqual(specs[0x80].kind, "switch")
        for epc in (0x8F, 0xA0, 0xA3, 0xB0):
            self.assertEqual(specs[epc].kind, "select", hex(epc))
        self.assertEqual(specs[0xB3].kind, "number")
        self.assertEqual(specs[0x93].kind, "sensor")  # not in policy list
        self.assertEqual(specs[0x81].kind, "sensor")  # read-only by policy

    def test_map_less_falls_back_to_mra(self) -> None:
        # map-less node answers only the Inf map -> set_epcs None; MRA accessRule
        # is the authority then (0xA1 風向自動設定: set optional -> select)
        policy = WritePolicy(default="deny", allow_classes={
            "0x0130": [0xa1]})
        specs = {e.epc: e for e in entities_for_device(
            "192.0.2.20", self.ac, [0xa1], policy, self.mra, None)}
        self.assertEqual(specs[0xA1].kind, "select")
        table = specs[0xA1].codes
        self.assertEqual(table[bytes.fromhex("41")], "AUTO")


class PayloadTests(unittest.TestCase):
    def test_discovery_config_switch_and_sensor(self) -> None:
        eoj = Eoj(0x01, 0x35, 0x01)
        mra = FakeMra({0x80: (b"\x30", b"\x31")})
        policy = WritePolicy(default="deny", allow_classes={"0x0135": [0x80]})
        ents = entities_for_device("192.0.2.2", eoj, [0x80, 0xB0], policy, mra)
        base, prefix = "elgawa", "homeassistant"
        bridge = f"{base}/availability"

        topics = {}
        for spec in ents:
            topic, payload = discovery_config(spec, "192.0.2.2", eoj, base, prefix,
                                              "空気清浄機 #01 (192.0.2.2)",
                                              "ECHONET Lite 0x0135", bridge)
            topics[spec.epc] = (topic, json.loads(payload))

        t_sw, sw = topics[0x80]
        self.assertEqual(t_sw, f"homeassistant/switch/elgawa/{sw['unique_id']}/config")
        self.assertEqual(sw["command_topic"], "elgawa/192.0.2.2/013501/80/set")
        self.assertEqual(sw["state_topic"], topic_state(base, "192.0.2.2", eoj, 0x80))
        self.assertEqual((sw["payload_on"], sw["payload_off"]), ("ON", "OFF"))
        self.assertNotIn("icon", sw)  # icon made HA drop switch configs (2026-11-16 e2e)
        self.assertEqual([a["topic"] for a in sw["availability"]],
                         ["elgawa/availability", "elgawa/192.0.2.2/013501/availability"])
        self.assertEqual(sw["availability_mode"], "all")
        self.assertEqual(sw["device"]["identifiers"], ["elgawa:192.0.2.2:013501"])
        self.assertEqual(sw["device"]["name"], "空気清浄機 #01 (192.0.2.2)")

        _t_sensor, sen = topics[0xB0]
        self.assertNotIn("command_topic", sen)
        self.assertEqual(sen["state_topic"], "elgawa/192.0.2.2/013501/b0/state")
        # unique ids are ip+EOJ+epc based (D5 identity)
        self.assertTrue(sw["unique_id"].startswith("elgawa-192_0_2_2_013501_80"))

    def test_refresh_and_bridge_button_configs(self) -> None:
        eoj = Eoj(0x01, 0x35, 0x01)
        t, p = refresh_button_config(
            "192.0.2.2", eoj, "elgawa", "homeassistant",
            "空気清浄機 #01 (192.0.2.2)", "ECHONET Lite 0x0135",
            "elgawa/availability")
        b = json.loads(p)
        self.assertEqual(
            t, "homeassistant/button/elgawa/elgawa-192_0_2_2_013501_refresh/config")
        self.assertEqual(b["command_topic"], "elgawa/192.0.2.2/013501/refresh")
        self.assertNotIn("icon", b)  # icon key quirk guard applies everywhere
        self.assertEqual(b["device"]["identifiers"], ["elgawa:192.0.2.2:013501"])
        self.assertEqual([a["topic"] for a in b["availability"]],
                         ["elgawa/availability",
                          "elgawa/192.0.2.2/013501/availability"])
        t2, p2 = bridge_button_config(
            "rescan", "ECHONET 再スキャン", "elgawa", "homeassistant",
            "elgawa/availability")
        b2 = json.loads(p2)
        self.assertEqual(t2, "homeassistant/button/elgawa/elgawa-bridge-rescan/config")
        self.assertEqual(b2["command_topic"], "elgawa/cmd/rescan")
        self.assertEqual(b2["device"]["identifiers"], ["elgawa-bridge"])


class _Prop:
    def __init__(self, inf: str | None) -> None:
        self.access = {"get": "required", "set": "notApplicable"}
        if inf is not None:
            self.access["inf"] = inf


class TierMra:
    """MRA duck that only answers prop() for poll_tiers."""

    def __init__(self, infos: dict[int, str | None]) -> None:
        self._infos = infos

    def prop(self, eoj, epc):
        if epc not in self._infos:  # unknown to MRA (vendor EPC)
            return None
        return _Prop(self._infos[epc])


class SettablePayloadTests(unittest.TestCase):
    """Discovery configs for HA select/number platforms, universally
    supported keys only (icon-drop quirk memory -- no exotic keys)."""

    def test_select_config(self) -> None:
        eoj = Eoj(0x01, 0x30, 0x01)
        mra = FakeMra(enums={0xB0: [(b"\x41", "自動"), (b"\x42", "冷房"),
                                    (b"\x43", "暖房")]})
        policy = WritePolicy(default="allow")
        sp = next(e for e in entities_for_device("10.0.0.1", eoj, [0xB0],
                                                 policy, mra, None)
                  if e.epc == 0xB0)
        topic, raw = discovery_config(sp, "10.0.0.1", eoj, "elgawa",
                                      "homeassistant", "d", "m",
                                      "elgawa/availability")
        self.assertIn("/select/", topic)
        self.assertIn(sp.uid, topic)
        payload = json.loads(raw)
        self.assertEqual(payload["options"], ["自動", "冷房", "暖房"])
        self.assertEqual(payload["command_topic"],
                         "elgawa/10.0.0.1/013001/b0/set")
        self.assertEqual(payload["state_topic"],
                         "elgawa/10.0.0.1/013001/b0/state")
        self.assertNotIn("icon", payload)
        self.assertNotIn("payload_on", payload)

    def test_number_config(self) -> None:
        eoj = Eoj(0x01, 0x30, 0x01)
        mra = FakeMra(numbers={0xB3: {"min": 0, "max": 50, "unit": "Celsius",
                                      "scale": 0.5, "signed": False,
                                      "byte_len": 1}})
        sp = next(e for e in entities_for_device("10.0.0.1", eoj, [0xB3],
                                                 WritePolicy(default="allow"),
                                                 mra, None)
                  if e.epc == 0xB3)
        topic, raw = discovery_config(sp, "10.0.0.1", eoj, "elgawa",
                                      "homeassistant", "d", "m",
                                      "elgawa/availability")
        self.assertIn("/number/", topic)
        payload = json.loads(raw)
        self.assertEqual((payload["min"], payload["max"], payload["step"]),
                         (0.0, 25.0, 0.5))
        self.assertEqual(payload["unit_of_measurement"], "°C")
        self.assertEqual(payload["device_class"], "temperature")
        self.assertEqual(payload["command_topic"],
                         "elgawa/10.0.0.1/013001/b3/set")
        self.assertNotIn("icon", payload)


class VendorRawTests(unittest.TestCase):
    """Vendor EPCs the device lists in its OWN Set map get a raw
    write path (HA text entity for <=49-byte values, sensor+raw_write for
    longer). MRA-defined multi-byte STRUCT props (data type "object",
    e.g. EcoCute 0xB9 solar utilization time HHMMx2) round-trip the same
    exact-hex way, still gated by the device's own Set map + policy."""

    def setUp(self) -> None:
        self.eoj = Eoj(0x01, 0x35, 0x01)
        self.policy = WritePolicy(default="deny", allow_classes={
            "0x0135": [0x80, 0xA0, 0xF1, 0xF2]})

    def test_phase_b_struct_epc_becomes_text(self) -> None:
        # EcoCute 0x02A601: b0/b6/b8 (1B enums) -> selects via the normal
        # interactive path; b9 (MRA object start/end time) -> exact-hex text.
        from elgawa.spec.mra import load as load_mra
        eoj = Eoj(0x02, 0xA6, 0x01)
        pol = WritePolicy(default="deny",
                          allow_classes={"0x02a6": [0xB0, 0xB6, 0xB8, 0xB9]})
        ents = entities_for_device(
            "192.0.2.31", eoj, [0xB0, 0xB6, 0xB8, 0xB9], pol, load_mra(),
            set_epcs={0xB0, 0xB6, 0xB8, 0xB9},
            values={0xB0: b"\x41", 0xB6: b"\x42", 0xB8: b"\x42",
                    0xB9: bytes.fromhex("09001500")})
        specs = {e.epc: e for e in ents}
        for epc in (0xB0, 0xB6, 0xB8):
            self.assertEqual(specs[epc].kind, "select", hex(epc))
        self.assertEqual((specs[epc := 0xB9].kind, specs[epc].hex_len),
                         ("text", 4))

    def test_phase_b_struct_needs_set_map_and_policy(self) -> None:
        # no Set map entry -> read-only sensor; policy deny -> same.
        from elgawa.spec.mra import load as load_mra
        eoj = Eoj(0x02, 0xA6, 0x01)
        vals = {0xB9: bytes.fromhex("09001500")}
        pol = WritePolicy(default="deny",
                          allow_classes={"0x02a6": [0xB0, 0xB6, 0xB8, 0xB9]})
        ents = entities_for_device("10.0.0.1", eoj, [0xB9], pol, load_mra(),
                                   set_epcs=set(), values=vals)
        self.assertEqual(ents[0].kind, "sensor")
        self.assertFalse(ents[0].raw_write)
        ents = entities_for_device(
            "10.0.0.1", eoj, [0xB9], WritePolicy(default="deny",
                                                 allow_classes={}),
            load_mra(), set_epcs={0xB9}, values=vals)
        self.assertEqual(ents[0].kind, "sensor")
        self.assertFalse(ents[0].raw_write)

    def test_short_vendor_settable_becomes_text(self) -> None:
        vals = {0xF1: bytes(16), 0xF2: bytes(64)}
        ents = entities_for_device("192.0.2.2", self.eoj,
                                   [0xF1, 0xF2, 0xF0], self.policy, None,
                                   set_epcs={0x80, 0xA0, 0xF1, 0xF2},
                                   values=vals)
        specs = {e.epc: e for e in ents}
        self.assertEqual(specs[0xF1].kind, "text")
        self.assertEqual(specs[0xF1].hex_len, 16)
        self.assertEqual(specs[0xF2].kind, "sensor")
        self.assertTrue(specs[0xF2].raw_write)
        # F0 readable but NOT in the device Set map -> read-only sensor
        self.assertEqual(specs[0xF0].kind, "sensor")
        self.assertFalse(specs[0xF0].raw_write)

    def test_no_set_map_means_no_raw_path(self) -> None:
        ents = entities_for_device("10.0.0.1", self.eoj, [0xF1],
                                   self.policy, None, set_epcs=None,
                                   values={0xF1: bytes(8)})
        self.assertEqual(ents[0].kind, "sensor")
        self.assertFalse(ents[0].raw_write)

    def test_mra_defined_unformattable_epc_becomes_hex_text(self) -> None:
        from elgawa.spec.mra import load as load_mra
        mra = load_mra()
        if mra is None:
            self.skipTest("MRA dataset not installed")
        # 0x81 設置場所: MRA superclass raw_1 shape (no enum to describe),
        # listed in the device's OWN Set map -> since 2026-11-20 the device map's
        # authority wins and the prop gets the exact-hex text round-trip
        # (width pinned from the observed 1-byte value).
        ents = entities_for_device("192.0.2.2", self.eoj, [0x81],
                                   WritePolicy(default="deny",
                                               allow_classes={"0x0135":
                                                              [0x81]}),
                                   mra, set_epcs={0x81},
                                   values={0x81: b"\x00"})
        self.assertEqual(ents[0].kind, "text")
        self.assertEqual(ents[0].hex_len, 1)
        self.assertFalse(ents[0].raw_write)

    def test_text_discovery_config_shape(self) -> None:
        sp = next(e for e in entities_for_device(
            "10.0.0.1", self.eoj, [0xF1], self.policy, None,
            set_epcs={0xF1}, values={0xF1: bytes(16)}) if e.epc == 0xF1)
        topic, raw = discovery_config(sp, "10.0.0.1", self.eoj, "elgawa",
                                      "homeassistant", "d", "m",
                                      "elgawa/availability")
        self.assertIn("/text/", topic)
        payload = json.loads(raw)
        self.assertEqual(payload["min"], 34)
        self.assertEqual(payload["max"], 34)
        self.assertEqual(payload["pattern"], "^0x[0-9a-fA-F]{32}$")
        self.assertEqual(payload["command_topic"],
                         "elgawa/10.0.0.1/013501/f1/set")
        self.assertNotIn("icon", payload)


    def test_client_merges_operator_extras(self) -> None:
        from elgawa.net.endpoint import Endpoint
        from elgawa.net.discovery import Client
        from elgawa.spec.mra import load as load_mra
        mra = load_mra()
        if mra is None:
            self.skipTest("MRA dataset not installed")
        cl = Client(Endpoint(), extra_probe={0x0130: (0xF0, 0xF2)})
        cands = cl._candidates(Eoj(0x01, 0x30, 0x01), mra)
        self.assertIn(0xF0, cands)
        self.assertEqual(cands.count(0xF0), 1)
        # the lookup key is the full GGKK class code, not the bare klass
        self.assertEqual(cl._candidates(Eoj(0x02, 0x30, 0x01), mra).count(0xF0),
                         0)


class TierTests(unittest.TestCase):
    def setUp(self) -> None:
        self.eoj = Eoj(0x01, 0x35, 0x01)

    def test_notification_flags_split_tiers(self) -> None:
        mra = TierMra({
            0x80: "required",         # pushes on change -> slow safety net
            0xb3: "optional",         # may or may not push -> fast
            0x86: "notApplicable",    # never pushes -> fast
            0xf3: None,               # vendor EPC, unknown -> slow (load)
            0x82: "notApplicable",    # static descriptor -> never polled
            0x9F: "notApplicable",    # property map -> never polled
        })
        fast, slow = poll_tiers(mra, self.eoj, [0x80, 0x82, 0x86, 0x9F, 0xb3, 0xf3])
        self.assertEqual(fast, [0x86, 0xb3])
        self.assertEqual(slow, [0x80, 0xf3])

    def test_no_mra_conservative_all_slow(self) -> None:
        fast, slow = poll_tiers(None, self.eoj, [0x80, 0xB3])
        self.assertEqual(fast, [])
        self.assertEqual(slow, [0x80, 0xB3])


class _FakeResp:
    pass


class _RMsg:
    def __init__(self, esv: int, props: list["_RProp"]) -> None:
        self.esv = esv
        self.props = props


class _RProp:
    def __init__(self, epc: int, error_code: int | None = None) -> None:
        self.epc = epc
        self.error_code = error_code


class _FakeClient:
    def __init__(self) -> None:
        self.reads: list[tuple[list[int], str]] = []
        self.probes: list[bool] = []
        self.scans = 0
        self.requests: list[tuple] = []
        self.set_props: list[list[tuple[int, bytes]]] = []
        self.replies: list[tuple[int, int | None] | None] = []
        self.msets: list[tuple] = []
        self.set_replies: list[tuple[int, int | None] | None] = []
        self.read_val = b"\x30"

    async def _read_epcs(self, addr, eoj, epcs, info, probing=False, mode="unicast"):
        self.reads.append((sorted(epcs), mode))
        self.probes.append(probing)
        if self.read_val is not None:
            info.values = {e: self.read_val for e in epcs}
        return mode

    async def scan(self, addrs, **kw):
        self.scans += 1
        self.last_addrs = list(addrs)
        return {}

    async def request(self, addr, eoj, esv, props, seoj=None, timeout=None):
        self.requests.append((addr, esv, [p.epc for p in props]))
        if esv == Esv.SET_C:
            self.set_props.append([(p.epc, p.edt) for p in props])
        if not self.replies:
            return None
        r = self.replies.pop(0)
        if r is None:
            return None
        return (_RMsg(r[0], [_RProp(props[0].epc, r[1])]), addr)

    async def request_multicast(self, eoj, esv, props, src_ip=None, seoj=None,
                                timeout=None):
        self.msets.append((eoj.hex(), esv, [p.epc for p in props], src_ip))
        if not self.set_replies:
            return None
        r = self.set_replies.pop(0)
        if r is None:
            return None
        return (_RMsg(r[0], [_RProp(props[0].epc, r[1])]), ("224.0.23.0", 3610))


class _Spec:
    def __init__(self, epc: int, kind: str, on_code: bytes, off_code: bytes) -> None:
        self.epc = epc
        self.kind = kind
        self.on_code = on_code
        self.off_code = off_code


class PollTierTests(unittest.IsolatedAsyncioTestCase):
    DB = "var/tmp_poll_tier_test.sqlite3"

    def setUp(self) -> None:
        cfg = Config(
            mqtt=MqttConfig(host="127.0.0.1"),
            echonet=EchonetConfig(poll_interval_s=300, poll_fast_s=60,
                                  set_min_gap_s=0.0),
            storage=StorageConfig(db_path=self.DB),
        )
        self.app = BridgeApp(cfg)
        self.app.client = _FakeClient()
        eoj = Eoj(0x01, 0x35, 0x01)
        self.key = "10.0.0.1|013501"
        self.app.devices[self.key] = {
            "ip": "10.0.0.1", "eoj": eoj, "port": 3610, "transport": "unicast",
            "values": {0x80: b"\x30", 0xb3: b"\x31", 0xc0: b"\x30"},
            "supported": [0x80, 0xb3, 0xc0], "entities": [],
            "tier_fast": [0xB3, 0xC0], "tier_slow": [0x80],
            "last_fast": 0.0, "last_slow": 0.0,
            "last_success": time.time(), "online": True,
        }

    def tearDown(self) -> None:
        self.app.registry.close()
        for suffix in ("", "-wal", "-shm"):
            try:
                os.remove(self.DB + suffix)
            except FileNotFoundError:
                pass

    def test_multicast_write_ambiguity_guard(self) -> None:
        # Multicast SET_C is EOJ-addressed; a multicast-transport
        # write must be refused while another adopted device shares the
        # exact EOJ (multiple ACs sharing 0x013001).
        app = self.app
        ac = Eoj(0x01, 0x30, 0x01)
        base = {"eoj": ac, "port": 3610, "values": {}, "supported": [0x80],
                "entities": [], "tier_fast": [], "tier_slow": [0x80],
                "last_fast": 0.0, "last_slow": 0.0,
                "last_success": time.time(), "online": True}
        app.devices["192.0.2.21|013001"] = {**base, "ip": "192.0.2.21",
                                              "transport": "unicast"}
        app.devices["192.0.2.20|013001"] = {**base, "ip": "192.0.2.20",
                                              "transport": "multicast"}
        # unicast-transport write is never ambiguous
        self.assertFalse(app._multicast_write_ambiguous("192.0.2.21", "013001"))
        # multicast write + EOJ-identical peer -> blocked
        self.assertTrue(app._multicast_write_ambiguous("192.0.2.20", "013001"))
        # other classes (setUp's 013501 air cleaner) unaffected
        self.assertFalse(app._multicast_write_ambiguous("10.0.0.1", "013501"))
        # peer gone -> multicast write allowed again
        del app.devices["192.0.2.21|013001"]
        self.assertFalse(app._multicast_write_ambiguous("192.0.2.20", "013001"))

    async def test_scan_seed_ips_reach_scan_targets(self) -> None:
        # Seed IPs must be sent unicast search frames by every scan
        # cycle (an AC silent on multicast, discoverable only
        # via unicast). Destination is ALWAYS the spec port (3610): the
        # remembered node port is where a node ANSWERED from, and some
        # firmwares answer from ephemeral sockets (e.g. :49153) -- routing
        # search frames there was a black hole and broke rediscovery.
        self.app.cfg.echonet.scan_seed_ips = ("10.0.0.8", "10.0.0.1")
        self.app.ports["10.0.0.1"] = 3610
        self.app.ports["10.0.0.8"] = 49153  # remembered answer port, must be ignored
        await self.app._scan_cycle()
        self.assertIn(("10.0.0.8", 3610), self.app.client.last_addrs)
        self.assertIn(("10.0.0.1", 3610), self.app.client.last_addrs)
        self.assertNotIn(("10.0.0.8", 49153), self.app.client.last_addrs)

    async def test_transport_reprobe_flips_stale_multicast_rows(self) -> None:
        # The old "unicast ignored" rows came from sending the interview
        # Get to the answer-source port (black hole). With request() now
        # falling back to the spec port, one maps-Get re-decides.
        app = self.app
        ac = Eoj(0x01, 0x30, 0x01)
        key = "192.0.2.20|013001"
        app.devices[key] = {
            "ip": "192.0.2.20", "eoj": ac, "port": 50324,
            "transport": "multicast", "values": {0x80: b"\x31"},
            "supported": [0x80], "entities": [],
            "tier_fast": [], "tier_slow": [0x80], "fast_s": 60,
            "last_fast": 0.0, "last_slow": 0.0, "last_any_get": 0.0,
            "last_success": time.time(), "online": True,
        }
        app.client.replies = [(Esv.GET_RES, None)]
        await app._reprobe_transport()
        self.assertEqual(app.devices[key]["transport"], "unicast")
        self.assertEqual(app.client.requests[-1][0][1], 50324)
        rows = {r["ip"] + "|" + r["eoj"]: r for r in app.registry.list_devices()}
        self.assertEqual(rows[key]["transport"], "unicast")
        # the 10.0.0.1 row from setUp was already unicast: untouched
        self.assertEqual(len(app.client.requests), 1)

    async def test_transport_reprobe_map_sna_4e_confirms_data_epc(self) -> None:
        app = self.app
        ac = Eoj(0x01, 0x30, 0x01)
        key = "192.0.2.22|013001"
        app.devices[key] = {
            "ip": "192.0.2.22", "eoj": ac, "port": 49153,
            "transport": "multicast", "values": {0x80: b"\x31"},
            "supported": [0x80], "entities": [],
            "tier_fast": [], "tier_slow": [0x80], "fast_s": 60,
            "last_fast": 0.0, "last_slow": 0.0, "last_any_get": 0.0,
            "last_success": time.time(), "online": True,
        }
        app.client.replies = [(Esv.GET_SNA, 0x4E), (Esv.GET_RES, None)]
        await app._reprobe_transport()
        self.assertEqual(app.devices[key]["transport"], "unicast")
        self.assertEqual([r[2] for r in app.client.requests], [[0x9F], [0x80]])

    async def test_transport_reprobe_silent_stays_multicast(self) -> None:
        app = self.app
        ac = Eoj(0x01, 0x30, 0x01)
        key = "192.0.2.20|013001"
        app.devices[key] = {
            "ip": "192.0.2.20", "eoj": ac, "port": 50324,
            "transport": "multicast", "values": {0x80: b"\x31"},
            "supported": [0x80], "entities": [],
            "tier_fast": [], "tier_slow": [0x80], "fast_s": 60,
            "last_fast": 0.0, "last_slow": 0.0, "last_any_get": 0.0,
            "last_success": time.time(), "online": True,
        }
        app.client.replies = []  # request -> None (both candidates silent)
        await app._reprobe_transport()
        self.assertEqual(app.devices[key]["transport"], "multicast")
        self.assertEqual(len(app.client.requests), 1)

    async def test_online_transition_triggers_transport_reprobe(self) -> None:
        # Wake-up re-check (when the boot-time reprobe
        # ran while the module slept, its Inf wake-up event needed a new
        # unicast test -- else transport stayed "multicast"). The
        # offline->online transition must re-probe immediately, while the
        # device is demonstrably awake.
        app = self.app
        ac = Eoj(0x01, 0x30, 0x01)
        key = "192.0.2.22|013001"
        app.devices[key] = {
            "ip": "192.0.2.22", "eoj": ac, "port": 49153,
            "transport": "multicast", "values": {0x80: b"\x31"},
            "supported": [0x80], "entities": [],
            "tier_fast": [], "tier_slow": [0x80], "fast_s": 60,
            "last_fast": 0.0, "last_slow": 0.0, "last_any_get": 0.0,
            "last_success": time.time(), "online": False,
        }
        app.client.replies = [(Esv.GET_RES, None)]
        await app._availability_sweep(time.time())
        for _ in range(4):
            await asyncio.sleep(0)
        self.assertEqual(app.devices[key]["transport"], "unicast")
        self.assertEqual(app.client.requests[-1][0][1], 49153)

    def _inject_ac(self, ip: str = "192.0.2.20", port: int = 50324,
                   transport: str = "multicast") -> str:
        ac = Eoj(0x01, 0x30, 0x01)
        key = f"{ip}|013001"
        self.app.devices[key] = {
            "ip": ip, "eoj": ac, "port": port, "transport": transport,
            "values": {0x80: b"\x31"}, "supported": [0x80],
            "entities": [_Spec(0x80, "switch", b"\x30", b"\x31")],
            "tier_fast": [], "tier_slow": [0x80], "fast_s": 0,
            "last_fast": 0.0, "last_slow": 0.0, "last_any_get": 0.0,
            "last_success": time.time(), "online": True,
        }
        self.app.cfg.write_policy.allow_classes = {"0x0130": [0x80]}
        return key

    def _audits(self) -> list[dict]:
        return self.app.registry.recent_audit(limit=10)

    async def test_set_multicast_device_unicast_first_readback_confirms(self) -> None:
        # Unicast SetC on a "multicast" device that never answers but
        # clearly EXECUTED (read-back shows the new state) -> ok-nores, and
        # the multicast group frame is never sent.
        key = self._inject_ac()
        self.app.client.replies = []          # unicast SetC: no answer
        self.app.client.read_val = b"\x30"    # read-back: actuated anyway
        await self.app._handle_set("192.0.2.20", "013001", "80", b"ON")
        self.assertEqual(self.app.client.msets, [])
        self.assertEqual(len(self.app.client.reads), 1)  # only the verify read
        self.assertEqual(self.app.devices[key]["values"][0x80], b"\x30")
        self.assertEqual(self.app.devices[key]["transport"], "multicast")
        self.assertTrue(any(a["result"] == "ok-nores" for a in self._audits()))

    async def test_set_multicast_device_guard_blocks_group_fallback(self) -> None:
        # unicast silent + read-back shows no actuation + an EOJ-identical
        # twin is adopted -> the multicast fallback frame stays unsent
        self._inject_ac()
        ac = Eoj(0x01, 0x30, 0x01)
        self.app.devices["192.0.2.21|013001"] = {
            "ip": "192.0.2.21", "eoj": ac, "port": 3610,
            "transport": "unicast", "values": {0x80: b"\x31"},
            "supported": [0x80], "entities": [],
            "tier_fast": [], "tier_slow": [0x80], "fast_s": 0,
            "last_fast": 0.0, "last_slow": 0.0, "last_any_get": 0.0,
            "last_success": time.time(), "online": True,
        }
        self.app.client.replies = []
        self.app.client.read_val = b"\x31"    # not actuated
        await self.app._handle_set("192.0.2.20", "013001", "80", b"ON")
        self.assertEqual(self.app.client.msets, [])
        self.assertTrue(any(a["result"] == "unicast-unconfirmed"
                            for a in self._audits()))

    async def test_set_group_fallback_when_no_eoj_twin(self) -> None:
        # same device but no twin sharing the EOJ: unicast silent, read-back
        # unchanged -> multicast SetC is safe (this device is the only holder)
        self._inject_ac()
        self.app.client.replies = []
        self.app.client.read_val = b"\x31"
        self.app.client.set_replies = [(Esv.SET_C_RES, None)]
        await self.app._handle_set("192.0.2.20", "013001", "80", b"ON")
        self.assertEqual(len(self.app.client.msets), 1)
        self.assertEqual(self.app.client.msets[0][0], "013001")
        self.assertEqual(self.app.client.msets[0][3], "192.0.2.20")
        self.assertTrue(any(a["result"] == "ok" for a in self._audits()))
        # exactly one GET round happened (the verify read-back is reused by
        # the ok tail -- no second read on this path)
        self.assertEqual(len(self.app.client.reads), 1)

    async def test_set_unicast_setcres_promotes_transport(self) -> None:
        key = self._inject_ac()
        self.app.client.replies = [(Esv.SET_C_RES, None)]
        await self.app._handle_set("192.0.2.20", "013001", "80", b"ON")
        self.assertEqual(self.app.devices[key]["transport"], "unicast")
        self.assertEqual(self.app.client.msets, [])
        self.assertEqual(self.app.client.requests[0][1], Esv.SET_C)
        self.assertTrue(any(a["result"] == "ok" for a in self._audits()))
        rows = {r["ip"] + "|" + r["eoj"]: r for r in self.app.registry.list_devices()}
        self.assertEqual(rows[key]["transport"], "unicast")

    async def test_set_unicast_row_silent_setc_readback_confirms(self) -> None:
        # A PROMOTED-unicast row answers
        # Gets but can stop answering SetC when its answer window closes --
        # yet still executes. Silent SetC must be confirmed by a read-back
        # (mode=unicast), classifying as ok-nores, never a raw no-response.
        key = self._inject_ac(transport="unicast", port=3610)
        self.app.client.replies = []          # SetC unanswered
        self.app.client.read_val = b"\x30"    # read-back shows actuation
        await self.app._handle_set("192.0.2.20", "013001", "80", b"ON")
        self.assertEqual(self.app.client.msets, [])
        self.assertEqual(self.app.client.reads[-1][1], "unicast")
        self.assertEqual(self.app.devices[key]["values"][0x80], b"\x30")
        self.assertTrue(any(a["result"] == "ok-nores" for a in self._audits()))

    async def test_set_unicast_row_never_escalates_to_group_setc(self) -> None:
        # The safety half: a unicast-classified row with an unanswered SetC
        # and an unchanged read-back must NOT send a group SetC even with no
        # EOJ twin (the multicast guard below only understands multicast
        # rows; group SET_C to 0x013001 would hit every adopted AC anyway).
        self._inject_ac(transport="unicast", port=3610)
        self.app.client.replies = []
        self.app.client.read_val = b"\x31"    # unchanged
        await self.app._handle_set("192.0.2.20", "013001", "80", b"ON")
        self.assertEqual(self.app.client.msets, [])
        self.assertTrue(any(a["result"] == "unicast-unconfirmed"
                            for a in self._audits()))

    # ------------------------------------------------------------ select/number
    def _inject_multi(self, transport: str = "unicast") -> str:
        ac = Eoj(0x01, 0x30, 0x01)
        key = "192.0.2.21|013001"
        self.app.devices[key] = {
            "ip": "192.0.2.21", "eoj": ac, "port": 3610,
            "transport": transport,
            "values": {0x80: b"\x30", 0xB0: b"\x42", 0xB3: b"\x1e",
                       0x88: b"\x30", 0xF3: b"\x01\x02\x03",
                       0xF4: b"\xaa" * 4},
            "supported": [0x80, 0x88, 0xB0, 0xB3, 0xF3, 0xF4],
            "entities": [
                EntitySpec(kind="switch", epc=0x80, uid="u-80",
                           name="動作状態", on_code=b"\x30",
                           off_code=b"\x31"),
                EntitySpec(kind="sensor", epc=0x88, uid="u-88", name="室内温度"),
                EntitySpec(kind="select", epc=0xB0, uid="u-b0",
                           name="運転モード設定",
                           codes={b"\x41": "自動", b"\x42": "冷房",
                                  b"\x43": "暖房"}),
                EntitySpec(kind="number", epc=0xB3, uid="u-b3",
                           name="温度設定値", num_min=0, num_max=50,
                           num_signed=False, num_len=1),
                EntitySpec(kind="text", epc=0xF3, uid="u-f3",
                           name="EPC 0xf3", hex_len=3),
                EntitySpec(kind="sensor", epc=0xF4, uid="u-f4",
                           name="EPC 0xf4", raw_write=True),
            ],
            "tier_fast": [], "tier_slow": [0x80], "fast_s": 0,
            "last_fast": 0.0, "last_slow": 0.0, "last_any_get": 0.0,
            "last_success": time.time(), "online": True,
        }
        self.app.cfg.write_policy.allow_classes = {
            "0x0130": [0x80, 0xB0, 0xB3, 0xF3, 0xF4]}
        return key

    def test_warm_start_builds_text_from_decoded_rows(self) -> None:
        # regression: registry rows arrive ALREADY decoded (int epc ->
        # bytes edt); the first production cut crashed converting hex strs
        self.app.registry.upsert_device(
            "192.0.2.2", "013501", time.time(), class_code=0x0135,
            transport="unicast", maps={"set": [0x80, 0xF1, 0xF2]},
            values={0xF1: b"\x00" * 16, 0xF2: b"\x00" * 64},
            errors={}, readable=[0x80, 0xF1, 0xF2])
        self.app.cfg.write_policy.allow_classes = {
            "0x0135": [0x80, 0xF1, 0xF2]}
        self.app._adopt_persisted()
        d = self.app.devices["192.0.2.2|013501"]
        f1 = next(s for s in d["entities"] if s.epc == 0xF1)
        f2 = next(s for s in d["entities"] if s.epc == 0xF2)
        self.assertEqual(f1.kind, "text")
        self.assertEqual(f1.hex_len, 16)
        self.assertEqual(f2.kind, "sensor")
        self.assertTrue(f2.raw_write)
        self.assertEqual(d["set_epcs"], {0x80, 0xF1, 0xF2})

    async def test_vendor_probe_done_skipped_force_overrides(self) -> None:
        key = self._inject_multi()
        d = self.app.devices[key]
        calls: list = []

        async def fake_probe(addr, eoj, mode="unicast"):
            calls.append(eoj)
            return {}, {}, False

        self.app.client.probe_vendor = fake_probe
        # no registry row yet: state unknown -> sweep runs (silence ->
        # "tried" is a no-op without a row; must not raise)
        await self.app._vendor_probe_one(d)
        self.assertEqual(len(calls), 1)
        self.app.registry.upsert_device("192.0.2.21", "013001",
                                        time.time(), readable=[0x80])
        self.app.registry.set_vendor_probe("192.0.2.21", "013001", "done")
        await self.app._vendor_probe_one(d)
        self.assertEqual(len(calls), 1)  # done -> never again
        self.app.cfg.echonet.vendor_probe_force = True
        await self.app._vendor_probe_one(d)
        self.assertEqual(len(calls), 2)  # force ignores the column

    async def test_vendor_probe_swept_values_stay_read_only(self) -> None:
        key = self._inject_multi()
        d = self.app.devices[key]
        self.app.registry.upsert_device("192.0.2.21", "013001",
                                        time.time(), readable=[0x80],
                                        values={0x80: b"\x30"})
        caps: list[tuple[str, str]] = []

        async def cap(topic, payload, retain=False, qos=0):
            caps.append((topic, payload))

        self.app._safe_pub = cap

        async def fake_probe(addr, eoj, mode="unicast"):
            return ({0xF5: b"\x01\x02"},
                    {0xF0: "not accepted (Get_SNA PDC=0 esv=0x52)"}, True)

        self.app.client.probe_vendor = fake_probe
        await self.app._vendor_probe_one(d)
        self.assertEqual(d["values"][0xF5], b"\x01\x02")
        self.assertIn(0xF5, d["supported"])
        f5 = next(s for s in d["entities"] if s.epc == 0xF5)
        # NOT in the device Set map (d["set_epcs"] has no 0xF5) and not
        # policy-allowed -> plain read-only sensor, no raw_write
        self.assertEqual(f5.kind, "sensor")
        self.assertFalse(f5.raw_write)
        row = self.app.registry.get_device("192.0.2.21", "013001")
        self.assertEqual(row["vendor_probe"], "done")
        self.assertIn(0xF5, row["readable"])
        self.assertTrue(any(t.endswith("/config")
                            and "elgawa-192_0_2_21_013001_f5" in t
                            and payload for t, payload in caps))
        # second time: column says done -> no values churn, no re-publish
        n_cfg = len([1 for t, _ in caps if t.endswith("/config")])
        await self.app._vendor_probe_one(d)
        self.assertEqual(
            len([1 for t, _ in caps if t.endswith("/config")]), n_cfg)

    async def test_vendor_probe_setup_backfills_swept_rows(self) -> None:
        key = self._inject_multi()  # values already carry 0xF3/0xF4
        self.app.registry.upsert_device("192.0.2.21", "013001",
                                        time.time(), readable=[0x80],
                                        values={0x80: b"\x30"})
        calls: list = []

        async def fake_probe(addr, eoj, mode="unicast"):
            calls.append(eoj)
            return {}, {}, False

        self.app.client.probe_vendor = fake_probe
        self.app._vp_setup_delay = 0.0
        await self.app._vendor_probe_setup()
        # the injected 21|013001 row has vendor values -> backfilled, never
        # probed (the fixture's own 10.0.0.1|013501 row has none -> swept;
        # filter it out)
        self.assertEqual([c for c in calls if c.klass == 0x30], [])
        row = self.app.registry.get_device("192.0.2.21", "013001")
        self.assertEqual(row["vendor_probe"], "done")

    # ------------------------------------------------------- poll & width
    def _freeze_tiers(self, d: dict) -> None:
        now = time.time()
        d["last_slow"] = now   # slow cycle NOT due
        d["last_fast"] = now   # fast interval NOT due
        d["last_any_get"] = 0.0  # 60s kick floor satisfied

    async def test_kick_full_reread_for_fast_exempt(self) -> None:
        # Fast-exempt node (fast_s=0) must FULLY re-read on its own
        # Inf push instead of leaving Get-only EPCs stale until the slow net.
        key = self._inject_multi()
        d = self.app.devices[key]  # fast_s=0, tier_fast=[] by construction
        d["tier_slow"] = [0x80, 0x88, 0xB0, 0xB3, 0xF3, 0xF4]
        self._freeze_tiers(d)
        d["_kick"] = True
        self.app.client.read_val = None
        self.app.client.reads.clear()
        await self.app._poll_cycle()
        full = ([0x80, 0x88, 0xB0, 0xB3, 0xF3, 0xF4], "unicast")
        self.assertIn(full, self.app.client.reads)
        # next tick: kick consumed, gap not yet satisfied -> no re-read for
        # THIS device (the fixture node's separate empty-value slow retry
        # keeps re-arming; count only the exact full-set matches)
        n = sum(1 for r in self.app.client.reads if r[0] == full)
        await self.app._poll_cycle()
        self.assertEqual(sum(1 for r in self.app.client.reads
                             if r[0] == full), n)

    async def test_kick_still_prefers_fast_tier_when_available(self) -> None:
        d = self.app.devices[self.key]  # fixture node: fast tier [B3, C0]
        self._freeze_tiers(d)
        d["_kick"] = True
        self.app.client.read_val = None
        self.app.client.reads.clear()
        await self.app._poll_cycle()
        self.assertIn(([0xB3, 0xC0], "unicast"), self.app.client.reads)
        self.assertNotIn(([0x80, 0xB3, 0xC0], "unicast"),
                         self.app.client.reads)

    async def test_poll_reads_always_probe_abort(self) -> None:
        # Periodic polling is change-watching, so EVERY poll read uses probe
        # semantics (no binary-split retry storms on silent/partial rows).
        # Strict full reads live only in interview/refresh paths (other tests).
        key = self._inject_multi()
        d = self.app.devices[key]
        d["tier_slow"] = [0x80, 0x88, 0xB0, 0xB3, 0xF3, 0xF4]
        self.app.client.read_val = None
        self.app.client.reads.clear()
        await self.app._poll_cycle()
        self.assertTrue(self.app.client.reads)
        self.assertTrue(all(self.app.client.probes))
        # deadline stamps at SEND even with zero values: the next tick must
        # NOT re-arm want_slow for the same row (else a cheap abort would
        # still hammer every ~10 s).
        n = sum(1 for e, _m in self.app.client.reads if 0xF4 in e)
        await self.app._poll_cycle()
        self.assertEqual(sum(1 for e, _m in self.app.client.reads
                             if 0xF4 in e), n)

    async def test_multicast_row_always_probe_abort(self) -> None:
        key = self._inject_multi("multicast")
        d = self.app.devices[key]
        d["tier_slow"] = [0x80, 0x88, 0xB0, 0xB3, 0xF3, 0xF4]
        self.app.client.read_val = None
        self.app.client.reads.clear()
        await self.app._poll_cycle()
        hit = [i for i, (e, m) in enumerate(self.app.client.reads)
               if e and 0xF4 in e and m == "multicast"]
        self.assertTrue(hit)
        self.assertTrue(self.app.client.probes[hit[0]])

    def test_poll_fast_by_ip_override_values(self) -> None:
        ac = Eoj(0x01, 0x30, 0x01)
        self.app.cfg.echonet.poll_fast_by_ip["1.1.1.1"] = 120
        _, _, fs = self.app._tiers_for("1.1.1.1", ac, [0xB3])
        self.assertEqual(fs, 120)
        self.app.cfg.echonet.poll_fast_by_ip["2.2.2.2"] = 0
        fast, slow, fs = self.app._tiers_for("2.2.2.2", ac, [0xB3])
        self.assertEqual(fs, 0)
        self.assertEqual(fast, [])
        self.assertIn(0xB3, slow)  # everything folds into the uniform tier

    def test_text_state_is_exact_hex_roundtrip(self) -> None:
        # Phase B bug (2026-11-19): an MRA-defined multi-byte STRUCT text
        # (EcoCute 0xB9) must never fall through to render_value's decimal
        # int -- HA pins pattern ^0x...$, so decimal made it unavailable.
        from elgawa.mapping.entities import EntitySpec
        key = self._inject_multi()
        d = self.app.devices[key]
        d["values"][0xB9] = bytes.fromhex("09001500")
        spec = EntitySpec(kind="text", epc=0xB9,
                          uid="elgawa-192_0_2_31_02a601_b9",
                          name="太陽光発電利用時間", hex_len=4)
        self.assertEqual(self.app._state_payload(d, spec), "0x09001500")

    def test_number_state_out_of_range_is_unknown(self) -> None:
        # 2026-11-20 "*" wildcard surfaced honest out-of-range current
        # values (e.g. 0xAA reading 0 below official min 1, or 0xBF reading
        # 0x7E above max 125). HA refuses an out-of-range number state, and
        # clamping would invent data -> publish unknown, never adjust.
        from elgawa.mapping.entities import EntitySpec
        key = self._inject_multi()
        d = self.app.devices[key]
        spec = EntitySpec(kind="number", epc=0xAA,
                          uid="elgawa-192_0_2_32_027d01_aa",
                          name="充放电電量設定値", num_min=1, num_max=999999999,
                          num_scale=1, num_signed=False)
        d["values"][0xAA] = bytes(4)
        self.assertIsNone(self.app._state_payload(d, spec))
        d["values"][0xAA] = bytes.fromhex("00002710")
        self.assertEqual(self.app._state_payload(d, spec), "10000")

    async def test_text_width_drift_repins(self) -> None:
        # Vendor EDT width drift must re-pin the
        # text entity: min/max/pattern follow the new live width.
        key = self._inject_multi()
        d = self.app.devices[key]
        d["set_epcs"] = {0x80, 0xB0, 0xB3, 0xF3, 0xF4}
        caps: list[tuple[str, str]] = []

        async def cap(topic, payload, retain=False, qos=0):
            caps.append((topic, payload))

        self.app._safe_pub = cap
        self.app._rebuild_delay = 0.0
        await self.app._update_value(d, 0xF3, b"\x01\x02\x03\x04\x05")
        if d.get("_rebuild_task"):
            await d["_rebuild_task"]
        f3 = next(s for s in d["entities"] if s.epc == 0xF3)
        self.assertEqual((f3.kind, f3.hex_len), ("text", 5))
        cfg = [p for t, p in caps
               if t.endswith("/text/elgawa/elgawa-192_0_2_21_013001_f3/config")
               and p]
        self.assertTrue(cfg)
        import json as _json
        payload = _json.loads(cfg[-1])
        self.assertEqual(payload["min"], 12)
        self.assertEqual(payload["max"], 12)
        self.assertEqual(payload["pattern"], "^0x[0-9a-fA-F]{10}$")
        self.assertTrue(any(t.endswith("/f3/state")
                            and p == "0x0102030405" for t, p in caps))

    async def test_text_grows_past_window_becomes_raw_sensor(self) -> None:
        key = self._inject_multi()
        d = self.app.devices[key]
        d["set_epcs"] = {0x80, 0xB0, 0xB3, 0xF3, 0xF4}
        caps: list[tuple[str, str]] = []

        async def cap(topic, payload, retain=False, qos=0):
            caps.append((topic, payload))

        self.app._safe_pub = cap
        self.app._rebuild_delay = 0.0
        await self.app._update_value(d, 0xF3, b"\x55" * 60)
        if d.get("_rebuild_task"):
            await d["_rebuild_task"]
        f3 = next(s for s in d["entities"] if s.epc == 0xF3)
        self.assertEqual((f3.kind, f3.raw_write), ("sensor", True))
        # stale text discovery topic cleared (empty retained payload)
        self.assertTrue(any(t.endswith(
            "/text/elgawa/elgawa-192_0_2_21_013001_f3/config")
            and p == "" for t, p in caps))
        self.assertTrue(any(t.endswith(
            "/sensor/elgawa/elgawa-192_0_2_21_013001_f3/config")
            and p for t, p in caps))

    async def test_raw_shrinks_into_text_window(self) -> None:
        key = self._inject_multi()
        d = self.app.devices[key]
        d["set_epcs"] = {0x80, 0xB0, 0xB3, 0xF3, 0xF4}
        caps: list[tuple[str, str]] = []

        async def cap(topic, payload, retain=False, qos=0):
            caps.append((topic, payload))

        self.app._safe_pub = cap
        self.app._rebuild_delay = 0.0
        # 4B -> 3B: inside the UI-textable window AND in the device Set map
        # AND policy-allowed -> becomes a width-pinned text entity; the old
        # sensor config must be cleared (symmetric to the text->sensor flip).
        await self.app._update_value(d, 0xF4, b"\xbb" * 3)
        if d.get("_rebuild_task"):
            await d["_rebuild_task"]
        f4 = next(s for s in d["entities"] if s.epc == 0xF4)
        self.assertEqual((f4.kind, f4.hex_len), ("text", 3))
        self.assertTrue(any(t.endswith(
            "/sensor/elgawa/elgawa-192_0_2_21_013001_f4/config")
            and p == "" for t, p in caps))
        self.assertTrue(any(t.endswith(
            "/text/elgawa/elgawa-192_0_2_21_013001_f4/config")
            and p for t, p in caps))

    # ------------------------------------------------------- SetC rate limit
    async def test_set_rate_gap_queues_and_coalesces(self) -> None:
        # at most one SetC per gap per device: first frame straight through,
        # later ones queue (audit "queued"), per-EPC newest-wins (superseded
        # audited "coalesced"), drain re-sends the FINAL intent after the gap
        key = self._inject_multi()
        self.app.cfg.echonet.set_min_gap_s = 0.5
        self.app.client.read_val = b"\x30"
        audited: list[tuple[str, int, str]] = []
        real = self.app.registry.audit_set

        def cap(source, ip, eoj_hex, epc, want, result):
            audited.append((result, epc, want))
            return real(source, ip, eoj_hex, epc, want, result)

        self.app.registry.audit_set = cap
        self.app.client.set_props.clear()
        await self.app._handle_set("192.0.2.21", "013001", "80", b"ON")
        self.assertEqual(len(self.app.client.set_props), 1)
        await self.app._handle_set("192.0.2.21", "013001", "80", b"OFF")
        await self.app._handle_set("192.0.2.21", "013001", "80", b"ON")
        self.assertEqual(len(self.app.client.set_props), 1)  # both queued
        g = self.app._set_gate[key]
        self.assertEqual(list(g["pending"]), [0x80])
        self.assertEqual(g["pending"][0x80][2], "ON")  # newest wins
        results = [a[0] for a in audited]
        self.assertIn("queued", results)
        self.assertIn("coalesced", results)
        await g["task"]
        self.assertEqual(len(self.app.client.set_props), 2)
        self.assertEqual(self.app.client.set_props[-1], [(0x80, b"\x30")])
        self.assertIsNone(g["task"])

    async def test_set_gate_zero_sends_every_frame(self) -> None:
        # set_min_gap_s = 0 disables rate limiting and sends every frame immediately
        key = self._inject_multi()  # fixture pins 0.0
        self.app.client.read_val = b"\x30"
        self.app.client.set_props.clear()
        for v in (b"ON", b"OFF", b"ON"):
            await self.app._handle_set("192.0.2.21", "013001", "80", v)
        self.assertEqual(len(self.app.client.set_props), 3)
        self.assertNotIn(key, self.app._set_gate)

    async def test_set_gate_queue_distinct_epcs_all_drain(self) -> None:
        # different EPCs written inside one gap all survive (per-EPC slots)
        # and drain one frame each, gap-spaced
        key = self._inject_multi()
        self.app.cfg.echonet.set_min_gap_s = 0.3
        self.app.client.read_val = b"\x30"
        self.app.client.set_props.clear()
        await self.app._handle_set("192.0.2.21", "013001", "80", b"ON")
        await self.app._handle_set("192.0.2.21", "013001", "b0",
                                   "冷房".encode("utf-8"))
        await self.app._handle_set("192.0.2.21", "013001", "b3", b"25")
        g = self.app._set_gate[key]
        self.assertEqual(set(g["pending"]), {0xB0, 0xB3})
        await g["task"]
        frames = self.app.client.set_props
        self.assertEqual(len(frames), 3)
        self.assertEqual(frames[1], [(0xB0, b"\x42")])
        self.assertEqual(frames[2], [(0xB3, b"\x19")])

    async def test_set_gate_validation_stays_synchronous(self) -> None:
        # bad payloads must be rejected NOW (never reach the queue/wire),
        # even while the gap has a legit write parked
        key = self._inject_multi()
        self.app.cfg.echonet.set_min_gap_s = 0.5
        self.app.client.read_val = b"\x30"
        self.app.client.set_props.clear()
        await self.app._handle_set("192.0.2.21", "013001", "80", b"ON")
        await self.app._handle_set("192.0.2.21", "013001", "b3", b"400")
        g = self.app._set_gate[key]
        self.assertEqual(list(g["pending"]), [])
        await self.app._handle_set("192.0.2.21", "013001", "b3", b"25")
        self.assertEqual(list(g["pending"]), [0xB3])
        await g["task"]
        self.assertEqual(len(self.app.client.set_props), 2)

    def test_state_payload_select_and_number(self) -> None:
        # select state is the option label (HA requirement); number state
        # is the scaled decimal string
        key = self._inject_multi()
        d = self.app.devices[key]
        sel = next(s for s in d["entities"] if s.epc == 0xB0)
        num = next(s for s in d["entities"] if s.epc == 0xB3)
        self.assertEqual(self.app._state_payload(d, sel), "冷房")
        self.assertEqual(self.app._state_payload(d, num), "30")
        f3 = next(s for s in d["entities"] if s.epc == 0xF3)
        # text entity state == the hex string HA will send back verbatim
        self.assertEqual(self.app._state_payload(d, f3), "0x010203")

    async def test_select_set_label_encodes_mra_code(self) -> None:
        key = self._inject_multi()
        self.app.client.replies = [(Esv.SET_C_RES, None)]
        self.app.client.read_val = b"\x43"
        await self.app._handle_set("192.0.2.21", "013001", "b0",
                                   "暖房".encode("utf-8"))
        self.assertEqual(self.app.client.set_props[-1], [(0xB0, b"\x43")])
        self.assertEqual(self.app.client.msets, [])
        self.assertEqual(self.app.devices[key]["values"][0xB0], b"\x43")
        self.assertTrue(any(a["result"] == "ok" for a in self._audits()))

    async def test_select_unknown_label_refused_before_any_frame(self) -> None:
        # an option outside the MRA table (e.g. the excluded 0x40 その他
        # wording or a typo) must NEVER leave the house as a SetC
        self._inject_multi()
        self.app.client.replies = [(Esv.SET_C_RES, None)]
        await self.app._handle_set("192.0.2.21", "013001", "b0",
                                   "除湿".encode("utf-8"))
        self.assertEqual(self.app.client.requests, [])
        self.assertEqual(self.app.client.set_props, [])
        self.assertTrue(any(a["result"] == "bad-payload"
                            for a in self._audits()))

    async def test_sensor_epc_set_refused_no_settable_entity(self) -> None:
        self._inject_multi()
        await self.app._handle_set("192.0.2.21", "013001", "88", b"ON")
        self.assertEqual(self.app.client.requests, [])
        self.assertTrue(any(a["result"] == "no-settable-entity"
                            for a in self._audits()))

    async def test_number_bounds_step_enforced_before_send(self) -> None:
        key = self._inject_multi()
        self.app.client.replies = [(Esv.SET_C_RES, None)]
        self.app.client.read_val = b"\x19"
        await self.app._handle_set("192.0.2.21", "013001", "b3", b"25")
        self.assertEqual(self.app.client.set_props[-1], [(0xB3, b"\x19")])
        self.assertEqual(self.app.devices[key]["values"][0xB3], b"\x19")
        n = len(self.app.client.requests)
        await self.app._handle_set("192.0.2.21", "013001", "b3", b"400")
        await self.app._handle_set("192.0.2.21", "013001", "b3", b"-1")
        await self.app._handle_set("192.0.2.21", "013001", "b3", b"25.5")
        self.assertEqual(len(self.app.client.requests), n)  # nothing sent
        bad = [a for a in self._audits() if a["result"] == "bad-payload"]
        self.assertEqual(len(bad), 3)

    async def test_number_scale_grid_and_signed_encode(self) -> None:
        key = self._inject_multi()
        sp = next(s for s in self.app.devices[key]["entities"]
                  if s.epc == 0xB3)
        sp.num_scale = Decimal("0.5")
        sp.num_min = -100
        sp.num_max = 100
        sp.num_signed = True
        self.app.client.replies = [(Esv.SET_C_RES, None)]
        self.app.client.read_val = b"\x33"
        await self.app._handle_set("192.0.2.21", "013001", "b3", b"25.5")
        self.assertEqual(self.app.client.set_props[-1], [(0xB3, b"\x33")])
        self.app.client.read_val = b"\xfb"
        self.app.client.replies = []
        await self.app._handle_set("192.0.2.21", "013001", "b3", b"-2.5")
        self.assertEqual(self.app.client.set_props[-1], [(0xB3, b"\xfb")])
        self.assertTrue(any(a["result"] == "ok-nores"
                            for a in self._audits()))
        await self.app._handle_set("192.0.2.21", "013001", "b3", b"25.3")
        self.assertTrue(sum(a["result"] == "bad-payload"
                            for a in self._audits()) >= 1)

    async def test_text_vendor_set_exact_length_ok(self) -> None:
        key = self._inject_multi()
        self.app.client.replies = [(Esv.SET_C_RES, None)]
        self.app.client.read_val = b"\x01\x02\x04"
        await self.app._handle_set("192.0.2.21", "013001", "f3",
                                   b"0x010203")
        self.assertEqual(self.app.client.set_props[-1],
                         [(0xF3, b"\x01\x02\x03")])
        self.assertEqual(self.app.devices[key]["values"][0xF3],
                         b"\x01\x02\x04")
        self.assertTrue(any(a["result"] == "ok" for a in self._audits()))
        n = len(self.app.client.requests)
        await self.app._handle_set("192.0.2.21", "013001", "f3",
                                   b"0x0102")  # width != hex_len
        self.assertEqual(len(self.app.client.requests), n)  # nothing sent
        self.assertTrue(any(a["result"] == "bad-payload"
                            for a in self._audits()))

    async def test_raw_sensor_write_length_pinned_by_current_value(self) -> None:
        key = self._inject_multi()
        self.app.client.replies = [(Esv.SET_C_RES, None)]
        self.app.client.read_val = b"\xbb" * 4  # keep the 4-byte width on
        # the post-write read-back so the pin follows the device truth
        await self.app._handle_set("192.0.2.21", "013001", "f4",
                                   b"0x" + b"aa" * 4)
        self.assertEqual(self.app.client.set_props[-1], [(0xF4, b"\xaa" * 4)])
        n = len(self.app.client.requests)
        await self.app._handle_set("192.0.2.21", "013001", "f4", b"aa")
        self.assertEqual(len(self.app.client.requests), n)
        self.assertTrue(sum(a["result"] == "bad-payload"
                            for a in self._audits()) >= 1)

    async def test_publish_device_clears_stale_configs_all_domains(self) -> None:
        # kind flips can go any direction (sensor->interactive,
        # text->sensor shrink, single-option text->select).
        # Every domain topic EXCEPT the spec's current kind must be
        # emptied for each uid, so no ghost entity survives in HA.
        key = self._inject_multi()
        d = self.app.devices[key]
        pubs: list[tuple[str, str, bool]] = []

        async def cap(topic: str, payload: str, *, retain: bool = False,
                      qos: int = 0) -> None:
            pubs.append((topic, payload, retain))

        orig = self.app._safe_pub
        self.app._safe_pub = cap
        try:
            await self.app._publish_device(d)
        finally:
            self.app._safe_pub = orig
        self.assertTrue(any("/select/" in t and r and p != ""
                            for t, p, r in pubs))
        self.assertTrue(any("/number/" in t and r and p != ""
                            for t, p, r in pubs))
        clears: dict[str, set[str]] = {}
        for t, p, r in pubs:
            parts = t.split("/")
            if (p == "" and r and len(parts) == 5
                    and parts[0] == "homeassistant" and parts[4] == "config"):
                clears.setdefault(parts[3], set()).add(parts[1])
        kinds = {s.uid: s.kind for s in d["entities"]}
        all_domains = {"sensor", "switch", "select", "number", "text",
                       "climate", "fan"}
        for uid, kind in kinds.items():
            self.assertEqual(clears.get(uid), all_domains - {kind},
                             f"stale clear set wrong for {uid} ({kind})")

    async def test_two_tier_and_kick(self) -> None:
        d = self.app.devices[self.key]
        # first pass: slow due -> everything in one frame
        await self.app._poll_cycle()
        self.assertEqual(self.app.client.reads[-1][0], [0x80, 0xB3, 0xC0])
        # immediate second pass: nothing due
        await self.app._poll_cycle()
        self.assertEqual(len(self.app.client.reads), 1)
        # fast tier due -> fast EPCs only
        d["last_fast"] -= 61
        await self.app._poll_cycle()
        self.assertEqual(self.app.client.reads[-1][0], [0xB3, 0xC0])
        # kick within KICK_MIN_GAP_S of the last *sent* Get -> suppressed (the
        # firmware-hang field report guard, §5.3)
        d["_kick"] = True
        await self.app._poll_cycle()
        self.assertEqual(len(self.app.client.reads), 2)
        # kick 60s+ after the last sent Get -> re-read even when the tier
        # interval is not due (kick is the only trigger here)
        d["last_any_get"] -= 61
        d["last_fast"] -= 35  # <60s tier interval in this fixture
        d["_kick"] = True
        await self.app._poll_cycle()
        self.assertEqual(len(self.app.client.reads), 3)
        self.assertEqual(self.app.client.reads[-1][0], [0xB3, 0xC0])
        # fast tier disabled -> kick has no effect, only slow backstop
        self.app.cfg.echonet.poll_fast_s = 0
        d["_kick"] = True
        await self.app._poll_cycle()
        self.assertEqual(len(self.app.client.reads), 3)

    async def test_zero_fast_node_exempt(self) -> None:
        # node-level exemption via poll_fast_by_ip = 0: _tiers_for folds fast
        # into slow, so the node only ever sees one backstop frame per cycle
        d = self.app.devices[self.key]
        d["fast_s"] = 0
        d["tier_fast"], d["tier_slow"] = [], [0x80, 0xB3, 0xC0]
        d["_kick"] = True
        await self.app._poll_cycle()  # slow due (last_slow 0) -> one full frame
        self.assertEqual(len(self.app.client.reads), 1)
        self.assertEqual(self.app.client.reads[-1][0], [0x80, 0xB3, 0xC0])
        d["_kick"] = True
        await self.app._poll_cycle()  # nothing due -> no fast read despite kick
        self.assertEqual(len(self.app.client.reads), 1)

    def test_tiers_for_per_ip_override(self) -> None:
        eoj = Eoj(0x02, 0x7E, 0x01)
        self.app.mra = TierMra({0xE0: "optional", 0x80: "required"})
        epcset = [0x80, 0xE0]
        self.app.cfg.echonet.poll_fast_by_ip = {"10.0.0.1": 0}
        f, s, fs = self.app._tiers_for("10.0.0.1", eoj, epcset)
        self.assertEqual((f, s, fs), ([], [0x80, 0xE0], 0))
        self.app.cfg.echonet.poll_fast_by_ip = {"10.0.0.1": 600}
        f, s, fs = self.app._tiers_for("10.0.0.1", eoj, epcset)
        self.assertEqual((f, s, fs), ([0xE0], [0x80], 600))
        self.app.cfg.echonet.poll_fast_by_ip = {}
        f, s, fs = self.app._tiers_for("10.0.0.1", eoj, epcset)
        self.assertEqual((f, s, fs), ([0xE0], [0x80], 60))  # fixture fast=60

    async def test_manual_refresh_routing_and_fresh_guard(self) -> None:
        d = self.app.devices[self.key]
        d["last_any_get"] = 0.0
        d["last_fast"] = d["last_slow"] = 12345.0  # sentinel tier deadlines
        self.app._on_mqtt("elgawa/10.0.0.1/013501/refresh", b"PRESS", False)
        await self.app._cmd_task
        self.assertEqual(len(self.app.client.reads), 1)
        self.assertEqual(self.app.client.reads[-1][0], [0x80, 0xB3, 0xC0])
        self.assertGreater(d["last_any_get"], 0.0)
        # refresh must NOT reschedule tier deadlines
        self.assertEqual((d["last_fast"], d["last_slow"]), (12345.0, 12345.0))
        # immediate re-press: data already fresh -> no Get (firmware guard)
        self.app._on_mqtt("elgawa/10.0.0.1/013501/refresh", b"PRESS", False)
        await self.app._cmd_task
        self.assertEqual(len(self.app.client.reads), 1)
        # retained publish on a command topic -> ignored (no reconnect replay)
        self.app._on_mqtt("elgawa/10.0.0.1/013501/refresh", b"PRESS", True)
        self.assertEqual(len(self.app.client.reads), 1)
        # unknown device -> no read
        self.app._on_mqtt("elgawa/10.9.9.9/013501/refresh", b"PRESS", False)
        await self.app._cmd_task
        self.assertEqual(len(self.app.client.reads), 1)

    async def test_refresh_all_and_rescan_throttle(self) -> None:
        self.app.devices["10.0.0.2|013502"] = {
            "ip": "10.0.0.2", "eoj": Eoj(0x01, 0x35, 0x02), "port": 3610,
            "transport": "unicast", "values": {}, "supported": [0x80],
            "entities": [], "tier_fast": [], "tier_slow": [0x80], "fast_s": 0,
            "last_fast": time.time(), "last_slow": time.time(),
            "last_any_get": time.time(),  # fresh -> skipped
            "last_success": time.time(), "online": True,
        }
        self.app._on_mqtt("elgawa/cmd/refresh", b"PRESS", False)
        await self.app._cmd_task
        self.assertEqual(len(self.app.client.reads), 1)  # stale fixture device only
        self.app._on_mqtt("elgawa/cmd/refresh", b"PRESS", False)
        await self.app._cmd_task
        self.assertEqual(len(self.app.client.reads), 1)  # 30s fleet throttle
        await self.app._cmd_rescan()
        self.assertEqual(self.app.client.scans, 1)
        await self.app._cmd_rescan()  # rescan 30s throttle
        self.assertEqual(self.app.client.scans, 1)

    async def test_inf_hot_update_and_kick(self) -> None:
        import asyncio

        from elgawa.core.esv import Esv
        from elgawa.core.message import Message, Property
        d = self.app.devices[self.key]
        msg = Message(tid=1, seoj=d["eoj"], deoj=Eoj(0x05, 0xFF, 0x01),
                      esv=Esv.INF, props=[Property(0x80, b"\x31")])
        self.app._on_el(msg, ("10.0.0.1", 3610))
        await asyncio.sleep(0)  # let the ensure_future update settle
        self.assertEqual(d["values"][0x80], b"\x31")
        self.assertTrue(d.get("_kick"))


class _CoefProp:
    def __init__(self, data: dict) -> None:
        self.data = data
        self.access = {"get": "required", "set": "notApplicable", "inf": "required"}


class CoefMra:
    """MRA duck for coefficient curation (electricity 0xE0 x 0xE2,
    water 0xE0 x 0xE1), shapes copied from the official dataset."""

    def __init__(self) -> None:
        self._props: dict[Eoj, dict[int, _CoefProp]] = {
            Eoj(0x02, 0x80, 0x01): {
                0xE0: _CoefProp({"$ref": "#/definitions/number_0-99999999kWh",
                                 "coefficient": ["0xE2"]}),
                0xE2: _CoefProp({"type": "numericValue", "size": 1,
                                 "enum": [{"edt": "0x01", "numericValue": 0.1},
                                          {"edt": "0x02", "numericValue": 0.01}]}),
            },
            Eoj(0x02, 0x81, 0x01): {
                0xE0: _CoefProp({"$ref": "#/definitions/number_0-999999999m3",
                                 "coefficient": ["0xE1"]}),
                0xE1: _CoefProp({"type": "numericValue", "size": 1,
                                 "enum": [{"edt": "0x03", "numericValue": 0.001}]}),
            },
        }
        self._names = {
            (Eoj(0x02, 0x80, 0x01), 0xE0): "積算電力量計測値",
            (Eoj(0x02, 0x80, 0x01), 0xE2): "積算電力量単位",
            (Eoj(0x02, 0x81, 0x01), 0xE0): "積算水流量計測値",
            (Eoj(0x02, 0x81, 0x01), 0xE1): "積算水流量計測値単位",
        }

    def prop(self, eoj, epc):
        return self._props.get(eoj, {}).get(epc)

    def prop_name(self, eoj, epc):
        return self._names.get((eoj, epc))


class EnergyCurationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.mra = CoefMra()
        self.elec = Eoj(0x02, 0x80, 0x01)
        self.water = Eoj(0x02, 0x81, 0x01)
        self.policy = WritePolicy(default="deny")

    def test_coef_linked_sensor_gets_kwh_energy(self) -> None:
        ents = entities_for_device("10.0.0.1", self.elec, [0xE0, 0xE2],
                                   self.policy, self.mra)
        by = {e.epc: e for e in ents}
        self.assertEqual((by[0xE0].unit, by[0xE0].device_class,
                          by[0xE0].state_class, by[0xE0].coefficient_from),
                         ("kWh", "energy", "total", 0xE2))
        self.assertIsNone(by[0xE2].unit)  # the unit EPC itself stays generic

    def test_water_sensor_gets_m3_water(self) -> None:
        ents = entities_for_device("10.0.0.1", self.water, [0xE0, 0xE1],
                                   self.policy, self.mra)
        by = {e.epc: e for e in ents}
        self.assertEqual((by[0xE0].unit, by[0xE0].device_class,
                          by[0xE0].coefficient_from), ("m³", "water", 0xE1))

    def test_scaling_decimal_exact(self) -> None:
        spec = entities_for_device("10.0.0.1", self.elec, [0xE0],
                                   self.policy, self.mra)[0]
        vals = {0xE0: (12345).to_bytes(4, "big"), 0xE2: b"\x02"}
        self.assertEqual(scaled_sensor_value(self.mra, self.elec, spec,
                                             vals[0xE0], vals), "123.45")
        vals[0xE0] = (12399).to_bytes(4, "big")
        self.assertEqual(scaled_sensor_value(self.mra, self.elec, spec,
                                             vals[0xE0], vals), "123.99")
        vals[0xE2] = b"\x01"
        self.assertEqual(scaled_sensor_value(self.mra, self.elec, spec,
                                             vals[0xE0], vals), "1239.9")
        # unit byte outside the MRA enum -> None (caller falls back to raw)
        vals[0xE2] = b"\x07"
        self.assertIsNone(scaled_sensor_value(self.mra, self.elec, spec,
                                              vals[0xE0], vals))
        del vals[0xE2]
        self.assertIsNone(scaled_sensor_value(self.mra, self.elec, spec,
                                              vals[0xE0], vals))

    def test_discovery_payload_carries_curated_keys(self) -> None:
        spec = entities_for_device("192.0.2.31", self.elec, [0xE0],
                                   self.policy, self.mra)[0]
        _t, payload = discovery_config(spec, "192.0.2.31", self.elec,
                                       "elgawa", "homeassistant",
                                       "電力量メータ #01", "ECHONET Lite 0x0280",
                                       "elgawa/availability")
        b = json.loads(payload)
        self.assertEqual((b["unit_of_measurement"], b["device_class"],
                          b["state_class"]), ("kWh", "energy", "total"))
        self.assertNotIn("icon", b)
        # an uncurated sensor must NOT carry the keys (no invented units)
        unit_spec = entities_for_device("192.0.2.31", self.elec, [0xE2],
                                        self.policy, self.mra)[0]
        _t2, p2 = discovery_config(unit_spec, "192.0.2.31", self.elec,
                                   "elgawa", "homeassistant",
                                   "電力量メータ #01", "ECHONET Lite 0x0280",
                                   "elgawa/availability")
        b2 = json.loads(p2)
        for key in ("unit_of_measurement", "device_class", "state_class"):
            self.assertNotIn(key, b2)

    def test_node_grouping_and_mfr_metadata(self) -> None:
        dev_meta = {
            "name": "ECHONET ノード 192.0.2.32",
            "identifiers": ["elgawa:node:192.0.2.32"],
            "model": "MODEL-X1",
            "manufacturer": "(test)",
            "via_device": "elgawa-bridge",
        }
        spec = entities_for_device("192.0.2.32", self.elec, [0xE0],
                                   self.policy, self.mra)[0]
        _t, p = discovery_config(spec, "192.0.2.32", self.elec,
                                 "elgawa", "homeassistant",
                                 "name-unused", "model-unused",
                                 "elgawa/availability", dev_meta)
        b = json.loads(p)
        self.assertEqual(b["device"]["identifiers"],
                         ["elgawa:node:192.0.2.32"])
        self.assertEqual(b["device"]["manufacturer"], "(test)")
        self.assertEqual(b["device"]["model"], "MODEL-X1")
        # Z2M-bridge chain: the bridge page lists its connected devices
        # (HA core mqtt schema: via_device must be a STRING, not a pair list)
        self.assertEqual(b["device"]["via_device"], "elgawa-bridge")
        self.assertNotIn("icon", b)
        # without dev_meta: legacy per-EOJ identity (fallback intact)
        _t2, p3 = discovery_config(spec, "192.0.2.32", self.elec,
                                   "elgawa", "homeassistant",
                                   "電力量メータ #01", "ECHONET Lite 0x0280",
                                   "elgawa/availability")
        b3 = json.loads(p3)
        self.assertEqual(b3["device"]["identifiers"],
                         ["elgawa:192.0.2.32:028001"])

    def test_mfr_code_lookup(self) -> None:
        from elgawa.spec import mfr as mfr_mod
        # official list_code.xlsx shape: title block,
        # header rows, then A=6-hex code / B=company name / C=remark
        table = mfr_mod.parse_mfr_table([
            ["", "発行済会員ID／メーカコード一覧", ""],
            ["コード№", "申請会社名", "備考"],
            ["16進数", "", ""],
            ["0000AA", "示例電機株式会社", ""],
            ["00004D", "旧会員サンプル株式会社", " 退会"],
            ["0000EB", "", "名無し行は対象外"],
            ["コード№", "申請会社名"],  # header repeat: name follows but the
            ["0123456789", "x"],        # non hex-6 shapes are skipped
        ])
        self.assertEqual(table["0000AA"], "示例電機株式会社")
        self.assertEqual(table["00004D"], "旧会員サンプル株式会社")
        self.assertNotIn("0000EB", table)
        old = mfr_mod._singleton
        try:
            mfr_mod._singleton = table
            # operator-stated member code (hex or decimal int)
            self.assertEqual(mfr_mod.name_by_hex("0xAA"), "示例電機株式会社")
            self.assertEqual(mfr_mod.name_by_hex("aa"), "示例電機株式会社")
            self.assertEqual(mfr_mod.name_by_hex(170), "示例電機株式会社")
            self.assertIsNone(mfr_mod.name_by_hex("0x4B"))  # no such row
            self.assertIsNone(mfr_mod.name_by_hex("zz"))
            # member-code EDT: 3 bytes only (EPC 0x8A raw_3). The 4-byte
            # 0x82 value stays NOT-a-member-code: MRA names 0x82
            # 規格Version情報 with byte3 = ASCII spec-release letter
            # (e.g. 'M' = 0x4D):
            self.assertEqual(mfr_mod.name_by_code(b"\x00\x00\xaa"),
                             "示例電機株式会社")
            self.assertIsNone(mfr_mod.name_by_code(b"\x00\x00\x4d\x00"))
            self.assertIsNone(mfr_mod.name_by_code(b""))
        finally:
            mfr_mod._singleton = old


class NodeGroupingTests(unittest.TestCase):
    """Bridge-side device metadata: Z2M-bridge chaining (via_device)
    + manufacturer resolution (operator override/mfr_code, else the device's
    own 0x8A/0x83 member id via the table; the 0x82 reading stays dead)."""

    def _app(self, overrides=None, group: bool = False,
             values: dict | None = None) -> BridgeApp:
        cfg = Config(
            mqtt=MqttConfig(host="127.0.0.1"),
            discovery=DiscoveryConfig(group_by_node=group,
                                      device_overrides=overrides or {}),
            storage=StorageConfig(db_path="var/tmp_node_test.sqlite3"),
        )
        app = BridgeApp(cfg)
        app.devices["10.0.0.1|027901"] = {
            "ip": "10.0.0.1", "eoj": Eoj(0x02, 0x79, 0x01), "port": 3610,
            "transport": "unicast",
            "values": values if values is not None else {0x82: b"\x00\x00\x4d\x00"},
            "entities": [], "tier_fast": [], "tier_slow": [], "fast_s": 0,
            "last_fast": 0.0, "last_slow": 0.0, "last_any_get": 0.0,
            "last_success": 0.0, "online": True,
        }
        return app

    def test_default_per_eoj_chained_to_bridge(self) -> None:
        app = self._app()
        eoj = Eoj(0x02, 0x79, 0x01)
        meta = app._device_meta("10.0.0.1", eoj)
        self.assertEqual(meta["identifiers"], ["elgawa:10.0.0.1:027901"])
        self.assertEqual(meta["via_device"], "elgawa-bridge")
        self.assertEqual(meta["name"],
                         app._class_label(eoj) + " #01 (10.0.0.1)")
        self.assertNotIn("manufacturer", meta)
        self.assertNotIn("model", meta)

    def test_mfr_code_resolves_company_via_table(self) -> None:
        app = self._app({"10.0.0.1": {"mfr_code": "0000AA",
                                      "model": "MODEL-X1"}})
        from elgawa.spec import mfr as mfr_mod
        old = mfr_mod._singleton
        try:
            mfr_mod._singleton = {"0000AA": "示例電機株式会社"}
            meta = app._device_meta("10.0.0.1", Eoj(0x02, 0x79, 0x01))
        finally:
            mfr_mod._singleton = old
        self.assertEqual(meta["manufacturer"], "示例電機株式会社")
        self.assertEqual(meta["model"], "MODEL-X1")
        self.assertEqual(meta["identifiers"], ["elgawa:10.0.0.1:027901"])
        self.assertEqual(meta["via_device"], "elgawa-bridge")

    def test_82_values_never_resolve_manufacturer(self) -> None:
        # 0x82 (00004d00 = spec release 'M') must not produce a manufacturer
        # even when the table happens to have a 00004D row
        from elgawa.spec import mfr as mfr_mod
        app = self._app()
        old = mfr_mod._singleton
        try:
            mfr_mod._singleton = {"00004D": "旧会員サンプル株式会社"}
            meta = app._device_meta("10.0.0.1", Eoj(0x02, 0x79, 0x01))
        finally:
            mfr_mod._singleton = old
        self.assertNotIn("manufacturer", meta)
        self.assertNotIn("model", meta)  # 0x88 is a 1-byte letter: not used

    def test_wire_8a_member_id_auto_resolves_manufacturer(self) -> None:
        # 0x8A 会員ID/メーカコード is the official 3-byte member-code carrier
        from elgawa.spec import mfr as mfr_mod
        app = self._app(values={0x8A: bytes.fromhex("0000aa")})
        old = mfr_mod._singleton
        try:
            mfr_mod._singleton = {"0000AA": "示例電機株式会社"}
            meta = app._device_meta("10.0.0.1", Eoj(0x02, 0x79, 0x01))
        finally:
            mfr_mod._singleton = old
        self.assertEqual(meta["manufacturer"], "示例電機株式会社")

    def test_wire_83_identification_carries_member_id(self) -> None:
        # MRA 0x83 識別番号 remark: byte1=0xFE, bytes2-4 = member code
        from elgawa.spec import mfr as mfr_mod
        app = self._app(values={0x83: b"\xfe\x00\x00\xaa" + b"\x00" * 13})
        old = mfr_mod._singleton
        try:
            mfr_mod._singleton = {"0000AA": "示例電機株式会社"}
            meta = app._device_meta("10.0.0.1", Eoj(0x02, 0x79, 0x01))
        finally:
            mfr_mod._singleton = old
        self.assertEqual(meta["manufacturer"], "示例電機株式会社")

    def test_wire_83_without_fe_prefix_is_not_a_member_id(self) -> None:
        from elgawa.spec import mfr as mfr_mod
        app = self._app(values={0x83: b"\x00\x00\x00\xaa" + b"\x00" * 13})
        old = mfr_mod._singleton
        try:
            mfr_mod._singleton = {"0000AA": "示例電機株式会社"}
            meta = app._device_meta("10.0.0.1", Eoj(0x02, 0x79, 0x01))
        finally:
            mfr_mod._singleton = old
        self.assertNotIn("manufacturer", meta)

    def test_override_wins_over_wire_member_id(self) -> None:
        # operator mfr_code overrides or covers EOJs that omit 0x8A
        from elgawa.spec import mfr as mfr_mod
        app = self._app({"10.0.0.1": {"mfr_code": "0000BB"}},
                        values={0x8A: bytes.fromhex("0000aa")})
        old = mfr_mod._singleton
        try:
            mfr_mod._singleton = {"0000BB": "サンプル工業株式会社",
                                  "0000AA": "示例電機株式会社"}
            meta = app._device_meta("10.0.0.1", Eoj(0x02, 0x79, 0x01))
        finally:
            mfr_mod._singleton = old
        self.assertEqual(meta["manufacturer"], "サンプル工業株式会社")

    def test_direct_manufacturer_string_wins_over_code(self) -> None:
        app = self._app({"10.0.0.1": {"mfr_code": "0000AA",
                                      "manufacturer": "直接指定"}})
        meta = app._device_meta("10.0.0.1", Eoj(0x02, 0x79, 0x01))
        self.assertEqual(meta["manufacturer"], "直接指定")

    def test_per_eoj_key_override_shadows_ip_level(self) -> None:
        # [devices."ip|eojhex"] addresses exactly one row; the
        # row inherits the IP-level entry for fields it does not set
        app = self._app({"10.0.0.1": {"model": "IP-LEVEL",
                                      "manufacturer": "IPメーカ"},
                         "10.0.0.1|027901": {"model": "EOJ-SPECIFIC"},
                         "10.0.0.1|027902": {"model": "OTHER-ROW"}})
        meta = app._device_meta("10.0.0.1", Eoj(0x02, 0x79, 0x01))
        self.assertEqual(meta["model"], "EOJ-SPECIFIC")
        self.assertEqual(meta["manufacturer"], "IPメーカ")

    def test_name_override_applies_per_eoj(self) -> None:
        # the 2026-11-17 "dormant name setting" is now live: per-EOJ device
        # name = operator name + class label (labels never collapse)
        app = self._app({"10.0.0.1": {"name": "テスト室"}})
        eoj = Eoj(0x02, 0x79, 0x01)
        meta = app._device_meta("10.0.0.1", eoj)
        self.assertEqual(meta["name"],
                         "テスト室 " + app._class_label(eoj) + " #01 (10.0.0.1)")

    def test_group_by_node_alternative_still_works(self) -> None:
        app = self._app({"10.0.0.1": {"manufacturer": "示例工業株式会社",
                                      "model": "MODEL-X1",
                                      "name": "テストゲートウェイ"}},
                        group=True)
        meta = app._device_meta("10.0.0.1", Eoj(0x02, 0x79, 0x01))
        self.assertEqual(meta["identifiers"], ["elgawa:node:10.0.0.1"])
        self.assertEqual(meta["name"], "テストゲートウェイ (10.0.0.1)")
        self.assertEqual(meta["manufacturer"], "示例工業株式会社")
        self.assertEqual(meta["model"], "MODEL-X1")
        self.assertEqual(meta["via_device"], "elgawa-bridge")

    def test_class_prefix_only_under_grouping(self) -> None:
        app = self._app(group=True)
        eoj = Eoj(0x01, 0x35, 0x01)
        ents = app._build_entities("10.0.0.1", eoj,
                                   [0x80], app.cfg.write_policy, None)
        self.assertTrue(ents)
        prefix = app._class_label(eoj)
        for spec in ents:
            self.assertTrue(spec.name.startswith(prefix + " "), spec.name)
        # default (bridge-chained per-EOJ): no prefix (device name carries it)
        app.cfg.discovery.group_by_node = False
        ents2 = app._build_entities("10.0.0.1", Eoj(0x01, 0x35, 0x01),
                                    [0x80], app.cfg.write_policy, None)
        self.assertFalse(ents2[0].name.startswith(prefix + " "))


class VendorFieldTests(unittest.TestCase):
    """docs/architecture.md §7.3: operator-declared decomposition of a vendor EPC block.
    The bridge only slices declared byte ranges -- it never infers meaning,
    so these tests pin structure (uid/topic separation) and byte rendering,
    not any unit or semantics."""

    def _app(self, vf_fields):
        cfg = Config(
            mqtt=MqttConfig(host="127.0.0.1"),
            discovery=DiscoveryConfig(
                device_overrides={"10.0.0.1|013501":
                                  {"vendor_fields": vf_fields}}),
            storage=StorageConfig(db_path="var/tmp_node_test.sqlite3"),
        )
        return BridgeApp(cfg)

    def test_specs_only_for_readable_parent(self):
        eoj = Eoj(0x01, 0x35, 0x01)
        fields = [
            {"epc": 0xf1, "offset": 1, "length": 1, "kind": "uint",
             "name": "計測A", "unit": "%"},
            {"epc": 0xf2, "offset": 0, "length": 1, "kind": "hex",
             "name": "設定B", "unit": None},
        ]
        # only the readable parent (0xf1) yields a sub-field
        specs = vendor_field_specs("10.0.0.1", eoj, fields, {0xf1})
        self.assertEqual(len(specs), 1)
        s = specs[0]
        self.assertEqual(s.kind, "sensor")
        self.assertEqual(s.epc, 0xf1)
        self.assertEqual(s.derive, (0xf1, 1, 1, "uint"))
        self.assertEqual(s.state_suffix, "f01_01")
        self.assertEqual(s.uid, "elgawa-10_0_0_1_013501_f1_f01_01")
        self.assertEqual(s.unit, "%")

    def test_build_entities_appends_vendor_fields(self):
        app = self._app([{"epc": 0xf1, "offset": 1, "length": 1,
                          "kind": "uint", "name": "計測A", "unit": None}])
        ents = app._build_entities("10.0.0.1", Eoj(0x01, 0x35, 0x01),
                                   [0xf1], app.cfg.write_policy, None)
        derived = [s for s in ents if getattr(s, "derive", None)]
        self.assertEqual(len(derived), 1)
        self.assertEqual(derived[0].state_suffix, "f01_01")

    def test_state_payload_derive_uint_hex_range(self):
        app = self._app([])
        eoj = Eoj(0x01, 0x35, 0x01)
        d = {"ip": "10.0.0.1", "eoj": eoj,
             "values": {0xf1: bytes.fromhex("0064abcd")}, "entities": []}
        uint = EntitySpec(kind="sensor", epc=0xf1, uid="u", name="n",
                          derive=(0xf1, 1, 1, "uint"), state_suffix="f01_01")
        hexf = EntitySpec(kind="sensor", epc=0xf1, uid="u2", name="n",
                          derive=(0xf1, 2, 2, "hex"), state_suffix="f02_02")
        oob = EntitySpec(kind="sensor", epc=0xf1, uid="u3", name="n",
                         derive=(0xf1, 3, 2, "uint"), state_suffix="f03_02")
        self.assertEqual(app._state_payload(d, uint), "100")
        self.assertEqual(app._state_payload(d, hexf), "0xabcd")
        # block shorter than the declared field -> unknown, never truncated
        self.assertIsNone(app._state_payload(d, oob))
        # parent value absent -> unknown
        d["values"] = {}
        self.assertIsNone(app._state_payload(d, uint))

    def test_discovery_config_state_topic_carries_suffix(self):
        spec = EntitySpec(kind="sensor", epc=0xf1,
                          uid="elgawa-10_0_0_1_013501_f1_f01_01",
                          name="計測A", derive=(0xf1, 1, 1, "uint"),
                          state_suffix="f01_01")
        topic, payload = discovery_config(
            spec, "10.0.0.1", Eoj(0x01, 0x35, 0x01), "elgawa",
            "homeassistant", "dev", "model", "elgawa/availability")
        self.assertEqual(json.loads(payload)["state_topic"],
                         "elgawa/10.0.0.1/013501/f1/f01_01/state")
        # the parent raw block keeps the suffix-free topic (no collision)
        self.assertEqual(topic_state("elgawa", "10.0.0.1",
                                     Eoj(0x01, 0x35, 0x01), 0xf1),
                         "elgawa/10.0.0.1/013501/f1/state")


class _RefProp:
    def __init__(self, data: dict) -> None:
        self.data = data
        self.access = {"get": "required", "set": "notApplicable", "inf": "optional"}


class RefMra:
    """duck-typed MRA for fixed-scale curation: $ref bodies copied
    verbatim from the official dataset, resolved through numeric()."""

    def __init__(self) -> None:
        self._props = {
            (Eoj(0x02, 0x79, 0x01), 0xE1): _RefProp(
                {"$ref": "#/definitions/number_0-999999.999kWh"}),
            (Eoj(0x02, 0xA5, 0x01), 0xE7): _RefProp(
                {"$ref": "#/definitions/number_-999999999-999999999W"}),
            (Eoj(0x02, 0x82, 0x01), 0xE0): _RefProp(
                {"$ref": "#/definitions/number_0-999999.999m3"}),
            (Eoj(0x02, 0x82, 0x01), 0x90): _RefProp(
                {"type": "numericValue", "size": 1}),
        }
        self._names = {
            (Eoj(0x02, 0x79, 0x01), 0xE1): "積算発電電力量計測値",
            (Eoj(0x02, 0xA5, 0x01), 0xE7): "瞬時電力計測値",
            (Eoj(0x02, 0x82, 0x01), 0xE0): "積算ガス消費量計測値",
            (Eoj(0x02, 0x82, 0x01), 0x90): "制御方式設定1",
        }

    def prop(self, eoj, epc):
        return self._props.get((eoj, epc))

    def prop_name(self, eoj, epc):
        return self._names.get((eoj, epc))

    def numeric(self, prop):
        ref = (prop.data or {}).get("$ref", "")
        if ref.endswith("number_0-999999.999kWh"):
            return ("kWh", Decimal("0.001"), False)
        if ref.endswith("number_-999999999-999999999W"):
            return ("W", None, True)
        if ref.endswith("number_0-999999.999m3"):
            return ("m3", Decimal("0.001"), False)
        return None


class FixedScaleCurationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.mra = RefMra()
        self.pv = Eoj(0x02, 0x79, 0x01)
        self.pcs = Eoj(0x02, 0xA5, 0x01)
        self.gas = Eoj(0x02, 0x82, 0x01)
        self.policy = WritePolicy(default="deny")

    def test_cumulative_kwh_fixed_scale(self) -> None:
        spec = entities_for_device("10.0.0.1", self.pv, [0xE1],
                                   self.policy, self.mra)[0]
        self.assertEqual((spec.unit, spec.device_class, spec.state_class),
                         ("kWh", "energy", "total"))
        self.assertIsNone(spec.coefficient_from)  # no coefficient EPC in MRA
        self.assertEqual(spec.scale, Decimal("0.001"))
        raw = (1234567).to_bytes(4, "big")
        self.assertEqual(scaled_sensor_value(self.mra, self.pv, spec, raw, {}),
                         "1234.567")

    def test_signed_power_measurement(self) -> None:
        spec = entities_for_device("10.0.0.1", self.pcs, [0xE7],
                                   self.policy, self.mra)[0]
        self.assertEqual((spec.unit, spec.device_class, spec.state_class),
                         ("W", "power", "measurement"))
        self.assertTrue(spec.signed)  # int* format in the definition
        self.assertIsNone(spec.scale)
        self.assertEqual(scaled_sensor_value(self.mra, self.pcs, spec,
                                             (1500).to_bytes(3, "big"), {}),
                         "1500")
        self.assertEqual(scaled_sensor_value(
            self.mra, self.pcs, spec, (-1500).to_bytes(3, "big", signed=True),
            {}), "-1500")

    def test_gas_m3_fixed_scale_gas_class(self) -> None:
        spec = entities_for_device("10.0.0.1", self.gas, [0xE0],
                                   self.policy, self.mra)[0]
        self.assertEqual((spec.unit, spec.device_class, spec.state_class),
                         ("m³", "gas", "total"))
        self.assertEqual(scaled_sensor_value(self.mra, self.gas, spec,
                                             (54321).to_bytes(4, "big"), {}),
                         "54.321")

    def test_unscaled_descriptor_stays_raw(self) -> None:
        spec = entities_for_device("10.0.0.1", self.gas, [0x90],
                                   self.policy, self.mra)[0]
        self.assertIsNone(spec.unit)
        self.assertIsNone(spec.scale)
        self.assertFalse(spec.signed)


class RealMraNumericSensorTests(unittest.TestCase):
    """Real official MRA dataset verification: unit/device_class/state_class
    for unscaled measurement sensors (L/Wh/W/%/°C/V/A) and oneOf sentinel
    handling (e.g. 0x7E unmeasurable -> None / HA 'None' reset-to-unknown)."""

    @classmethod
    def setUpClass(cls) -> None:
        from elgawa.spec import mra as mra_mod
        cls.mra = mra_mod.load()
        if cls.mra is None:
            raise unittest.SkipTest("official MRA dataset not installed")
        cls.policy = WritePolicy(default="deny")

    def _one(self, eoj: Eoj, epc: int):
        return entities_for_device("192.0.2.20", eoj, [epc],
                                   self.policy, self.mra)[0]

    def test_unscaled_storage_power_percent_units(self) -> None:
        # Hybrid water heater 0x02A6 0xE1 remaining hot water (L)
        hw = Eoj(0x02, 0xA6, 0x01)
        sp_l = self._one(hw, 0xE1)
        self.assertEqual((sp_l.unit, sp_l.device_class, sp_l.state_class),
                         ("L", "volume_storage", "measurement"))
        self.assertEqual(scaled_sensor_value(self.mra, hw, sp_l, (55).to_bytes(2, "big"), {}), "55")
        self.assertIsNone(scaled_sensor_value(self.mra, hw, sp_l, b"\xff\xff", {}))

        # Storage battery 0x027D 0xE2 remaining capacity (Wh -> energy_storage/measurement)
        bat = Eoj(0x02, 0x7D, 0x01)
        sp_wh = self._one(bat, 0xE2)
        self.assertEqual((sp_wh.unit, sp_wh.device_class, sp_wh.state_class),
                         ("Wh", "energy_storage", "measurement"))
        self.assertEqual(scaled_sensor_value(self.mra, bat, sp_wh, (2200).to_bytes(4, "big"), {}), "2200")
        # Cumulative battery energy keeps energy + total
        sp_kwh = self._one(bat, 0xD6)
        self.assertEqual((sp_kwh.unit, sp_kwh.device_class, sp_kwh.state_class),
                         ("kWh", "energy", "total"))

        # Battery health 0x027D 0xE5 (% -> measurement, no fabricated device_class)
        sp_pct = self._one(bat, 0xE5)
        self.assertEqual((sp_pct.unit, sp_pct.device_class, sp_pct.state_class),
                         ("%", None, "measurement"))
        self.assertEqual(scaled_sensor_value(self.mra, bat, sp_pct, bytes([89]), {}), "89")

        # PV instantaneous power 0x0279 0xE0 (unsigned W -> power/measurement)
        pv = Eoj(0x02, 0x79, 0x01)
        sp_w = self._one(pv, 0xE0)
        self.assertEqual((sp_w.unit, sp_w.device_class, sp_w.state_class),
                         ("W", "power", "measurement"))
        self.assertEqual(scaled_sensor_value(self.mra, pv, sp_w, (1250).to_bytes(2, "big"), {}), "1250")

        # EV charger instantaneous current/voltage 0x027E 0xD4 (0.1 A) / 0xD5 (V)
        ev = Eoj(0x02, 0x7E, 0x01)
        sp_a = self._one(ev, 0xD4)
        self.assertEqual((sp_a.unit, sp_a.device_class, sp_a.state_class),
                         ("A", "current", "measurement"))
        self.assertEqual(scaled_sensor_value(self.mra, ev, sp_a, (-15).to_bytes(2, "big", signed=True), {}), "-1.5")
        sp_v = self._one(ev, 0xD5)
        self.assertEqual((sp_v.unit, sp_v.device_class, sp_v.state_class),
                         ("V", "voltage", "measurement"))

    def test_oneof_temperature_and_humidity_sentinels_reset_to_none(self) -> None:
        ac = Eoj(0x01, 0x30, 0x01)
        sp_t = self._one(ac, 0xBE)  # outdoor temperature: int8 [-127..125] + 0x7E unmeasurable
        self.assertEqual((sp_t.unit, sp_t.device_class, sp_t.state_class),
                         ("°C", "temperature", "measurement"))
        self.assertTrue(sp_t.signed)
        self.assertEqual(scaled_sensor_value(self.mra, ac, sp_t, bytes([13]), {}), "13")
        self.assertEqual(scaled_sensor_value(self.mra, ac, sp_t, (-3).to_bytes(1, "big", signed=True), {}), "-3")
        self.assertIsNone(scaled_sensor_value(self.mra, ac, sp_t, b"\x7e", {}))

        sp_h = self._one(ac, 0xBA)  # indoor humidity: uint8 [0..100] + 0xFF unmeasurable
        self.assertEqual((sp_h.unit, sp_h.device_class, sp_h.state_class),
                         ("%", "humidity", "measurement"))
        self.assertEqual(scaled_sensor_value(self.mra, ac, sp_h, bytes([55]), {}), "55")
        self.assertIsNone(scaled_sensor_value(self.mra, ac, sp_h, b"\xff", {}))

        # Bridge _state_payload publishes literal "None" (HA reset-to-unknown)
        # for out-of-range / unmeasurable sentinels on numeric sensors, never
        # a non-numeric string like "計測不能".
        cfg = Config(
            mqtt=MqttConfig(host="127.0.0.1"),
            storage=StorageConfig(db_path=":memory:"),
        )
        app = BridgeApp(cfg)
        app.mra = self.mra
        d = {"eoj": ac, "values": {0xBE: b"\x7e", 0xBA: b"\xff"}}
        try:
            self.assertEqual(app._state_payload(d, sp_t), "None")
            self.assertEqual(app._state_payload(d, sp_h), "None")
            d["values"][0xBE] = (-2).to_bytes(1, "big", signed=True)
            self.assertEqual(app._state_payload(d, sp_t), "-2")
        finally:
            app.registry.close()


class ClimateCardTests(unittest.IsolatedAsyncioTestCase):
    """HA climate CARD over an AC whose member EPC entities are
    actionable. Composite is DERIVED from those entity kinds, state is
    read-back only (never optimistic), and every command is routed back
    through the exact _handle_set path (policy/gate/coalesce/audit)."""
    DB = "var/tmp_climate_test.sqlite3"

    AC = Eoj(0x01, 0x30, 0x01)
    ENUMS = {
        0xB0: [(b"\x41", "自動"), (b"\x42", "冷房"), (b"\x43", "暖房"),
               (b"\x44", "除湿"), (b"\x45", "送風")],
        0xA0: [(b"\x31", "レベル1"), (b"\x32", "レベル2"),
               (b"\x41", "風量自動設定")],
    }
    NUMBERS = {0xB3: {"min": 0, "max": 50, "unit": "Celsius", "scale": 1,
                      "signed": False, "byte_len": 1}}
    WRITABLE = {0x80, 0xB0, 0xA0, 0xB3}

    def setUp(self) -> None:
        cfg = Config(
            mqtt=MqttConfig(host="127.0.0.1"),
            echonet=EchonetConfig(poll_interval_s=300, poll_fast_s=60,
                                  set_min_gap_s=0.0),
            storage=StorageConfig(db_path=self.DB),
        )
        self.app = BridgeApp(cfg)
        self.app.client = _FakeClient()
        self.pubs: list[tuple[str, str, bool, int]] = []
        orig_pub = self.app._safe_pub

        async def cap(topic, payload, *, retain=False, qos=0):
            self.pubs.append((topic, payload, retain, qos))
            if topic.endswith("/config") and "/climate/" in topic:
                return  # config publishes are exercised explicitly
            await orig_pub(topic, payload, retain=retain, qos=qos)

        self.app._safe_pub = cap
        self.pubs = []

    def tearDown(self) -> None:
        self.app.registry.close()
        for suffix in ("", "-wal", "-shm"):
            try:
                os.remove(self.DB + suffix)
            except FileNotFoundError:
                pass

    def _mra(self) -> FakeMra:
        return FakeMra({0x80: (b"\x30", b"\x31")}, enums=self.ENUMS,
                       numbers=self.NUMBERS, settable=self.WRITABLE)

    def _policy(self) -> WritePolicy:
        return WritePolicy(default="deny",
                           allow_classes={"0x0130": sorted(self.WRITABLE)})

    def _ents(self) -> list:
        return entities_for_device("192.0.2.21", self.AC,
                                   [0x80, 0xA0, 0xB0, 0xB3, 0xBB],
                                   self._policy(), self._mra(),
                                   set_epcs=set(self.WRITABLE))

    def _inject_climate(self, power: bytes = b"\x31") -> str:
        key = "192.0.2.21|013001"
        supported = [0x80, 0xA0, 0xB0, 0xB3, 0xBB]
        policy = WritePolicy(default="deny",
                             allow_classes={"0x0130": sorted(self.WRITABLE)})
        self.app.cfg.write_policy.default = "deny"
        self.app.cfg.write_policy.allow_classes = {"0x0130": sorted(self.WRITABLE)}
        ents = entities_for_device("192.0.2.21", self.AC, supported,
                                   policy, self._mra(),
                                   set_epcs=set(self.WRITABLE))
        self.app.devices[key] = {
            "ip": "192.0.2.21", "eoj": self.AC, "port": 3610,
            "transport": "unicast",
            "values": {0x80: power, 0xB0: b"\x42", 0xB3: b"\x1e",
                       0xA0: b"\x31", 0xBB: b"\x7e"},
            "supported": supported, "entities": ents,
            "set_epcs": sorted(self.WRITABLE),
            "tier_fast": [], "tier_slow": supported,
            "last_fast": 0.0, "last_slow": 0.0, "last_any_get": 0.0,
            "last_success": time.time(), "online": True,
        }
        self.app.devices[key]["climate"] = climate_spec("192.0.2.21",
                                                        self.AC, ents)
        return key

    def _audits(self) -> list[dict]:
        return self.app.registry.recent_audit(limit=20)

    # ---------------------------------------------------------------- spec
    def test_climate_spec_over_actionable_members(self) -> None:
        ents = entities_for_device("192.0.2.21", self.AC,
                                   [0x80, 0xA0, 0xB0, 0xB3, 0xBB],
                                   WritePolicy(default="deny",
                                               allow_classes={"0x0130": sorted(self.WRITABLE)}),
                                   self._mra(), set_epcs=set(self.WRITABLE))
        cl = climate_spec("192.0.2.21", self.AC, ents)
        self.assertIsNotNone(cl)
        self.assertEqual(cl.uid, "elgawa-192_0_2_21_013001_climate")
        self.assertEqual(cl.ha_modes, ["off", "auto", "cool", "heat", "dry",
                                       "fan_only"])
        self.assertEqual(cl.label_by_ha["cool"], "冷房")  # official label
        self.assertEqual(cl.temp_min, 0)
        self.assertEqual(cl.temp_max, 50)
        self.assertEqual(cl.cur_epc, 0xBB)
        self.assertEqual(cl.members, frozenset({0x80, 0xA0, 0xB0, 0xB3,
                                                0xBB}))

    def test_climate_spec_absent_off_class_or_without_members(self) -> None:
        ents = entities_for_device("10.0.0.1", self.AC,
                                   [0x80, 0xA0, 0xB0, 0xB3, 0xBB],
                                   WritePolicy(default="deny",
                                               allow_classes={"0x0130": sorted(self.WRITABLE)}),
                                   self._mra(), set_epcs=set(self.WRITABLE))
        self.assertIsNone(climate_spec("10.0.0.1", Eoj(0x01, 0x35, 0x01),
                                       ents))
        # 0xA0 (fan level) missing as actionable member -> no card
        self.assertIsNone(climate_spec(
            "10.0.0.1", self.AC, [s for s in ents if s.epc != 0xA0]))
        # denied member (number b3 stays sensor) -> no card
        denied = entities_for_device("10.0.0.1", self.AC,
                                     [0x80, 0xA0, 0xB0, 0xB3, 0xBB],
                                     WritePolicy(default="deny",
                                                 allow_classes={"0x0130": [0x80, 0xB0, 0xA0]}),
                                     self._mra(), set_epcs=set(self.WRITABLE))
        self.assertIsNone(climate_spec("10.0.0.1", self.AC, denied))
        # 0xBB unreadable -> card without current_temperature slot
        no_cur = climate_spec("10.0.0.1", self.AC,
                              [s for s in ents if s.epc != 0xBB])
        self.assertIsNotNone(no_cur)
        self.assertIsNone(no_cur.cur_epc)

    def test_climate_config_payload(self) -> None:
        cl = climate_spec("192.0.2.21", self.AC, self._ents())
        topic, payload = climate_config(cl, "192.0.2.21", self.AC,
                                        "elgawa", "homeassistant",
                                        "エアコン #01 (192.0.2.21)",
                                        "ECHONET Lite 0x0130",
                                        "elgawa/availability")
        self.assertEqual(
            topic, "homeassistant/climate/elgawa/"
                   "elgawa-192_0_2_21_013001_climate/config")
        d = json.loads(payload)
        self.assertIsNone(d["name"])            # card carries device name
        self.assertEqual(d["modes"], ["off", "auto", "cool", "heat", "dry",
                                      "fan_only"])
        self.assertEqual(d["fan_modes"], ["レベル1", "レベル2",
                                          "風量自動設定"])  # official labels
        self.assertEqual((d["min_temp"], d["max_temp"], d["temp_step"]),
                         (0.0, 50.0, 1.0))
        self.assertEqual(d["mode_command_topic"],
                         "elgawa/192.0.2.21/013001/climate/mode")
        self.assertEqual(d["temperature_state_topic"],
                         "elgawa/192.0.2.21/013001/climate/temperature_state")
        self.assertEqual(d["current_temperature_topic"],
                         "elgawa/192.0.2.21/013001/climate/current_temperature")
        self.assertNotIn("icon", d)  # config-drop quirk: no icon key, ever

    # ------------------------------------------------------------- publish
    async def test_publish_device_emits_climate_config_and_state(self) -> None:
        self._inject_climate()
        self.pubs.clear()
        await self.app._publish_device(self.app.devices["192.0.2.21|013001"],
                                       states=True)
        cfg = [p for p in self.pubs
               if p[0] == "homeassistant/climate/elgawa/"
                          "elgawa-192_0_2_21_013001_climate/config"]
        self.assertEqual(len(cfg), 1)
        self.assertTrue(cfg[0][2])  # retained, QoS 1
        # the card's config topic is never emptied by its own stale loop
        self.assertNotEqual(cfg[0][1], "")
        # power OFF -> card mode "off"; 0xBB 0x7E is the official
        # unmeasurable code -> current_temperature "None" (never a number)
        states = {p[0].rsplit("/", 1)[-1]: p[1] for p in self.pubs
                  if "/climate/" in p[0] and p[0].endswith(
                      ("mode_state", "temperature_state", "fan_mode_state",
                       "current_temperature"))}
        self.assertEqual(states["mode_state"], "off")
        self.assertEqual(states["temperature_state"], "30")
        self.assertEqual(states["fan_mode_state"], "レベル1")
        self.assertEqual(states["current_temperature"], "None")

    async def test_member_updates_republish_card_but_non_members_do_not(self) -> None:
        key = self._inject_climate(power=b"\x30")  # ON
        self.pubs.clear()
        await self.app._update_value(self.app.devices[key], 0xB0, b"\x43")
        mode = [p[1] for p in self.pubs
                if p[0].endswith("climate/mode_state")]
        self.assertEqual(mode, ["heat"])
        self.pubs.clear()
        await self.app._update_value(self.app.devices[key], 0xBB, b"\x17")
        cur = [p[1] for p in self.pubs if p[0].endswith("climate/current_temperature")]
        self.assertEqual(cur, ["23"])  # signed MRA Celsius decode
        self.pubs.clear()
        await self.app._update_value(self.app.devices[key], 0x88, b"\x00")
        self.assertFalse([p for p in self.pubs if "/climate/" in p[0]])

    # ------------------------------------------------------------ commands
    def _capture_sets(self) -> list[tuple[str, bytes, str]]:
        calls: list[tuple[str, bytes, str]] = []

        async def fake(ip, eoj_hex, epc_hex, payload, source="mqtt"):
            calls.append((epc_hex, payload, source))

        self.app._handle_set = fake
        return calls

    async def test_mode_command_ensures_power_on_then_label(self) -> None:
        key = self._inject_climate(power=b"\x31")  # OFF
        calls = self._capture_sets()
        await self.app._handle_climate("192.0.2.21", "013001", "mode",
                                       "cool".encode())
        self.assertEqual(calls, [("80", b"ON", "climate"),
                                 ("b0", "冷房".encode("utf-8"), "climate")])
        calls.clear()
        self.app.devices[key]["values"][0x80] = b"\x30"  # already ON
        await self.app._handle_climate("192.0.2.21", "013001", "mode",
                                       b"cool")
        self.assertEqual(calls, [("b0", "冷房".encode("utf-8"), "climate")])
        calls.clear()
        await self.app._handle_climate("192.0.2.21", "013001", "mode",
                                       b"off")
        self.assertEqual(calls, [("80", b"OFF", "climate")])

    async def test_mode_and_field_rejections_audit_bad_payload(self) -> None:
        self._inject_climate()
        calls = self._capture_sets()
        await self.app._handle_climate("192.0.2.21", "013001", "mode",
                                       b"eco")  # not a mapped official mode
        await self.app._handle_climate("192.0.2.21", "013001", "bogus",
                                       b"x")
        self.assertEqual(calls, [])
        bad = [a for a in self._audits() if a["result"] == "bad-payload"]
        self.assertEqual(len(bad), 2)  # newest first
        self.assertEqual(bad[0]["source"], "climate")
        self.assertEqual(bad[0]["epc"], 0)  # unknown field audits epc 0
        self.assertEqual(bad[1]["epc"], 0xB0)  # unmapped mode audits 0xB0

    async def test_temperature_and_fan_delegate_to_set_path(self) -> None:
        self._inject_climate()
        calls = self._capture_sets()
        await self.app._handle_climate("192.0.2.21", "013001",
                                       "temperature", b"26")
        await self.app._handle_climate("192.0.2.21", "013001",
                                       "fan_mode", "風量自動設定".encode("utf-8"))
        self.assertEqual(calls, [("b3", b"26", "climate"),
                                 ("a0", "風量自動設定".encode("utf-8"),
                                  "climate")])

    async def test_climate_routing_from_mqtt_topic(self) -> None:
        seen: list[tuple[str, str, str, bytes]] = []

        async def fake(ip, eoj_hex, field, payload):
            seen.append((ip, eoj_hex, field, payload))

        self.app._handle_climate = fake
        self.app._on_mqtt("elgawa/192.0.2.21/013001/climate/mode",
                          b"cool", False)
        await asyncio.sleep(0)
        self.assertEqual(seen, [("192.0.2.21", "013001", "mode", b"cool")])
        # retained command publishes are still refused (actuation replay)
        seen.clear()
        self.app._on_mqtt("elgawa/192.0.2.21/013001/climate/mode",
                          b"cool", True)
        self.assertEqual(seen, [])
        # a normal per-EPC set topic is NOT routed to the card branch
        sets: list[tuple] = []

        async def fake_set(ip, eoj_hex, epc_hex, payload):
            sets.append((epc_hex, payload))

        self.app._handle_set = fake_set
        self.app._on_mqtt("elgawa/192.0.2.21/013001/b0/set",
                          "冷房".encode("utf-8"), False)
        await asyncio.sleep(0)
        self.assertEqual(sets, [("b0", "冷房".encode("utf-8"))])

    async def test_temperature_command_full_set_path_end_to_end(self) -> None:
        # no mocks: the card command must traverse policy, the fake wire,
        # audit (source "climate") and the read-back -> card re-publish
        key = self._inject_climate()
        self.app.client.replies = [(Esv.SET_C_RES, None)]
        self.app.client.read_val = b"\x1a"  # read-back 26C
        self.pubs.clear()
        await self.app._handle_climate("192.0.2.21", "013001",
                                       "temperature", b"26")
        self.assertEqual(self.app.client.set_props,
                         [[(0xB3, b"\x1a")]])
        self.assertTrue(any(a["result"] == "ok" and a["source"] == "climate"
                            and a["epc"] == 0xB3 for a in self._audits()))
        temps = [p[1] for p in self.pubs
                 if p[0].endswith("climate/temperature_state")]
        self.assertEqual(temps, ["26"])
        # out-of-range number payload -> bad-payload audit, wire untouched
        self.app.client.set_props.clear()
        await self.app._handle_climate("192.0.2.21", "013001",
                                       "temperature", b"999")
        self.assertEqual(self.app.client.set_props, [])
        self.assertTrue(any(a["result"] == "bad-payload"
                            and a["source"] == "climate"
                            and a["epc"] == 0xB3 for a in self._audits()))

    async def test_climate_override_modes_temp_fan_and_swings_end_to_end(self) -> None:
        enums = dict(self.ENUMS)
        enums[0xA0] = [
            (b"\x41", "風量自動設定"),
            (b"\x31", "レベル1"), (b"\x32", "レベル2"),
            (b"\x33", "レベル3"), (b"\x34", "レベル4"), (b"\x35", "レベル5"),
        ]
        enums[0xA3] = [(b"\x31", "OFF"), (b"\x41", "上下"), (b"\x42", "左右")]
        enums[0xA5] = [(b"\x54", "中"), (b"\x52", "右中"), (b"\x6f", "すべて")]
        writable = self.WRITABLE | {0xA3, 0xA5}
        mra = FakeMra({0x80: (b"\x30", b"\x31")}, enums=enums,
                      numbers=self.NUMBERS, settable=writable)
        policy = WritePolicy(default="deny",
                             allow_classes={"0x0130": sorted(writable)})
        self.app.cfg.write_policy.default = "deny"
        self.app.cfg.write_policy.allow_classes = {"0x0130": sorted(writable)}
        supported = [0x80, 0xA0, 0xA3, 0xA5, 0xB0, 0xB3, 0xBB]
        ents = entities_for_device("192.0.2.21", self.AC, supported,
                                   policy, mra, set_epcs=set(writable))
        override = {
            "min_temp": 16,
            "max_temp": 31,
            "modes": ["heat", "cool", "dry", "fan_only"],
            "mode_codes": {"fan_only": 0x40},
            "fan_modes": [
                {"label": "Auto", "edt": 0x41},
                {"label": "Quiet", "edt": 0x31},
                {"label": "High", "edt": 0x35},
            ],
            "swing_modes": [
                {"label": "Vertical", "epcs": {0xA3: 0x41}, "match": {0xA3: 0x41}},
                {"label": "Off", "epcs": {0xA3: 0x31}, "match": {0xA3: 0x31}},
            ],
            "swing_horizontal_modes": [
                {"label": "Swing", "epcs": {0xA3: 0x42, 0xA5: 0x6F}, "match": {0xA3: 0x42}},
                {"label": "Center", "epcs": {0xA3: 0x31, 0xA5: 0x54}, "match": {0xA3: 0x31, 0xA5: 0x54}},
                {"label": "Right", "epcs": {0xA3: 0x31, 0xA5: 0x52}, "match": {0xA3: 0x31, 0xA5: 0x52}},
            ],
        }
        cl = climate_spec("192.0.2.21", self.AC, ents, override=override)
        self.assertIsNotNone(cl)
        _, raw_cfg = climate_config(cl, "192.0.2.21", self.AC,
                                    "elgawa", "homeassistant",
                                    "AC #01", "ECHONET Lite 0x0130",
                                    "elgawa/availability")
        cfg_d = json.loads(raw_cfg)
        self.assertEqual((cfg_d["min_temp"], cfg_d["max_temp"]), (16.0, 31.0))
        self.assertEqual(cfg_d["modes"], ["off", "heat", "cool", "dry", "fan_only"])
        self.assertEqual(cfg_d["fan_modes"], ["Auto", "Quiet", "High"])
        self.assertEqual(cfg_d["swing_modes"], ["Vertical", "Off"])
        self.assertEqual(cfg_d["swing_horizontal_modes"], ["Swing", "Center", "Right"])
        self.assertEqual(cfg_d["swing_mode_command_topic"],
                         "elgawa/192.0.2.21/013001/climate/swing_mode")
        self.assertEqual(cfg_d["swing_horizontal_mode_command_topic"],
                         "elgawa/192.0.2.21/013001/climate/swing_horizontal_mode")

        key = "192.0.2.21|013001"
        self.app.devices[key] = {
            "ip": "192.0.2.21", "eoj": self.AC, "port": 3610,
            "transport": "unicast",
            "values": {0x80: b"\x30", 0xB0: b"\x40", 0xB3: b"\x18",
                       0xA0: b"\x31", 0xA3: b"\x31", 0xA5: b"\x54", 0xBB: b"\x17"},
            "supported": supported, "entities": ents,
            "set_epcs": sorted(writable),
            "tier_fast": [], "tier_slow": supported,
            "last_fast": 0.0, "last_slow": 0.0, "last_any_get": 0.0,
            "last_success": time.time(), "online": True,
            "climate": cl,
        }
        # State publishing reflects custom mode_code 0x40, fan label, and swings
        self.pubs.clear()
        await self.app._publish_climate(self.app.devices[key])
        st = {p[0].rsplit("/", 1)[-1]: p[1] for p in self.pubs if "/climate/" in p[0]}
        self.assertEqual(st["mode_state"], "fan_only")
        self.assertEqual(st["fan_mode_state"], "Quiet")
        self.assertEqual(st["swing_mode_state"], "Off")
        self.assertEqual(st["swing_horizontal_mode_state"], "Center")

        # Out-of-override temp bounds (15 < 16) rejected before hitting wire
        self.app.client.set_props.clear()
        await self.app._handle_climate("192.0.2.21", "013001", "temperature", b"15")
        self.assertEqual(self.app.client.set_props, [])

        # Custom mode_code (fan_only -> 0x40) sends 0x40 through full SetC gate
        self.app.client.replies = [(Esv.SET_C_RES, None)]
        self.app.client.read_val = b"\x40"
        await self.app._handle_climate("192.0.2.21", "013001", "mode", b"fan_only")
        self.assertEqual(self.app.client.set_props, [[(0xB0, b"\x40")]])

        # Custom fan_mode ("High" -> 0x35) sends 0x35 through full SetC gate
        self.app.client.set_props.clear()
        self.app.client.replies = [(Esv.SET_C_RES, None)]
        self.app.client.read_val = b"\x35"
        await self.app._handle_climate("192.0.2.21", "013001", "fan_mode", b"High")
        self.assertEqual(self.app.client.set_props, [[(0xA0, b"\x35")]])

        # Multi-EPC horizontal swing: Center (a3=31, a5=54) -> Right (a3=31, a5=52)
        # skips unchanged 0xA3 and writes only 0xA5
        self.app.client.set_props.clear()
        self.app.client.replies = [(Esv.SET_C_RES, None)]
        self.app.client.read_val = b"\x52"
        await self.app._handle_climate("192.0.2.21", "013001",
                                       "swing_horizontal_mode", b"Right")
        self.assertEqual(self.app.client.set_props, [[(0xA5, b"\x52")]])

        # Switching to Swing writes both changed EPCs (0xA3=42 and 0xA5=6f)
        self.app.client.set_props.clear()
        self.app.client.replies = [(Esv.SET_C_RES, None), (Esv.SET_C_RES, None)]
        self.app.client.read_val = b"\x42"
        await self.app._handle_climate("192.0.2.21", "013001",
                                       "swing_horizontal_mode", b"Swing")
        self.assertEqual(self.app.client.set_props,
                         [[(0xA3, b"\x42")], [(0xA5, b"\x6f")]])
        # Match condition {0xA3: 0x42} matches "Swing" even if 0xA5 differs
        self.app.devices[key]["values"][0xA3] = b"\x42"
        self.app.devices[key]["values"][0xA5] = b"\x52"
        self.pubs.clear()
        await self.app._publish_climate(self.app.devices[key])
        st2 = {p[0].rsplit("/", 1)[-1]: p[1] for p in self.pubs if "/climate/" in p[0]}
        self.assertEqual(st2["swing_horizontal_mode_state"], "Swing")

    def test_climate_swing_group_suppressed_when_epc_not_writable(self) -> None:
        # If 0xA5 is read-only (not in write_policy), horizontal swing group is omitted
        enums = dict(self.ENUMS)
        enums[0xA3] = [(b"\x31", "OFF"), (b"\x41", "上下")]
        enums[0xA5] = [(b"\x54", "中")]
        writable_map = self.WRITABLE | {0xA3, 0xA5}
        mra = FakeMra({0x80: (b"\x30", b"\x31")}, enums=enums,
                      numbers=self.NUMBERS, settable=writable_map)
        # Allow 0xA3 but NOT 0xA5 in write_policy
        policy = WritePolicy(default="deny",
                             allow_classes={"0x0130": sorted(self.WRITABLE | {0xA3})})
        ents = entities_for_device("192.0.2.21", self.AC,
                                   [0x80, 0xA0, 0xA3, 0xA5, 0xB0, 0xB3],
                                   policy, mra, set_epcs=set(writable_map))
        override = {
            "swing_modes": [
                {"label": "Vertical", "epcs": {0xA3: 0x41}, "match": {0xA3: 0x41}},
                {"label": "Off", "epcs": {0xA3: 0x31}, "match": {0xA3: 0x31}},
            ],
            "swing_horizontal_modes": [
                {"label": "Center", "epcs": {0xA3: 0x31, 0xA5: 0x54}, "match": {0xA3: 0x31, 0xA5: 0x54}},
            ],
        }
        cl = climate_spec("192.0.2.21", self.AC, ents, override=override)
        self.assertIsNotNone(cl)
        self.assertEqual(cl.swing_modes, ["Vertical", "Off"])
        self.assertEqual(cl.hswing_modes, [])


class FanCardTests(unittest.IsolatedAsyncioTestCase):
    """HA fan CARD over the air cleaner (0x0135). Power reuses the
    switch entity's topics verbatim; 0xA0 levels ride the percentage
    slider; the official auto label is the preset name verbatim."""
    DB = "var/tmp_fan_test.sqlite3"

    PUR = Eoj(0x01, 0x35, 0x01)
    ENUMS = {
        0xA0: [(b"\x31", "レベル1"), (b"\x32", "レベル2"), (b"\x33", "レベル3"),
               (b"\x34", "レベル4"), (b"\x35", "レベル5"), (b"\x36", "レベル6"),
               (b"\x37", "レベル7"), (b"\x38", "レベル8"),
               (b"\x41", "換気風量自動状態")],
    }

    def setUp(self) -> None:
        cfg = Config(
            mqtt=MqttConfig(host="127.0.0.1"),
            echonet=EchonetConfig(poll_interval_s=300, poll_fast_s=60,
                                  set_min_gap_s=0.0),
            storage=StorageConfig(db_path=self.DB),
        )
        self.app = BridgeApp(cfg)
        self.app.client = _FakeClient()
        self.pubs: list[tuple[str, str, bool, int]] = []
        orig_pub = self.app._safe_pub

        async def cap(topic, payload, *, retain=False, qos=0):
            self.pubs.append((topic, payload, retain, qos))
            if topic.endswith("/config") and "/fan/" in topic:
                return
            await orig_pub(topic, payload, retain=retain, qos=qos)

        self.app._safe_pub = cap
        self.pubs = []

    def tearDown(self) -> None:
        self.app.registry.close()
        for suffix in ("", "-wal", "-shm"):
            try:
                os.remove(self.DB + suffix)
            except FileNotFoundError:
                pass

    def _mra(self) -> FakeMra:
        return FakeMra({0x80: (b"\x30", b"\x31")}, enums=self.ENUMS,
                       settable={0x80, 0xA0})

    def _ents(self) -> list:
        return entities_for_device("192.0.2.2", self.PUR,
                                   [0x80, 0xA0],
                                   WritePolicy(default="deny",
                                               allow_classes={"0x0135": [0x80, 0xA0]}),
                                   self._mra(), set_epcs={0x80, 0xA0})

    def _inject_fan(self, power: bytes = b"\x30", speed: bytes = b"\x41") -> str:
        key = "192.0.2.2|013501"
        ents = self._ents()
        self.app.cfg.write_policy.default = "deny"
        self.app.cfg.write_policy.allow_classes = {"0x0135": [0x80, 0xA0]}
        self.app.devices[key] = {
            "ip": "192.0.2.2", "eoj": self.PUR, "port": 3610,
            "transport": "unicast",
            "values": {0x80: power, 0xA0: speed},
            "supported": [0x80, 0xA0], "entities": ents,
            "set_epcs": [0x80, 0xA0],
            "tier_fast": [], "tier_slow": [0x80, 0xA0],
            "last_fast": 0.0, "last_slow": 0.0, "last_any_get": 0.0,
            "last_success": time.time(), "online": True,
        }
        self.app.devices[key]["fan"] = fan_spec("192.0.2.2", self.PUR,
                                                ents)
        return key

    def _audits(self) -> list[dict]:
        return self.app.registry.recent_audit(limit=20)

    # ---------------------------------------------------------------- spec
    def test_fan_spec_levels_and_preset(self) -> None:
        fn = fan_spec("192.0.2.2", self.PUR, self._ents())
        self.assertIsNotNone(fn)
        self.assertEqual(fn.uid, "elgawa-192_0_2_2_013501_fan")
        self.assertEqual(fn.n_levels, 8)
        self.assertEqual(fn.level_by_code[b"\x34"], 4)
        self.assertEqual(fn.presets, ["換気風量自動状態"])  # official verbatim
        self.assertEqual(fn.code_by_preset["換気風量自動状態"], b"\x41")
        # wrong class -> no card
        self.assertIsNone(fan_spec("1.2.3.4", Eoj(0x01, 0x30, 1),
                                   self._ents()))
        # non-contiguous level labels -> percentage feature off, presets kept
        odd = FakeMra({0x80: (b"\x30", b"\x31")},
                      enums={0xA0: [(b"\x31", "レベル1"),
                                    (b"\x33", "レベル3"),
                                    (b"\x41", "風量自動")]},
                      settable={0x80, 0xA0})
        odd_ents = entities_for_device("1.2.3.4", self.PUR, [0x80, 0xA0],
                                       WritePolicy(default="deny",
                                                   allow_classes={"0x0135": [0x80, 0xA0]}),
                                       odd, set_epcs={0x80, 0xA0})
        fo = fan_spec("1.2.3.4", self.PUR, odd_ents)
        self.assertEqual(fo.n_levels, 0)
        self.assertEqual(fo.presets, ["風量自動"])

    def test_fan_config_reuses_switch_topics(self) -> None:
        fn = fan_spec("192.0.2.2", self.PUR, self._ents())
        topic, payload = fan_config(fn, "192.0.2.2", self.PUR,
                                    "elgawa", "homeassistant",
                                    "空気清浄機 #01 (192.0.2.2)",
                                    "ECHONET Lite 0x0135",
                                    "elgawa/availability")
        self.assertEqual(
            topic, "homeassistant/fan/elgawa/elgawa-192_0_2_2_013501_fan/config")
        d = json.loads(payload)
        self.assertIsNone(d["name"])
        self.assertEqual(d["state_topic"], "elgawa/192.0.2.2/013501/80/state")
        self.assertEqual(d["command_topic"], "elgawa/192.0.2.2/013501/80/set")
        self.assertEqual((d["speed_range_min"], d["speed_range_max"]), (1, 8))
        self.assertEqual(d["preset_modes"], ["換気風量自動状態"])
        self.assertEqual(d["percentage_command_topic"],
                         "elgawa/192.0.2.2/013501/fan/percentage")
        self.assertNotIn("icon", d)

    # ------------------------------------------------------------- publish
    async def test_publish_device_emits_fan_config_and_state(self) -> None:
        self._inject_fan(power=b"\x30", speed=b"\x41")  # ON + auto
        self.pubs.clear()
        await self.app._publish_device(self.app.devices["192.0.2.2|013501"],
                                       states=True)
        cfg = [p for p in self.pubs
               if p[0] == "homeassistant/fan/elgawa/"
                          "elgawa-192_0_2_2_013501_fan/config"]
        self.assertEqual(len(cfg), 1)
        self.assertTrue(cfg[0][2] and cfg[0][1] != "")
        states = {p[0].rsplit("/", 1)[-1]: p[1] for p in self.pubs
                  if "/fan/" in p[0] and p[0].endswith(
                      ("percentage_state", "preset_mode_state"))}
        # auto speed -> slider unknown (None), preset shows the official label
        self.assertEqual(states["percentage_state"], "None")
        self.assertEqual(states["preset_mode_state"], "換気風量自動状態")

    async def test_level_value_republishes_percentage(self) -> None:
        key = self._inject_fan(power=b"\x30", speed=b"\x41")
        self.pubs.clear()
        await self.app._update_value(self.app.devices[key], 0xA0, b"\x34")
        pct = [p[1] for p in self.pubs if p[0].endswith("fan/percentage_state")]
        pre = [p[1] for p in self.pubs if p[0].endswith("fan/preset_mode_state")]
        self.assertEqual(pct, ["50"])       # level 4 of 8 = 50%
        self.assertEqual(pre, ["None"])
        self.pubs.clear()
        await self.app._update_value(self.app.devices[key], 0xA0, b"\x31")
        pct = [p[1] for p in self.pubs if p[0].endswith("fan/percentage_state")]
        self.assertEqual(pct, ["12.5"])

    # ------------------------------------------------------------ commands
    def _capture_sets(self) -> list[tuple[str, bytes, str]]:
        calls: list[tuple[str, bytes, str]] = []

        async def fake(ip, eoj_hex, epc_hex, payload, source="mqtt"):
            calls.append((epc_hex, payload, source))

        self.app._handle_set = fake
        return calls

    async def test_percentage_maps_to_official_labels(self) -> None:
        self._inject_fan()
        calls = self._capture_sets()
        for pct, lbl in (("50", "レベル4"), ("100", "レベル8"),
                         ("12.5", "レベル1"), ("6.25", "レベル1")):
            await self.app._handle_fan("192.0.2.2", "013501",
                                       "percentage", pct.encode())
        self.assertEqual([c[1].decode() for c in calls],
                         ["レベル4", "レベル8", "レベル1", "レベル1"])
        self.assertTrue(all(c[0] == "a0" and c[2] == "fan" for c in calls))
        calls.clear()
        await self.app._handle_fan("192.0.2.2", "013501", "percentage",
                                   b"0")  # HA fan semantics: 0% = off
        self.assertEqual(calls, [("80", b"OFF", "fan")])
        calls.clear()
        await self.app._handle_fan("192.0.2.2", "013501", "percentage",
                                   b"101")
        await self.app._handle_fan("192.0.2.2", "013501", "percentage",
                                   b"fast")
        self.assertEqual(calls, [])
        bad = [a for a in self._audits() if a["result"] == "bad-payload"]
        self.assertEqual(len(bad), 2)
        self.assertTrue(all(a["source"] == "fan" and a["epc"] == 0xA0
                            for a in bad))

    async def test_preset_and_unknown_field_handling(self) -> None:
        self._inject_fan()
        calls = self._capture_sets()
        await self.app._handle_fan("192.0.2.2", "013501", "preset_mode",
                                   "換気風量自動状態".encode("utf-8"))
        self.assertEqual(calls, [("a0", "換気風量自動状態".encode("utf-8"),
                                  "fan")])
        calls.clear()
        await self.app._handle_fan("192.0.2.2", "013501", "preset_mode",
                                   b"turbo")  # invented preset -> refused
        self.assertEqual(calls, [])
        await self.app._handle_fan("192.0.2.2", "013501", "nonsense", b"x")
        self.assertTrue(any(a["result"] == "bad-payload" and a["epc"] == 0
                            for a in self._audits()))

    async def test_fan_routing_from_mqtt_topic(self) -> None:
        seen: list[tuple[str, str, str, bytes]] = []

        async def fake(ip, eoj_hex, field, payload):
            seen.append((ip, eoj_hex, field, payload))

        self.app._handle_fan = fake
        self.app._on_mqtt("elgawa/192.0.2.2/013501/fan/percentage",
                          b"50", False)
        await asyncio.sleep(0)
        self.assertEqual(seen, [("192.0.2.2", "013501", "percentage",
                                 b"50")])
        seen.clear()
        self.app._on_mqtt("elgawa/192.0.2.2/013501/fan/preset_mode_state",
                          "換気風量自動状態".encode("utf-8"), True)
        self.assertEqual(seen, [])  # retained self-echo refused as before

    async def test_vendor_probe_rebuild_keeps_map_less_authority(self) -> None:
        # regression: the vendor-probe merge rebuilt entities passing
        # d["set_epcs"] (EMPTY set stand-in for map-less rows) as the map
        # authority -- that claims "the device's own map lists zero writable
        # EPCs" and silently demoted every accessRule switch/select on the row
        # to raw sensors. Authority for entity builds must stay None for map-less rows.
        key = self._inject_fan()
        d = self.app.devices[key]
        d["set_epcs"] = set()  # map-less stand-in, exactly as _adopt stores

        async def fake_probe(addr, eoj, mode="unicast"):
            return ({0xF1: b"\x02"},
                    {0xF0: "not accepted (Get_SNA PDC=0 esv=0x52)"}, True)

        self.app.client.probe_vendor = fake_probe
        self.pubs.clear()
        await self.app._vendor_probe_one(d)
        kinds = {s.epc: s.kind for s in d["entities"]}
        self.assertEqual(kinds.get(0x80), "switch")
        self.assertEqual(kinds.get(0xA0), "select")
        sw = [p for p in self.pubs
              if p[0].endswith("/elgawa-192_0_2_2_013501_80/config")
              and "/switch/" in p[0]]
        sen = [p for p in self.pubs
               if p[0].endswith("/elgawa-192_0_2_2_013501_80/config")
               and "/sensor/" in p[0]]
        self.assertTrue(sw and sw[-1][1] != "")
        self.assertTrue(sen and all(p[1] == "" for p in sen))

    async def test_percentage_command_full_set_path_end_to_end(self) -> None:
        key = self._inject_fan(power=b"\x30", speed=b"\x41")
        self.app.client.replies = [(Esv.SET_C_RES, None)]
        self.app.client.read_val = b"\x38"  # read-back level 8
        self.pubs.clear()
        await self.app._handle_fan("192.0.2.2", "013501", "percentage",
                                   b"100")
        self.assertEqual(self.app.client.set_props,
                         [[(0xA0, b"\x38")]])  # label back to official code
        self.assertTrue(any(a["result"] == "ok" and a["source"] == "fan"
                            and a["epc"] == 0xA0 for a in self._audits()))
        pct = [p[1] for p in self.pubs if p[0].endswith("fan/percentage_state")]
        self.assertEqual(pct, ["100"])


class DateRenderTests(unittest.TestCase):
    """MRA date-typed EPCs render the corroborated YYYY-MM-DD
    layout, never a fake decimal; garbage falls back to hex."""

    def test_date_epc_rendering(self) -> None:
        mra = load_mra()
        ac = Eoj.from_hex("013001")
        pcs = Eoj.from_hex("027901")
        self.assertEqual(
            render_value(mra, ac, 0x8E, bytes.fromhex("07e9060f")),
            "2025-06-15")
        self.assertEqual(
            render_value(mra, pcs, 0x98, bytes.fromhex("07ea0114")),
            "2026-01-20")
        # out-of-range month/day -> honest hex, no invented date
        self.assertEqual(
            render_value(mra, ac, 0x8E, bytes.fromhex("07e8ff01")),
            "0x07e8ff01")
        # 1-byte enum EPCs unaffected; ASCII EPCs unaffected
        self.assertEqual(render_value(mra, ac, 0x8F, bytes.fromhex("42")),
                         "通常動作中")
        # an all-zero 4-byte date is NOT a date -> hex (measured registry has
        # no such row today, but the guard must stay honest)
        self.assertEqual(
            render_value(mra, pcs, 0x98, bytes.fromhex("00000000")),
            "0x00000000")


class QuirksTests(unittest.IsolatedAsyncioTestCase):
    """Operator behaviour pins from [devices.*] -- transport pin,
    expect_setcres=false (measured silent-SetC models), sync_delay_s hint."""

    DB = "var/tmp_m3_quirks_test.sqlite3"

    def setUp(self) -> None:
        cfg = Config(
            mqtt=MqttConfig(host="127.0.0.1"),
            echonet=EchonetConfig(poll_interval_s=300, poll_fast_s=60,
                                  set_min_gap_s=0.0, vendor_probe=False),
            discovery=DiscoveryConfig(device_overrides={
                "192.0.2.22": {"transport": "unicast"},
                "192.0.2.23": {"transport": "multicast"},
                "192.0.2.20": {"expect_setcres": False, "sync_delay_s": 1},
            }),
            storage=StorageConfig(db_path=self.DB),
            write_policy=WritePolicy(default="deny",
                                     allow_classes={"0x0130": [0x80]}),
        )
        self.app = BridgeApp(cfg)
        self.app.client = _FakeClient()
        self.ac = Eoj(0x01, 0x30, 0x01)

    def tearDown(self) -> None:
        self.app.registry.close()
        for suffix in ("", "-wal", "-shm"):
            try:
                os.remove(self.DB + suffix)
            except FileNotFoundError:
                pass

    def _inject_ac(self, ip: str, transport: str) -> dict:
        self.app.devices[f"{ip}|013001"] = {
            "ip": ip, "eoj": self.ac, "port": 3610, "transport": transport,
            "values": {0x80: b"\x31"}, "supported": [0x80], "entities": [],
            "set_epcs": {0x80}, "tier_fast": [], "tier_slow": [0x80],
            "last_fast": 0.0, "last_slow": 0.0, "last_any_get": 0.0,
            "last_success": time.time(), "online": True,
        }
        return self.app.devices[f"{ip}|013001"]

    def _audits(self) -> list[dict]:
        return self.app.registry.recent_audit(limit=10)

    def test_transport_pin_applies_on_warm_start(self) -> None:
        # registry row still says multicast (measured before the 2026-11-20
        # power cycle); the operator pin wins for the runtime view
        self.app.registry.upsert_device(
            "192.0.2.22", "013001", time.time(), class_code=0x0130,
            transport="multicast", values={0x80: b"\x31"}, errors={},
            readable=[0x80])
        self.app._adopt_persisted()
        d = self.app.devices["192.0.2.22|013001"]
        self.assertEqual(d["transport"], "unicast")
        self.assertTrue(d["transport_pinned"])

    async def test_adopt_applies_pin(self) -> None:
        from elgawa.model.device import DeviceInfo
        info = DeviceInfo(eoj=self.ac, values={0x80: b"\x31"},
                          transport="multicast")
        await self.app._adopt("192.0.2.22", 3610, self.ac, info,
                              time.time())
        d = self.app.devices["192.0.2.22|013001"]
        self.assertEqual(d["transport"], "unicast")
        self.assertTrue(d["transport_pinned"])

    async def test_pinned_multicast_skips_transport_reprobe(self) -> None:
        # wake-window heuristic must not re-litigate a deliberate pin
        d = self._inject_ac("192.0.2.23", "multicast")
        self.app._apply_transport_quirk(d)
        self.assertEqual(d["transport"], "multicast")
        self.assertTrue(d["transport_pinned"])
        await self.app._reprobe_one(d)
        self.assertEqual(self.app.client.requests, [])

    async def test_pinned_multicast_not_promoted_by_setcres(self) -> None:
        d = self._inject_ac("192.0.2.23", "multicast")
        self.app._apply_transport_quirk(d)
        spec = _Spec(0x80, "switch", b"\x30", b"\x31")
        d["entities"] = [spec]
        self.app.client.replies = [(Esv.SET_C_RES, None)]
        self.app.client.read_val = b"\x30"
        await self.app._execute_set(d, spec, 0x80, b"\x30", "ON", "mqtt")
        self.assertEqual(d["transport"], "multicast")  # promotion suppressed
        self.assertTrue(any(a["result"] == "ok" for a in self._audits()))

    async def test_expect_setcres_false_info_and_sync_reread(self) -> None:
        import logging
        d = self._inject_ac("192.0.2.20", "unicast")
        spec = _Spec(0x80, "switch", b"\x30", b"\x31")
        d["entities"] = [spec]
        self.app.client.replies = []  # SetC silence (measured model trait)
        calls = {"n": 0}

        async def read_later(addr, eoj, epcs, info, probing=False,
                             mode="unicast"):
            calls["n"] += 1
            if calls["n"] > 1:  # immediate read-back silent; sync read ON
                info.values = {0x80: b"\x30"}
            return mode

        self.app.client._read_epcs = read_later
        with self.assertLogs("elgawa", level="INFO") as logs:
            await self.app._execute_set(d, spec, 0x80, b"\x30", "ON", "mqtt")
            await d["_sync_task"]
        # audit keeps the wire truth regardless of the quirk
        self.assertTrue(any(a["result"] == "unicast-unconfirmed"
                            and a["epc"] == 0x80 for a in self._audits()))
        joined = "\n".join(logs.output)
        self.assertIn("quirk expect_setcres=false", joined)
        self.assertNotIn("set unconfirmed: unicast SetC", joined)  # no WARN
        self.assertFalse([r for r in logs.records
                          if r.levelno >= logging.WARNING])
        # the delayed re-read synced the reported value
        self.assertIn("quirk sync re-read", joined)
        self.assertEqual(d["values"][0x80], b"\x30")


class CommandSubscriptionMatchTests(unittest.TestCase):
    """Regression: every command_topic emitted by ha/payloads.py must match
    at least one MQTT filter in BridgeApp._command_subscriptions()."""

    @staticmethod
    def _mqtt_matches(topic_filter: str, topic: str) -> bool:
        f_parts = topic_filter.split("/")
        t_parts = topic.split("/")
        for i, fp in enumerate(f_parts):
            if fp == "#":
                return True
            if i >= len(t_parts):
                return False
            if fp != "+" and fp != t_parts[i]:
                return False
        return len(f_parts) == len(t_parts)

    def test_all_command_topics_are_subscribed(self) -> None:
        from elgawa.ha.payloads import (
            topic_climate, topic_cmd, topic_fan, topic_refresh, topic_set,
        )
        cfg = Config(
            mqtt=MqttConfig(host="127.0.0.1", base_topic="elgawa"),
            storage=StorageConfig(db_path=":memory:"),
        )
        app = BridgeApp(cfg)
        try:
            filters = [f for f, _qos in app._command_subscriptions()]
        finally:
            app.registry.close()

        ac = Eoj(0x01, 0x30, 0x01)
        ap = Eoj(0x01, 0x35, 0x01)
        cmd_topics = [
            topic_set("elgawa", "192.0.2.20", ac, 0x80),
            topic_climate("elgawa", "192.0.2.20", ac, "mode"),
            topic_climate("elgawa", "192.0.2.20", ac, "temperature"),
            topic_climate("elgawa", "192.0.2.20", ac, "fan_mode"),
            topic_climate("elgawa", "192.0.2.20", ac, "swing_mode"),
            topic_climate("elgawa", "192.0.2.20", ac, "swing_horizontal_mode"),
            topic_fan("elgawa", "192.0.2.21", ap, "percentage"),
            topic_fan("elgawa", "192.0.2.21", ap, "preset_mode"),
            topic_refresh("elgawa", "192.0.2.20", ac),
            topic_cmd("elgawa", "refresh"),
            topic_cmd("elgawa", "rescan"),
            topic_cmd("elgawa", "mra_update"),
        ]
        for topic in cmd_topics:
            with self.subTest(cmd=topic):
                self.assertTrue(
                    any(self._mqtt_matches(flt, topic) for flt in filters),
                    f"command topic {topic!r} does not match any filter in {filters}",
                )

        # State topics under climate/fan must NOT match command filters (avoid self-echo)
        state_topics = [
            topic_climate("elgawa", "192.0.2.20", ac, "mode_state"),
            topic_climate("elgawa", "192.0.2.20", ac, "temperature_state"),
            topic_climate("elgawa", "192.0.2.20", ac, "fan_mode_state"),
            topic_climate("elgawa", "192.0.2.20", ac, "current_temperature"),
            topic_climate("elgawa", "192.0.2.20", ac, "swing_mode_state"),
            topic_climate("elgawa", "192.0.2.20", ac, "swing_horizontal_mode_state"),
            topic_fan("elgawa", "192.0.2.21", ap, "percentage_state"),
            topic_fan("elgawa", "192.0.2.21", ap, "preset_mode_state"),
        ]
        for topic in state_topics:
            with self.subTest(state=topic):
                self.assertFalse(
                    any(self._mqtt_matches(flt, topic) for flt in filters),
                    f"state topic {topic!r} must not match command filters {filters}",
                )


if __name__ == "__main__":
    unittest.main()
