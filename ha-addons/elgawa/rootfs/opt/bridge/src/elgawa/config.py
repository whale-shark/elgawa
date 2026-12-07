"""Config loader for the ECHONET Lite 2 -> Home Assistant MQTT bridge.

TOML is used so the loader stays zero-dependency (stdlib ``tomllib``,
Python 3.11+); the dependency policy is recorded in the bridge docs
(§14: ``dependencies = []``).  Unknown keys and unknown sections are
ignored on purpose so forward-compatible files keep loading on older
bridges.

Usage::

    cfg = load_config("config/config.toml")   # file given -> [mqtt].host required
    cfg = load_config(None)                   # pure defaults (host 127.0.0.1)
"""
from __future__ import annotations

import re
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

# Used only when no config file is in play (path None / missing / empty).
# Once a file is provided, [mqtt].host must be explicit -- a silent
# 127.0.0.1 against a remote broker (e.g. 192.0.2.10) would
# fail confusingly at connect time, not at parse time.
DEFAULT_MQTT_HOST = "127.0.0.1"


class ConfigError(ValueError):
    """Invalid or unusable configuration."""


@dataclass
class MqttConfig:
    host: str  # no dataclass default: see DEFAULT_MQTT_HOST / load_config
    port: int = 1883
    base_topic: str = "elgawa"
    discovery_prefix: str = "homeassistant"
    username: str | None = None
    password: str | None = None
    keepalive: int = 60


@dataclass
class EchonetConfig:
    port: int = 3610
    multicast_group: str = "224.0.23.0"
    bind: str = "0.0.0.0"
    scan_interval_s: int = 900
    poll_interval_s: int = 300
    # fast tier (§5.3): EPCs the MRA says never require change-notification
    # (access.inf != required) get polled at this interval; 0 disables the
    # tier (uniform polling at poll_interval_s remains the backstop).
    # 120s default: field report (2026-11-16) of appliance firmware hanging
    # under another bridge's continuous sub-60s polling -- conservative until
    # a given device's tolerance is proven. KICK_MIN_GAP_S also caps
    # event-triggered re-reads at 1 per 60s per device (spaced against *sent*
    # frames incl. set read-backs, so no automatic Get ever goes sub-60s).
    poll_fast_s: int = 120
    # Per-IP fast-tier overrides (§5.3): dotted-quad IP -> fast interval in
    # seconds; 0 exempts that node from the fast tier and kick re-reads
    # entirely (uniform poll_interval_s backstop only). Useful for gateways
    # with firmware-hang history under frequent polling (e.g. 192.0.2.31 /
    # 192.0.2.32) -- especially multicast-transport nodes whose Gets reach
    # every other Lite2 node's stack.
    poll_fast_by_ip: dict[str, int] = field(default_factory=dict)
    # SetC rate limit -- minimum seconds between SetC frames sent to
    # the SAME device (ip|eoj). Firmware hang reports cover aggressive
    # write access too; HA taps/automations that hammer one device coalesce
    # into the queue (per-EPC newest-wins, superseded writes audited).
    # 0 disables the gate entirely.
    set_min_gap_s: float = 2.0
    offline_after_s: int = 900
    response_timeout_s: float = 2.0
    min_send_gap_s: float = 0.3
    value_chunk: int = 40
    probe_max: int = 64
    # Map top-up (docs/architecture.md §5.2): when a device answers its Get map but
    # under-reports (e.g. a HEMS gateway omits cumulative EPCs it actually
    # answers), additionally probe MRA spec candidates the maps never listed,
    # under normal probe semantics (Get_SNA per-EPC; one-time per interview).
    # Opt-in: for hardware sensitive to extra frames the operator decides.
    spec_topup: bool = False
    # Scan seed (docs/architecture.md §5.2): scan is multicast-only otherwise, and
    # some appliances never answer the multicast group yet do answer a direct
    # unicast Get [EPC 0xD6] node search (e.g. certain AC Wi-Fi
    # adapters at 192.0.2.22 -- ARP-alive, zero multicast replies). Seed IPs
    # get unicast search frames every scan round; cost = len(seed) frames/round.
    scan_seed_ips: tuple[str, ...] = ()
    # Vendor-EPC top-up (docs/architecture.md §5.2): some appliances answer
    # vendor-range EPCs (0xF0-0xFE) with data while returning a malformed Get
    # property map (rejected by the Fig. 3.7 check) and omitting those EPCs
    # from inf/set maps, so map+MRA candidates never reach them.
    # Operator-listed extra probe EPCs per class join the one-time
    # probe (Get_SNA is one frame, harmless). Keys "0xGGKK" like
    # write_policy; values EPC hex strings, 0x80-0xFE only.
    extra_probe_epcs: dict[str, list[int]] = field(default_factory=dict)
    # Vendor sweep setup (docs/architecture.md §5.2):
    # at boot, once per device row that was never swept (registry column
    # vendor_probe), probe the vendor range 0xF0-0xFE (one batched Get,
    # probe semantics -- silence aborts fast, so asleep devices cost ~5 s
    # and simply retry next boot). Results are persisted; swept rows are
    # never probed again. vendor_probe_force re-sweeps every row anyway
    # (flip it on for one boot after adding a device or when in doubt).
    vendor_probe: bool = True
    vendor_probe_force: bool = False


# sentinel inside WritePolicy.allow_classes EPC lists meaning "any EPC the
# device's own Set map (or MRA accessRule when map-less) lists"
_WILDCARD = -1


@dataclass
class WritePolicy:
    """SetC gate. Keys are EOJ class hex "0xGGKK" (group+klass bytes).
    An EPC entry may also be the string "*" (stored as _WILDCARD)."""

    default: str = "deny"
    allow_classes: dict[str, list[int]] = field(default_factory=dict)

    def has_wildcard(self, eoj_group: int, eoj_klass: int) -> bool:
        """True when the class entry contains the "*" wildcard (encoded as
        _WILDCARD in the EPC list): every EPC the DEVICE's own Set map lists
        (or the MRA accessRule, for map-less rows) becomes writable --
        authority moves from the operator's per-EPC list to the device's
        measured capability (user grant 2026-11-20: "HA 上で Options に Set
        が含まれるものは操作できるように")"""
        key = f"0x{eoj_group:02x}{eoj_klass:02x}"
        for k, epcs in self.allow_classes.items():
            if str(k).strip().lower() == key:
                return _WILDCARD in epcs
        return False

    def allowed(self, eoj_group: int, eoj_klass: int, epc: int) -> bool:
        key = f"0x{eoj_group:02x}{eoj_klass:02x}"
        for k, epcs in self.allow_classes.items():
            if str(k).strip().lower() == key:  # case-insensitive lookup
                return _WILDCARD in epcs or epc in epcs
        return self.default == "allow"


@dataclass
class StorageConfig:
    db_path: str = "var/registry.sqlite3"


@dataclass
class DiscoveryConfig:
    """HA discovery shape (ZigBee2MQTT-style)."""

    # Z2M-bridge model (user redirect 2026-11-17): each ECHONET device stays
    # its OWN HA device, chained UNDER the elgawa-bridge device via
    # via_device -- the bridge device page then lists connected devices
    # exactly like the Zigbee2MQTT Bridge page does. group_by_node=True
    # stays available as the alternative that merges one IP's EOJs into one
    # device (entity unique_ids never change either way, so entity_id and
    # history survive; stale device entries are auto-removed by HA).
    group_by_node: bool = False
    # Operator identity hints (like Z2M external_converters). Note: EPC 0x82
    # is NOT a member-code carrier -- byte 3 is the ASCII spec-release letter
    # (e.g. 'M' = 0x4D); the real on-wire carriers are EPC 0x8A and bytes 2-4
    # of EPC 0x83, resolved through the startup-loaded official manufacturer
    # table. For devices that omit 0x8A/0x83, the operator can state mfr_code
    # or manufacturer per IP/EOJ.
    # Keys are dotted-quad IPs (or "ip|eojhex"); fields: manufacturer / model /
    # name / room (non-empty strings; room groups devices in the Web console),
    # mfr_code ("0xAA" / "AA" hex string or int 170).
    # Quirk fields (measured-evidence behaviour pins, per IP or EOJ):
    #   transport      -- "unicast"/"multicast" operator pin; skips the
    #                     auto-reprobe and the SetCRes-driven promotion for
    #                     that row (the registry keeps the measured value).
    #   expect_setcres -- false = this model never answers SetC (measured:
    #                     one AC / one EcoCute-family unit) -- the unconfirmed log
    #                     line drops from WARNING to INFO (audit unchanged,
    #                     no whitewash -- the wire truth stays recorded).
    #   sync_delay_s   -- hint seconds (0..3600): after a unicast-
    #                     unconfirmed Set the bridge re-reads the written
    #                     EPC once after this delay (measured: module
    #                     actuates immediately but syncs the reported value
    #                     >60 s later). 0/omitted = rely on poll tiers.
    device_overrides: dict[str, dict] = field(default_factory=dict)


@dataclass
class LoggingConfig:
    level: str = "INFO"
    packet_capture: bool = False


@dataclass
class MraConfig:
    """MRA reference-dataset startup fetch & auto-update configuration.
    The official page lists MRA_v*.zip hrefs directly (no separate API).
    A newer dataset is downloaded and applied at the NEXT START (spec.mra
    picks the highest MRA_v* dir). Network failure never affects runtime --
    offline-first unchanged.

    Optional URL/pattern overrides (also overridable via env vars
    ELGAWA_MRA_PAGE_URL / ELGAWA_MRA_ZIP_URL / ELGAWA_MRA_HREF_PATTERN /
    ELGAWA_MFR_URL) allow adapting to upstream URL/HTML changes without
    modifying code."""
    auto_update: bool = False        # check+download once at startup
    download_dir: str = ""           # "" = <repo>/data/mra
    # extra parents to search for MRA_v* dataset dirs (the add-on uses
    # ["/data/mra/unpacked"])
    search_dirs: list[str] = field(default_factory=list)
    page_url: str = ""               # "" = official MRA download page
    zip_url: str = ""                # direct MRA zip URL (bypasses HTML parse)
    href_pattern: str = ""           # regex with (?P<href>...) and (?P<ver>...)
    mfr_url: str = ""                # "" = official manufacturer code xlsx URL


@dataclass
class WebConfig:
    """Built-in elgawa web console (stdlib HTTP+HTML): device list / EPC
    explorer / log stream / manual scan+refresh / SET through the SAME SetC
    gate. Operations complete in a browser without Home Assistant. Default
    OFF: serve stays headless unless enabled."""
    enabled: bool = False
    host: str = "127.0.0.1"          # 0.0.0.0 to expose on the LAN
    port: int = 8080
    ring: int = 800                  # in-memory log ring size (SSE backlog)


@dataclass
class Config:
    mqtt: MqttConfig = field(
        default_factory=lambda: MqttConfig(host=DEFAULT_MQTT_HOST)
    )
    echonet: EchonetConfig = field(default_factory=EchonetConfig)
    write_policy: WritePolicy = field(default_factory=WritePolicy)
    discovery: DiscoveryConfig = field(default_factory=DiscoveryConfig)
    storage: StorageConfig = field(default_factory=StorageConfig)
    logging: LoggingConfig = field(default_factory=LoggingConfig)
    mra: MraConfig = field(default_factory=MraConfig)
    web: WebConfig = field(default_factory=WebConfig)


_MISSING = object()


def _section(raw: dict, name: str) -> dict:
    sec = raw.get(name, _MISSING)
    if sec is _MISSING or sec is None:
        return {}
    if not isinstance(sec, dict):
        raise ConfigError(f"[{name}] must be a TOML table, got {type(sec).__name__}")
    return sec


def _s(sec: dict, name: str, default: str | None) -> str | None:
    v = sec.get(name, _MISSING)
    if v is _MISSING or v is None:
        return default
    if isinstance(v, str):
        return v
    raise ConfigError(f"{name}: expected a string, got {v!r}")


def _i(sec: dict, name: str, default: int) -> int:
    v = sec.get(name, _MISSING)
    if v is _MISSING or v is None:
        return default
    if isinstance(v, bool):
        raise ConfigError(f"{name}: expected an integer, got boolean {v!r}")
    if isinstance(v, int):
        return v
    if isinstance(v, float) and v.is_integer():
        return int(v)
    if isinstance(v, str):
        try:
            return int(v, 0)
        except ValueError as exc:
            raise ConfigError(f"{name}: not an integer: {v!r}") from exc
    raise ConfigError(f"{name}: expected an integer, got {v!r}")


def _f(sec: dict, name: str, default: float) -> float:
    v = sec.get(name, _MISSING)
    if v is _MISSING or v is None:
        return default
    if isinstance(v, bool):
        raise ConfigError(f"{name}: expected a number, got boolean {v!r}")
    if isinstance(v, (int, float)):
        return float(v)
    if isinstance(v, str):
        try:
            return float(v)
        except ValueError as exc:
            raise ConfigError(f"{name}: not a number: {v!r}") from exc
    raise ConfigError(f"{name}: expected a number, got {v!r}")


def _b(sec: dict, name: str, default: bool) -> bool:
    v = sec.get(name, _MISSING)
    if v is _MISSING or v is None:
        return default
    if isinstance(v, bool):
        return v
    raise ConfigError(f"{name}: expected true/false, got {v!r}")


def _interval(sec: dict, name: str, default: int) -> int:
    v = _i(sec, name, default)
    if v < 1:
        raise ConfigError(f"{name}: must be >= 1, got {v}")
    return v


def _count(sec: dict, name: str, default: int) -> int:
    v = _i(sec, name, default)
    if v < 1:
        raise ConfigError(f"{name}: must be >= 1, got {v}")
    return v


def _parse_epcs_by_class(v: object) -> dict[str, list[int]]:
    """extra_probe_epcs: class-hex -> EPC list. Keys must be "0xGGKK";
    EPCs restricted to the property range 0x80-0xFE (b7 set; 0xFF reserved)."""
    if not isinstance(v, dict):
        raise ConfigError(
            "echonet.extra_probe_epcs must be a table of "
            'class-hex -> EPC list, e.g. { "0x0135" = ["0xf0"] }'
        )
    out: dict[str, list[int]] = {}
    for raw_key, raw_val in v.items():
        key = str(raw_key).strip().lower()
        if len(key) != 6 or not key.startswith("0x") \
                or any(c not in "0123456789abcdef" for c in key[2:]):
            raise ConfigError(
                "echonet.extra_probe_epcs: class key "
                f"{raw_key!r} must look like \"0x0135\"")
        items = list(raw_val) if isinstance(raw_val, (list, tuple)) else [raw_val]
        epcs: list[int] = []
        for it in items:
            try:
                epc = int(it, 0) if isinstance(it, str) else int(it)
            except (TypeError, ValueError) as exc:
                raise ConfigError(
                    f"echonet.extra_probe_epcs[{raw_key!r}]: bad EPC {it!r}"
                ) from exc
            if not 0x80 <= epc <= 0xFE:
                raise ConfigError(
                    f"echonet.extra_probe_epcs[{raw_key!r}]: EPC {it!r} "
                    f"parsed as {epc} (must be 0x80..0xFE)")
            epcs.append(epc)
        out[key] = epcs
    return out


def _parse_allow_classes(ac: object) -> dict[str, list[int]]:
    if not isinstance(ac, dict):
        raise ConfigError(
            "write_policy.allow_classes must be a table of "
            'class-hex -> EPC list, e.g. { "0x0135" = ["0x80"] }'
        )
    out: dict[str, list[int]] = {}
    for raw_key, raw_val in ac.items():
        key = str(raw_key).strip().lower()
        items = list(raw_val) if isinstance(raw_val, (list, tuple)) else [raw_val]
        epcs: list[int] = []
        for it in items:
            if isinstance(it, str) and it.strip() == "*":
                # wildcard: class-level "everything the device's Set map
                # lists" (see WritePolicy.has_wildcard); encoded as -1
                epcs.append(_WILDCARD)
                continue
            try:
                epc = int(it, 0) if isinstance(it, str) else int(it)
            except (TypeError, ValueError) as exc:
                raise ConfigError(
                    f"write_policy.allow_classes[{raw_key!r}]: bad EPC {it!r}"
                ) from exc
            if not 0 <= epc <= 0xFF:
                raise ConfigError(
                    f"write_policy.allow_classes[{raw_key!r}]: EPC {it!r} "
                    f"parsed as {epc} (must be 0x00..0xFF)"
                )
            epcs.append(epc)
        out[key] = epcs
    return out


def _parse_vendor_fields(key: str, vfields: object) -> list[dict]:
    """Operator-declared vendor EPC sub-fields (docs/architecture.md §7.3). The
    operator declares byte ranges + a label; the bridge only slices bytes
    and never infers meaning, so validation is structural only."""
    if not isinstance(vfields, list) or not vfields:
        raise ConfigError(
            f"[devices.{key}].vendor_fields: expected a non-empty array of "
            "tables, e.g. [[devices.<key>.vendor_fields]] epc/offset/length/"
            "kind/name")
    out: list[dict] = []
    for i, f in enumerate(vfields):
        if not isinstance(f, dict):
            raise ConfigError(
                f"[devices.{key}].vendor_fields[{i}]: expected a table with "
                "epc/offset/length/kind/name")
        epc_raw = f.get("epc")
        try:
            epc = int(epc_raw, 0) if isinstance(epc_raw, str) else int(
                epc_raw)
        except (TypeError, ValueError):
            raise ConfigError(
                f"[devices.{key}].vendor_fields[{i}].epc: expected a hex "
                f"EPC like \"0xf1\", got {epc_raw!r}") from None
        if not 0 <= epc <= 0xFF:
            raise ConfigError(
                f"[devices.{key}].vendor_fields[{i}].epc: {epc_raw!r} must "
                "be 0x00..0xFF")
        off = f.get("offset")
        if isinstance(off, bool) or not isinstance(off, int) or off < 0:
            raise ConfigError(
                f"[devices.{key}].vendor_fields[{i}].offset: expected a "
                f"non-negative int byte offset, got {off!r}")
        ln = f.get("length")
        if isinstance(ln, bool) or not isinstance(ln, int) or ln < 1:
            raise ConfigError(
                f"[devices.{key}].vendor_fields[{i}].length: expected a "
                f"positive int byte length, got {ln!r}")
        kind = f.get("kind")
        if kind not in ("uint", "hex"):
            raise ConfigError(
                f"[devices.{key}].vendor_fields[{i}].kind: expected \"uint\" "
                f"or \"hex\", got {kind!r}")
        name = f.get("name")
        if not isinstance(name, str) or not name.strip():
            raise ConfigError(
                f"[devices.{key}].vendor_fields[{i}].name: expected a "
                f"non-empty label string, got {name!r}")
        unit = f.get("unit")
        if unit is not None and (not isinstance(unit, str) or not unit.strip()):
            raise ConfigError(
                f"[devices.{key}].vendor_fields[{i}].unit: expected a "
                f"display string or omitted, got {unit!r}")
        out.append({"epc": epc, "offset": off, "length": ln, "kind": kind,
                    "name": name.strip(), "unit": (unit.strip()
                                                   if unit else None)})
    return out


_CLIMATE_MODES = ("auto", "cool", "heat", "dry", "fan_only")


def _parse_byte(raw: object, where: str) -> int:
    if isinstance(raw, bool):
        raise ConfigError(f"{where}: expected a 1-byte int or hex string, got {raw!r}")
    try:
        val = int(raw, 0) if isinstance(raw, str) else int(raw)
    except (TypeError, ValueError):
        raise ConfigError(
            f"{where}: expected a 1-byte int or hex string like \"0x41\", got {raw!r}"
        ) from None
    if not 0 <= val <= 0xFF:
        raise ConfigError(f"{where}: {raw!r} must be 0x00..0xFF")
    return val


def _parse_epc_byte_map(raw: object, where: str) -> dict[int, int]:
    if not isinstance(raw, dict) or not raw:
        raise ConfigError(f"{where}: expected a non-empty table of {{ epc = edt }}")
    out: dict[int, int] = {}
    for k, v in raw.items():
        epc = _parse_byte(k, f"{where} key {k!r}")
        if not 0x80 <= epc <= 0xFE:
            raise ConfigError(f"{where}: EPC 0x{epc:02x} must be 0x80..0xFE")
        edt = _parse_byte(v, f"{where}[{k!r}]")
        out[epc] = edt
    return out


def _parse_swing_entries(raw: object, where: str) -> list[dict]:
    if not isinstance(raw, list) or not raw:
        raise ConfigError(f"{where}: expected a non-empty array of tables")
    out: list[dict] = []
    seen_labels: set[str] = set()
    for i, item in enumerate(raw):
        loc = f"{where}[{i}]"
        if not isinstance(item, dict):
            raise ConfigError(f"{loc}: expected a table with label and edt/epcs")
        lbl = item.get("label")
        if not isinstance(lbl, str) or not lbl.strip():
            raise ConfigError(f"{loc}.label: expected a non-empty string, got {lbl!r}")
        lbl = lbl.strip()
        if lbl in seen_labels:
            raise ConfigError(f"{loc}.label: duplicate label {lbl!r}")
        seen_labels.add(lbl)
        has_edt = "edt" in item and item["edt"] is not None
        has_epcs = "epcs" in item and item["epcs"] is not None
        if has_edt == has_epcs:
            raise ConfigError(
                f"{loc}: specify either edt (shorthand for EPC 0xA3) or epcs (not both)")
        if has_edt:
            epcs = {0xA3: _parse_byte(item["edt"], f"{loc}.edt")}
        else:
            epcs = _parse_epc_byte_map(item["epcs"], f"{loc}.epcs")
        if "match" in item and item["match"] is not None:
            match = _parse_epc_byte_map(item["match"], f"{loc}.match")
        else:
            match = dict(epcs)
        out.append({"label": lbl, "epcs": epcs, "match": match})
    return out


def _parse_climate_override(key: str, raw: object) -> dict:
    """Operator-declared per-device HA climate card overrides (all optional):
    min_temp / max_temp, modes, mode_codes, fan_modes, swing_modes,
    swing_horizontal_modes."""
    where = f"[devices.{key}].climate"
    if not isinstance(raw, dict):
        raise ConfigError(f"{where}: expected a table")
    out: dict = {}
    for tkey in ("min_temp", "max_temp"):
        if tkey in raw and raw[tkey] is not None:
            tv = raw[tkey]
            if isinstance(tv, bool) or not isinstance(tv, int) or not 0 <= tv <= 50:
                raise ConfigError(
                    f"{where}.{tkey}: expected an int 0..50, got {tv!r}")
            out[tkey] = tv
    if "min_temp" in out and "max_temp" in out and out["min_temp"] > out["max_temp"]:
        raise ConfigError(
            f"{where}: min_temp ({out['min_temp']}) must be <= max_temp ({out['max_temp']})")

    if "modes" in raw and raw["modes"] is not None:
        ms = raw["modes"]
        if not isinstance(ms, list) or not ms:
            raise ConfigError(f"{where}.modes: expected a non-empty array of HA modes")
        cleaned: list[str] = []
        seen_modes: set[str] = set()
        for m in ms:
            if not isinstance(m, str) or m.strip() not in (*_CLIMATE_MODES, "off"):
                raise ConfigError(
                    f"{where}.modes: invalid mode {m!r} "
                    f"(expected one of {(*_CLIMATE_MODES, 'off')})")
            m_clean = m.strip()
            if m_clean in seen_modes:
                raise ConfigError(f"{where}.modes: duplicate mode {m_clean!r}")
            seen_modes.add(m_clean)
            if m_clean != "off":
                cleaned.append(m_clean)
        if not cleaned:
            raise ConfigError(f"{where}.modes: must include at least one active mode")
        out["modes"] = cleaned

    if "mode_codes" in raw and raw["mode_codes"] is not None:
        mc = raw["mode_codes"]
        if not isinstance(mc, dict) or not mc:
            raise ConfigError(f"{where}.mode_codes: expected a non-empty table")
        parsed_mc: dict[str, int] = {}
        for k, v in mc.items():
            if not isinstance(k, str) or k.strip() not in _CLIMATE_MODES:
                raise ConfigError(
                    f"{where}.mode_codes: invalid mode key {k!r} "
                    f"(expected one of {_CLIMATE_MODES})")
            parsed_mc[k.strip()] = _parse_byte(v, f"{where}.mode_codes.{k}")
        out["mode_codes"] = parsed_mc

    if "fan_modes" in raw and raw["fan_modes"] is not None:
        fm = raw["fan_modes"]
        if not isinstance(fm, list) or not fm:
            raise ConfigError(f"{where}.fan_modes: expected a non-empty array of tables")
        parsed_fm: list[dict] = []
        seen_lbl: set[str] = set()
        seen_edt: set[int] = set()
        for i, item in enumerate(fm):
            loc = f"{where}.fan_modes[{i}]"
            if not isinstance(item, dict):
                raise ConfigError(f"{loc}: expected a table with label and edt")
            lbl = item.get("label")
            if not isinstance(lbl, str) or not lbl.strip():
                raise ConfigError(f"{loc}.label: expected a non-empty string, got {lbl!r}")
            lbl = lbl.strip()
            if lbl in seen_lbl:
                raise ConfigError(f"{loc}.label: duplicate label {lbl!r}")
            seen_lbl.add(lbl)
            edt = _parse_byte(item.get("edt"), f"{loc}.edt")
            if edt in seen_edt:
                raise ConfigError(f"{loc}.edt: duplicate EDT 0x{edt:02x}")
            seen_edt.add(edt)
            parsed_fm.append({"label": lbl, "edt": edt})
        out["fan_modes"] = parsed_fm

    for skey in ("swing_modes", "swing_horizontal_modes"):
        if skey in raw and raw[skey] is not None:
            out[skey] = _parse_swing_entries(raw[skey], f"{where}.{skey}")

    return out


def _parse_seed_ips(v: object) -> tuple[str, ...]:
    if not isinstance(v, list):
        raise ConfigError(
            'scan_seed_ips must be an array of IPv4 strings, '
            'e.g. ["192.0.2.22"]')
    out: list[str] = []
    for raw in v:
        if not isinstance(raw, str):
            raise ConfigError(
                f"scan_seed_ips: {raw!r} is not an IPv4 dotted quad")
        ip = raw.strip()
        parts = ip.split(".")
        if len(parts) != 4 or not all(p.isdigit() and 0 <= int(p) <= 255
                                      for p in parts):
            raise ConfigError(
                f"scan_seed_ips: {raw!r} is not an IPv4 dotted quad")
        out.append(ip)
    return tuple(out)


def _parse_fast_by_ip(v: object) -> dict[str, int]:
    if not isinstance(v, dict):
        raise ConfigError(
            'poll_fast_by_ip must be a table of ip -> interval, '
            'e.g. { "192.0.2.32" = 0 }'
        )
    out: dict[str, int] = {}
    for raw_key, raw_val in v.items():
        ip = str(raw_key).strip()
        parts = ip.split(".")
        if len(parts) != 4 or not all(p.isdigit() and 0 <= int(p) <= 255
                                      for p in parts):
            raise ConfigError(
                f"poll_fast_by_ip: key {raw_key!r} is not an IPv4 dotted quad")
        if isinstance(raw_val, bool):
            raise ConfigError(
                f"poll_fast_by_ip[{ip}]: expected an integer, got boolean {raw_val!r}")
        try:
            val = int(raw_val, 0) if isinstance(raw_val, str) else int(raw_val)
        except (TypeError, ValueError) as exc:
            raise ConfigError(
                f"poll_fast_by_ip[{ip}]: not an integer: {raw_val!r}") from exc
        if val < 0:
            raise ConfigError(
                f"poll_fast_by_ip[{ip}]: must be >= 0 (0 disables fast tier), "
                f"got {val}")
        out[ip] = val
    return out


def load_config(path: str | None) -> Config:
    """Load bridge config from a TOML file.

    - ``path is None``          -> full defaults (mqtt host ``127.0.0.1``).
    - file missing or empty     -> full defaults.
    - file provided (non-empty) -> ``[mqtt].host`` is required, else
      ``ConfigError`` (a ``ValueError`` subclass).

    Unknown keys/sections are ignored; validation failures raise
    ``ConfigError``.
    """
    cfg = Config()
    if path is None:
        return cfg

    p = Path(path)
    try:
        text = p.read_text(encoding="utf-8-sig")
    except FileNotFoundError:
        return cfg
    except UnicodeDecodeError as exc:
        raise ConfigError(f"{path}: not valid UTF-8: {exc}") from exc

    if not text.strip():
        return cfg
    try:
        raw = tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"{path}: invalid TOML: {exc}") from exc
    if not raw:  # comments-only file == empty file
        return cfg

    # [mqtt] -- host is mandatory once a file is provided.
    sec = _section(raw, "mqtt")
    host = _s(sec, "host", None)
    if not host or not host.strip():
        raise ConfigError(
            "config error: [mqtt].host is required when a config file is "
            f"provided (bare default {DEFAULT_MQTT_HOST} applies only with no file)"
        )
    m = cfg.mqtt
    m.host = host.strip()
    m.port = _count(sec, "port", m.port)
    m.base_topic = _s(sec, "base_topic", m.base_topic)
    m.discovery_prefix = _s(sec, "discovery_prefix", m.discovery_prefix)
    m.username = _s(sec, "username", m.username)
    m.password = _s(sec, "password", m.password)
    m.keepalive = _interval(sec, "keepalive", m.keepalive)

    # [echonet]
    sec = _section(raw, "echonet")
    e = cfg.echonet
    e.port = _count(sec, "port", e.port)
    e.multicast_group = _s(sec, "multicast_group", e.multicast_group) or e.multicast_group
    e.bind = _s(sec, "bind", e.bind) or e.bind
    e.scan_interval_s = _interval(sec, "scan_interval_s", e.scan_interval_s)
    e.poll_interval_s = _interval(sec, "poll_interval_s", e.poll_interval_s)
    e.poll_fast_s = _i(sec, "poll_fast_s", e.poll_fast_s)
    if e.poll_fast_s < 0:
        raise ConfigError(f"poll_fast_s: must be >= 0 (0 disables), got {e.poll_fast_s}")
    pfb = sec.get("poll_fast_by_ip")
    if pfb is not None:
        e.poll_fast_by_ip = _parse_fast_by_ip(pfb)
    e.set_min_gap_s = _f(sec, "set_min_gap_s", e.set_min_gap_s)
    if e.set_min_gap_s < 0:
        raise ConfigError(f"set_min_gap_s: must be >= 0 (0 disables), got {e.set_min_gap_s}")
    e.offline_after_s = _interval(sec, "offline_after_s", e.offline_after_s)
    e.response_timeout_s = _f(sec, "response_timeout_s", e.response_timeout_s)
    if e.response_timeout_s <= 0:
        raise ConfigError(f"response_timeout_s: must be > 0, got {e.response_timeout_s}")
    e.min_send_gap_s = _f(sec, "min_send_gap_s", e.min_send_gap_s)
    if e.min_send_gap_s < 0:
        raise ConfigError(f"min_send_gap_s: must be >= 0, got {e.min_send_gap_s}")
    e.value_chunk = _count(sec, "value_chunk", e.value_chunk)
    e.probe_max = _count(sec, "probe_max", e.probe_max)
    e.spec_topup = _b(sec, "spec_topup", e.spec_topup)
    ssi = sec.get("scan_seed_ips")
    if ssi is not None:
        e.scan_seed_ips = _parse_seed_ips(ssi)
    epe = sec.get("extra_probe_epcs")
    if epe is not None:
        e.extra_probe_epcs = _parse_epcs_by_class(epe)
    e.vendor_probe = _b(sec, "vendor_probe", e.vendor_probe)
    e.vendor_probe_force = _b(sec, "vendor_probe_force",
                              e.vendor_probe_force)

    # [write_policy]
    sec = _section(raw, "write_policy")
    wp = cfg.write_policy
    default = sec.get("default", _MISSING)
    if default is _MISSING or default is None:
        default = wp.default
    elif not isinstance(default, str):
        raise ConfigError(
            f"write_policy.default: expected 'allow' or 'deny', got {default!r}"
        )
    default = default.strip().lower()
    if default not in ("allow", "deny"):
        raise ConfigError(
            f"write_policy.default: must be 'allow' or 'deny', got {default!r}"
        )
    wp.default = default
    ac = sec.get("allow_classes")
    if ac is not None:
        wp.allow_classes = _parse_allow_classes(ac)

    # [discovery] + [devices]
    sec = _section(raw, "discovery")
    d = cfg.discovery
    d.group_by_node = _b(sec, "group_by_node", d.group_by_node)
    dev = _section(raw, "devices")
    for ip_key, blk in dev.items():
        key = str(ip_key).strip()
        ip, sep, eoj_part = key.partition("|")
        parts = ip.split(".")
        if len(parts) != 4 or not all(p.isdigit() and 0 <= int(p) <= 255
                                      for p in parts):
            raise ConfigError(
                f"[devices] key {ip_key!r} is not an IPv4 dotted quad "
                '(optionally "|eojhex", e.g. "192.0.2.50|027901")')
        if sep:
            e = eoj_part.strip().lower()
            if e.startswith("0x"):
                e = e[2:]
            if len(e) != 6 or any(c not in "0123456789abcdef" for c in e):
                raise ConfigError(
                    f"[devices] key {ip_key!r}: after '|' a 6-hex-digit EOJ "
                    "like 027901 is required")
            key = f"{ip}|{e}"
        if not isinstance(blk, dict):
            raise ConfigError(
                f"[devices.{key}] must be a table with optional keys "
                "manufacturer / model / name / room (strings), mfr_code "
                '(hex string like "0xAA", or int), quirk fields '
                'transport ("unicast"/"multicast"), expect_setcres (bool), '
                'sync_delay_s (int 0..3600), and vendor_fields (array of '
                "sub-field tables, ip|eoj key only)")
        ov: dict[str, str] = {}
        for f in ("manufacturer", "model", "name", "room"):
            v = blk.get(f)
            if v is None:
                continue
            if not isinstance(v, str) or not v.strip():
                raise ConfigError(
                    f"[devices.{key}].{f}: expected a non-empty string, "
                    f"got {v!r}")
            ov[f] = v.strip()
        code = blk.get("mfr_code")
        if code is not None:
            if isinstance(code, int) and not isinstance(code, bool):
                if not 0 <= code <= 0xFFFFFF:
                    raise ConfigError(
                        f"[devices.{key}].mfr_code: {code} out of range for a "
                        "24-bit member code")
                ov["mfr_code"] = f"{code:06X}"
            elif isinstance(code, str) and code.strip():
                s = code.strip().lower()
                if s.startswith("0x"):
                    s = s[2:]
                try:
                    n = int(s, 16)
                except ValueError:
                    raise ConfigError(
                        f"[devices.{key}].mfr_code: {code!r} is not a hex "
                        "member code") from None
                ov["mfr_code"] = f"{n:06X}"
            else:
                raise ConfigError(
                    f"[devices.{key}].mfr_code: expected a hex string or int, "
                    f"got {code!r}")
        tr = blk.get("transport")
        if tr is not None:
            s = tr.strip().lower() if isinstance(tr, str) else tr
            if s not in ("unicast", "multicast"):
                raise ConfigError(
                    f"[devices.{key}].transport: expected \"unicast\" or "
                    f"\"multicast\", got {tr!r}")
            ov["transport"] = s
        esc = blk.get("expect_setcres")
        if esc is not None:
            if not isinstance(esc, bool):
                raise ConfigError(
                    f"[devices.{key}].expect_setcres: expected a boolean, "
                    f"got {esc!r}")
            ov["expect_setcres"] = esc
        sd = blk.get("sync_delay_s")
        if sd is not None:
            if isinstance(sd, bool) or not isinstance(sd, int) \
                    or not 0 <= sd <= 3600:
                raise ConfigError(
                    f"[devices.{key}].sync_delay_s: expected an int "
                    f"seconds 0..3600, got {sd!r}")
            ov["sync_delay_s"] = sd
        vfields = blk.get("vendor_fields")
        if vfields is not None:
            if not sep:
                raise ConfigError(
                    f"[devices.{key}].vendor_fields: a vendor sub-field must "
                    "be declared under an ip|eoj key (e.g. "
                    '"192.0.2.2|013501") so the parent EOJ is unambiguous')
            ov["vendor_fields"] = _parse_vendor_fields(key, vfields)
        clim = blk.get("climate")
        if clim is not None:
            parsed_clim = _parse_climate_override(key, clim)
            if parsed_clim:
                ov["climate"] = parsed_clim
        if ov:
            d.device_overrides[key] = ov

    # [storage]
    sec = _section(raw, "storage")
    cfg.storage.db_path = (
        _s(sec, "db_path", cfg.storage.db_path) or cfg.storage.db_path
    )

    # [logging]
    sec = _section(raw, "logging")
    cfg.logging.level = _s(sec, "level", cfg.logging.level) or cfg.logging.level
    cfg.logging.packet_capture = _b(sec, "packet_capture", cfg.logging.packet_capture)

    # [mra]
    sec = _section(raw, "mra")
    cfg.mra.auto_update = _b(sec, "auto_update", cfg.mra.auto_update)
    cfg.mra.download_dir = _s(sec, "download_dir", cfg.mra.download_dir) or ""
    sd = sec.get("search_dirs", _MISSING)
    if sd is not _MISSING:
        if not isinstance(sd, list) or not all(isinstance(x, str) and x
                                              for x in sd):
            raise ConfigError(
                "mra.search_dirs: must be an array of non-empty directory "
                f"paths, got {sd!r}")
        cfg.mra.search_dirs = list(sd)
    for field_name in ("page_url", "zip_url", "mfr_url"):
        val = (_s(sec, field_name, "") or "").strip()
        if val and not (val.startswith("http://") or val.startswith("https://")):
            raise ConfigError(
                f"mra.{field_name}: must start with http:// or https://, "
                f"got {val!r}")
        setattr(cfg.mra, field_name, val)
    pat = (_s(sec, "href_pattern", "") or "").strip()
    if pat:
        try:
            compiled = re.compile(pat, re.IGNORECASE)
        except re.error as exc:
            raise ConfigError(f"mra.href_pattern: invalid regex: {exc}") from exc
        if "href" not in compiled.groupindex or "ver" not in compiled.groupindex:
            raise ConfigError(
                "mra.href_pattern: must define named groups (?P<href>...) "
                "and (?P<ver>...)")
    cfg.mra.href_pattern = pat

    # [web]
    sec = _section(raw, "web")
    cfg.web.enabled = _b(sec, "enabled", cfg.web.enabled)
    cfg.web.host = _s(sec, "host", cfg.web.host) or cfg.web.host
    cfg.web.port = _i(sec, "port", cfg.web.port)
    if not (1 <= cfg.web.port <= 65535):
        raise ConfigError(f"web.port: out of range 1..65535, got {cfg.web.port}")
    cfg.web.ring = _i(sec, "ring", cfg.web.ring)
    if cfg.web.ring < 50:
        raise ConfigError(f"web.ring: minimum 50, got {cfg.web.ring}")

    return cfg
