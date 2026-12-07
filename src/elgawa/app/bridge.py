"""Resident bridge service: discovery loop + polling + MQTT/HA publishing.

Design anchors (docs/architecture.md):
- discovery/registry identity is ip+EOJ; ports are per-node hints only (§2 D5, §5.1)
- nodes that ignore unicast are polled via the multicast group with source-IP
  attribution (transport recorded per device, persisted in the registry)
- ECHONET state updates stay primary via read-back/polling (Inf is a bonus,
  §5.3); every published state is retained so HA restores without re-poll
- SetC goes through write_policy.allow_classes first, then rate-limit gate,
  immediate read-back of the same EPC, and SQLite audit (§9)
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from decimal import Decimal, InvalidOperation
from pathlib import Path

from .. import __version__
from ..config import Config
from ..core.esv import Esv
from ..core.message import EPC_MAP_GET, Eoj, Message, Property
from ..ha.payloads import (
    bridge_button_config, bridge_update_config, climate_config,
    discovery_config, fan_config,
    refresh_button_config, slug,
    topic_climate, topic_cmd, topic_device_avail, topic_fan, topic_refresh,
    topic_set, topic_state,
)
from ..mapping.entities import (
    climate_spec, device_identifiers, entities_for_device, fan_spec,
    fmt_scaled, poll_tiers, render_value, scaled_sensor_value,
    vendor_field_specs,
)
from ..model.device import DeviceInfo
from ..mqtt import MqttClient, MqttError
from ..net.discovery import Client
from ..net.endpoint import Endpoint
from ..spec import mfr as mfr_mod
from ..spec import mra as mra_mod
from ..spec import mra_update
from ..spec.mfr import name_by_code, name_by_hex
from ..spec.mra import load as load_mra
from ..spec.names import class_name
from ..store import Registry

# discovery domains this bridge can (re-)publish an entity under;
# every topic of a uid's OTHER domains is emptied on each republish so a
# kind flip never leaves a ghost entity in HA
_DISC_DOMAINS = ("sensor", "switch", "select", "number", "text", "climate",
                 "fan")

log = logging.getLogger("elgawa.bridge")


def ensure_console_logging(level_name: str) -> None:
    """Console logging that survives a pre-attached non-stream handler.

    logging.basicConfig() is a NO-OP once the root logger has ANY handler --
    and the web console attaches its RingSink before run(). That ordering
    would silently suppress serve logs if basicConfig were used. This sets
    the level and guarantees a stderr StreamHandler without disturbing other
    handlers; calling it twice adds nothing."""
    level = getattr(logging, str(level_name).upper(), logging.INFO)
    root = logging.getLogger()
    root.setLevel(level)
    if not any(isinstance(h, logging.StreamHandler) for h in root.handlers):
        h = logging.StreamHandler()
        h.setLevel(level)
        h.setFormatter(logging.Formatter(
            "%(asctime)s %(name)s %(levelname)s %(message)s"))
        root.addHandler(h)


CONTROLLER_CLASSES = {(0x05, 0xFF)}


def _key(ip: str, eoj_hex: str) -> str:
    return f"{ip}|{eoj_hex.lower()}"


def _v_tuple(text: str) -> tuple[int, ...]:
    """'1.4.0' -> (1,4,0). Only ever called with digits/dots here (both
    sides come from MRA_v* release naming); raises otherwise -- which is
    exactly right, because an unparsable version must never compare
    equal to a real one."""
    return tuple(int(x) for x in text.split("."))


class BridgeApp:
    def __init__(self, cfg: Config) -> None:
        self.cfg = cfg
        self.mra = load_mra(search_dirs=tuple(cfg.mra.search_dirs))
        # MRA update-status surface for HA (user spec 2026-11-21).
        # installed comes from the loaded dataset's release name only --
        # never guessed; "unknown" means no dataset is loaded.
        self.mra_installed = self.mra.release if self.mra else "unknown"
        self.mra_latest = self.mra_installed
        self.mra_summary = "not checked yet (auto_update disabled)"
        if cfg.mra.auto_update:
            self.mra_summary = "not checked yet"
        self.mra_check_in_progress = False
        self._mra_check_task: asyncio.Task | None = None
        self.registry = Registry(cfg.storage.db_path)
        self.base = cfg.mqtt.base_topic
        self.avail_topic = f"{self.base}/availability"
        self.endpoint: Endpoint | None = None
        self.client: Client | None = None
        self.mqtt = MqttClient(
            cfg.mqtt.host, cfg.mqtt.port, keepalive=cfg.mqtt.keepalive,
            username=cfg.mqtt.username, password=cfg.mqtt.password,
        )
        # devices keyed ip|eojhex
        self.devices: dict[str, dict] = {}
        self._vp_busy: set[str] = set()  # in-flight vendor sweeps
        self._vp_setup_delay = 20.0     # boot settle before the sweep
        self._rebuild_delay = 1.0       # width-flip rebuild coalescing
        # Per-device SetC rate limiter -- key ip|eojhex ->
        # {"last": ts of last SetC frame sent, "pending": {epc: (spec, code,
        # want)}, "task": drain task or None}
        self._set_gate: dict[str, dict] = {}
        self.ports: dict[str, int] = {}
        self._stop = asyncio.Event()
        self._cmd_task: asyncio.Task | None = None
        # manual refresh / rescan guards
        self._refresh_busy = False
        self._last_refresh_all = 0.0
        self._scan_busy = False
        self._last_rescan = 0.0
        # devices currently under a transport re-probe (wake-up re-check)
        self._reprobe_running: set[str] = set()
        # web console bridges HTTP worker threads back onto this loop
        self._loop: asyncio.AbstractEventLoop | None = None

    def _mra_fetch_kwargs(self) -> dict:
        """Resolve MRA source overrides (env > config.toml > defaults)."""
        kw: dict = {}
        page = (os.environ.get("ELGAWA_MRA_PAGE_URL")
                or self.cfg.mra.page_url).strip()
        zurl = (os.environ.get("ELGAWA_MRA_ZIP_URL")
                or self.cfg.mra.zip_url).strip()
        pat = (os.environ.get("ELGAWA_MRA_HREF_PATTERN")
               or self.cfg.mra.href_pattern).strip()
        if page:
            kw["page_url"] = page
        if zurl:
            kw["zip_url"] = zurl
        if pat:
            kw["href_pattern"] = pat
        return kw

    async def _ensure_reference_data(self) -> None:
        """Fetch official MRA dataset and manufacturer code table at startup
        when absent locally. Network failures are logged and ignored so
        offline-first startup is never blocked."""
        if self.mra is None:
            dest = (Path(self.cfg.mra.download_dir)
                    if self.cfg.mra.download_dir
                    else mra_update.default_dest_root())
            try:
                kw = self._mra_fetch_kwargs()
                found = await asyncio.to_thread(
                    mra_update.fetch_latest, **kw)
                if found is None:
                    log.warning("mra startup fetch: no MRA_v*.zip link found "
                                "on official page (continuing without MRA)")
                else:
                    ver, url = found
                    log.info("mra absent locally; fetching MRA_v%s -> %s",
                             ver, dest)
                    got, sha, size = await asyncio.to_thread(
                        mra_update.download_extract, url, dest)
                    mra_mod.reset_cache()
                    sdirs = list(self.cfg.mra.search_dirs)
                    unpacked = str(dest / "unpacked")
                    if unpacked not in sdirs:
                        sdirs.append(unpacked)
                    self.mra = load_mra(search_dirs=tuple(sdirs))
                    if self.mra is not None:
                        self.mra_installed = self.mra.release
                        self.mra_latest = self.mra_installed
                        self.mra_summary = "fetched at startup"
                        log.info("mra loaded after startup fetch: MRA_v%s "
                                 "(%d B, sha %s…)", got, size, sha[:12])
            except Exception as exc:
                log.warning("mra startup fetch failed: %s "
                            "(continuing offline without MRA)", exc)

        if not mfr_mod.default_path().is_file():
            try:
                mfr_url = (os.environ.get("ELGAWA_MFR_URL")
                           or self.cfg.mra.mfr_url).strip()
                if mfr_url:
                    fetched = await asyncio.to_thread(
                        mfr_mod.ensure_available, url=mfr_url)
                else:
                    fetched = await asyncio.to_thread(
                        mfr_mod.ensure_available)
                if fetched:
                    log.info("manufacturer code table fetched to %s",
                             mfr_mod.default_path())
            except Exception as exc:
                log.warning("manufacturer code table startup fetch failed: %s "
                            "(continuing with fallback names)", exc)

    # ------------------------------------------------------------------ run
    async def run(self, duration: float | None = None) -> None:
        self._loop = asyncio.get_running_loop()
        ensure_console_logging(self.cfg.logging.level)
        await self._ensure_reference_data()
        self.endpoint = Endpoint()
        await self.endpoint.start(
            port=self.cfg.echonet.port, bind=self.cfg.echonet.bind,
            join_multicast=True, iface_ips=(),
        )
        self.client = Client(
            self.endpoint,
            response_timeout=self.cfg.echonet.response_timeout_s,
            min_send_gap=self.cfg.echonet.min_send_gap_s,
            value_chunk=self.cfg.echonet.value_chunk,
            probe_max=self.cfg.echonet.probe_max,
            spec_topup=self.cfg.echonet.spec_topup,
            extra_probe={int(str(k), 16): tuple(v) for k, v
                         in self.cfg.echonet.extra_probe_epcs.items()},
        )
        self.endpoint.add_message_handler(self._on_el)
        self.mqtt.set_message_handler(self._on_mqtt)
        self._adopt_persisted()
        log.info("bridge starting: version=%s mqtt=%s:%d base=%s db=%s mra=%s",
                 __version__, self.cfg.mqtt.host, self.cfg.mqtt.port, self.base,
                 self.cfg.storage.db_path,
                 self.mra.meta.get("dataVersion", "-") if self.mra else "-")
        await self._reprobe_transport()
        tasks = [
            asyncio.create_task(self._connect_loop(), name="mqtt-connect"),
            asyncio.create_task(self._scan_loop(), name="scan"),
            asyncio.create_task(self._poll_loop(), name="poll"),
        ]
        if self.cfg.echonet.vendor_probe:
            # one-time vendor-range sweep (skips rows already done)
            tasks.append(asyncio.create_task(
                self._vendor_probe_setup(), name="vendor-probe"))
        if self.cfg.mra.auto_update:
            # MRA version check once at startup (never fatal: _mra_check
            # catches everything and reports through the HA update entity)
            tasks.append(asyncio.create_task(
                self._mra_check("startup"), name="mra-check"))
        try:
            if duration is not None:
                try:
                    await asyncio.wait_for(self._stop.wait(), timeout=duration)
                except (TimeoutError, asyncio.TimeoutError):
                    pass
            else:
                await self._stop.wait()
        finally:
            for t in tasks:
                t.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            try:
                await self.mqtt.publish(self.avail_topic, "offline", qos=1, retain=True)
            except (MqttError, Exception):
                pass
            await self.mqtt.disconnect()
            if self.endpoint:
                await self.endpoint.aclose()
            self.registry.close()
            log.info("bridge stopped")

    def stop(self) -> None:
        self._stop.set()

    def _adopt_persisted(self) -> None:
        """Warm in-memory state from the registry (HA discovery payloads are
        retained in the broker; we still need devices for polling)."""
        for row in self.registry.list_nodes():
            if row.get("port"):
                self.ports[row["ip"]] = row["port"]
        for row in self.registry.list_devices():
            eoj = Eoj.from_hex(row["eoj"])
            supported = row.get("readable") or sorted(row.get("values", {}))
            if not supported:
                continue
            tier_fast, tier_slow, fast_s = self._tiers_for(row["ip"], eoj, supported)
            # registry rows arrive ALREADY decoded (int epc -> bytes edt)
            row_vals = dict(row.get("values") or {})
            self.devices[_key(row["ip"], row["eoj"])] = {
                "ip": row["ip"], "eoj": eoj,
                "port": self.ports.get(row["ip"], 3610),
                "transport": row.get("transport") or "unicast",
                "values": dict(row.get("values", {})),
                "supported": sorted(set(supported)),
                "entities": self._build_entities(
                    row["ip"], eoj, supported, self.cfg.write_policy,
                    self.mra, self._set_epcs_of(row), row_vals),
                "set_epcs": self._set_epcs_of(row) or set(),
                # TRUE map authority, kept distinct from "set_epcs": for a
                # map-less row this is None (= MRA accessRule governs).
                # Passing the empty-set stand-in back into entities_for_
                # device would claim "the device's map lists ZERO writable
                # EPCs" and silently demote accessRule switch/select rows
                # to raw sensors (measured 2026-11-20 on 0f0201 after the
                # vendor-probe rebuild -- fixed here).
                "map_authority": self._set_epcs_of(row),
                "tier_fast": tier_fast, "tier_slow": tier_slow, "fast_s": fast_s,
                "last_fast": 0.0, "last_slow": 0.0,  # poll fresh right after boot
                "last_any_get": 0.0,
                "last_success": row.get("last_seen") or 0.0,
                "online": True,
            }
            self._apply_transport_quirk(self.devices[_key(row["ip"], row["eoj"])])
        tf = sum(len(d.get("tier_fast") or []) for d in self.devices.values())
        ts = sum(len(d.get("tier_slow") or []) for d in self.devices.values())
        log.info("warm-start: %d devices, poll tiers fast=%d slow=%d",
                 len(self.devices), tf, ts)

    async def _reprobe_transport(self) -> None:
        """One-shot re-decision for rows recorded as "multicast" before the
        port fix (2026-11-18). The old interview unicasted to the node's
        ANSWER port -- some firmwares reply from ephemeral sockets
        (measured: :50324, :49153) while their command socket is
        the spec port 3610 -- so the unicast attempt timed out and the
        device was stored as "unicast ignored; answered via multicast
        group". With Client.request() now falling back to 3610, one
        maps-Get re-decides the transport honestly; devices that stay
        silent on both ports keep the multicast classification.

        This is what restores per-device SET_C on colliding EOJs (several
        ACs may share 0x013001): a unicast frame reaches exactly
        one IP, so writes are device-scoped by construction and the
        multicast-ambiguity guard never applies to these devices again.
        """
        assert self.client
        for d in list(self.devices.values()):
            if d["transport"] != "multicast":
                continue
            await self._reprobe_one(d)

    async def _reprobe_one(self, d: dict) -> None:
        """Re-decide one multicast row (boot sweep AND every offline->online
        transition, 2026-11-18): sleep-capable firmwares (measured: an AC
        pushes an Inf when the remote wakes it, then answers nothing
        else) are only testable while awake -- a boot-time reprobe against a
        sleeping module is invalid and must be retried at the wake-up event
        itself."""
        assert self.client
        if d["transport"] != "multicast":
            return
        if d.get("transport_pinned"):
            # operator pinned this classification deliberately (quirk)
            # -- the wake-window heuristic must not re-litigate it.
            return
        key = f"{d['ip']}|{d['eoj'].hex()}"
        if key in self._reprobe_running:
            return
        self._reprobe_running.add(key)
        try:
            res = await self.client.request(
                (d["ip"], d["port"]), d["eoj"], Esv.GET, [Property(EPC_MAP_GET)])
            if (res is not None and res[0].esv == Esv.GET_SNA
                    and res[0].props and res[0].props[0].error_code == 0x4E):
                # understood but no Get map on this object (0x4E
                # NOT_SUPPORT): confirm with one data EPC instead
                epc = (d["tier_slow"] or d["supported"] or [None])[0]
                if epc is None:
                    return
                res = await self.client.request(
                    (d["ip"], d["port"]), d["eoj"], Esv.GET, [Property(epc)])
            if res is None:
                log.info("transport reprobe %s 0x%s: unicast silent on both "
                         "candidate ports (stays %s) -- if this device just "
                         "woke up, the answer window may be too short; try "
                         "controlling it anyway (a unicast SetC can execute "
                         "without any reply on some firmware, docs/architecture.md §9)",
                         d["ip"], d["eoj"].hex(), d["transport"])
                return
            d["transport"] = "unicast"
            now = time.time()
            d["last_any_get"] = now
            self.registry.upsert_device(
                d["ip"], d["eoj"].hex(), now, values=d["values"],
                transport="unicast")
            log.info("transport reclassified %s 0x%s: multicast -> unicast "
                     "(answers unicast after the 3610 fallback; the old row "
                     "came from sending commands to the answer-source port "
                     "%d -- a black hole on these firmwares)",
                     d["ip"], d["eoj"].hex(), d["port"])
        finally:
            self._reprobe_running.discard(key)

    # -------------------------------------------------------- vendor sweep
    async def _vendor_probe_setup(self) -> None:
        """Boot sweep, once per device row never swept before (user decision
        2026-11-19): the registry column vendor_probe remembers completion
        ("done"), so swept rows are NEVER probed again; a silent row stays
        "tried" and retries at the next boot (device was likely asleep).
        vendor_probe_force re-sweeps every row regardless of the column."""
        await asyncio.sleep(self._vp_setup_delay)  # boot interview+scan settle
        for d in list(self.devices.values()):
            eoj_hex = d["eoj"].hex()
            row = self.registry.get_device(d["ip"], eoj_hex) or {}
            if (row.get("vendor_probe") is None
                    and any(e >= 0xF0 for e in d.get("values", {}))):
                # vendor EPCs already collected by other means (e.g. the
                # air cleaner via operator-listed extra_probe_epcs) count
                self.registry.set_vendor_probe(d["ip"], eoj_hex, "done")
                log.info("vendor probe %s 0x%s: backfilled done "
                         "(vendor-range values already present)",
                         d["ip"], eoj_hex)
                continue
            await self._vendor_probe_one(d)

    async def _vendor_probe_one(self, d: dict) -> None:
        """One row's sweep: batched Get over 0xF0-0xFE with probe semantics.
        ANY answer (values and/or definitive Get_SNA) means the device told
        us the truth about its vendor surface -> "done". Total silence is
        inconclusive -> "tried". Discovery/entities are rebuilt only when
        new values appeared; write gating is untouched (a swept vendor EPC
        is a read-only hex sensor unless the device's own Set map lists it
        AND write_policy allows it)."""
        cfg = self.cfg.echonet
        assert self.client
        key = _key(d["ip"], d["eoj"].hex())
        if not cfg.vendor_probe or key in self._vp_busy:
            return
        eoj_hex = d["eoj"].hex()
        state = (self.registry.get_device(d["ip"], eoj_hex)
                 or {}).get("vendor_probe")
        if state == "done" and not cfg.vendor_probe_force:
            return
        self._vp_busy.add(key)
        try:
            vals, errs, answered = await self.client.probe_vendor(
                (d["ip"], d["port"]), d["eoj"],
                mode="multicast" if d["transport"] == "multicast"
                else "unicast")
            if not answered:
                self.registry.set_vendor_probe(d["ip"], eoj_hex, "tried")
                log.info("vendor probe %s 0x%s: no answer (asleep?) -- "
                         "retried at next boot", d["ip"], eoj_hex)
                return
            self.registry.set_vendor_probe(d["ip"], eoj_hex, "done")
            if not vals:
                log.info("vendor probe %s 0x%s: done (all %d vendor EPCs "
                         "answered Get_SNA = no vendor surface)",
                         d["ip"], eoj_hex, len(errs))
                return
            new = {e: v for e, v in vals.items() if e not in d["values"]}
            d["values"].update(vals)
            errors = dict((self.registry.get_device(d["ip"], eoj_hex)
                           or {}).get("errors") or {})
            errors.update(errs)
            if new:
                d["supported"] = sorted(set(d["supported"]) | set(new))
                d["entities"] = self._build_entities(
                    d["ip"], d["eoj"], d["supported"], self.cfg.write_policy,
                    self.mra, self._entity_authority(d),
                    d["values"])
                tf, ts, fs = self._tiers_for(d["ip"], d["eoj"],
                                             d["supported"])
                d["tier_fast"], d["tier_slow"], d["fast_s"] = tf, ts, fs
            self.registry.upsert_device(
                d["ip"], eoj_hex, time.time(), values=d["values"],
                errors=errors, readable=d["supported"])
            log.info("vendor probe %s 0x%s: done -- new EPCs %s, SNA %d "
                     "(read-only hex sensors unless the device's own Set "
                     "map lists them)", d["ip"], eoj_hex,
                     ",".join(f"0x{e:02x}" for e in sorted(new)) or "-",
                     len(errs))
            if new:
                await self._publish_device(d, states=True)
        except Exception as exc:  # one bad row must not stop the rest
            log.warning("vendor probe %s 0x%s failed: %r",
                        d["ip"], eoj_hex, exc)
        finally:
            self._vp_busy.discard(key)

    # ------------------------------------------------------------------ mqtt
    def _command_subscriptions(self) -> list[tuple[str, int]]:
        """MQTT command-topic filters subscribed on every broker connect.

        Command fields are listed explicitly so state topics under climate/fan
        (e.g. mode_state, current_temperature) never loop back into handlers."""
        return [
            (f"{self.base}/+/+/+/set", 1),
            (f"{self.base}/+/+/climate/mode", 1),
            (f"{self.base}/+/+/climate/temperature", 1),
            (f"{self.base}/+/+/climate/fan_mode", 1),
            (f"{self.base}/+/+/climate/swing_mode", 1),
            (f"{self.base}/+/+/climate/swing_horizontal_mode", 1),
            (f"{self.base}/+/+/fan/percentage", 1),
            (f"{self.base}/+/+/fan/preset_mode", 1),
            (f"{self.base}/+/+/refresh", 1),        # per-device refresh
            (f"{self.base}/cmd/refresh", 1),        # global refresh
            (f"{self.base}/cmd/rescan", 1),         # global rescan
            (f"{self.base}/cmd/mra_update", 1),     # MRA re-check
        ]

    async def _connect_loop(self) -> None:
        # some brokers (e.g. 192.0.2.10) force-close CONNECTs carrying a
        # Will with QoS>0 (verified 2026-11-16: bare CONNACK 0x00 accepted,
        # will-QoS-1 killed before CONNACK). Availability changes are also
        # published explicitly at QoS 1, so a QoS 0 Will loses nothing here.
        will = (self.avail_topic, b"offline", 0, True)
        backoff = 2.0
        while not self._stop.is_set():
            if self.mqtt.connected:
                await asyncio.sleep(2.0)
                continue
            try:
                # clean_session=True => the will must be re-registered on
                # every CONNECT, not only the first one
                await self.mqtt.connect(will=will)
                backoff = 2.0
                await self.mqtt.subscribe(self._command_subscriptions())
                await self.mqtt.publish(self.avail_topic, "online", qos=1, retain=True)
                await self._republish_all()
                log.info("mqtt connected (%s:%d)", self.cfg.mqtt.host, self.cfg.mqtt.port)
            except (MqttError, OSError) as exc:
                log.warning("mqtt connect failed: %s (retry in %.0fs)", exc, backoff)
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, 30.0)

    async def _safe_pub(self, topic: str, payload: str, *, retain: bool = False, qos: int = 0) -> None:
        try:
            if self.mqtt.connected:
                await self.mqtt.publish(topic, payload, qos=qos, retain=retain)
        except (MqttError, OSError) as exc:
            log.warning("publish failed (%s): %s", topic, exc)

    async def _republish_all(self) -> None:
        """Re-assert retained discovery/state after (re)connect."""
        await self._publish_bridge_buttons()
        await self._publish_mra_status()
        for d in list(self.devices.values()):
            await self._publish_device(d, states=True)

    async def _publish_bridge_buttons(self) -> None:
        """Bridge-level utility buttons: refresh all values / rescan."""
        for cmd, name in (("refresh", "ECHONET 全機器 状態更新"),
                          ("rescan", "ECHONET 再スキャン")):
            topic, payload = bridge_button_config(
                cmd, name, self.base, self.cfg.mqtt.discovery_prefix,
                self.avail_topic)
            await self._safe_pub(topic, payload, retain=True, qos=1)

    async def _publish_mra_status(self) -> None:
        """HA update entity for the MRA dataset (user spec 2026-11-21):
        version checkable from HA, CHECK button re-runs the check."""
        topic, payload = bridge_update_config(
            self.base, self.cfg.mqtt.discovery_prefix, self.avail_topic)
        await self._safe_pub(topic, payload, retain=True, qos=1)
        await self._safe_pub(f"{self.base}/mra/state",
                             self._mra_state_json(), retain=True, qos=1)

    def _mra_state_json(self) -> str:
        # update.mqtt JSON contract: installed_version / latest_version /
        # in_progress / release_summary (plus title shown on the card)
        return json.dumps({
            "installed_version": self.mra_installed,
            "latest_version": self.mra_latest or self.mra_installed,
            "title": "ECHONET Machine Readable Appendix",
            "in_progress": self.mra_check_in_progress,
            "release_summary": self.mra_summary,
        }, ensure_ascii=False)

    async def _mra_check(self, trigger: str) -> None:
        """One official-page version check (+download if newer). Network
        work runs in a thread; NOTHING here can take the bridge down --
        offline-first is a property of the runtime, not an ambition."""
        if self.mra_check_in_progress:
            log.info("mra check skipped (%s): already in progress", trigger)
            return
        self.mra_check_in_progress = True
        await self._safe_pub(f"{self.base}/mra/state",
                             self._mra_state_json(), retain=True, qos=1)
        try:
            try:
                kw = self._mra_fetch_kwargs()
                found = await asyncio.to_thread(mra_update.fetch_latest, **kw)
            except Exception as exc:
                self.mra_latest = self.mra_installed
                self.mra_summary = (f"version check failed: {exc} "
                                    "(network? keeping current dataset)")
                log.info("mra version check failed (%s): %s", trigger, exc)
                return
            if found is None:
                self.mra_latest = self.mra_installed
                self.mra_summary = ("no MRA_v*.zip link found on the "
                                    "official page (layout changed?)")
                log.warning("mra check: official page carried no dataset "
                            "link (%s)", trigger)
                return
            ver, url = found
            self.mra_latest = ver
            inst = (None if self.mra_installed == "unknown"
                    else _v_tuple(self.mra_installed))
            newer = inst is None or _v_tuple(ver) > inst
            if not newer:
                self.mra_summary = "current (latest = installed)"
                log.info("mra check (%s): installed %s is current",
                         trigger, self.mra_installed)
                return
            dest = (Path(self.cfg.mra.download_dir)
                    if self.cfg.mra.download_dir
                    else mra_update.default_dest_root())
            self.mra_summary = (f"latest {ver} > installed "
                                f"{self.mra_installed}: downloading…")
            await self._safe_pub(f"{self.base}/mra/state",
                                 self._mra_state_json(), retain=True, qos=1)
            try:
                got, sha, size = await asyncio.to_thread(
                    mra_update.download_extract, url, dest)
            except Exception as exc:
                self.mra_summary = f"download failed: {exc}"
                log.warning("mra download failed (%s): %s", trigger, exc)
                return
            self.mra_summary = (f"downloaded MRA_v{got} ({size} B, sha "
                                f"{sha[:12]}…) to {dest} — applied on the "
                                "NEXT start (restart the process / the "
                                "add-on)")
            log.info("mra update (%s): MRA_v%s downloaded to %s; applies "
                     "on next start", trigger, got, dest)
        finally:
            self.mra_check_in_progress = False
            await self._safe_pub(f"{self.base}/mra/state",
                                 self._mra_state_json(), retain=True, qos=1)

    async def _publish_device(self, d: dict, *, states: bool = False) -> None:
        ip, eoj = d["ip"], d["eoj"]
        cls = self._class_label(eoj)
        dev_name = f"{cls} #{eoj.instance:02x} ({ip})"
        model = f"ECHONET Lite 0x{eoj.group:02x}{eoj.klass:02x}"
        # Z2M-bridge style: the device block always comes from
        # _device_meta -- per-EOJ identity + via_device under elgawa-bridge
        # (or node-merged with group_by_node), manufacturer/model from the
        # operator's [devices] hints. Entity unique_ids untouched, so
        # entity_id/history never move.
        dev_meta = self._device_meta(ip, eoj)
        for spec in d["entities"]:
            topic, payload = discovery_config(
                spec, ip, eoj, self.base, self.cfg.mqtt.discovery_prefix,
                dev_name, model, self.avail_topic, dev_meta)
            await self._safe_pub(topic, payload, retain=True, qos=1)
            # Ghost-free re-kinding (sensor->interactive, text->sensor shrink,
            # or any kind flip such as single-option enum text->select): HA
            # keeps one retained config per
            # discovery topic (domain in path), so EVERY other domain
            # topic for the same uid is explicitly emptied. Clearing a
            # topic that never carried a config is a documented no-op.
            for dom in _DISC_DOMAINS:
                if dom != spec.kind:
                    stale = (f"{self.cfg.mqtt.discovery_prefix}/{dom}/"
                             f"{slug(self.base)}/{spec.uid}/config")
                    await self._safe_pub(stale, "", retain=True, qos=1)
        # Official HA climate CARD over the AC's actionable
        # member entities (0x0130 only). Recomputed from the CURRENT entity
        # kinds every publish, so policy/Set-map drift removes the card too.
        cl = climate_spec(ip, eoj, d["entities"],
                          self._quirks(ip, eoj.hex()).get("climate"))
        d["climate"] = cl
        if cl is not None:
            ctopic, cpayload = climate_config(
                cl, ip, eoj, self.base, self.cfg.mqtt.discovery_prefix,
                dev_name, model, self.avail_topic, dev_meta)
            await self._safe_pub(ctopic, cpayload, retain=True, qos=1)
            for dom in _DISC_DOMAINS:
                if dom == "climate":
                    continue  # that IS this config topic
                stale = (f"{self.cfg.mqtt.discovery_prefix}/{dom}/"
                         f"{slug(self.base)}/{cl.uid}/config")
                await self._safe_pub(stale, "", retain=True, qos=1)
            await self._publish_climate(d)
        # HA fan CARD over the air cleaner's actionable 0x80/0xA0
        # (power topics REUSED verbatim from the switch entity; 0xA0 levels
        # ride the percentage slider, the official auto label goes into
        # the preset dropdown untouched).
        fn = fan_spec(ip, eoj, d["entities"])
        d["fan"] = fn
        if fn is not None:
            ftopic, fpayload = fan_config(
                fn, ip, eoj, self.base, self.cfg.mqtt.discovery_prefix,
                dev_name, model, self.avail_topic, dev_meta)
            await self._safe_pub(ftopic, fpayload, retain=True, qos=1)
            for dom in _DISC_DOMAINS:
                if dom == "fan":
                    continue  # that IS this config topic
                stale = (f"{self.cfg.mqtt.discovery_prefix}/{dom}/"
                         f"{slug(self.base)}/{fn.uid}/config")
                await self._safe_pub(stale, "", retain=True, qos=1)
            await self._publish_fan(d)
        btopic, bpayload = refresh_button_config(
            ip, eoj, self.base, self.cfg.mqtt.discovery_prefix,
            dev_name, model, self.avail_topic, dev_meta,
            name=f"{cls} 状態更新" if self.cfg.discovery.group_by_node
            else "状態更新")
        await self._safe_pub(btopic, bpayload, retain=True, qos=1)
        await self._safe_pub(topic_device_avail(self.base, ip, eoj),
                             "online" if d["online"] else "offline",
                             retain=True, qos=1)
        if states:
            for spec in d["entities"]:
                val = self._state_payload(d, spec)
                if val is not None:
                    await self._safe_pub(topic_state(self.base, ip, eoj, spec.epc, getattr(spec, "state_suffix", "")), val, retain=True)

    def _class_label(self, eoj: Eoj) -> str:
        return (self.mra.class_name(eoj) if self.mra else None) or class_name(
            eoj.group, eoj.klass)

    @staticmethod
    def _set_epcs_of(info) -> set[int] | None:
        """EPCs this device itself listed in its Set/SetP property maps.
        None = the node never answered the map Get (measured: one AC unit
        answered only the Inf map -- entity mapping then falls back to the class MRA
        accessRule)."""
        maps = info.get("maps") if isinstance(info, dict) \
            else getattr(info, "maps", None)
        sm = (maps or {}).get("set")
        if not sm:
            return None
        return {e if isinstance(e, int) else int(str(e), 16) for e in sm}

    def _entity_authority(self, d: dict) -> set[int] | None:
        """Map authority for ENTITY BUILDS (distinct from d["set_epcs"],
        the write-guard stand-in whose empty set means "no settable EPCs"
        only for map-HAVING rows). Never feed that stand-in back into
        entities_for_device: for map-less rows it would silently flip
        accessRule-driven switch/select entities into raw sensors."""
        if "map_authority" in d:
            return d["map_authority"]
        # legacy/hand-built dicts (tests): set_epcs carried the intent --
        # non-empty = the with-map authority; EMPTY = the map-less stand-in,
        # which must degrade to None here (that conflation was the bug).
        if "set_epcs" in d:
            return d["set_epcs"] or None
        row = self.registry.get_device(d["ip"], d["eoj"].hex()) or {}
        return self._set_epcs_of(row)

    # ------------------------------------------------------------ quirks
    def _quirks(self, ip: str, eoj_hex: str) -> dict:
        """Operator-declared per-device behaviour pins. Merged with
        the SAME precedence as the identity overrides: the per-EOJ block
        wins over the per-IP one."""
        return {**self.cfg.discovery.device_overrides.get(ip, {}),
                **self.cfg.discovery.device_overrides.get(
                    f"{ip}|{eoj_hex}", {})}

    def _apply_transport_quirk(self, d: dict) -> None:
        """Pin the transport from config (measured-evidence operator call,
        e.g. an AC after a 2026-11-20 Wi-Fi-unit power cycle: it now
        answers unicast and the wake-window flapping must not re-litigate
        that). The registry row keeps the measured transport; only the
        runtime view is pinned, and auto-reprobe/promotion skip pinned rows
        -- the operator overrode the heuristic deliberately."""
        pin = self._quirks(d["ip"], d["eoj"].hex()).get("transport")
        if not pin:
            return
        if pin != d["transport"]:
            log.info("quirk %s 0x%s: transport %s -> %s (operator pin)",
                     d["ip"], d["eoj"].hex(), d["transport"], pin)
        d["transport"] = pin
        d["transport_pinned"] = True

    def _build_entities(self, ip, eoj, supported, policy, mra, set_epcs=None,
                        values=None):
        """Entity specs; under node grouping the EOJ class is prepended to
        every entity name (a multi-EOJ energy gateway can expose two 積算放電
        EPCs on different EOJs; without the prefix their friendly names would
        collide)."""
        ents = entities_for_device(ip, eoj, supported, policy, mra, set_epcs,
                                   values)
        # Operator-declared vendor sub-fields (docs/architecture.md §7.3): a read-only
        # decomposition of a vendor block the operator labelled in config.
        # Looked up by ip|eoj only (config enforces the EOJ-qualified key),
        # so a field never leaks across EOJs. Appended before the node
        # grouping prefix so sub-fields carry the same class prefix.
        ov = self.cfg.discovery.device_overrides.get(
            f"{ip}|{eoj.hex()}", {})
        vfields = ov.get("vendor_fields")
        if vfields:
            ents += vendor_field_specs(ip, eoj, vfields, set(supported))
        if self.cfg.discovery.group_by_node:
            cls = self._class_label(eoj)
            for spec in ents:
                spec.name = f"{cls} {spec.name}"
        return ents

    def _device_meta(self, ip: str, eoj: Eoj) -> dict:
        """Device block for an EOJ (or its whole node with group_by_node).
        Z2M-bridge style (user redirect 2026-11-17): every device hangs
        UNDER the elgawa-bridge device via via_device, so opening the bridge
        device in HA lists connected devices just like the Zigbee2MQTT
        Bridge page. Manufacturer precedence: operator override string >
        operator mfr_code (official table) > the device's own 0x8A/0x83
        member id auto-resolved through the table (see _mfr_from_values).
        The 0x82 reading stays dead (its byte 3 is the ASCII spec release
        letter -- e.g. 'M' = 0x4D, not a company code)."""
        ov = {**self.cfg.discovery.device_overrides.get(ip, {}),
              **self.cfg.discovery.device_overrides.get(
                  f"{ip}|{eoj.hex()}", {})}
        mfr = ov.get("manufacturer")
        if mfr is None and ov.get("mfr_code"):
            mfr = name_by_hex(ov["mfr_code"])
        if mfr is None:
            dev = self.devices.get(_key(ip, eoj.hex()))
            if dev is not None:
                mfr = self._mfr_from_values(dev["values"])
        model = ov.get("model")
        cls = self._class_label(eoj)
        if self.cfg.discovery.group_by_node:
            name = ov.get("name") or mfr or "ECHONET ノード"
            meta: dict = {"identifiers": [f"elgawa:node:{ip}"],
                          "name": f"{name} ({ip})"}
        else:
            label = f"{cls} #{eoj.instance:02x} ({ip})"
            # Per-EOJ operator name (the class label remains in front so
            # multiple EOJs of one gateway never collapse into one name)
            name = ov.get("name")
            meta = {"identifiers": [device_identifiers(ip, eoj)],
                    "name": f"{name} {label}" if name else label}
        # HA core's mqtt schema validates device via_device as cv.string ONLY
        # (measured 2026-11-17: the ["mqtt", id] pair form makes the whole
        # payload invalid and HA silently keeps the previous config). A bare
        # identifier string means same-platform (mqtt), exactly what
        # Zigbee2MQTT uses to chain devices under its bridge.
        meta["via_device"] = "elgawa-bridge"
        if mfr:
            meta["manufacturer"] = mfr
        if model:
            meta["model"] = model
        return meta

    @staticmethod
    def _mfr_from_values(values: dict) -> str | None:
        """Manufacturer auto-resolution from MRA superClass descriptors:

        - 0x8A "会員ID/メーカコード" (raw_3, get required): 3-byte member code
          resolved against the official manufacturer table loaded at startup.
        - 0x83 "識別番号" remark: byte1=0xFE, bytes2-4 = member code.
        - Devices that do not answer Get(0x8A/0x83) remain without a
          resolved manufacturer unless overridden in config."""
        code = values.get(0x8A)
        if code:
            name = name_by_code(bytes(code))
            if name:
                return name
        eid = bytes(values.get(0x83) or b"")
        if len(eid) >= 4 and eid[0] == 0xFE:
            return name_by_code(eid[1:4])
        return None

    def _device_name(self, ip: str, eoj: Eoj) -> str:
        return f"{self._class_label(eoj)} #{eoj.instance:02x} ({ip})"

    def _state_payload(self, d: dict, spec) -> str | None:
        if getattr(spec, "derive", None) is not None:
            # operator-declared vendor sub-field (docs/architecture.md §7.3): slice the
            # declared byte range out of the parent block. Out-of-range
            # (block shorter than the field) publishes unknown -- never a
            # truncated guess.
            parent, off, ln, kind = spec.derive
            raw = d["values"].get(parent)
            if raw is None:
                return None
            raw = bytes(raw)
            if off + ln > len(raw):
                return None
            chunk = raw[off:off + ln]
            if kind == "uint":
                return str(int.from_bytes(chunk, "big"))
            return "0x" + chunk.hex()
        edt = d["values"].get(spec.epc)
        if edt is None:
            return None
        if spec.kind == "switch":
            if edt == spec.on_code:
                return "ON"
            if edt == spec.off_code:
                return "OFF"
            return None
        if spec.kind == "select":
            # codes doubles as the state map: the option labels ARE the
            # state payloads, so state and options can never drift. An
            # unmapped (vendor) code falls back to the generic render and
            # HA shows the select as unknown until the next read.
            return spec.codes.get(edt) or render_value(
                self.mra, d["eoj"], spec.epc, edt)
        if spec.kind == "number":
            raw = int.from_bytes(edt, "big", signed=spec.num_signed)
            # out-of-range current values (measured 2026-11-20: PCS 0xAA/0xAB
            # sit at 0 below the official min 1; one AC's 0xBF reads 0x7E
            # above max 125): HA's number integration refuses an out-of-
            # range state (unavailable + log noise), and clamping would
            # invent a value -- publish None (unknown), the honest state.
            if not spec.num_min <= raw <= spec.num_max:
                return None
            return fmt_scaled(Decimal(raw) * spec.num_scale)
        if spec.kind == "text":
            # state/command round-trip invariant (vendor hex and MRA-defined
            # struct text): a text entity's state MUST
            # be the exact "0x<hex>" payload its pinned pattern and set
            # path accept -- generic render_value would emit decimal ints
            # for MRA-defined multi-byte props (e.g. a 4-byte HHMMx2 struct
            # rendered as a 9-digit decimal integer
            # -> HA pattern mismatch -> unavailable), so text never falls
            # through to it.
            return "0x" + edt.hex()
        val = scaled_sensor_value(self.mra, d["eoj"], spec, edt, d["values"])
        if val is None:
            if spec.unit is not None and spec.coefficient_from is None:
                # Numeric sensor with out-of-range / unmeasurable sentinel
                # (e.g. 0x7E "計測不能", 0xFFFF overflow): publish HA's literal
                # "None" so HA resets to unknown instead of raising a
                # non-numeric ValueError and clears any stale retained label.
                return "None"
            val = render_value(self.mra, d["eoj"], spec.epc, edt)
        return val

    async def _update_value(self, d: dict, epc: int, edt: bytes) -> None:
        old = d["values"].get(epc)
        if old == edt:
            return
        d["values"][epc] = edt
        # a parent block and its operator-declared sub-fields share the
        # epc, so re-publish every spec keyed on it (docs/architecture.md §7.3)
        for spec in [s for s in d["entities"] if s.epc == epc]:
            val = self._state_payload(d, spec)
            if val is not None:
                await self._safe_pub(topic_state(self.base, d["ip"], d["eoj"], epc, getattr(spec, "state_suffix", "")), val, retain=True)
        cl = d.get("climate")
        if cl is not None and epc in cl.members:
            # card fields are derived, so any member change re-publishes
            # the whole derived set (cheap, keeps them mutually consistent)
            await self._publish_climate(d)
        fn = d.get("fan")
        if fn is not None and epc in fn.members:
            # 0x80 changes ride the switch topic for on/off but the
            # percentage/preset pair stays consistent either way, so just
            # republish the fan-side topics on any member change
            await self._publish_fan(d)
        self.registry.upsert_device(
            d["ip"], d["eoj"].hex(), time.time(), values=d["values"],
            transport=d["transport"])
        # Vendor EDT widths can drift between interviews or states.
        # A text entity pins its
        # min/max/pattern to the width seen at (re-)build time, so when a
        # polled value changes width, re-derive the entity set for that
        # device once (text<->raw-sensor kind flips included, 49B boundary)
        # and republish the discovery configs with the new pin.
        if epc >= 0xF0 and spec is not None:
            new_len = len(edt)
            flip = (spec.kind == "text" and new_len != spec.hex_len) or (
                spec.kind == "sensor" and spec.raw_write
                and old is not None and new_len != len(old)
                and 1 <= new_len <= 49
                and epc in (d.get("set_epcs") or ())
                and self.cfg.write_policy.allowed(d["eoj"].group,
                                                  d["eoj"].klass, epc))
            if flip:
                self._schedule_rebuild(d, epc,
                                       len(old) if old else 0, new_len)

    def _schedule_rebuild(self, d: dict, epc: int, old_len: int,
                          new_len: int) -> None:
        if d.get("_rebuild_task"):
            d["_rebuild_pending"] = True  # coalesce widths changing together
            return
        d["_rebuild_task"] = asyncio.ensure_future(
            self._deferred_rebuild(d, epc, old_len, new_len))

    async def _deferred_rebuild(self, d: dict, epc: int, old_len: int,
                                new_len: int) -> None:
        try:
            await asyncio.sleep(self._rebuild_delay)
            while True:
                d["_rebuild_pending"] = False
                fresh = self._build_entities(
                    d["ip"], d["eoj"], d["supported"], self.cfg.write_policy,
                    self.mra, self._entity_authority(d),
                    d["values"])
                keyf = lambda s: (s.epc, s.kind, s.hex_len, s.raw_write)
                before = {keyf(s) for s in d["entities"]}
                after = {keyf(s) for s in fresh}
                if after != before:
                    d["entities"] = fresh
                    log.info("vendor EDT width re-pin %s 0x%s: epc 0x%02x "
                             "%dB -> %dB, entity set republished",
                             d["ip"], d["eoj"].hex(), epc, old_len, new_len)
                    await self._publish_device(d, states=True)
                if not d.get("_rebuild_pending"):
                    break
        except Exception:
            log.exception("vendor width rebuild %s 0x%s failed",
                          d["ip"], d["eoj"].hex())
        finally:
            d["_rebuild_task"] = None

    # ------------------------------------------------------------------ scan
    async def _scan_loop(self) -> None:
        # first cycle immediately; intervals from config afterwards
        while not self._stop.is_set():
            try:
                await self._scan_cycle()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("scan cycle failed")
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=self.cfg.echonet.scan_interval_s)
            except (TimeoutError, asyncio.TimeoutError):
                pass

    async def _scan_cycle(self) -> None:
        assert self.client
        now = time.time()
        ec = self.cfg.echonet
        # Seed IPs receive unicast search frames alongside the group
        # broadcast -- appliances that ignore 224.0.23.0 (measured: one AC)
        # are otherwise undiscoverable no matter how long the bridge runs.
        # Destination is ALWAYS the spec port (3610): self.ports remembers
        # the port a node ANSWERED from, and several firmwares reply from
        # ephemeral sockets (:49153, :50324) while their command
        # socket is 3610 -- sending there is a black hole (measured: once
        # ports[node]=49153 was remembered, seed frames reached nothing;
        # the node's first-ever reply at 22:35:51 was the pre-remembering
        # frame sent to 3610).
        targets = [(ip, ec.port) for ip in ec.scan_seed_ips]
        nodes = await self.client.scan(
            targets, rounds=3, round_gap=1.0, settle=2.0,
            multicast=(ec.multicast_group, ec.port),
        )
        for ip, node in nodes.items():
            self.ports.setdefault(ip, node.port)
            eoj_hexes = sorted(node.eojs)
            self.registry.upsert_node(ip, node.port, eoj_hexes, None, now)
            for eoj_hex, eoj in node.eojs.items():
                if (eoj.group, eoj.klass) in CONTROLLER_CLASSES:
                    continue
                key = _key(ip, eoj_hex)
                if key not in self.devices:
                    info = await self.client.interview((ip, node.port), eoj)
                    await self._adopt(ip, node.port, eoj, info, now)
        log.info("scan cycle: %d nodes, %d devices", len(nodes), len(self.devices))
        await self._availability_sweep(now)

    async def _adopt(self, ip: str, port: int, eoj: Eoj, info: DeviceInfo, now: float) -> None:
        map_epcs = {e for lst in info.maps.values() for e in lst}
        rejected = {e for e, m in info.errors.items() if m.startswith("not accepted")}
        supported = sorted((map_epcs | set(info.values)) - rejected)
        if not supported:
            log.info("adopt skipped (nothing readable): %s 0x%s errors=%s",
                     ip, eoj.hex(), list(info.errors)[:6])
            return
        entities = self._build_entities(ip, eoj, supported,
                                        self.cfg.write_policy, self.mra,
                                        self._set_epcs_of(info),
                                        info.values)
        tier_fast, tier_slow, fast_s = self._tiers_for(ip, eoj, supported)
        d = {
            "ip": ip, "eoj": eoj, "port": port,
            "transport": info.transport or "unicast",
            "values": dict(info.values), "supported": supported,
            "entities": entities,
            "set_epcs": self._set_epcs_of(info) or set(),
            "map_authority": self._set_epcs_of(info),  # None = map-less
            "tier_fast": tier_fast, "tier_slow": tier_slow, "fast_s": fast_s,
            "last_fast": now, "last_slow": now, "last_any_get": now,
            "last_success": now if info.values else now - self.cfg.echonet.offline_after_s,
            "online": bool(info.values),
        }
        self.devices[_key(ip, eoj.hex())] = d
        self._apply_transport_quirk(d)
        self.registry.upsert_device(
            ip, eoj.hex(), now, class_code=(eoj.group << 8) | eoj.klass,
            transport=d["transport"], maps=info.maps, values=info.values,
            errors=info.errors, readable=supported,
            probe_note=info.probe_note, map_note=info.map_note)
        log.info("adopted %s 0x%s transport=%s entities=%d values=%d "
                 "tiers fast=%d slow=%d",
                 ip, eoj.hex(), d["transport"], len(entities), len(info.values),
                 len(tier_fast), len(tier_slow))
        await self._publish_device(d, states=True)
        if self.cfg.echonet.vendor_probe:
            # A freshly adopted device was just answering -- sweep
            # its vendor surface NOW while it is awake (the boot setup task
            # would otherwise have to catch it; the "done" column keeps
            # this to once per device for its whole life)
            asyncio.ensure_future(self._vendor_probe_one(d))

    async def _availability_sweep(self, now: float) -> None:
        for d in list(self.devices.values()):
            online = (now - d["last_success"]) < self.cfg.echonet.offline_after_s
            if online != d["online"]:
                d["online"] = online
                log.info("availability %s 0x%s -> %s", d["ip"], d["eoj"].hex(),
                         "online" if online else "offline")
                if online and d["transport"] == "multicast":
                    # a device that just proved it is awake deserves a fresh
                    # unicast reachability check (see _reprobe_one)
                    asyncio.ensure_future(self._reprobe_one(d))
                await self._safe_pub(
                    topic_device_avail(self.base, d["ip"], d["eoj"]),
                    "online" if online else "offline", retain=True, qos=1)

    def _tiers_for(self, ip, eoj, supported) -> tuple[list[int], list[int], int]:
        """MRA-derived poll tiers with the per-IP fast override folded in
        (§5.3). Returns (tier_fast, tier_slow, fast_interval_s); a fast
        interval of 0 exempts the node from the fast tier and kick re-reads
        entirely (uniform poll_interval_s backstop only) -- used for nodes
        with firmware-hang history."""
        ec = self.cfg.echonet
        fast, slow = poll_tiers(self.mra, eoj, supported)
        fast_s = ec.poll_fast_by_ip.get(ip, ec.poll_fast_s)
        if fast_s <= 0:
            fast, slow = [], sorted(set(fast) | set(slow))
        return fast, slow, fast_s

    # ------------------------------------------------------------------ poll
    POLL_TICK_S = 10.0
    # field report 2026-11-16: a third-party Lite2->MQTT bridge hung appliance
    # firmware when polling continuously at sub-60s rates. Guards: (a) one
    # batched Get frame per device per cycle (never per-EPC), (b) tiers never
    # fire two frames in one tick (slow subsumes fast), (c) every Get to one
    # device -- tier polls, trigger re-reads (kick) AND manual refresh -- is
    # spaced by at least KICK_MIN_GAP_S, measured against *sent* frames
    # (last_any_get includes set read-backs), so no flapping pattern, held
    # button, or refresh spam can drive a device below the 60s line the
    # report names as harmful.
    KICK_MIN_GAP_S = 60.0
    # min spacing between whole-fleet refresh-all / manual rescan commands
    MANUAL_ALL_MIN_S = 30.0

    async def _poll_loop(self) -> None:
        await asyncio.sleep(15.0)  # let the first scan adopt devices before polling
        while not self._stop.is_set():
            try:
                await self._poll_cycle()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("poll cycle failed")
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=self.POLL_TICK_S)
            except (TimeoutError, asyncio.TimeoutError):
                pass

    async def _poll_cycle(self) -> None:
        """Two-tier change-watch polling (§5.3). slow = poll_interval_s safety
        net over everything polled; fast = MRA no-notification EPCs (Get-only)
        at poll_fast_s. A device that pushed an INF sets kick -> its fast tier
        is re-read on the next tick (correlated Get-only values, e.g. energy
        after an ON notification, refresh without waiting for the interval)."""
        assert self.client
        now = time.time()
        ec = self.cfg.echonet
        for d in list(self.devices.values()):
            fast, slow = d.get("tier_fast") or [], d.get("tier_slow") or []
            if not fast and not slow:
                fast, slow = [], list(d["supported"])  # defensive (no MRA)
            kick = d.pop("_kick", False)
            fs = d.get("fast_s", ec.poll_fast_s)  # per-IP fast interval (§5.3)
            want_slow = (now - d.get("last_slow", 0.0)) >= ec.poll_interval_s
            fast_due = (now - d.get("last_fast", 0.0)) >= fs
            kick_due = kick and (now - d.get("last_any_get", 0.0)) >= self.KICK_MIN_GAP_S
            want_fast = bool(fast) and fs > 0 and (fast_due or kick_due)
            # Fast-tier-exempt nodes (fast_s=0 / empty fast set) used
            # to ignore their own notifications for re-read purposes -- an
            # Inf push refreshed ONLY the pushed EPC and correlated Get-only
            # values (no-notification per MRA) stayed stale until the slow
            # cycle. A notification now schedules one FULL read (fast ∪ slow)
            # on the next tick, same 60s firmware floor.
            kick_full = (kick and not want_fast and kick_due
                         and not want_slow)
            if want_slow:
                epcs = sorted(set(fast) | set(slow))
            elif want_fast:
                epcs = fast
                if not d.get("_fast_seen"):
                    d["_fast_seen"] = True
                    log.info("fast-tier poll %s 0x%s epcs=%d (interval %ds)",
                             d["ip"], d["eoj"].hex(), len(epcs), fs)
                elif kick_due:
                    log.info("kick fast re-read %s 0x%s epcs=%d (inf/set trigger)",
                             d["ip"], d["eoj"].hex(), len(epcs))
            elif kick_full:
                epcs = sorted(set(fast) | set(slow))
                log.info("kick full re-read %s 0x%s epcs=%d (inf/set trigger, "
                         "no fast tier)",
                         d["ip"], d["eoj"].hex(), len(epcs))
            else:
                continue
            info = DeviceInfo(eoj=d["eoj"])
            # Why periodic polling uses probe semantics (docs/architecture.md §5.3):
            #  - binary-split strict retries burn ~100 s on a single silent
            #    row, starving the fast tier across the fleet.
            #  - splitting a multicast batch with straggler EPCs multiplies
            #    group frames onto every ECHONET Lite node on the subnet.
            #  - even an awake unicast device with partial timeouts can stall
            #    a serial cycle for minutes under binary-split retries.
            # Polling is change-WATCHING, not auditing: every poll read uses
            # probe semantics (one frame per chunk, abort on silence,
            # stragglers land in info.errors and get retried next cycle --
            # <=120 s away). The FULL spec-correct strict read stays where
            # explicitly requested: interview at adopt, the 状態更新 button,
            # refresh-all, and the boot vendor sweep.
            mode = await self.client._read_epcs(
                (d["ip"], d["port"]), d["eoj"], epcs, info,
                probing=True, mode=d["transport"])
            d["transport"] = mode
            sent = time.time()
            # Stamp tier deadlines at *send* time per device -- for
            # attempts, not only successes. With probe-abort a silent row
            # costs ~8 s and would otherwise re-arm want_slow on every 10 s
            # tick (pre-abort the ~100 s split retries accidentally throttled
            # this). last_success still only moves on real values.
            d["last_any_get"] = sent  # counts *sent* frames (timeout still burdens firmware)
            if want_slow:
                d["last_slow"] = sent
            if want_fast or want_slow or kick_full:
                d["last_fast"] = sent
            if info.values:
                d["last_success"] = sent
                for epc, edt in info.values.items():
                    await self._update_value(d, epc, edt)
        await self._availability_sweep(now)

    # ------------------------------------------------------------ echonet INF
    def _on_el(self, msg: Message, addr: tuple[str, int]) -> None:
        if msg.esv not in (Esv.INF, Esv.INF_C):
            return
        d = self.devices.get(_key(addr[0], msg.seoj.hex()))
        if d is None:
            log.debug("inf from unknown node %s 0x%s epc=%s (ignored)",
                      addr[0], msg.seoj.hex(),
                      ",".join(f"{p.epc:02x}" for p in msg.props))
            return
        d["last_success"] = time.time()
        names = []
        for p in msg.props:
            if p.epc in d["supported"] and p.edt is not None:
                names.append(f"0x{p.epc:02x}")
                asyncio.ensure_future(self._update_value(d, p.epc, p.edt))
        if names:
            # notification seen => the device moved; refresh its Get-only
            # (no-notification MRA) EPCs right away instead of waiting a tier
            # interval -- one coalesced read per tick covers repeats
            d["_kick"] = True
            log.info("inf %s 0x%s esv=0x%02x epc=%s (fast re-read queued)",
                     addr[0], msg.seoj.hex(), msg.esv, ",".join(names))

    # ------------------------------------------------------------- mqtt cmds
    def _on_mqtt(self, topic: str, payload: bytes, retain: bool) -> None:
        if retain:
            # command topics must never be retained: a retained publish would
            # replay on every reconnect (set replay = unsolicited actuation)
            log.info("ignoring retained message on command topic %s", topic)
            return
        parts = topic.split("/")
        base_parts = self.base.split("/")
        if topic == topic_cmd(self.base, "rescan"):
            self._cmd_task = asyncio.ensure_future(self._cmd_rescan())
            return
        if topic == topic_cmd(self.base, "mra_update"):
            self._mra_check_task = asyncio.ensure_future(self._mra_check("ha"))
            return
        if topic == topic_cmd(self.base, "refresh"):
            self._cmd_task = asyncio.ensure_future(self._cmd_refresh_all())
            return
        if (len(parts) == len(base_parts) + 3 and
                topic.startswith(self.base + "/") and parts[-1] == "refresh"):
            ip, eoj_hex = parts[len(base_parts):-1]
            self._cmd_task = asyncio.ensure_future(self._cmd_refresh(ip, eoj_hex))
            return
        if (len(parts) == len(base_parts) + 4 and
                topic.startswith(self.base + "/") and parts[-2] == "fan"):
            ip, eoj_hex = parts[len(base_parts)], parts[len(base_parts) + 1]
            self._cmd_task = asyncio.ensure_future(
                self._handle_fan(ip, eoj_hex, parts[-1], payload))
            return
        if (len(parts) == len(base_parts) + 4 and
                topic.startswith(self.base + "/") and parts[-2] == "climate"):
            ip, eoj_hex = parts[len(base_parts)], parts[len(base_parts) + 1]
            self._cmd_task = asyncio.ensure_future(
                self._handle_climate(ip, eoj_hex, parts[-1], payload))
            return
        if (len(parts) == len(base_parts) + 4 and
                topic.startswith(self.base + "/") and parts[-1] == "set"):
            ip, eoj_hex, epc_hex = parts[len(base_parts):-1]
            self._cmd_task = asyncio.ensure_future(
                self._handle_set(ip, eoj_hex, epc_hex, payload))
            return
        # round-9 observability (2026-11-18 ~20:55 incident): commands that
        # match no branch used to fall off the end with ZERO log lines, which
        # made a broker-side non-delivery indistinguishable from a bridge-side
        # silent drop. Now every delivered command topic leaves a trace.
        log.info("mqtt command ignored: no route matched topic %r payload %r",
                 topic, payload[:24])

    async def _cmd_refresh(self, ip: str, eoj_hex: str) -> None:
        d = self.devices.get(_key(ip, eoj_hex))
        if d is None:
            log.warning("refresh rejected: unknown device %s %s", ip, eoj_hex)
            return
        await self._refresh_device(d)

    async def _refresh_device(self, d: dict, quiet: bool = False) -> bool:
        """One batched Get over the device's whole polled EPC set. Never
        reschedules tier deadlines; the freshness guard (same 60s line as the
        kick guard) means a press on a device read <60s ago is a no-op --
        the data is already current, and firmware stays protected."""
        assert self.client
        now = time.time()
        gap = now - d.get("last_any_get", 0.0)
        if gap < self.KICK_MIN_GAP_S:
            if not quiet:
                log.info("manual refresh skipped: %s 0x%s read %.0fs ago (fresh)",
                         d["ip"], d["eoj"].hex(), gap)
            return False
        fast, slow = d.get("tier_fast") or [], d.get("tier_slow") or []
        epcs = sorted(set(fast) | set(slow)) or list(d["supported"])
        info = DeviceInfo(eoj=d["eoj"])
        mode = await self.client._read_epcs(
            (d["ip"], d["port"]), d["eoj"], epcs, info,
            probing=False, mode=d["transport"])
        d["transport"] = mode
        now = time.time()
        d["last_any_get"] = now
        if info.values:
            d["last_success"] = now
            for epc, edt in info.values.items():
                await self._update_value(d, epc, edt)
        log.info("manual refresh %s 0x%s epcs=%d values=%d",
                 d["ip"], d["eoj"].hex(), len(epcs), len(info.values))
        return True

    async def _cmd_refresh_all(self) -> None:
        if self._refresh_busy:
            log.info("refresh-all skipped (already running)")
            return
        now = time.time()
        if now - self._last_refresh_all < self.MANUAL_ALL_MIN_S:
            log.info("refresh-all skipped (last run %.0fs ago, min %.0fs)",
                     now - self._last_refresh_all, self.MANUAL_ALL_MIN_S)
            return
        self._last_refresh_all = now
        self._refresh_busy = True
        try:
            n = m = 0
            for d in list(self.devices.values()):
                if await self._refresh_device(d, quiet=True):
                    n += 1
                else:
                    m += 1
            log.info("manual refresh-all: %d devices read, %d skipped (fresh <60s)",
                     n, m)
        finally:
            self._refresh_busy = False

    async def _cmd_rescan(self) -> None:
        if self._scan_busy:
            log.info("rescan skipped (already running)")
            return
        now = time.time()
        if now - self._last_rescan < self.MANUAL_ALL_MIN_S:
            log.info("rescan skipped (last run %.0fs ago, min %.0fs)",
                     now - self._last_rescan, self.MANUAL_ALL_MIN_S)
            return
        self._last_rescan = now
        self._scan_busy = True
        try:
            log.info("manual rescan requested")
            await self._scan_cycle()
        finally:
            self._scan_busy = False

    def _multicast_write_ambiguous(self, ip: str, eoj_hex: str) -> bool:
        """Multicast SET_C is EOJ-addressed: EVERY adopted device whose EOJ
        matches executes the frame. Writes must stay device-scoped, so the
        multicast FALLBACK frame (only ever reached after an unanswered
        unicast SetC and a read-back showing no actuation) is refused while
        another adopted device shares the exact EOJ (measured 2026-11-18:
        several ACs can share 0x013001 -- one group write would toggle
        them all at once). Unicast SET_C is never ambiguous: the frame only
        reaches one IP."""
        key = _key(ip, eoj_hex)
        d = self.devices.get(key)
        if d is None or d.get("transport") != "multicast":
            return False
        return any(o["eoj"] == d["eoj"] for k, o in self.devices.items() if k != key)

    @staticmethod
    def _encode_number(spec, want: str) -> bytes | None:
        """HA number payload -> MRA EDT. Bounds/step come straight from the
        number_* definition (raw x multiple); off-grid or out-of-range input
        is refused BEFORE any SetC frame is sent."""
        try:
            val = Decimal(want)
        except InvalidOperation:
            return None
        scale = spec.num_scale
        raw_q = val / scale
        if raw_q != raw_q.to_integral_value():
            return None
        raw = int(raw_q)
        if not spec.num_min <= raw <= spec.num_max:
            return None
        try:
            return raw.to_bytes(spec.num_len, "big", signed=spec.num_signed)
        except OverflowError:
            return None

    @staticmethod
    def _decode_hex(want: str, expect_len: int | None) -> bytes | None:
        """Decode a vendor raw payload ("0x..." / bare hex / spaced) -> EDT.
        When expect_len is known the payload must match it EXACTLY -- the
        safe primitive against vendor blobs is re-writing the exact width
        the device itself reports."""
        s = (want.strip().lower().replace("0x", "").replace(" ", "")
             .replace("_", "").replace("-", ""))
        if not s or len(s) % 2 or len(s) > 510:
            return None
        try:
            code = bytes.fromhex(s)
        except ValueError:
            return None
        if expect_len is not None and len(code) != expect_len:
            return None
        return code

    @staticmethod
    def _classify_setc(res: tuple[Message, tuple[str, int]] | None) -> str:
        if res is None:
            return "no-response"
        if res[0].esv == Esv.SET_C_RES:
            return "ok"
        ec = res[0].props[0].error_code if res[0].props else None
        return f"sna esv=0x{res[0].esv:02x} esvd={ec}"

    async def _publish_fan(self, d: dict) -> None:
        """Fan card derived state (read-back only). ON/OFF state needs no
        extra publish -- the card's state_topic IS the switch entity's
        topic. Percentage/preset come from the single 0xA0 value."""
        fn = d.get("fan")
        if fn is None:
            return
        v, ip, eoj = d["values"], d["ip"], d["eoj"]

        def t(field: str) -> str:
            return topic_fan(self.base, ip, eoj, field)

        a0 = v.get(fn.speed_epc)
        lvl = fn.level_by_code.get(a0) if a0 is not None else None
        if fn.n_levels:
            if lvl is not None:
                pct = (Decimal(lvl * 100) / Decimal(fn.n_levels)).quantize(
                    Decimal("0.1"))
                payl = (str(int(pct)) if pct == pct.to_integral_value()
                        else str(pct))
            else:
                payl = "None"  # payload_reset_percentage
            await self._safe_pub(t("percentage_state"), payl, retain=True,
                                 qos=1)
        if fn.presets:
            await self._safe_pub(
                t("preset_mode_state"),
                fn.preset_by_code.get(a0, "None") if a0 is not None
                else "None",
                retain=True, qos=1)

    async def _handle_fan(self, ip: str, eoj_hex: str, field: str,
                          payload: bytes) -> None:
        """Fan card commands -> the SAME _handle_set member path.
        Power (fan on/off) never arrives here: the card's command_topic is
        the switch entity's existing set topic. percentage = HA's slider
        (0..100, pinned by speed_range to n steps) -> level n=round(pct*n/
        100) -> the official "レベルn" label, so the card writes exactly
        what the raw select writes. pct 0 means fan-off in HA fan
        semantics -> 0x80 OFF frame (documented platform behavior, not an
        invented ECHONET value). preset_mode payloads are the official
        auto labels verbatim."""
        d = self.devices.get(_key(ip, eoj_hex))
        want = payload.decode("utf-8", "replace").strip()
        log.info("fan cmd %s 0x%s %s -> %r", ip, eoj_hex, field, want)
        if d is None:
            self.registry.audit_set("fan", ip, eoj_hex, 0, want,
                                    "unknown-device")
            return
        fn = d.get("fan")
        if fn is None:
            log.warning("fan cmd rejected: %s 0x%s has no fan card "
                        "(members not all actionable)", ip, eoj_hex)
            self.registry.audit_set("fan", ip, eoj_hex, 0, want,
                                    "no-fan-entity")
            return
        if field == "percentage":
            try:
                q = Decimal(want)
            except Exception:
                self.registry.audit_set("fan", ip, eoj_hex, fn.speed_epc,
                                        want, "bad-payload")
                return
            if q < 0 or q > 100:
                self.registry.audit_set("fan", ip, eoj_hex, fn.speed_epc,
                                        want, "bad-payload")
                return
            if q <= 0:
                await self._handle_set(ip, eoj_hex, "80", b"OFF",
                                       source="fan")
                return
            if not fn.n_levels:
                self.registry.audit_set("fan", ip, eoj_hex, fn.speed_epc,
                                        want, "bad-payload")
                return
            lv = int((q * fn.n_levels / Decimal(100)).quantize(
                Decimal("1"), rounding="ROUND_HALF_UP"))
            if not 1 <= lv <= fn.n_levels:
                self.registry.audit_set("fan", ip, eoj_hex, fn.speed_epc,
                                        want, "bad-payload")
                return
            await self._handle_set(ip, eoj_hex, "a0",
                                   fn.label_by_level[lv].encode("utf-8"),
                                   source="fan")
        elif field == "preset_mode":
            code = fn.code_by_preset.get(want)
            if code is None:
                log.warning("fan preset rejected: %r not official %s",
                            want, fn.presets)
                self.registry.audit_set("fan", ip, eoj_hex, fn.speed_epc,
                                        want, "bad-payload")
                return
            await self._handle_set(ip, eoj_hex, "a0", want.encode("utf-8"),
                                   source="fan")
        else:
            self.registry.audit_set("fan", ip, eoj_hex, 0, want,
                                    "bad-payload")

    async def _publish_climate(self, d: dict) -> None:
        """Retained card state from READ-BACK values only (never optimistic:
        what the device confirmed is what the card shows). Unknown member
        values publish the literal "None" payload, HA's documented reset-to-
        unknown."""
        cl = d.get("climate")
        if cl is None:
            return
        v, ip, eoj = d["values"], d["ip"], d["eoj"]

        def t(field: str) -> str:
            return topic_climate(self.base, ip, eoj, field)

        p = v.get(cl.power_epc)
        if p == cl.off_code:
            mode = "off"
        elif p == cl.on_code:
            mode = cl.ha_by_label.get(v.get(cl.mode_epc), "None")
        else:
            mode = "None"
        await self._safe_pub(t("mode_state"), mode, retain=True, qos=1)
        tv = v.get(cl.temp_epc)
        if tv:
            b = int.from_bytes(tv, "big", signed=False)
            payl = str(b) if cl.temp_min <= b <= cl.temp_max else "None"
        else:
            payl = "None"
        await self._safe_pub(t("temperature_state"), payl, retain=True,
                             qos=1)
        await self._safe_pub(t("fan_mode_state"),
                             cl.fan_label_by_code.get(v.get(cl.fan_epc),
                                                      "None"),
                             retain=True, qos=1)
        if cl.cur_epc is not None:
            cv = v.get(cl.cur_epc)
            # MRA oneOf(number_-127-125Celsius, state_UnmeasurableA_7E):
            # 0x7E is the official unmeasurable code; any other byte must
            # decode inside -127..125 (signed) or it is unknown too.
            if cv:
                b = int.from_bytes(cv, "big", signed=True)
                payl = str(b) if -127 <= b <= 125 else "None"
            else:
                payl = "None"
            await self._safe_pub(t("current_temperature"), payl,
                                 retain=True, qos=1)
        if cl.swing_modes:
            sw_val = "None"
            for lbl, pairs in cl.swing_matchers:
                if all(v.get(epc) == edt for epc, edt in pairs):
                    sw_val = lbl
                    break
            await self._safe_pub(t("swing_mode_state"), sw_val,
                                 retain=True, qos=1)
        if cl.hswing_modes:
            hsw_val = "None"
            for lbl, pairs in cl.hswing_matchers:
                if all(v.get(epc) == edt for epc, edt in pairs):
                    hsw_val = lbl
                    break
            await self._safe_pub(t("swing_horizontal_mode_state"), hsw_val,
                                 retain=True, qos=1)

    async def _handle_climate(self, ip: str, eoj_hex: str, field: str,
                              payload: bytes) -> None:
        """Climate card commands: translate to member-EPC SETs and hand them
        to the SAME _handle_set path (write_policy, the per-device
        2 s SetC gate, newest-wins coalescing, read-back and audit all
        inherited). source="climate" keeps the audit trail distinguishable.
        Turning to an active mode skips the redundant 0x80 ON frame when
        the device already reports ON (no superfluous physical writes)."""
        d = self.devices.get(_key(ip, eoj_hex))
        want = payload.decode("utf-8", "replace").strip()
        log.info("climate cmd %s 0x%s %s -> %r", ip, eoj_hex, field, want)
        if d is None:
            self.registry.audit_set("climate", ip, eoj_hex, 0, want,
                                    "unknown-device")
            return
        cl = d.get("climate")
        if cl is None:
            log.warning("climate cmd rejected: %s 0x%s has no climate card "
                        "(members not all actionable)", ip, eoj_hex)
            self.registry.audit_set("climate", ip, eoj_hex, 0, want,
                                    "no-climate-entity")
            return
        if field == "mode":
            if want == "off":
                await self._handle_set(ip, eoj_hex, "80", b"OFF",
                                       source="climate")
                return
            code = cl.mode_code_by_ha.get(want)
            lbl = cl.label_by_ha.get(want)
            if code is None and lbl is None:
                log.warning("climate mode rejected: %r not one of %s",
                            want, cl.ha_modes)
                self.registry.audit_set("climate", ip, eoj_hex, cl.mode_epc,
                                        want, "bad-payload")
                return
            if d["values"].get(cl.power_epc) != cl.on_code:
                await self._handle_set(ip, eoj_hex, "80", b"ON",
                                       source="climate")
            use_lbl = lbl or want
            sp_b0 = next((s for s in d["entities"] if s.epc == cl.mode_epc), None)
            if sp_b0 is not None and sp_b0.codes.get(code) == use_lbl:
                await self._handle_set(ip, eoj_hex, "b0",
                                       use_lbl.encode("utf-8"),
                                       source="climate")
            else:
                await self._handle_set(ip, eoj_hex, "b0",
                                       use_lbl.encode("utf-8"),
                                       source="climate", raw_code=code)
        elif field == "temperature":
            try:
                tval = Decimal(want)
                if not (Decimal(cl.temp_min) <= tval <= Decimal(cl.temp_max)):
                    log.warning("climate temp rejected: %r outside %d..%d",
                                want, cl.temp_min, cl.temp_max)
                    self.registry.audit_set("climate", ip, eoj_hex,
                                            cl.temp_epc, want, "bad-payload")
                    return
            except InvalidOperation:
                pass
            await self._handle_set(ip, eoj_hex, "b3", payload,
                                   source="climate")
        elif field == "fan_mode":
            code = cl.fan_code_by_label.get(want)
            if code is None:
                log.warning("climate fan_mode rejected: %r not one of %s",
                            want, cl.fan_modes)
                self.registry.audit_set("climate", ip, eoj_hex, cl.fan_epc,
                                        want, "bad-payload")
                return
            sp_a0 = next((s for s in d["entities"] if s.epc == cl.fan_epc), None)
            if sp_a0 is not None and sp_a0.codes.get(code) == want:
                await self._handle_set(ip, eoj_hex, "a0", want.encode("utf-8"),
                                       source="climate")
            else:
                await self._handle_set(ip, eoj_hex, "a0", want.encode("utf-8"),
                                       source="climate", raw_code=code)
        elif field in ("swing_mode", "swing_horizontal_mode"):
            table = (cl.swing_epcs_by_label if field == "swing_mode"
                     else cl.hswing_epcs_by_label)
            pairs = table.get(want)
            if not pairs:
                log.warning("climate %s rejected: %r", field, want)
                self.registry.audit_set("climate", ip, eoj_hex, 0xA3,
                                        want, "bad-payload")
                return
            changed = [(epc, edt) for epc, edt in pairs
                       if d["values"].get(epc) != edt]
            for epc, edt in (changed or pairs):
                await self._handle_set(ip, eoj_hex, f"{epc:02x}",
                                       want.encode("utf-8"),
                                       source="climate", raw_code=edt)
        else:
            self.registry.audit_set("climate", ip, eoj_hex, 0, want,
                                    "bad-payload")

    async def _handle_set(self, ip: str, eoj_hex: str, epc_hex: str,
                          payload: bytes,
                          source: str = "mqtt",
                          raw_code: bytes | None = None) -> None:
        assert self.client
        d = self.devices.get(_key(ip, eoj_hex))
        epc = int(epc_hex, 16)
        want = payload.decode("utf-8", "replace").strip()
        if d is None:
            log.warning("set rejected: unknown device %s %s", ip, eoj_hex)
            self.registry.audit_set(source, ip, eoj_hex, epc, want, "unknown-device")
            return
        spec = next((s for s in d["entities"] if s.epc == epc
                     and s.kind in ("switch", "select", "number", "text")),
                    None)
        raw_sensor = False
        if spec is None:
            # Sensor-kind EPCs carry the raw_write flag when the
            # DEVICE's own Set map + write_policy approved a vendor EPC
            # whose value exceeds the HA text entity limit (>49 B).
            sp = next((s for s in d["entities"] if s.epc == epc
                       and s.kind == "sensor" and s.raw_write), None)
            if sp is not None:
                spec, raw_sensor = sp, True
        if spec is None:
            log.warning("set rejected: %s 0x%s epc 0x%02x has no settable "
                        "entity (sensor-only or policy-deny)",
                        ip, eoj_hex, epc)
            self.registry.audit_set(source, ip, eoj_hex, epc, want,
                                    "no-settable-entity")
            return
        if not self.cfg.write_policy.allowed(d["eoj"].group, d["eoj"].klass, epc):
            log.warning("set rejected by write_policy: %s 0x%s epc 0x%02x", ip, eoj_hex, epc)
            self.registry.audit_set(source, ip, eoj_hex, epc, want, "policy-deny")
            return
        code: bytes | None = raw_code
        if code is not None:
            pass
        elif spec.kind == "switch":
            code = (spec.on_code if want.upper() == "ON"
                    else spec.off_code if want.upper() == "OFF" else None)
        elif spec.kind == "select":
            # exact option label first (HA select sends exactly that), then
            # the MRA reverse lookup (accepts en/name spellings too) -- but
            # only into a code that IS an option, never an excluded
            # read-state code such as 0x40 その他 / 0xFD 不明.
            code = {lbl: b for b, lbl in spec.codes.items()}.get(want)
            if code is None:
                for b, lbl in spec.codes.items():
                    if lbl.lower() == want.lower():
                        code = b
                        break
            if code is None and self.mra is not None:
                enc = self.mra.encode_label(d["eoj"], epc, want)
                if enc is not None and enc in spec.codes:
                    code = enc
        elif spec.kind == "number":
            code = self._encode_number(spec, want)
        else:
            # Text entity / raw sensor: vendor raw hex round-trip.
            # Length is pinned: text from the entity (observed EDT width),
            # raw sensors from the CURRENT value when known -- an exact
            # re-write of what the device reports is the safe primitive.
            expect: int | None = spec.hex_len or None
            if raw_sensor and expect is None:
                cur = d["values"].get(epc)
                if isinstance(cur, str):
                    try:
                        cur = bytes.fromhex(
                            cur[2:] if cur.lower().startswith("0x") else cur)
                    except ValueError:
                        cur = None
                if isinstance(cur, bytes) and cur:
                    expect = len(cur)
            code = self._decode_hex(want, expect)
        if code is None:
            if spec.kind == "switch":
                need = "ON/OFF"
            elif spec.kind == "select":
                need = "one of: " + ", ".join(sorted(set(
                    spec.codes.values())))
            elif spec.kind == "number":
                need = (f"number {spec.num_min}..{spec.num_max} "
                        f"(step {spec.num_scale})")
            else:
                need = (f"raw hex string of exactly {expect} byte(s)"
                        if expect else "raw hex string (even length)")
            log.warning("set rejected: bad payload %r for %s epc 0x%02x "
                        "(need %s)", want, spec.kind, epc, need)
            self.registry.audit_set(source, ip, eoj_hex, epc, want, "bad-payload")
            return
        # SetC rate limit: at most one
        # SetC frame per set_min_gap_s per device. Payload/policy validation
        # above stays SYNCHRONOUS (bad requests never queue, never reach the
        # wire); everything from here on is either sent now or queued. The
        # queue is per-EPC newest-wins: a rapid HA/automation flip-flop
        # collapses to the final intent, and every superseded request is
        # audited "coalesced" -- the wire shows the coalesced frame, the
        # audit trail stays honest about what was dropped and why.
        gap = self.cfg.echonet.set_min_gap_s
        key = _key(ip, eoj_hex)
        if gap > 0:
            g = self._set_gate.setdefault(key, {"last": 0.0, "pending": {},
                                                "task": None})
            if g["pending"] or time.time() - g["last"] < gap:
                prev = g["pending"].get(epc)
                if prev is not None:
                    log.info("set coalesced: superseded queued %s 0x%s "
                             "epc=0x%02x %r by %r", ip, eoj_hex, epc,
                             prev[2], want)
                    self.registry.audit_set(source, ip, eoj_hex, epc,
                                            prev[2], "coalesced")
                g["pending"][epc] = (spec, code, want, source)
                log.info("set queued (%.1fs SetC gap) %s 0x%s epc=0x%02x %r",
                         gap, ip, eoj_hex, epc, want)
                self.registry.audit_set(source, ip, eoj_hex, epc, want,
                                        "queued")
                if g["task"] is None:
                    g["task"] = asyncio.ensure_future(
                        self._set_gate_drain(key))
                return
            self._set_gate[key]["last"] = time.time()
        await self._execute_set(d, spec, epc, code, want, source)

    async def _set_gate_drain(self, key: str) -> None:
        """Send queued SetCs for one device honouring set_min_gap_s."""
        g = self._set_gate.get(key)
        assert g is not None
        gap = self.cfg.echonet.set_min_gap_s
        ip, eoj_hex = key.split("|", 1)
        try:
            while g["pending"]:
                wait = gap - (time.time() - g["last"])
                if wait > 0:
                    await asyncio.sleep(wait)
                if not g["pending"]:
                    break  # coalesced/superseded race window closed
                epc = next(iter(g["pending"]))  # insertion order = FIFO
                spec, code, want, src = g["pending"].pop(epc)
                d = self.devices.get(key)
                if d is None:
                    log.warning("set dropped (device gone): key=%s epc=0x%02x %r",
                                key, epc, want)
                    self.registry.audit_set(src, ip, eoj_hex, epc, want,
                                            "device-gone")
                    continue
                g["last"] = time.time()
                await self._execute_set(d, spec, epc, code, want, src)
        except Exception:
            log.exception("set-gate drain %s failed", key)
        finally:
            g["task"] = None

    async def _execute_set(self, d: dict, spec, epc: int, code: bytes,
                           want: str, source: str = "mqtt") -> None:
        """The single-SetC write path: frame, confirm, read-back, audit.
        Reached straight through when the rate gate allows, else from the
        drain task. Device row is re-looked-up by drain before
        arrival, so it is always a live dict here."""
        assert self.client
        ip, eoj_hex = d["ip"], d["eoj"].hex()
        props = [Property(epc, code)]
        rb_values: dict[int, bytes] | None = None
        # SetC is unicast-first for EVERY row. A row classified "unicast"
        # only means its GETs are answered -- measured 2026-11-18 (one AC):
        # a promoted-unicast row still EXECUTES a SetC yet may stop
        # ANSWERING it when the answer window closes, so a silent SetC gets
        # the same read-back confirmation here as on multicast rows. A
        # unicast-classified row NEVER escalates to a group SetC: the frame
        # was confirmed IP-routed, and the EOJ-collision guard below (which
        # only understands multicast rows) must not be bypassed by group
        # escalation -- several ACs on the same LAN may share EOJ 0x013001.
        res = await self.client.request((ip, d["port"]), d["eoj"], Esv.SET_C, props)
        if res is not None and res[0].esv == Esv.SET_C_RES:
            if d["transport"] == "multicast" and not d.get("transport_pinned"):
                # answered unicast after all: promote it
                d["transport"] = "unicast"
                self.registry.upsert_device(ip, eoj_hex, time.time(),
                                            values=d["values"], transport="unicast")
                log.info("unicast SetCRes from %s 0x%s: transport "
                         "promoted multicast -> unicast", ip, eoj_hex)
            result = "ok"
        elif res is None:
            rb = DeviceInfo(eoj=d["eoj"])
            await self.client._read_epcs((ip, d["port"]), d["eoj"], [epc], rb,
                                         probing=False, mode=d["transport"])
            rb_values = rb.values
            got = rb.values.get(epc)
            if got and code and (got == code
                                 or (len(code) == 1 and got[-1:] == code)):
                result = "ok-nores"
            elif d["transport"] == "unicast" or self._multicast_write_ambiguous(ip, eoj_hex):
                rb_what = f"the {d['transport']} read-back"
                if not rb_values or epc not in rb_values:
                    rb_detail = (f"{rb_what} got NO answer "
                                 "at all (device answering nothing right "
                                 "now, deep-sleep window?)")
                else:
                    rb_detail = (f"{rb_what} answered "
                                 f"0x{got.hex()} (device answers Gets "
                                 "but the Set has not registered yet)")
                if d["transport"] == "unicast":
                    tail = ("row is unicast-classified, so a group SetC was "
                            "never considered -- writes stay device-scoped")
                else:
                    key = _key(ip, eoj_hex)
                    peers = ", ".join(sorted(
                        k.split("|")[0] for k, o in self.devices.items()
                        if k != key and o["eoj"] == d["eoj"]))
                    tail = (f"Multicast escalation suppressed while "
                            f"EOJ-identical peer(s) {peers} exist -- writes "
                            "stay device-scoped")
                # Quirk: models known to never answer SetC (one AC,
                # one EcoCute-family unit) carry expect_setcres=false --
                # the line drops to INFO because this silence is the known
                # wire behaviour, not an incident. The audit result string
                # stays identical ("unicast-unconfirmed"): the wire truth
                # is recorded either way, no whitewashing.
                if self._quirks(ip, eoj_hex).get("expect_setcres") is False:
                    log.info(
                        "set unconfirmed (quirk expect_setcres=false, this "
                        "model never answers SetC -- measured): unicast SetC "
                        "to %s got no SetCRes and %s -- old state persists; "
                        "the next poll/Inf will confirm. %s",
                        d["eoj"], rb_detail, tail)
                else:
                    log.warning("set unconfirmed: unicast SetC to %s got no "
                                "SetCRes and %s -- old state persists "
                                "(measured 2026-11-18: the unit DOES actuate a unicast "
                                "SetC but its module syncs 0x80 >60 s later); "
                                "the next poll/Inf will confirm. %s",
                                d["eoj"], rb_detail, tail)
                result = "unicast-unconfirmed"
            else:
                res = await self.client.request_multicast(
                    d["eoj"], Esv.SET_C, props, src_ip=ip)
                result = self._classify_setc(res)
        else:
            result = self._classify_setc(res)
        self.registry.audit_set(source, ip, eoj_hex, epc, want, result)
        log.info("set %s 0x%s epc=0x%02x %s -> %s", ip, eoj_hex, epc, want, result)
        if not result.startswith("ok"):
            # re-assert the last known state so the HA switch reverts
            val = self._state_payload(d, spec)
            if val is not None:
                await self._safe_pub(topic_state(self.base, ip, d["eoj"], epc, getattr(spec, "state_suffix", "")), val, retain=True)
            if result == "unicast-unconfirmed":
                delay = self._quirks(ip, eoj_hex).get("sync_delay_s")
                if delay:
                    # Quirk hint (actuates at once but
                    # syncs the REPORTED value >60 s later) -- one delayed
                    # re-read brings HA in line without waiting a poll tier.
                    log.info("quirk sync_delay_s=%ss: delayed re-read of "
                             "0x%02x scheduled for %s", delay, epc, ip)
                    d["_sync_task"] = asyncio.ensure_future(
                        self._sync_delay_reread(d, epc))
            return
        # read-back (docs/architecture.md §9): authoritative state after SetCRes -- the
        # ok-nores path already read back inside the attempt above
        if rb_values is None:
            rinfo = DeviceInfo(eoj=d["eoj"])
            await self.client._read_epcs((ip, d["port"]), d["eoj"], [epc], rinfo,
                                         probing=False, mode=d["transport"])
            rb_values = rinfo.values
        d["last_success"] = time.time()
        d["last_any_get"] = time.time()
        for e, edt in rb_values.items():
            await self._update_value(d, e, edt)
        # our write can move correlated Get-only values (e.g. detections and
        # measurements after a power ON) -- queue a fast-tier re-read (§5.3)
        d["_kick"] = True

    async def _sync_delay_reread(self, d: dict, epc: int) -> None:
        """Quirk-driven delayed confirmation (sync_delay_s hint):
        some firmwares execute a unicast
        SetC immediately but sync the REPORTED EPC much later -- GETs in the
        window answer the old value. One re-read after the operator-hinted
        delay lets HA follow the real state without waiting a whole poll
        tier. GET-only, device-scoped, and re-checks that the row is still
        the live dict (re-adopt/stale sweep may have replaced it)."""
        try:
            delay = int(self._quirks(d["ip"], d["eoj"].hex())
                        .get("sync_delay_s") or 0)
            if delay > 0:
                await asyncio.sleep(delay)
            if self.devices.get(_key(d["ip"], d["eoj"].hex())) is not d:
                return
            rb = DeviceInfo(eoj=d["eoj"])
            await self.client._read_epcs((d["ip"], d["port"]), d["eoj"],
                                         [epc], rb, probing=False,
                                         mode=d["transport"])
            if not rb.values:
                log.info("quirk sync re-read %s 0x%s 0x%02x: still no answer "
                         "(rely on poll tiers)", d["ip"], d["eoj"].hex(), epc)
                return
            for e, edt in rb.values.items():
                await self._update_value(d, e, edt)
            d["last_success"] = time.time()
            d["last_any_get"] = time.time()
            self.registry.upsert_device(d["ip"], d["eoj"].hex(), time.time(),
                                        values=dict(d["values"]))
            log.info("quirk sync re-read %s 0x%s 0x%02x -> 0x%s",
                     d["ip"], d["eoj"].hex(), epc,
                     rb.values.get(epc, b"").hex())
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log.warning("quirk sync re-read %s 0x%s failed: %r",
                        d["ip"], d["eoj"].hex(), exc)
