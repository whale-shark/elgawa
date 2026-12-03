"""MRA auto-update support tests (user spec 2026-11-21).

Nothing here touches the network: page parsing uses fixtures, downloads
use injected byte fetchers, and the bridge check runs against monkey-
patched fetchers. Version comparison is release naming (MRA_v*) only --
never the in-content dataVersion.
"""
from __future__ import annotations

import io
import json
import unittest
import zipfile
from pathlib import Path

from elgawa import config as cfgmod
from elgawa.spec import mra as mramod
from elgawa.spec import mra_update as mu

TMP = Path(__file__).resolve().parents[1] / "var"


def _fake_dataset(root: Path, name: str) -> Path:
    d = root / name
    (d / "devices").mkdir(parents=True)
    (d / "definitions").mkdir(parents=True)
    (d / "superClass").mkdir(parents=True)
    (d / "nodeProfile").mkdir(parents=True)
    (d / "definitions" / "definitions.json").write_text(
        json.dumps({"definitions": {}}), encoding="utf-8")
    (d / "superClass" / "0x0000.json").write_text(
        json.dumps({"eoj": "0x0000"}), encoding="utf-8")
    (d / "nodeProfile" / "0x0EF0.json").write_text(
        json.dumps({"eoj": "0x0ef0"}), encoding="utf-8")
    (d / "metaData.json").write_text(
        json.dumps({"metaData": {"dataVersion": "0.0.1"}}), encoding="utf-8")
    return d


class ParseLatestTests(unittest.TestCase):
    def test_relative_and_absolute_hrefs(self):
        html = ('<a href="/wp/x/MRA_v1.4.0.zip">old</a> '
                '<a href="https://echonet.jp/wp/y/MRA_v1.10.0.zip">new</a>')
        ver, url = mu.parse_latest(html)
        self.assertEqual(ver, "1.10.0")  # numeric, not lexicographic
        self.assertEqual(url, "https://echonet.jp/wp/y/MRA_v1.10.0.zip")

    def test_no_link_means_unknown(self):
        self.assertIsNone(mu.parse_latest("<html>layout changed</html>"))

    def test_custom_pattern_and_page_url_base(self):
        html = '<div data-zip="/files/MRA_v2.3.4.zip">v2.3.4</div>'
        pat = r'data-zip="(?P<href>[^"]*MRA_v(?P<ver>\d+(?:\.\d+)+)\.zip)"'
        ver, url = mu.parse_latest(
            html, page_url="https://mirror.example/spec/", pattern=pat)
        self.assertEqual(ver, "2.3.4")
        self.assertEqual(url, "https://mirror.example/files/MRA_v2.3.4.zip")

    def test_fetch_latest_direct_zip_url_bypasses_html(self):
        def boom(*a, **kw):
            raise AssertionError("HTML getter must not be called when zip_url is set")

        ver, url = mu.fetch_latest(
            get=boom, zip_url="https://mirror.example/MRA_v3.0.1.zip")
        self.assertEqual(ver, "3.0.1")
        self.assertEqual(url, "https://mirror.example/MRA_v3.0.1.zip")

    def test_env_overrides_for_mra_and_mfr(self):
        import os
        from elgawa.spec import mfr as mfrmod
        orig_zip = os.environ.get("ELGAWA_MRA_ZIP_URL")
        orig_mfr = os.environ.get("ELGAWA_MFR_URL")
        try:
            os.environ["ELGAWA_MRA_ZIP_URL"] = "https://env.example/MRA_v4.2.0.zip"
            os.environ["ELGAWA_MFR_URL"] = "https://env.example/list_code.xlsx"
            ver, url = mu.fetch_latest(get=lambda u, t: b"")
            self.assertEqual((ver, url), ("4.2.0", "https://env.example/MRA_v4.2.0.zip"))
            self.assertEqual(
                mfrmod.default_url("https://cfg.example/list_code.xlsx"),
                "https://env.example/list_code.xlsx")
        finally:
            if orig_zip is None:
                os.environ.pop("ELGAWA_MRA_ZIP_URL", None)
            else:
                os.environ["ELGAWA_MRA_ZIP_URL"] = orig_zip
            if orig_mfr is None:
                os.environ.pop("ELGAWA_MFR_URL", None)
            else:
                os.environ["ELGAWA_MFR_URL"] = orig_mfr


class SelectVersionTests(unittest.TestCase):
    def test_highest_dataset_wins(self):
        root = TMP / "tmp_mra_sel" / "unpacked"
        if root.exists():
            import shutil
            shutil.rmtree(root)
        root.mkdir(parents=True)
        _fake_dataset(root, "MRA_v1.4.0")
        _fake_dataset(root, "MRA_v1.10.0")
        _fake_dataset(root, "MRA_v1.9.0")
        (root / "MRA_v2.0.0").mkdir()  # incomplete: no devices/ -> ignored
        best = mramod._select((str(root),))  # noqa: SLF001
        self.assertIsNotNone(best)
        self.assertEqual(best.release, "1.10.0")

    def test_release_ver_parsing(self):
        self.assertEqual(mramod.release_ver("MRA_v1.4.0"), (1, 4, 0))
        self.assertIsNone(mramod.release_ver("MRA_v1"))
        self.assertIsNone(mramod.release_ver("data"))


class DownloadExtractTests(unittest.TestCase):
    def test_roundtrip_bytes(self):
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr("MRA_v9.9.9/metaData.json",
                        json.dumps({"metaData": {"dataVersion": "9.9"}}))
            zf.writestr("MRA_v9.9.9/devices/0x0000.json", "{}")
        raw = buf.getvalue()

        def fake_get(url, timeout):
            return raw

        dest = TMP / "tmp_mra_dl"
        ver, sha, size = mu.download_extract(
            "https://echonet.jp/MRA_v9.9.9.zip", dest, get=fake_get)
        self.assertEqual(ver, "9.9.9")
        self.assertEqual(size, len(raw))
        rec = json.loads((dest / "VERSION.json").read_text(encoding="utf-8"))
        self.assertEqual(rec["bytes"], len(raw))
        self.assertEqual(rec["metaData"]["dataVersion"], "9.9")
        self.assertIn("9.9.9", mu.local_versions(dest / "unpacked"))


class BridgeMraCheckTests(unittest.TestCase):
    """run() never fires _mra_check (that is tested by config gating);
    here we drive _mra_check directly against fake fetchers."""

    def _app(self):
        from elgawa.app.bridge import BridgeApp
        cfg = cfgmod.Config()
        cfg.echonet.vendor_probe = False
        app = BridgeApp(cfg)
        pubs: list[tuple[str, str]] = []

        async def cap(topic, payload, *, retain=False, qos=0):
            pubs.append((topic, payload))
        app._safe_pub = cap  # noqa: SLF001
        return app, pubs

    def test_newer_downloads_and_summarizes_restart(self):
        app, pubs = self._app()
        app.mra_installed = "1.4.0"
        app.mra_latest = "1.4.0"
        calls: list = []

        def fake_fetch():
            return ("2.0.0", "https://echonet.jp/MRA_v2.0.0.zip")

        def fake_dl(url, dest, get=mu.http_get, timeout=120.0):
            calls.append((url, str(dest)))
            return "2.0.0", "a" * 64, 12345

        orig_fetch, orig_dl = mu.fetch_latest, mu.download_extract
        mu.fetch_latest, mu.download_extract = fake_fetch, fake_dl
        try:
            import asyncio
            asyncio.run(app._mra_check("test"))
        finally:
            mu.fetch_latest, mu.download_extract = orig_fetch, orig_dl
        self.assertEqual(calls[0][0], "https://echonet.jp/MRA_v2.0.0.zip")
        states = [json.loads(p) for t, p in pubs if t.endswith("/mra/state")]
        self.assertTrue(states, "state must be published")
        last = states[-1]
        self.assertEqual(last["latest_version"], "2.0.0")
        self.assertIn("NEXT start", last["release_summary"])
        self.assertFalse(last["in_progress"])

    def test_offline_keeps_current_and_surfaces_failure(self):
        app, pubs = self._app()
        app.mra_installed = "1.4.0"

        def boom():
            raise OSError("no network")

        orig_fetch = mu.fetch_latest
        mu.fetch_latest = boom
        try:
            import asyncio
            asyncio.run(app._mra_check("test"))
        finally:
            mu.fetch_latest = orig_fetch
        states = [json.loads(p) for t, p in pubs if t.endswith("/mra/state")]
        last = states[-1]
        self.assertEqual(last["latest_version"], "1.4.0")  # unknown == keep
        self.assertIn("check failed", last["release_summary"])
        self.assertFalse(last["in_progress"])

    def test_current_is_current(self):
        app, pubs = self._app()
        app.mra_installed = "1.4.0"

        def same():
            return ("1.4.0", "https://echonet.jp/MRA_v1.4.0.zip")

        orig_fetch = mu.fetch_latest
        mu.fetch_latest = same
        try:
            import asyncio
            asyncio.run(app._mra_check("test"))
        finally:
            mu.fetch_latest = orig_fetch
        states = [json.loads(p) for t, p in pubs if t.endswith("/mra/state")]
        self.assertIn("current", states[-1]["release_summary"])


class ConfigMraSectionTests(unittest.TestCase):
    def _load(self, text: str) -> Path:
        TMP.mkdir(parents=True, exist_ok=True)
        p = TMP / "tmp_mra_cfg.toml"
        p.write_text(text, encoding="utf-8")
        return p

    def test_defaults(self):
        cfg = cfgmod.load_config(self._load("[mqtt]\nhost='h'\n"))
        self.assertFalse(cfg.mra.auto_update)
        self.assertEqual(cfg.mra.download_dir, "")
        self.assertEqual(cfg.mra.search_dirs, [])

    def test_values(self):
        cfg = cfgmod.load_config(self._load(
            "[mqtt]\nhost='h'\n"
            '[mra]\nauto_update = true\ndownload_dir = "/x"\n'
            'search_dirs = ["/a", "/b"]\n'))
        self.assertTrue(cfg.mra.auto_update)
        self.assertEqual(cfg.mra.download_dir, "/x")
        self.assertEqual(cfg.mra.search_dirs, ["/a", "/b"])

    def test_bad_shape_rejected(self):
        with self.assertRaises(cfgmod.ConfigError):
            cfgmod.load_config(self._load('[mra]\nsearch_dirs = "/a"\n'))

    def test_source_url_and_pattern_overrides(self):
        cfg = cfgmod.load_config(self._load(
            "[mqtt]\nhost='h'\n[mra]\n"
            'page_url = "https://mirror.example/mra/"\n'
            'zip_url = "https://mirror.example/MRA_v2.1.0.zip"\n'
            'href_pattern = \'data-zip="(?P<href>[^"]*MRA_v(?P<ver>\\d+\\.\\d+\\.\\d+)\\.zip)"\'\n'
            'mfr_url = "https://mirror.example/list_code.xlsx"\n'))
        self.assertEqual(cfg.mra.page_url, "https://mirror.example/mra/")
        self.assertEqual(cfg.mra.zip_url, "https://mirror.example/MRA_v2.1.0.zip")
        self.assertIn("(?P<href>", cfg.mra.href_pattern)
        self.assertEqual(cfg.mra.mfr_url, "https://mirror.example/list_code.xlsx")

        # Invalid URL scheme rejected
        with self.assertRaises(cfgmod.ConfigError):
            cfgmod.load_config(self._load('[mra]\npage_url = "ftp://x/y"\n'))
        # Invalid regex rejected
        with self.assertRaises(cfgmod.ConfigError):
            cfgmod.load_config(self._load('[mra]\nhref_pattern = "[unclosed"\n'))
        # Regex missing required named groups rejected
        with self.assertRaises(cfgmod.ConfigError):
            cfgmod.load_config(self._load('[mra]\nhref_pattern = "MRA_v(\\\\d+)\\\\.zip"\n'))


class UpdateEntityPayloadTests(unittest.TestCase):
    def test_config_shape(self):
        from elgawa.ha.payloads import bridge_update_config
        topic, payload = bridge_update_config(
            "elgawa", "homeassistant", "elgawa/availability")
        self.assertEqual(topic,
                         "homeassistant/update/elgawa/elgawa-bridge-mra/config")
        p = json.loads(payload)
        self.assertEqual(p["unique_id"], "elgawa-bridge-mra")
        self.assertEqual(p["state_topic"], "elgawa/mra/state")
        self.assertEqual(p["command_topic"], "elgawa/cmd/mra_update")
        self.assertEqual(p["device"]["identifiers"], ["elgawa-bridge"])

    def test_state_json_contract(self):
        app, _ = self._app2()
        app.mra_installed, app.mra_latest = "1.4.0", "1.5.0"
        app.mra_summary = "downloaded"
        j = json.loads(app._mra_state_json())  # noqa: SLF001
        self.assertEqual(j["installed_version"], "1.4.0")
        self.assertEqual(j["latest_version"], "1.5.0")
        self.assertIs(j["in_progress"], False)

    def _app2(self):
        from elgawa.app.bridge import BridgeApp
        cfg = cfgmod.Config()
        cfg.echonet.vendor_probe = False
        return BridgeApp(cfg), None


class StartupReferenceDataTests(unittest.TestCase):
    def test_mfr_ensure_available_fetches_once_and_validates_pk(self):
        import shutil
        from elgawa.spec import mfr as mfrmod
        work = TMP / "tmp_mfr_fetch"
        if work.exists():
            shutil.rmtree(work)
        dest = work / "list_code.xlsx"
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr("dummy.txt", "ok")
        good_bytes = buf.getvalue()
        calls: list[str] = []

        def fake_get(url, timeout):
            calls.append(url)
            return good_bytes

        try:
            self.assertTrue(mfrmod.ensure_available(dest, get=fake_get))
            self.assertTrue(dest.is_file())
            self.assertEqual(len(calls), 1)
            # Second call sees the file and does NOT hit the network
            self.assertFalse(mfrmod.ensure_available(dest, get=fake_get))
            self.assertEqual(len(calls), 1)
            # Non-zip payload is rejected without creating the target
            bad_dest = work / "bad.xlsx"
            with self.assertRaises(ValueError):
                mfrmod.ensure_available(
                    bad_dest, get=lambda u, t: b"<html>error</html>")
            self.assertFalse(bad_dest.exists())
        finally:
            shutil.rmtree(work, ignore_errors=True)
            mfrmod.reset_cache()

    def test_bridge_ensure_reference_data_fetches_when_absent_and_survives_offline(self):
        import asyncio
        import os
        import shutil
        from elgawa.app.bridge import BridgeApp
        from elgawa.spec import mfr as mfrmod

        work = TMP / "tmp_boot_ref"
        if work.exists():
            shutil.rmtree(work)
        mra_dest = work / "mra"
        mfr_dest = work / "mfr" / "list_code.xlsx"

        # Minimal valid MRA zip
        mra_buf = io.BytesIO()
        with zipfile.ZipFile(mra_buf, "w") as zf:
            zf.writestr("MRA_v9.8.7/definitions/definitions.json",
                        json.dumps({"definitions": {}}))
            zf.writestr("MRA_v9.8.7/superClass/0x0000.json",
                        json.dumps({"eoj": "0x0000"}))
            zf.writestr("MRA_v9.8.7/nodeProfile/0x0EF0.json",
                        json.dumps({"eoj": "0x0ef0"}))
            zf.writestr("MRA_v9.8.7/devices/0x0130.json",
                        json.dumps({"eoj": "0x0130"}))
            zf.writestr("MRA_v9.8.7/metaData.json",
                        json.dumps({"metaData": {"dataVersion": "9.8"}}))
        mra_raw = mra_buf.getvalue()

        mfr_buf = io.BytesIO()
        with zipfile.ZipFile(mfr_buf, "w") as zf:
            zf.writestr("dummy.txt", "ok")
        mfr_raw = mfr_buf.getvalue()

        orig_env_mfr = os.environ.get("ELGAWA_MFR_XLSX")
        orig_fetch = mu.fetch_latest
        orig_dl = mu.download_extract
        orig_mfr_get = mfrmod.http_get
        orig_ensure = mfrmod.ensure_available
        try:
            os.environ["ELGAWA_MFR_XLSX"] = str(mfr_dest)
            cfg = cfgmod.Config()
            cfg.echonet.vendor_probe = False
            cfg.mra.download_dir = str(mra_dest)
            cfg.mra.search_dirs = [str(mra_dest / "unpacked")]
            app = BridgeApp(cfg)
            app.mra = None
            app.mra_installed = "unknown"

            # 1) Offline failure must not raise
            def fail(*a, **kw):
                raise OSError("network down")
            mu.fetch_latest = fail
            mfrmod.ensure_available = fail
            asyncio.run(app._ensure_reference_data())  # noqa: SLF001
            self.assertIsNone(app.mra)
            self.assertFalse(mfr_dest.exists())

            # 2) Online fetch populates both MRA and MFR immediately
            mu.fetch_latest = lambda: ("9.8.7", "https://echonet.jp/MRA_v9.8.7.zip")
            mu.download_extract = lambda url, dest: orig_dl(
                url, dest, get=lambda u, t: mra_raw)
            mfrmod.ensure_available = lambda: orig_ensure(
                mfr_dest, get=lambda u, t: mfr_raw)
            asyncio.run(app._ensure_reference_data())  # noqa: SLF001
            self.assertIsNotNone(app.mra)
            self.assertEqual(app.mra_installed, "9.8.7")
            self.assertTrue(mfr_dest.is_file())

            # 3) Already present -> neither fetcher is called
            called: list[str] = []
            mu.fetch_latest = lambda: called.append("mra")
            mfrmod.ensure_available = lambda: called.append("mfr")
            asyncio.run(app._ensure_reference_data())  # noqa: SLF001
            self.assertEqual(called, [])
        finally:
            if orig_env_mfr is None:
                os.environ.pop("ELGAWA_MFR_XLSX", None)
            else:
                os.environ["ELGAWA_MFR_XLSX"] = orig_env_mfr
            mu.fetch_latest = orig_fetch
            mu.download_extract = orig_dl
            mfrmod.http_get = orig_mfr_get
            mfrmod.ensure_available = orig_ensure
            mramod.reset_cache()
            mfrmod.reset_cache()
            shutil.rmtree(work, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
