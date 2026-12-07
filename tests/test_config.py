"""Config loader tests: defaults, TOML parsing, validation, write-policy matrix.

Temp TOML fixtures go under repo-local ``var/test-config-*.toml`` and are
deleted in cleanup (var/ is the runtime state dir; storage.db_path default
lives there too).
"""
import unittest
from pathlib import Path

from elgawa.config import (
    ConfigError,
    WritePolicy,
    _WILDCARD,
    load_config,
)

REPO = Path(__file__).resolve().parents[1]
VAR = REPO / "var"


def write_fixture(name: str, text: str, case: unittest.TestCase) -> str:
    """Write var/test-config-<name>.toml, schedule deletion, return path str."""
    VAR.mkdir(parents=True, exist_ok=True)
    path = VAR / f"test-config-{name}.toml"
    path.write_text(text, encoding="utf-8")
    case.addCleanup(path.unlink, True)
    return str(path)


class TestDefaults(unittest.TestCase):
    def test_none_path_gives_all_defaults(self):
        cfg = load_config(None)
        m, e = cfg.mqtt, cfg.echonet
        self.assertEqual(m.host, "127.0.0.1")
        self.assertEqual(m.port, 1883)
        self.assertEqual(m.base_topic, "elgawa")
        self.assertEqual(m.discovery_prefix, "homeassistant")
        self.assertIsNone(m.username)
        self.assertIsNone(m.password)
        self.assertEqual(m.keepalive, 60)
        self.assertEqual(e.port, 3610)
        self.assertEqual(e.multicast_group, "224.0.23.0")
        self.assertEqual(e.bind, "0.0.0.0")
        self.assertEqual(e.scan_interval_s, 900)
        self.assertEqual(e.poll_interval_s, 300)
        self.assertEqual(e.poll_fast_s, 120)
        self.assertEqual(e.poll_fast_by_ip, {})
        self.assertAlmostEqual(e.set_min_gap_s, 2.0)
        self.assertEqual(e.scan_seed_ips, ())
        self.assertEqual(e.offline_after_s, 900)
        self.assertAlmostEqual(e.response_timeout_s, 2.0)
        self.assertAlmostEqual(e.min_send_gap_s, 0.3)
        self.assertEqual(e.value_chunk, 40)
        self.assertEqual(e.probe_max, 64)
        self.assertEqual(cfg.write_policy.default, "deny")
        self.assertEqual(cfg.write_policy.allow_classes, {})
        self.assertFalse(cfg.discovery.group_by_node)  # Z2M-bridge chain default
        self.assertEqual(cfg.discovery.device_overrides, {})
        self.assertEqual(cfg.storage.db_path, "var/registry.sqlite3")
        self.assertEqual(cfg.logging.level, "INFO")
        self.assertFalse(cfg.logging.packet_capture)

    def test_missing_file_gives_defaults(self):
        cfg = load_config(str(VAR / "test-config-does-not-exist.toml"))
        self.assertEqual(cfg.mqtt.host, "127.0.0.1")
        self.assertEqual(cfg.echonet.poll_interval_s, 300)

    def test_empty_file_gives_defaults_without_host_error(self):
        path = write_fixture("empty", "", self)
        cfg = load_config(path)
        self.assertEqual(cfg.mqtt.host, "127.0.0.1")


class TestParse(unittest.TestCase):
    def test_full_file_all_fields(self):
        text = """
[mqtt]
host = "192.0.2.10"
port = 8883
base_topic = "ehl"
discovery_prefix = "ha-disc"
username = "u1"
password = "p1"
keepalive = 30

[echonet]
port = 3620
multicast_group = "224.0.26.0"
bind = "192.0.2.50"
scan_interval_s = 60
poll_interval_s = 10
offline_after_s = 120
response_timeout_s = 1.5
min_send_gap_s = 0.5
value_chunk = 20
probe_max = 32

[write_policy]
default = "deny"
allow_classes = { "0x0135" = ["0x80", "0x30"], "0x0130" = [128, "0x81"] }

[storage]
db_path = "var/x.sqlite3"

[logging]
level = "DEBUG"
packet_capture = true
"""
        path = write_fixture("full", text, self)
        cfg = load_config(path)
        m, e = cfg.mqtt, cfg.echonet
        self.assertEqual(m.host, "192.0.2.10")
        self.assertEqual(m.port, 8883)
        self.assertEqual(m.base_topic, "ehl")
        self.assertEqual(m.discovery_prefix, "ha-disc")
        self.assertEqual(m.username, "u1")
        self.assertEqual(m.password, "p1")
        self.assertEqual(m.keepalive, 30)
        self.assertEqual(e.port, 3620)
        self.assertEqual(e.multicast_group, "224.0.26.0")
        self.assertEqual(e.bind, "192.0.2.50")
        self.assertEqual(e.scan_interval_s, 60)
        self.assertEqual(e.poll_interval_s, 10)
        self.assertEqual(e.offline_after_s, 120)
        self.assertAlmostEqual(e.response_timeout_s, 1.5)
        self.assertAlmostEqual(e.min_send_gap_s, 0.5)
        self.assertEqual(e.value_chunk, 20)
        self.assertEqual(e.probe_max, 32)
        # hex strings AND plain ints, all parsed via int(x, 0)
        self.assertEqual(cfg.write_policy.allow_classes,
                         {"0x0135": [0x80, 0x30], "0x0130": [128, 0x81]})
        self.assertEqual(cfg.storage.db_path, "var/x.sqlite3")
        self.assertEqual(cfg.logging.level, "DEBUG")
        self.assertTrue(cfg.logging.packet_capture)

    def test_missing_host_raises_valueerror(self):
        path = write_fixture(
            "nohost", '[mqtt]\nport = 1883\n\n[echonet]\nport = 3610\n', self
        )
        with self.assertRaises(ValueError) as cm:
            load_config(path)
        self.assertIsInstance(cm.exception, ConfigError)
        self.assertIn("host", str(cm.exception))

    def test_no_mqtt_section_at_all_raises(self):
        path = write_fixture("nomqtt", '[logging]\nlevel = "DEBUG"\n', self)
        with self.assertRaises(ValueError):
            load_config(path)

    def test_unknown_section_and_keys_tolerated(self):
        text = ('[mqtt]\nhost = "10.0.0.1"\ntls = false\n\n'
                '[some_future_section]\nwhatever = 1\n\n'
                '[echonet]\nbogus_key = "x"\npoll_interval_s = 45\n')
        path = write_fixture("unknown", text, self)
        cfg = load_config(path)
        self.assertEqual(cfg.mqtt.host, "10.0.0.1")
        self.assertEqual(cfg.echonet.poll_interval_s, 45)
        self.assertEqual(cfg.echonet.scan_interval_s, 900)  # untouched default

    def test_interval_below_one_raises(self):
        path = write_fixture(
            "interval", '[mqtt]\nhost = "h"\n\n[echonet]\npoll_interval_s = 0\n', self
        )
        with self.assertRaises(ConfigError):
            load_config(path)

    def test_discovery_and_devices_sections(self):
        text = """
[mqtt]
host = "127.0.0.1"

[discovery]
group_by_node = true

[devices."192.0.2.32"]
mfr_code = "0xaa"
model = "MODEL-X1"
name = "テストゲートウェイ"

[devices."192.0.2.31"]
mfr_code = 187
manufacturer = "示例工業株式会社"
"""
        path = write_fixture("discovery", text, self)
        cfg = load_config(path)
        self.assertTrue(cfg.discovery.group_by_node)
        self.assertEqual(cfg.discovery.device_overrides, {
            "192.0.2.32": {"mfr_code": "0000AA",
                              "model": "MODEL-X1", "name": "テストゲートウェイ"},
            "192.0.2.31": {"mfr_code": "0000BB",
                              "manufacturer": "示例工業株式会社"},
        })

    def test_set_min_gap_s_parse_and_bounds(self):
        # SetC rate limit knob (0 = disabled, negative rejected,
        # bool/string values refused like every other numeric)
        p = write_fixture("setgap",
                          '[mqtt]\nhost = "127.0.0.1"\n[echonet]\n'
                          'set_min_gap_s = 0.5\n', self)
        self.assertAlmostEqual(load_config(p).echonet.set_min_gap_s, 0.5)
        p = write_fixture("setgap0",
                          '[mqtt]\nhost = "127.0.0.1"\n[echonet]\n'
                          'set_min_gap_s = 0\n', self)
        self.assertEqual(load_config(p).echonet.set_min_gap_s, 0.0)
        p = write_fixture("setgapneg",
                          '[mqtt]\nhost = "127.0.0.1"\n[echonet]\n'
                          'set_min_gap_s = -1\n', self)
        with self.assertRaises(ConfigError):
            load_config(p)
        p = write_fixture("setgapbool",
                          '[mqtt]\nhost = "127.0.0.1"\n[echonet]\n'
                          'set_min_gap_s = "yes"\n', self)
        with self.assertRaises(ConfigError):
            load_config(p)

    def test_devices_bad_key_or_type_raises(self):
        bad_key = write_fixture(
            "devbadkey",
            '[mqtt]\nhost = "127.0.0.1"\n[devices."192.0.2"]\nmodel = "x"\n',
            self)
        with self.assertRaises(ConfigError):
            load_config(bad_key)
        bad_type = write_fixture(
            "devbadtype",
            '[mqtt]\nhost = "127.0.0.1"\n[devices."10.0.0.1"]\n'
            'model = 12\n', self)
        with self.assertRaises(ConfigError):
            load_config(bad_type)
        bad_code = write_fixture(
            "devbadcode",
            '[mqtt]\nhost = "127.0.0.1"\n[devices."10.0.0.1"]\n'
            'mfr_code = "zz"\n', self)
        with self.assertRaises(ConfigError):
            load_config(bad_code)
        bad_bool = write_fixture(
            "devbadbool",
            '[mqtt]\nhost = "127.0.0.1"\n[devices."10.0.0.1"]\n'
            'mfr_code = true\n', self)
        with self.assertRaises(ConfigError):
            load_config(bad_bool)

    def test_devices_quirk_fields_parsed_and_validated(self):
        # Behaviour pins per IP / per EOJ row
        p = write_fixture(
            "devquirk",
            '[mqtt]\nhost = "127.0.0.1"\n'
            '[devices."10.0.0.1"]\nname = "テスト室"\n'
            'expect_setcres = false\nsync_delay_s = 90\n'
            '[devices."10.0.0.2|013001"]\ntransport = "unicast"\n', self)
        cfg = load_config(p)
        self.assertEqual(cfg.discovery.device_overrides, {
            "10.0.0.1": {"name": "テスト室", "expect_setcres": False,
                         "sync_delay_s": 90},
            "10.0.0.2|013001": {"transport": "unicast"},
        })
        # transport must be one of the two real modes
        for bad in ('transport = "auto"', 'transport = 1',
                    'expect_setcres = "no"', 'expect_setcres = 0',
                    'sync_delay_s = true', 'sync_delay_s = -5',
                    'sync_delay_s = 3601'):
            with self.subTest(bad):
                q = write_fixture(
                    "devquirkbad",
                    '[mqtt]\nhost = "127.0.0.1"\n[devices."10.0.0.1"]\n'
                    f"{bad}\n", self)
                with self.assertRaises(ConfigError):
                    load_config(q)

    def test_devices_per_eoj_key_accepted_and_validated(self):
        # Optional "|EOJhex" tail addresses one row exactly
        p = write_fixture("deveoj",
                          '[mqtt]\nhost = "127.0.0.1"\n'
                          '[devices."10.0.0.1|027901"]\nmodel = "MODEL-X1"\n',
                          self)
        cfg = load_config(p)
        self.assertEqual(list(cfg.discovery.device_overrides),
                         ["10.0.0.1|027901"])
        self.assertEqual(
            cfg.discovery.device_overrides["10.0.0.1|027901"]["model"],
            "MODEL-X1")
        for name, tail in (("deveojbad", "zz"), ("deveojshort", "0279"),
                           ("deveojlong", "0279010")):
            bad = write_fixture(
                name,
                f'[mqtt]\nhost = "127.0.0.1"\n[devices."10.0.0.1|{tail}"]\n'
                'model = "x"\n', self)
            with self.assertRaises(ConfigError):
                load_config(bad)

    def test_devices_vendor_fields_parsed_and_validated(self):
        # operator-declared vendor sub-fields, ip|eoj key only
        p = write_fixture(
            "devvf",
            '[mqtt]\nhost = "127.0.0.1"\n'
            '[devices."10.0.0.1|013501"]\n'
            '[[devices."10.0.0.1|013501".vendor_fields]]\n'
            'epc = "0xf1"\noffset = 0\nlength = 1\nkind = "uint"\n'
            'name = "計測A（意味未確認）"\nunit = "%"\n'
            '[[devices."10.0.0.1|013501".vendor_fields]]\n'
            'epc = 0xf2\noffset = 16\nlength = 2\nkind = "hex"\n'
            'name = "設定B"\n', self)
        cfg = load_config(p)
        self.assertEqual(
            cfg.discovery.device_overrides["10.0.0.1|013501"]["vendor_fields"],
            [{"epc": 0xf1, "offset": 0, "length": 1, "kind": "uint",
              "name": "計測A（意味未確認）", "unit": "%"},
             {"epc": 0xf2, "offset": 16, "length": 2, "kind": "hex",
              "name": "設定B", "unit": None}])
        # structural validation only -- the bridge never infers meaning
        for bad in (
            '[[devices."10.0.0.1|013501".vendor_fields]]\nepc = "zz"\n'
            'offset = 0\nlength = 1\nkind = "uint"\nname = "x"',
            '[[devices."10.0.0.1|013501".vendor_fields]]\nepc = "0xf1"\n'
            'offset = -1\nlength = 1\nkind = "uint"\nname = "x"',
            '[[devices."10.0.0.1|013501".vendor_fields]]\nepc = "0xf1"\n'
            'offset = 0\nlength = 0\nkind = "uint"\nname = "x"',
            '[[devices."10.0.0.1|013501".vendor_fields]]\nepc = "0xf1"\n'
            'offset = 0\nlength = 1\nkind = "float"\nname = "x"',
            '[[devices."10.0.0.1|013501".vendor_fields]]\nepc = "0xf1"\n'
            'offset = 0\nlength = 1\nkind = "uint"\nname = "  "'):
            with self.subTest(bad):
                q = write_fixture(
                    "devvfbad",
                    '[mqtt]\nhost = "127.0.0.1"\n'
                    '[devices."10.0.0.1|013501"]\n' + bad + "\n", self)
                with self.assertRaises(ConfigError):
                    load_config(q)
        # ip-only key (no |eoj) is ambiguous for a parent EOJ -> rejected
        q = write_fixture(
            "devvfnosep",
            '[mqtt]\nhost = "127.0.0.1"\n[devices."10.0.0.1"]\n'
            '[[devices."10.0.0.1".vendor_fields]]\nepc = "0xf1"\n'
            'offset = 0\nlength = 1\nkind = "uint"\nname = "x"\n', self)
        with self.assertRaises(ConfigError):
            load_config(q)

    def test_device_room_override_parses_and_rejects_bad(self):
        p = write_fixture(
            "devroom",
            '[mqtt]\nhost = "127.0.0.1"\n'
            '[devices."192.0.2.10"]\nroom = "  Room A  "\n'
            '[devices."192.0.2.10|013001"]\nroom = "Room B"\n',
            self,
        )
        cfg = load_config(p)
        self.assertEqual(
            cfg.discovery.device_overrides["192.0.2.10"],
            {"room": "Room A"},
        )
        self.assertEqual(
            cfg.discovery.device_overrides["192.0.2.10|013001"],
            {"room": "Room B"},
        )
        for bad in ('room = ""', 'room = "   "', "room = 123", "room = true"):
            with self.subTest(bad):
                q = write_fixture(
                    "devroombad",
                    '[mqtt]\nhost = "127.0.0.1"\n'
                    f'[devices."192.0.2.10"]\n{bad}\n',
                    self,
                )
                with self.assertRaises(ConfigError):
                    load_config(q)

    def test_devices_climate_override_parses_and_validates(self):
        p = write_fixture(
            "devclimate",
            """
[mqtt]
host = "127.0.0.1"

[devices."192.0.2.20".climate]
min_temp = 16
max_temp = 31
modes = ["heat", "cool", "dry", "fan_only"]
mode_codes = { fan_only = "0x40" }
fan_modes = [
  { label = "Auto", edt = "0x41" },
  { label = "Low", edt = "0x31" },
  { label = "High", edt = 0x35 },
]
swing_modes = [
  { label = "Vertical", edt = "0x41" },
  { label = "Off", edt = "0x31" },
]
swing_horizontal_modes = [
  { label = "Swing", epcs = { "0xa3" = "0x42", "0xa5" = "0x6f" }, match = { "0xa3" = "0x42" } },
  { label = "Center", epcs = { "0xa3" = "0x31", "0xa5" = "0x54" } },
]
""",
            self,
        )
        cfg = load_config(p)
        cl = cfg.discovery.device_overrides["192.0.2.20"]["climate"]
        self.assertEqual(cl["min_temp"], 16)
        self.assertEqual(cl["max_temp"], 31)
        self.assertEqual(cl["modes"], ["heat", "cool", "dry", "fan_only"])
        self.assertEqual(cl["mode_codes"], {"fan_only": 0x40})
        self.assertEqual(
            cl["fan_modes"],
            [
                {"label": "Auto", "edt": 0x41},
                {"label": "Low", "edt": 0x31},
                {"label": "High", "edt": 0x35},
            ],
        )
        self.assertEqual(
            cl["swing_modes"],
            [
                {"label": "Vertical", "epcs": {0xA3: 0x41}, "match": {0xA3: 0x41}},
                {"label": "Off", "epcs": {0xA3: 0x31}, "match": {0xA3: 0x31}},
            ],
        )
        self.assertEqual(
            cl["swing_horizontal_modes"],
            [
                {"label": "Swing", "epcs": {0xA3: 0x42, 0xA5: 0x6F}, "match": {0xA3: 0x42}},
                {"label": "Center", "epcs": {0xA3: 0x31, 0xA5: 0x54}, "match": {0xA3: 0x31, 0xA5: 0x54}},
            ],
        )

        bad_cases = (
            'climate = "bad"',
            '[devices."192.0.2.20".climate]\nmin_temp = 30\nmax_temp = 20',
            '[devices."192.0.2.20".climate]\nmin_temp = -1',
            '[devices."192.0.2.20".climate]\nmax_temp = 51',
            '[devices."192.0.2.20".climate]\nmin_temp = true',
            '[devices."192.0.2.20".climate]\nmodes = []',
            '[devices."192.0.2.20".climate]\nmodes = ["off"]',
            '[devices."192.0.2.20".climate]\nmodes = ["cool", "cool"]',
            '[devices."192.0.2.20".climate]\nmode_codes = { eco = "0x40" }',
            '[devices."192.0.2.20".climate]\nmode_codes = { fan_only = "0x1ff" }',
            '[devices."192.0.2.20".climate]\nfan_modes = []',
            '[devices."192.0.2.20".climate]\nfan_modes = [{ label = "A", edt = "0x41" }, { label = "A", edt = "0x31" }]',
            '[devices."192.0.2.20".climate]\nfan_modes = [{ label = "A", edt = "0x41" }, { label = "B", edt = "0x41" }]',
            '[devices."192.0.2.20".climate]\nswing_modes = [{ label = "X" }]',
            '[devices."192.0.2.20".climate]\nswing_modes = [{ label = "X", edt = "0x41", epcs = { "0xa3" = "0x41" } }]',
            '[devices."192.0.2.20".climate]\nswing_horizontal_modes = [{ label = "X", epcs = { "0x7f" = "0x41" } }]',
            '[devices."192.0.2.20".climate]\nswing_horizontal_modes = [{ label = "X", epcs = { "0xa3" = "0x41" }, match = {} }]',
        )
        for body in bad_cases:
            with self.subTest(body):
                prefix = ('[mqtt]\nhost = "127.0.0.1"\n[devices."192.0.2.20"]\n'
                          if not body.startswith("[") else '[mqtt]\nhost = "127.0.0.1"\n')
                q = write_fixture("devclimatebad", prefix + body + "\n", self)
                with self.assertRaises(ConfigError):
                    load_config(q)

    def test_poll_fast_by_ip_table_parses(self):
        path = write_fixture(
            "pfbi",
            '[mqtt]\nhost = "h"\n\n[echonet]\n'
            'poll_fast_by_ip = { "192.0.2.32" = 0, "192.0.2.31" = 600 }\n',
            self,
        )
        cfg = load_config(path)
        self.assertEqual(cfg.echonet.poll_fast_by_ip,
                         {"192.0.2.32": 0, "192.0.2.31": 600})

    def test_poll_fast_by_ip_rejects_bad_values(self):
        for toml_body, name in (
            ('poll_fast_by_ip = { "192.0.2.32" = -5 }', "pfbi-neg"),
            ('poll_fast_by_ip = { "192.0.2" = 0 }', "pfbi-key"),
            ('poll_fast_by_ip = 60', "pfbi-nottable"),
            ('poll_fast_by_ip = { "192.0.2.32" = true }', "pfbi-bool"),
        ):
            path = write_fixture(name, f'[mqtt]\nhost = "h"\n\n[echonet]\n{toml_body}\n', self)
            with self.subTest(toml_body):
                with self.assertRaises(ConfigError):
                    load_config(path)

    def test_scan_seed_ips_parses(self):
        path = write_fixture(
            "seed",
            '[mqtt]\nhost = "h"\n\n[echonet]\n'
            'scan_seed_ips = ["192.0.2.22", "10.0.0.1"]\n',
            self,
        )
        cfg = load_config(path)
        self.assertEqual(cfg.echonet.scan_seed_ips,
                         ("192.0.2.22", "10.0.0.1"))

    def test_scan_seed_ips_rejects_bad(self):
        for toml_body, name in (
            ('scan_seed_ips = ["192.0.2"]', "seed-key"),
            ('scan_seed_ips = "192.0.2.22"', "seed-notlist"),
            ('scan_seed_ips = [22]', "seed-int"),
        ):
            path = write_fixture(name, f'[mqtt]\nhost = "h"\n\n[echonet]\n{toml_body}\n', self)
            with self.subTest(toml_body):
                with self.assertRaises(ConfigError):
                    load_config(path)

    def test_extra_probe_epcs_parses(self):
        path = write_fixture(
            "epe-ok",
            '[mqtt]\nhost = "h"\n\n[echonet]\n'
            'extra_probe_epcs = { "0x0130" = ["0xf0", "0xFA", 241] }\n',
            self,
        )
        cfg = load_config(path)
        self.assertEqual(cfg.echonet.extra_probe_epcs,
                         {"0x0130": [0xF0, 0xFA, 241]})

    def test_extra_probe_epcs_rejects_bad(self):
        for toml_body, name in (
            ('extra_probe_epcs = ["0xf0"]', "epe-notable"),
            ('extra_probe_epcs = { "0x013500" = ["0xf0"] }', "epe-key"),
            ('extra_probe_epcs = { "0x0135" = ["0xff"] }', "epe-ff"),
            ('extra_probe_epcs = { "0x0135" = ["0x7f"] }', "epe-low"),
            ('extra_probe_epcs = { "0x0135" = ["zz"] }', "epe-bad"),
        ):
            path = write_fixture(name, f'[mqtt]\nhost = "h"\n\n[echonet]\n{toml_body}\n', self)
            with self.subTest(toml_body):
                with self.assertRaises(ConfigError):
                    load_config(path)

    def test_write_policy_default_invalid_raises(self):
        path = write_fixture(
            "badwp", '[mqtt]\nhost = "h"\n\n[write_policy]\ndefault = "maybe"\n', self
        )
        with self.assertRaises(ConfigError):
            load_config(path)

    def test_example_config_loads_with_production_values(self):
        cfg = load_config(str(REPO / "config" / "config.example.toml"))
        self.assertEqual(cfg.mqtt.host, "192.0.2.10")
        self.assertEqual(cfg.mqtt.port, 1883)
        self.assertEqual(cfg.mqtt.base_topic, "elgawa")
        self.assertEqual(cfg.mqtt.discovery_prefix, "homeassistant")
        self.assertIsNone(cfg.mqtt.username)
        self.assertIsNone(cfg.mqtt.password)
        self.assertEqual(cfg.echonet.port, 3610)
        self.assertEqual(cfg.echonet.multicast_group, "224.0.23.0")
        self.assertEqual(cfg.echonet.scan_interval_s, 900)
        self.assertEqual(cfg.echonet.poll_interval_s, 300)
        self.assertEqual(cfg.echonet.offline_after_s, 900)
        self.assertEqual(cfg.write_policy.default, "deny")
        self.assertEqual(cfg.write_policy.allow_classes, {"0x0135": [0x80]})
        self.assertEqual(cfg.storage.db_path, "var/registry.sqlite3")
        self.assertEqual(cfg.logging.level, "INFO")
        self.assertFalse(cfg.logging.packet_capture)


class TestWritePolicyMatrix(unittest.TestCase):
    def test_listed_class_epc_in_out(self):
        wp = WritePolicy(default="deny", allow_classes={"0x0135": [0x80, 0x30]})
        self.assertTrue(wp.allowed(0x01, 0x35, 0x80))
        self.assertTrue(wp.allowed(0x01, 0x35, 0x30))
        self.assertFalse(wp.allowed(0x01, 0x35, 0x81))  # EPC not in list

    def test_unlisted_class_default_deny(self):
        wp = WritePolicy(default="deny", allow_classes={"0x0135": [0x80]})
        self.assertFalse(wp.allowed(0x01, 0x30, 0x80))  # AC, not air purifier
        self.assertFalse(WritePolicy().allowed(0x08, 0x42, 0x80))  # bare default deny

    def test_default_allow_allows_unlisted(self):
        wp = WritePolicy(default="allow")
        self.assertTrue(wp.allowed(0x08, 0x42, 0xAA))

    def test_listed_class_narrows_even_under_default_allow(self):
        wp = WritePolicy(default="allow", allow_classes={"0x0135": [0x80]})
        self.assertTrue(wp.allowed(0x01, 0x35, 0x80))
        self.assertFalse(wp.allowed(0x01, 0x35, 0x81))
        self.assertTrue(wp.allowed(0x0A, 0xF0, 0x80))  # unlisted class falls to allow

    def test_class_key_lookup_is_case_insensitive(self):
        wp = WritePolicy(default="deny", allow_classes={"0X0135": [0x80]})
        self.assertTrue(wp.allowed(0x01, 0x35, 0x80))

    def test_wildcard_star_parsed_flagged_and_allows_any_epc(self):
        # 2026-11-20: "*" in an allow_classes list = "every EPC the device
        # itself lists in its Set map" (membership enforced one layer up
        # in entities_for_device); allowed() itself answers class-wide.
        text = '[mqtt]\nhost = "1.2.3.4"\n\n[write_policy]\n' \
               'default = "deny"\nallow_classes = { "0x0272" = ["*"] }\n'
        cfg = load_config(write_fixture("star", text, self))
        self.assertEqual(cfg.write_policy.allow_classes, {"0x0272": [_WILDCARD]})
        self.assertTrue(cfg.write_policy.has_wildcard(0x02, 0x72))
        self.assertTrue(cfg.write_policy.allowed(0x02, 0x72, 0xE4))
        self.assertFalse(cfg.write_policy.has_wildcard(0x01, 0x35))
        self.assertFalse(cfg.write_policy.allowed(0x01, 0x35, 0x80))


if __name__ == "__main__":
    unittest.main()
