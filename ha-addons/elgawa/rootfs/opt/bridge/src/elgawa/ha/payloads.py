"""Home Assistant MQTT-discovery payload builders (sensor/switch/select/number/
text, climate/fan cards, and manual-refresh buttons).

Topic layout (design §8):
  state      {base}/{ip}/{eojhex}/{epchex}/state     (retained)
  set        {base}/{ip}/{eojhex}/{epchex}/set       (subscribed, QoS1)
  refresh    {base}/{ip}/{eojhex}/refresh            (subscribed)
  cmd        {base}/cmd/refresh | {base}/cmd/rescan  (subscribed)
  device     {base}/{ip}/{eojhex}/availability       (retained online/offline)
  bridge     {base}/availability                     (retained, LWT offline)
"""
from __future__ import annotations

import json

from ..core.message import Eoj
from ..mapping.entities import EntitySpec, device_identifiers


def slug(s: str) -> str:
    return s.replace("/", "_").replace("+", "_").replace("#", "_")


def topic_state(base: str, ip: str, eoj: Eoj, epc: int,
                suffix: str = "") -> str:
    # suffix keeps an operator-declared vendor sub-field's state distinct
    # from the parent raw block that shares the EPC (docs/architecture.md §8.1).
    sub = f"/{suffix}" if suffix else ""
    return f"{base}/{ip}/{eoj.hex().lower()}/{epc:02x}{sub}/state"


def topic_set(base: str, ip: str, eoj: Eoj, epc: int) -> str:
    return f"{base}/{ip}/{eoj.hex().lower()}/{epc:02x}/set"


def topic_device_avail(base: str, ip: str, eoj: Eoj) -> str:
    return f"{base}/{ip}/{eoj.hex().lower()}/availability"


def _avail_block(bridge_topic: str, device_topic: str) -> list[dict]:
    entry = lambda t: {  # noqa: E731
        "topic": t,
        "payload_available": "online",
        "payload_unavailable": "offline",
    }
    return [entry(bridge_topic), entry(device_topic)]


def discovery_config(
    spec: EntitySpec,
    ip: str,
    eoj: Eoj,
    base: str,
    discovery_prefix: str,
    device_name: str,
    model: str,
    bridge_avail: str,
    dev_meta: dict | None = None,
) -> tuple[str, str]:
    """(topic, json payload) for one entity's retained discovery config.

    dev_meta (Z2M-style node grouping) when present replaces the
    per-EOJ device block: {"identifiers": [...], "name": ..., "model": ...,
    "manufacturer": ...} -- entities of one physical appliance (one IP) then
    share a single HA device. None keeps the legacy per-EOJ identity."""
    comp = spec.kind
    dev_avail = topic_device_avail(base, ip, eoj)
    device_block = dict(dev_meta) if dev_meta else {
        "identifiers": [device_identifiers(ip, eoj)],
        "name": device_name,
        "model": model,
        "manufacturer": "ECHONET Lite device",
    }
    payload: dict = {
        "unique_id": spec.uid,
        "name": spec.name,
        "availability": _avail_block(bridge_avail, dev_avail),
        "availability_mode": "all",
        "device": device_block,
        "state_topic": topic_state(base, ip, eoj, spec.epc,
                                   getattr(spec, "state_suffix", "")),
    }
    if spec.kind == "switch":
        # NOTE (2026-11-16 e2e): the icon key made this config be *dropped* by
        # the production HA (same payload minus icon was accepted; sensors
        # never carried icon). Discovery payloads stay to universally
        # supported keys only -- no icon.
        payload.update(
            command_topic=topic_set(base, ip, eoj, spec.epc),
            payload_on="ON",
            payload_off="OFF",
        )
    elif spec.kind == "select":
        # Options are the MRA labels; the retained state payload is
        # the same label string (spec.codes doubles as the state map), so
        # state and options can never drift apart. No icon (same quirk).
        payload.update(
            command_topic=topic_set(base, ip, eoj, spec.epc),
            options=[lbl for _, lbl in
                     sorted(spec.codes.items(), key=lambda kv: kv[0])],
        )
    elif spec.kind == "number":
        # Bounds come straight from the MRA number_* definition,
        # converted to the HA-facing scale (raw x multiple).
        scale = spec.num_scale
        payload.update(
            command_topic=topic_set(base, ip, eoj, spec.epc),
            min=float(spec.num_min * scale),
            max=float(spec.num_max * scale),
            step=float(scale),
        )
        for key, attr in (
            ("unit_of_measurement", getattr(spec, "unit", None)),
            ("device_class", getattr(spec, "device_class", None)),
        ):
            if attr:
                payload[key] = attr
    elif spec.kind == "text":
        # Vendor raw-write: an HA text entity whose state AND command
        # are exactly the "0x<hex>" string the sensor path already publishes
        # (round-trip safe). min/max/pattern pin the observed EDT width, so
        # the UI cannot submit a wrong-length write. (HA text caps length at
        # 100 chars -> the <=49-byte entity gate upstream.)
        chars = 2 + 2 * spec.hex_len
        payload.update(
            command_topic=topic_set(base, ip, eoj, spec.epc),
            min=chars,
            max=chars,
            pattern=fr"^0x[0-9a-fA-F]{{{2 * spec.hex_len}}}$",
        )
    else:
        # Energy/measurement curation (standard sensor keys only -- the icon-drop
        # lesson means we never add non-universal keys):
        for key, attr in (
            ("unit_of_measurement", getattr(spec, "unit", None)),
            ("device_class", getattr(spec, "device_class", None)),
            ("state_class", getattr(spec, "state_class", None)),
        ):
            if attr:
                payload[key] = attr
    topic = f"{discovery_prefix}/{comp}/{slug(base)}/{spec.uid}/config"
    return topic, json.dumps(payload, ensure_ascii=False, sort_keys=True)


# ---------------------------------------------------------------- climate card

def topic_climate(base: str, ip: str, eoj: Eoj, field: str) -> str:
    return f"{base}/{ip}/{eoj.hex().lower()}/climate/{field}"


def climate_config(
    spec,
    ip: str,
    eoj: Eoj,
    base: str,
    discovery_prefix: str,
    device_name: str,
    model: str,
    bridge_avail: str,
    dev_meta: dict | None = None,
) -> tuple[str, str]:
    """Retained discovery config for the HA climate CARD over an AC whose
    core EPC entities are already actionable (see mapping.entities.climate_spec).
    name=None so the card carries the device name; fan/mode option strings
    are the official MRA labels (1:1 with the raw select entities' states,
    never a second invented vocabulary). No icon (config-drop quirk)."""
    t = lambda f: topic_climate(base, ip, eoj, f)  # noqa: E731
    payload: dict = {
        "unique_id": spec.uid,
        "name": None,
        "availability": _avail_block(bridge_avail,
                                     topic_device_avail(base, ip, eoj)),
        "availability_mode": "all",
        "device": dict(dev_meta) if dev_meta else {
            "identifiers": [device_identifiers(ip, eoj)],
            "name": device_name,
            "model": model,
            "manufacturer": "ECHONET Lite device",
        },
        "modes": spec.ha_modes,
        "mode_command_topic": t("mode"),
        "mode_state_topic": t("mode_state"),
        "temperature_command_topic": t("temperature"),
        "temperature_state_topic": t("temperature_state"),
        "min_temp": float(spec.temp_min),
        "max_temp": float(spec.temp_max),
        "temp_step": 1.0,
        "precision": 1.0,
        "temperature_unit": "C",
        "fan_modes": (list(spec.fan_modes) if getattr(spec, "fan_modes", None)
                      else [spec.fan_label_by_code[c]
                            for c in sorted(spec.fan_label_by_code)]),
        "fan_mode_command_topic": t("fan_mode"),
        "fan_mode_state_topic": t("fan_mode_state"),
        "qos": 1,
    }
    if spec.cur_epc is not None:
        payload["current_temperature_topic"] = t("current_temperature")
    if getattr(spec, "swing_modes", None):
        payload.update(
            swing_modes=list(spec.swing_modes),
            swing_mode_command_topic=t("swing_mode"),
            swing_mode_state_topic=t("swing_mode_state"),
        )
    if getattr(spec, "hswing_modes", None):
        payload.update(
            swing_horizontal_modes=list(spec.hswing_modes),
            swing_horizontal_mode_command_topic=t("swing_horizontal_mode"),
            swing_horizontal_mode_state_topic=t("swing_horizontal_mode_state"),
        )
    topic = f"{discovery_prefix}/climate/{slug(base)}/{spec.uid}/config"
    return topic, json.dumps(payload, ensure_ascii=False, sort_keys=True)


# ---------------------------------------------------------------- fan card

def topic_fan(base: str, ip: str, eoj: Eoj, field: str) -> str:
    return f"{base}/{ip}/{eoj.hex().lower()}/fan/{field}"


def fan_config(
    spec,
    ip: str,
    eoj: Eoj,
    base: str,
    discovery_prefix: str,
    device_name: str,
    model: str,
    bridge_avail: str,
    dev_meta: dict | None = None,
) -> tuple[str, str]:
    """Retained discovery config for the HA fan CARD over an air cleaner
    whose 0x80/0xA0 entities are actionable (see mapping.entities.fan_spec).
    Power reuses the existing switch state/set topics verbatim (ON/OFF =
    official MRA labels); 0xA0 levels map to the percentage slider pinned
    to exactly n steps, and the official auto label goes into the preset
    dropdown VERBATIM (no invented tokens). No icon (config-drop quirk)."""
    t = lambda f: topic_fan(base, ip, eoj, f)  # noqa: E731
    payload: dict = {
        "unique_id": spec.uid,
        "name": None,
        "availability": _avail_block(bridge_avail,
                                     topic_device_avail(base, ip, eoj)),
        "availability_mode": "all",
        "device": dict(dev_meta) if dev_meta else {
            "identifiers": [device_identifiers(ip, eoj)],
            "name": device_name,
            "model": model,
            "manufacturer": "ECHONET Lite device",
        },
        "state_topic": topic_state(base, ip, eoj, spec.power_epc),
        "command_topic": topic_set(base, ip, eoj, spec.power_epc),
        "payload_on": "ON",
        "payload_off": "OFF",
        "qos": 1,
    }
    if spec.n_levels:
        payload.update(
            percentage_state_topic=t("percentage_state"),
            percentage_command_topic=t("percentage"),
            speed_range_min=1,
            speed_range_max=spec.n_levels,
        )
    if spec.presets:
        payload.update(
            preset_modes=list(spec.presets),
            preset_mode_state_topic=t("preset_mode_state"),
            preset_mode_command_topic=t("preset_mode"),
        )
    topic = f"{discovery_prefix}/fan/{slug(base)}/{spec.uid}/config"
    return topic, json.dumps(payload, ensure_ascii=False, sort_keys=True)


# ---------------------------------------------------------------- manual refresh

def topic_refresh(base: str, ip: str, eoj: Eoj) -> str:
    return f"{base}/{ip}/{eoj.hex().lower()}/refresh"


def topic_cmd(base: str, cmd: str) -> str:
    return f"{base}/cmd/{cmd}"


def refresh_button_config(
    ip: str,
    eoj: Eoj,
    base: str,
    discovery_prefix: str,
    device_name: str,
    model: str,
    bridge_avail: str,
    dev_meta: dict | None = None,
    name: str = "状態更新",
) -> tuple[str, str]:
    """Retained discovery config for a per-device 'press to re-read now'
    button. Joins the device the sensor/switch entities share
    (dev_meta node grouping applies identically).
    No icon key (see the switch-config drop quirk above)."""
    uid = f"elgawa-{ip.replace('.', '_')}_{eoj.hex().lower()}_refresh"
    payload: dict = {
        "unique_id": uid,
        "name": name,
        "command_topic": topic_refresh(base, ip, eoj),
        "payload_press": "PRESS",
        "availability": _avail_block(bridge_avail, topic_device_avail(base, ip, eoj)),
        "availability_mode": "all",
        "device": dict(dev_meta) if dev_meta else {
            "identifiers": [device_identifiers(ip, eoj)],
            "name": device_name,
            "model": model,
            "manufacturer": "ECHONET Lite device",
        },
    }
    topic = f"{discovery_prefix}/button/{slug(base)}/{uid}/config"
    return topic, json.dumps(payload, ensure_ascii=False, sort_keys=True)


def bridge_button_config(
    cmd: str,
    name: str,
    base: str,
    discovery_prefix: str,
    bridge_avail: str,
) -> tuple[str, str]:
    """Bridge-level utility button (refresh-all / rescan) under one virtual
    device "elgawa-bridge". cmd is the {base}/cmd/<cmd> suffix."""
    uid = f"elgawa-bridge-{cmd}"
    payload: dict = {
        "unique_id": uid,
        "name": name,
        "command_topic": topic_cmd(base, cmd),
        "payload_press": "PRESS",
        "availability": [{
            "topic": bridge_avail,
            "payload_available": "online",
            "payload_unavailable": "offline",
        }],
        "availability_mode": "all",
        "device": {
            "identifiers": ["elgawa-bridge"],
            "name": "elgawa ブリッジ",
            "model": "elgawa",
            "manufacturer": "elgawa",
        },
    }
    topic = f"{discovery_prefix}/button/{slug(base)}/{uid}/config"
    return topic, json.dumps(payload, ensure_ascii=False, sort_keys=True)


def bridge_update_config(
    base: str,
    discovery_prefix: str,
    bridge_avail: str,
) -> tuple[str, str]:
    """Bridge-level UPDATE entity for the MRA reference dataset
    (user spec 2026-11-21: version checkable from HA). HA-native update
    card: installed vs latest, and the install button re-checks and
    downloads (applying needs a restart -- release_summary says so).
    State JSON keys follow the update.mqtt contract:
    installed_version / latest_version / in_progress / release_summary."""
    uid = "elgawa-bridge-mra"
    payload: dict = {
        "unique_id": uid,
        "name": "MRA 版",
        "entity_category": "diagnostic",
        "state_topic": f"{base}/mra/state",
        "command_topic": topic_cmd(base, "mra_update"),
        "payload_install": "CHECK",
        "title": "ECHONET Machine Readable Appendix",
        "release_url": "https://echonet.jp/spec_mra_rr3/",
        "availability": [{
            "topic": bridge_avail,
            "payload_available": "online",
            "payload_unavailable": "offline",
        }],
        "availability_mode": "all",
        "device": {
            "identifiers": ["elgawa-bridge"],
            "name": "elgawa ブリッジ",
            "model": "elgawa",
            "manufacturer": "elgawa",
        },
    }
    topic = f"{discovery_prefix}/update/{slug(base)}/{uid}/config"
    return topic, json.dumps(payload, ensure_ascii=False, sort_keys=True)
