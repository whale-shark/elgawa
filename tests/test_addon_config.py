"""HAOS add-on options.json -> runtime config.toml.

The acceptance-grade test feeds the SITE's production config (site-local,
not in the repo -- see AGENTS §2.3/§5) as the config_toml option and
requires the rendered file to still load through the normal loader with
every operational field intact -- only storage.db_path is forced to
/data, and only an EMPTY mqtt host gets the Supervisor service default.
The test skips when the site config is absent; assertions derive from
the config itself, never from hardcoded site values.
"""
from __future__ import annotations

import asyncio
import os
import tomllib
import unittest
from types import SimpleNamespace

from elgawa.cli.addon import (
    DB_PATH, DEFAULT_CONFIG_TOML, MQTT_SERVICE_HOST, ConfigInputError,
    cmd_addon_config, emit_toml, render_config,
)
from elgawa.config import load_config

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PROD = os.path.join(ROOT, "config", "config.toml")


def _load_text(text: str):
    # workspace-local temp (the system temp is not writable under the
    # file sandbox; var/tmp_* files are the established pattern here)
    p = os.path.join(ROOT, "var", "tmp_addon_test.toml")
    os.makedirs(os.path.dirname(p), exist_ok=True)
    try:
        with open(p, "w", encoding="utf-8") as fh:
            fh.write(text)
        return load_config(p)
    finally:
        try:
            os.remove(p)
        except FileNotFoundError:
            pass


class AddonRenderTests(unittest.TestCase):
    def test_production_config_round_trip(self) -> None:
        if not os.path.exists(PROD):
            self.skipTest("production config is site-local (not in repo); "
                          "copy config/config.toml here to run this check")
        with open(PROD, encoding="utf-8") as fh:
            raw = fh.read()
        base = load_config(PROD)
        cfg = _load_text(render_config({"config_toml": raw}))
        # explicit site broker IP survives; only empty hosts are defaulted
        self.assertEqual(cfg.mqtt.host, base.mqtt.host)
        self.assertEqual(cfg.mqtt.port, base.mqtt.port)
        self.assertEqual(cfg.mqtt.base_topic, base.mqtt.base_topic)
        self.assertEqual(cfg.mqtt.discovery_prefix, base.mqtt.discovery_prefix)
        # installation-level override, forced regardless of site config
        self.assertEqual(cfg.storage.db_path, DB_PATH)
        e = cfg.echonet
        b = base.echonet
        self.assertEqual(e.port, b.port)
        self.assertEqual(e.multicast_group, b.multicast_group)
        self.assertEqual(e.scan_interval_s, b.scan_interval_s)
        self.assertEqual(e.poll_interval_s, b.poll_interval_s)
        self.assertEqual(e.poll_fast_s, b.poll_fast_s)
        self.assertEqual(e.poll_fast_by_ip, b.poll_fast_by_ip)
        self.assertEqual(e.set_min_gap_s, b.set_min_gap_s)
        self.assertEqual(e.offline_after_s, b.offline_after_s)
        self.assertEqual(e.spec_topup, b.spec_topup)
        self.assertEqual(e.probe_max, b.probe_max)
        self.assertEqual(e.extra_probe_epcs, b.extra_probe_epcs)
        self.assertEqual(e.vendor_probe, b.vendor_probe)
        self.assertEqual(e.scan_seed_ips, b.scan_seed_ips)
        # quirks/identity overrides intact (types too: bool/int/str)
        self.assertEqual(cfg.discovery.device_overrides,
                         base.discovery.device_overrides)
        # the site config carries host blocks + EOJ blocks; comment-only
        # empty tables yield no entry -- loader semantics identical on
        # both sides, the equal() above proves it. Counts and quirks
        # pins are derived from the site config itself (site-local).
        self.assertEqual(len(cfg.discovery.device_overrides),
                         len(base.discovery.device_overrides))
        pins = {ip: o for ip, o in base.discovery.device_overrides.items()
                if "expect_setcres" in o or "sync_delay_s" in o
                or "transport" in o}
        self.assertTrue(pins, "site config must carry at least one quirk pin")
        for ip, opts in pins.items():
            for key, val in opts.items():
                got = cfg.discovery.device_overrides[ip][key]
                self.assertIs(got, val) if isinstance(val, bool) \
                    else self.assertEqual(got, val)
        self.assertEqual(cfg.write_policy.default, base.write_policy.default)
        self.assertEqual(cfg.write_policy.allow_classes,
                         base.write_policy.allow_classes)

    def test_defaults_service_broker_read_only(self) -> None:
        cfg = _load_text(render_config({}))
        self.assertEqual(cfg.mqtt.host, MQTT_SERVICE_HOST)
        self.assertEqual(cfg.storage.db_path, DB_PATH)
        self.assertEqual(cfg.write_policy.default, "deny")
        self.assertEqual(cfg.write_policy.allow_classes, {})
        self.assertEqual(cfg.discovery.device_overrides, {})
        # the shipped option default parses identically
        cfg2 = _load_text(render_config({"config_toml": DEFAULT_CONFIG_TOML}))
        self.assertEqual(cfg2.mqtt.host, MQTT_SERVICE_HOST)

    def test_explicit_host_not_replaced(self) -> None:
        text = render_config({"config_toml": '[mqtt]\nhost = "192.0.2.10"\n'})
        self.assertEqual(tomllib.loads(text)["mqtt"]["host"], "192.0.2.10")

    def test_bad_config_input_raises(self) -> None:
        with self.assertRaises(ConfigInputError):
            render_config({"config_toml": "[mqtt\nhost = 1"})
        with self.assertRaises(ConfigInputError):
            render_config({"config_toml":
                           '[mqtt]\nhost = "a"\n[mqtt]\nport = 1'})

    def test_vendor_fields_array_of_tables_round_trip(self) -> None:
        raw = """\
[mqtt]
host = "192.0.2.10"

[devices."192.0.2.50|013001"]
name = "Test Unit"
room = "Room A"
transport = "unicast"

[[devices."192.0.2.50|013001".vendor_fields]]
epc = "0xf1"
offset = 0
length = 1
kind = "uint"
name = "Field A"
unit = "%"

[[devices."192.0.2.50|013001".vendor_fields]]
epc = "0xf2"
offset = 2
length = 2
kind = "hex"
name = "Field B"
"""
        rendered = render_config({"config_toml": raw})
        self.assertIn('[[devices."192.0.2.50|013001".vendor_fields]]', rendered)
        cfg = _load_text(rendered)
        ov = cfg.discovery.device_overrides["192.0.2.50|013001"]
        self.assertEqual(ov["name"], "Test Unit")
        self.assertEqual(ov["room"], "Room A")
        self.assertEqual(ov["transport"], "unicast")
        self.assertEqual(
            ov["vendor_fields"],
            [
                {"epc": 0xF1, "offset": 0, "length": 1, "kind": "uint",
                 "name": "Field A", "unit": "%"},
                {"epc": 0xF2, "offset": 2, "length": 2, "kind": "hex",
                 "name": "Field B", "unit": None},
            ],
        )

    def test_climate_override_round_trip(self) -> None:
        raw = """\
[mqtt]
host = "192.0.2.10"

[devices."192.0.2.50"]
room = "Room A"

[devices."192.0.2.50".climate]
min_temp = 16
max_temp = 31
modes = ["heat", "cool", "dry", "fan_only"]
mode_codes = { fan_only = "0x40" }
fan_modes = [
  { label = "Auto", edt = "0x41" },
  { label = "Quiet", edt = "0x31" },
  { label = "High", edt = "0x35" },
]
swing_modes = [
  { label = "Vertical", edt = "0x41" },
  { label = "Off", edt = "0x31" },
]
swing_horizontal_modes = [
  { label = "Swing", epcs = { "0xa3" = "0x42", "0xa5" = "0x6f" }, match = { "0xa3" = "0x42" } },
  { label = "Center", epcs = { "0xa3" = "0x31", "0xa5" = "0x54" } },
]
"""
        base = _load_text(raw)
        rendered = render_config({"config_toml": raw})
        cfg = _load_text(rendered)
        self.assertEqual(
            cfg.discovery.device_overrides["192.0.2.50"],
            base.discovery.device_overrides["192.0.2.50"],
        )

    def test_emit_toml_array_of_tables_and_edge_cases(self) -> None:
        data = {
            "empty_list": [],
            "mixed": [{"k": 1}, "plain"],
            "items": [
                {"name": "first", "meta": {"flag": True}},
                {},
            ],
        }
        text = emit_toml(data)
        self.assertEqual(tomllib.loads(text), data)
        with self.assertRaises(TypeError):
            emit_toml({"bad": None})

    def test_project_and_addon_slug_are_elgawa(self) -> None:
        with open(os.path.join(ROOT, "pyproject.toml"), "rb") as fh:
            proj = tomllib.load(fh)
        self.assertEqual(proj["project"]["name"], "elgawa")
        self.assertIn("elgawa", proj["project"]["scripts"])
        self.assertNotIn("echonetlite-bridge", proj["project"]["scripts"])
        manifest = os.path.join(ROOT, "ha-addons", "elgawa", "config.yaml")
        self.assertTrue(os.path.isfile(manifest))
        with open(manifest, encoding="utf-8") as fh:
            text = fh.read()
        self.assertIn('slug: "elgawa"', text)
        # Single-source layout: no duplicated source mirror under ha-addons/
        self.assertFalse(os.path.exists(os.path.join(ROOT, "ha-addons", "elgawa", "rootfs")))
        dockerfile = os.path.join(ROOT, "Dockerfile")
        with open(dockerfile, encoding="utf-8") as fh:
            df_text = fh.read()
        self.assertIn("COPY src/elgawa /opt/bridge/src/elgawa", df_text)
        # Third-party reference datasets are fetched at startup, never baked
        # into the container image.
        self.assertNotIn("fetch_mra.py", df_text)
        self.assertNotIn("fetch_mfr.py", df_text)
        ep = os.path.join(ROOT, "deploy", "entrypoint.sh")
        with open(ep, encoding="utf-8") as fh:
            ep_text = fh.read()
        self.assertIn("ELGAWA_MFR_XLSX=/data/mfr/list_code.xlsx", ep_text)
        self.assertIn("--config-in /config/config.toml", ep_text)
        self.assertIn("ELGAWA_CONFIG", ep_text)
        from elgawa.spec.mfr import DEFAULT_XLSX
        self.assertTrue(DEFAULT_XLSX.is_absolute())

    def test_version_declarations_match(self) -> None:
        import importlib.util
        import io
        import json
        import shutil
        from contextlib import redirect_stdout
        from pathlib import Path
        from elgawa import __version__
        from elgawa.cli.main import build_parser
        from elgawa.ha.payloads import bridge_button_config, bridge_update_config

        spec = importlib.util.spec_from_file_location(
            "version_check", os.path.join(ROOT, "tools", "version_check.py")
        )
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        versions = mod.read_versions()
        self.assertEqual(len(set(versions.values())), 1, f"mismatch: {versions}")
        ver = next(iter(versions.values()))
        self.assertEqual(ver, __version__)
        self.assertEqual(mod.main([]), 0)
        self.assertEqual(mod.main(["--tag", f"v{ver}"]), 0)
        self.assertEqual(mod.main(["--tag", "v0.0.0"]), 1)

        # HA bridge parent device exposes sw_version
        _, btn_raw = bridge_button_config(
            "rescan", "再スキャン", "elgawa", "homeassistant", "elgawa/availability"
        )
        _, upd_raw = bridge_update_config(
            "elgawa", "homeassistant", "elgawa/availability"
        )
        self.assertEqual(json.loads(btn_raw)["device"]["sw_version"], __version__)
        self.assertEqual(json.loads(upd_raw)["device"]["sw_version"], __version__)

        # CLI --version outputs "elgawa <version>"
        buf = io.StringIO()
        with redirect_stdout(buf), self.assertRaises(SystemExit) as cm:
            build_parser().parse_args(["--version"])
        self.assertEqual(cm.exception.code, 0)
        self.assertEqual(buf.getvalue().strip(), f"elgawa {__version__}")

        # bump_version updates a temporary copy cleanly and passes read_versions
        bspec = importlib.util.spec_from_file_location(
            "bump_version", os.path.join(ROOT, "tools", "bump_version.py")
        )
        bmod = importlib.util.module_from_spec(bspec)
        bspec.loader.exec_module(bmod)
        tmp = Path(ROOT) / "var" / "tmp_bump_test"
        if tmp.exists():
            shutil.rmtree(tmp)
        try:
            (tmp / "src" / "elgawa").mkdir(parents=True)
            (tmp / "ha-addons" / "elgawa").mkdir(parents=True)
            for rel in ("pyproject.toml", "src/elgawa/__init__.py", "ha-addons/elgawa/config.yaml"):
                shutil.copy2(Path(ROOT) / rel, tmp / rel)
            bmod.bump_versions("2.3.4", root=tmp)
            self.assertEqual(
                mod.read_versions(root=tmp),
                {
                    "pyproject.toml": "2.3.4",
                    "src/elgawa/__init__.py": "2.3.4",
                    "ha-addons/elgawa/config.yaml": "2.3.4",
                },
            )
            with self.assertRaises(ValueError):
                bmod.bump_versions("not-a-semver", root=tmp)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_addon_config_standalone_config_in(self) -> None:
        src = os.path.join(ROOT, "var", "tmp_standalone_in.toml")
        dst = os.path.join(ROOT, "var", "tmp_standalone_out.toml")
        os.makedirs(os.path.dirname(src), exist_ok=True)
        try:
            with open(src, "w", encoding="utf-8") as fh:
                fh.write(
                    '[mqtt]\nhost = "192.0.2.10"\n'
                    '[web]\nenabled = true\nport = 8088\n'
                )
            args = SimpleNamespace(options="", config_in=src, out=dst)
            rc = asyncio.run(cmd_addon_config(args))
            self.assertEqual(rc, 0)
            cfg = load_config(dst)
            self.assertEqual(cfg.mqtt.host, "192.0.2.10")
            self.assertEqual(cfg.storage.db_path, DB_PATH)
            self.assertEqual(cfg.web.port, 8088)
            # missing --config-in file fails fast (rc=2), never falls back silently
            missing = SimpleNamespace(options="", config_in=src + ".missing", out=dst)
            self.assertEqual(asyncio.run(cmd_addon_config(missing)), 2)
        finally:
            for p in (src, dst):
                try:
                    os.remove(p)
                except FileNotFoundError:
                    pass


if __name__ == "__main__":
    unittest.main()
