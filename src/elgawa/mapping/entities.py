"""Entity derivation: every supported EPC becomes a sensor by default;
write-policy-allowed EPCs become switch/select/number/text entities based on
official MRA definitions, plus composite climate/fan cards where core member
EPCs are actionable (docs/architecture.md §7)."""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from decimal import Decimal

from ..core.message import Eoj
from ..config import WritePolicy
from ..spec.mra import Mra

#: property maps are configuration, not user-facing values
_MAP_EPCS = {0x9D, 0x9E, 0x9F}

#: descriptors that never change after adoption (versions, serials, IDs, maps)
_NEVER_POLLED = _MAP_EPCS | {0x82, 0x83, 0x84, 0x8A, 0x8C, 0x8D, 0x8E}

#: unit suffixes recognized from an MRA $ref definition name.
#: Longest match first; keys are matched case-sensitively against the ref.
_REF_UNITS = (("kWh", "kWh"), ("MWh", "MWh"), ("Wh", "Wh"), ("m3", "m³"),
              ("L", "L"))


@dataclass
class EntitySpec:
    kind: str  # "sensor" | "switch" | "select" | "number" | "text"
    epc: int
    uid: str
    name: str
    on_code: bytes | None = None
    off_code: bytes | None = None
    extra: dict = field(default_factory=dict)
    # Actionable entities: select carries the MRA-derived option table
    # (EDT bytes -> label; labels double as the state payload), number the
    # MRA number_* bounds. min/max are in the RAW EDT integer space; the
    # HA-facing bounds are min*scale / max*scale.
    codes: dict[bytes, str] = field(default_factory=dict)
    num_min: int | None = None
    num_max: int | None = None
    num_scale: Decimal = Decimal(1)
    num_signed: bool = False
    num_len: int = 1
    # Energy/measurement curation: set when MRA data links a coefficient EPC
    # (measurement x unit-factor). HA then treats the sensor as a real
    # energy/water quantity (Energy dashboard eligible).
    unit: str | None = None
    device_class: str | None = None
    state_class: str | None = None
    coefficient_from: int | None = None  # EPC carrying the unit enum
    # Fixed-scale fallback: some measurement EPCs have NO coefficient link but
    # their MRA number_* definition states the scale outright (multiple) and
    # whether the EDT is signed (format int*). Authoritative fixed scaling,
    # e.g. number_0-999999.999kWh -> raw * 0.001 kWh, number_*W -> signed watts.
    scale: Decimal | None = None
    signed: bool = False
    # Vendor raw-write path (docs/architecture.md §7.1): for
    # vendor EPCs (undefined in MRA) that the device itself lists in its
    # Set map AND write_policy allows. The current value's byte length
    # decides the shape: <=49 bytes -> HA text entity carrying the exact
    # "0x<hex>" state string (hex_len = byte length; state/command round
    # trip), longer values -> sensor with raw_write=True (settable via the
    # same .../{epc}/set topic over MQTT, no UI entity -- HA text caps at
    # 100 characters).
    hex_len: int = 0
    raw_write: bool = False
    # Operator-declared vendor sub-field (docs/architecture.md §7.3): a read-only
    # sensor derived from a parent vendor EPC's raw block. The operator
    # declares the byte range + a label in config; the bridge never guesses
    # meaning. derive = (parent_epc, offset, length, kind) with kind in
    # {"uint","hex"}. state_suffix pins a distinct state topic under the
    # parent EPC so the raw block and its decomposition never collide.
    derive: tuple[int, int, int, str] | None = None
    state_suffix: str = ""


def device_identifiers(ip: str, eoj: Eoj) -> str:
    """D5 identity: ip + EOJ (port never identity — docs/architecture.md §2 D5)."""
    return f"elgawa:{ip}:{eoj.hex().lower()}"


def entity_uid(ip: str, eoj: Eoj, epc: int) -> str:
    return f"elgawa-{ip.replace('.', '_')}_{eoj.hex().lower()}_{epc:02x}"


# ---------------------------------------------------------------- climate card
# An HA "official UI" composite (MQTT climate) over the per-EPC entities that
# already passed the write_policy/Set-map gates. Semantics are 1:1 slots ONLY
# (hvac mode / target temp / fan mode / measured room temp); ECHONET richness
# with no HA climate slot (multi-position swing 0xA1/0xA4/0xA5, status 0xAA)
# deliberately stays on the raw select faces -- we never bend an official
# label into an unrelated HA slot. Member authority = the member EntitySpecs
# themselves (kinds decided by the same wildcard/Set-map rules), so the card
# can never be able to write what the raw entities cannot.

_HA_AC_MODE = {"自動": "auto", "冷房": "cool", "暖房": "heat",
               "除湿": "dry", "送風": "fan_only"}


@dataclass
class ClimateSpec:
    uid: str
    power_epc: int
    on_code: bytes
    off_code: bytes
    mode_epc: int
    ha_modes: list[str]                       # always starts with "off"
    ha_by_label: dict[bytes, str]             # 0xB0 EDT -> HA mode
    label_by_ha: dict[str, str]               # HA mode -> official/display label
    temp_epc: int
    temp_min: int
    temp_max: int
    fan_epc: int
    fan_label_by_code: dict[bytes, str]       # 0xA0 EDT -> HA fan mode label
    cur_epc: int | None                       # 0xBB when readable sensor
    members: frozenset[int]                   # EPCs that trigger republish
    # Extended fields (populated automatically from MRA defaults or
    # [devices."<ip>".climate] / [devices."<ip>|<eoj>".climate] overrides):
    mode_code_by_ha: dict[str, bytes] = field(default_factory=dict)
    fan_modes: list[str] = field(default_factory=list)
    fan_code_by_label: dict[str, bytes] = field(default_factory=dict)
    swing_modes: list[str] = field(default_factory=list)
    swing_epcs_by_label: dict[str, list[tuple[int, bytes]]] = field(default_factory=dict)
    swing_matchers: list[tuple[str, list[tuple[int, bytes]]]] = field(default_factory=list)
    hswing_modes: list[str] = field(default_factory=list)
    hswing_epcs_by_label: dict[str, list[tuple[int, bytes]]] = field(default_factory=dict)
    hswing_matchers: list[tuple[str, list[tuple[int, bytes]]]] = field(default_factory=list)


def _build_swing_group(
    entries: list[dict] | None,
    by: dict[int, EntitySpec],
) -> tuple[list[str], dict[str, list[tuple[int, bytes]]],
           list[tuple[str, list[tuple[int, bytes]]]], set[int]]:
    """Build swing/horizontal-swing mapping only when every referenced write
    EPC is an actionable entity on this device (card never exceeds raw entity
    write authority)."""
    if not entries:
        return [], {}, [], set()
    modes: list[str] = []
    epcs_by_label: dict[str, list[tuple[int, bytes]]] = {}
    matchers: list[tuple[str, list[tuple[int, bytes]]]] = []
    used_epcs: set[int] = set()
    for item in entries:
        for epc in item["epcs"]:
            sp = by.get(epc)
            if sp is None or not (
                sp.kind in ("switch", "select", "number", "text")
                or (sp.kind == "sensor" and sp.raw_write)
            ):
                return [], {}, [], set()
        lbl = item["label"]
        write_pairs = [(epc, bytes([edt])) for epc, edt in item["epcs"].items()]
        match_pairs = [(epc, bytes([edt])) for epc, edt in item["match"].items()]
        modes.append(lbl)
        epcs_by_label[lbl] = write_pairs
        matchers.append((lbl, match_pairs))
        used_epcs.update(item["epcs"].keys())
        used_epcs.update(item["match"].keys())
    return modes, epcs_by_label, matchers, used_epcs


def climate_spec(
    ip: str,
    eoj: Eoj,
    specs: list[EntitySpec],
    override: dict | None = None,
) -> ClimateSpec | None:
    """Composite HA climate over AC class 0x0130 when the four core members
    already exist as actionable entity kinds (power switch 0x80, mode select
    0xB0, target temp number 0xB3, fan level select 0xA0 -- measured
    authority: some ACs via their own Set maps, a map-less one via the
    class MRA accessRule). Modes/fans default to the official MRA labels and
    may be customized per device via ``[devices.<key>.climate]``. 0xBB
    (current temp) is optional."""
    if (eoj.group, eoj.klass) != (0x01, 0x30):
        return None
    by = {s.epc: s for s in specs}
    sw, mode = by.get(0x80), by.get(0xB0)
    temp, fan = by.get(0xB3), by.get(0xA0)
    if not (sw is not None and sw.kind == "switch"
            and mode is not None and mode.kind == "select"
            and temp is not None and temp.kind == "number"
            and fan is not None and fan.kind == "select"):
        return None
    ha_by_label: dict[bytes, str] = {}
    label_by_ha: dict[str, str] = {}
    mode_code_by_ha: dict[str, bytes] = {}
    for code, lbl in mode.codes.items():
        ha = _HA_AC_MODE.get(lbl)
        if ha is not None:
            ha_by_label[code] = ha
            label_by_ha[ha] = lbl
            mode_code_by_ha[ha] = code

    ov = override or {}
    # Operator 0xB0 byte overrides (e.g. mapping fan_only -> 0x40)
    for ha_m, edt_int in (ov.get("mode_codes") or {}).items():
        code = bytes([edt_int])
        # drop any previous code bound to this HA mode
        for old_c in [c for c, h in ha_by_label.items() if h == ha_m]:
            del ha_by_label[old_c]
        ha_by_label[code] = ha_m
        mode_code_by_ha[ha_m] = code
        label_by_ha[ha_m] = mode.codes.get(code, f"0x{edt_int:02x}")

    if ov.get("modes"):
        active = [m for m in ov["modes"] if m in mode_code_by_ha]
        allowed_set = set(active)
        ha_by_label = {c: h for c, h in ha_by_label.items() if h in allowed_set}
        label_by_ha = {h: l for h, l in label_by_ha.items() if h in allowed_set}
        mode_code_by_ha = {h: c for h, c in mode_code_by_ha.items() if h in allowed_set}
    else:
        active = [h for h in ("auto", "cool", "heat", "dry", "fan_only")
                  if h in mode_code_by_ha]

    if not active:
        return None
    ha_modes = ["off"] + active

    t_min = temp.num_min
    t_max = temp.num_max
    if "min_temp" in ov:
        t_min = max(temp.num_min, ov["min_temp"])
    if "max_temp" in ov:
        t_max = min(temp.num_max, ov["max_temp"])
    if t_min > t_max:
        t_min, t_max = temp.num_min, temp.num_max

    if ov.get("fan_modes"):
        fan_modes = [x["label"] for x in ov["fan_modes"]]
        fan_label_by_code = {bytes([x["edt"]]): x["label"] for x in ov["fan_modes"]}
        fan_code_by_label = {x["label"]: bytes([x["edt"]]) for x in ov["fan_modes"]}
    else:
        fan_label_by_code = dict(fan.codes)
        fan_modes = [fan_label_by_code[c] for c in sorted(fan_label_by_code)]
        fan_code_by_label = {lbl: c for c, lbl in fan_label_by_code.items()}

    swing_modes, swing_epcs_by_label, swing_matchers, swing_used = _build_swing_group(
        ov.get("swing_modes"), by
    )
    hswing_modes, hswing_epcs_by_label, hswing_matchers, hswing_used = _build_swing_group(
        ov.get("swing_horizontal_modes"), by
    )

    cur = by.get(0xBB)
    cur_epc = 0xBB if cur is not None and cur.kind == "sensor" else None
    members = ({0x80, 0xB0, 0xB3, 0xA0}
               | ({0xBB} if cur_epc else set())
               | swing_used | hswing_used)
    return ClimateSpec(
        uid=f"elgawa-{ip.replace('.', '_')}_{eoj.hex().lower()}_climate",
        power_epc=0x80, on_code=sw.on_code, off_code=sw.off_code,
        mode_epc=0xB0, ha_modes=ha_modes, ha_by_label=ha_by_label,
        label_by_ha=label_by_ha,
        temp_epc=0xB3, temp_min=t_min, temp_max=t_max,
        fan_epc=0xA0, fan_label_by_code=fan_label_by_code,
        cur_epc=cur_epc,
        members=frozenset(members),
        mode_code_by_ha=mode_code_by_ha,
        fan_modes=fan_modes,
        fan_code_by_label=fan_code_by_label,
        swing_modes=swing_modes,
        swing_epcs_by_label=swing_epcs_by_label,
        swing_matchers=swing_matchers,
        hswing_modes=hswing_modes,
        hswing_epcs_by_label=hswing_epcs_by_label,
        hswing_matchers=hswing_matchers,
    )


# ---------------------------------------------------------------- fan card
# HA fan over the air cleaner (0x0135): ON/OFF = 0x80 (the card REUSES the
# existing switch entity's state/set topics -- "ON"/"OFF" payloads are
# already the official MRA labels and the accepted set vocabulary), and
# the 0xA0 level select maps onto HA's percentage slider (レベル1..8 ->
# level numbers 1..n, speed_range pins the slider to exactly n steps).
# The official auto label (換気風量自動状態) is carried into HA's preset
# dropdown VERBATIM -- preset strings are free-form in HA, so no invented
# "auto" token here either. Anything HA has no honest slot for stays raw.

_LEVEL_RE = re.compile(r"^レベル(\d+)$")


@dataclass
class FanSpec:
    uid: str
    power_epc: int
    speed_epc: int
    level_by_code: dict[bytes, int]      # 0xA0 EDT -> level number
    code_by_level: dict[int, bytes]
    label_by_level: dict[int, str]       # level -> official label
    presets: list[str]                   # official auto labels verbatim
    code_by_preset: dict[str, bytes]
    preset_by_code: dict[bytes, str]     # reverse (state publish side)
    n_levels: int                        # 0 -> percentage feature off
    members: frozenset[int]


def fan_spec(ip: str, eoj: Eoj, specs: list[EntitySpec]) -> FanSpec | None:
    """Composite HA fan over 0x0135 when 0x80 is an actionable switch and
    0xA0 an actionable select. Percentage feature only when the level
    labels form a contiguous 1..n (official "レベルN" shape); otherwise the
    card keeps presets only -- we never renumber vendor labels."""
    if (eoj.group, eoj.klass) != (0x01, 0x35):
        return None
    by = {s.epc: s for s in specs}
    sw, sp = by.get(0x80), by.get(0xA0)
    if not (sw is not None and sw.kind == "switch"
            and sp is not None and sp.kind == "select"):
        return None
    level_by_code: dict[bytes, int] = {}
    label_by_level: dict[int, str] = {}
    presets: list[str] = []
    code_by_preset: dict[str, bytes] = {}
    for code, lbl in sp.codes.items():
        m = _LEVEL_RE.match(lbl)
        if m:
            n = int(m.group(1))
            level_by_code[code] = n
            label_by_level[n] = lbl
        elif "自動" in lbl:
            presets.append(lbl)
            code_by_preset[lbl] = code
    if not level_by_code and not presets:
        return None
    n = max(label_by_level) if label_by_level else 0
    if label_by_level and set(label_by_level) != set(range(1, n + 1)):
        n = 0  # non-contiguous numbering -> no slider renumbering, honest
    return FanSpec(
        uid=f"elgawa-{ip.replace('.', '_')}_{eoj.hex().lower()}_fan",
        power_epc=0x80, speed_epc=0xA0,
        level_by_code=level_by_code,
        code_by_level={n_: c for c, n_ in level_by_code.items()},
        label_by_level=label_by_level,
        presets=presets, code_by_preset=code_by_preset,
        preset_by_code={c: lbl for lbl, c in code_by_preset.items()},
        n_levels=n,
        members=frozenset({0x80, 0xA0}),
    )


def render_value(mra: Mra | None, eoj: Eoj, epc: int, edt: bytes | None) -> str | None:
    """Sensor payload: official enum label, else int, else hex (vendor EPCs
    stay hex — docs/architecture.md §7.1)."""
    if not edt:
        return None
    if len(edt) == 1 and mra is not None:
        label = mra.describe(eoj, epc, edt)
        if label:
            return label
    if epc == 0x8A and len(edt) == 3:
        # member id / manufacturer code: show the official table form
        # (6-hex, e.g. 0000AA) rather than an anonymous decimal
        return f"{int.from_bytes(edt, 'big'):06X}"
    if epc in (0x8C, 0x8D):
        # 製品番号 / 形番: MRA defines ASCII (zero/space padded). Measured
        # values are human-readable text (real model-number strings), so
        # render text -- hex would hide the
        # very info these descriptors exist to carry. These EPCs never
        # mean "integer", so a non-printable value falls back to hex.
        trimmed = edt.rstrip(b"\x00 ")
        if trimmed and all(0x20 <= b <= 0x7E for b in trimmed):
            return trimmed.decode("ascii")
        return "0x" + edt.hex()
    if epc >= 0xF0:
        # vendor implementation range: blobs, not numbers -- rendering them
        # as anonymous decimals (the <=4 byte rule below) would lie about
        # meaning; hex also round-trips with the raw-write text/sensor set path
        return "0x" + edt.hex()
    if mra is not None and len(edt) == 4:
        prop = mra.prop(eoj, epc) if hasattr(mra, "prop") else None
        if (getattr(prop, "data", None) or {}).get("type") == "date":
            # MRA date-typed EPCs (0x8E 製造年月日 / 0x98 現在年月日設定; the
            # official description only says 4バイトで指定). Wire layout:
            # big-endian uint16 year + uint8 month + uint8 day (e.g.
            # 0x07ea010f -> 2026-01-15). Rendering such a 4-byte date value
            # as a raw decimal integer would be noise,
            # so render the corroborated layout as YYYY-MM-DD; month/day
            # out of range falls back to hex -- never a fabricated date.
            year = int.from_bytes(edt[:2], "big")
            month, day = edt[2], edt[3]
            if 1 <= month <= 12 and 1 <= day <= 31:
                return f"{year:04d}-{month:02d}-{day:02d}"
            return "0x" + edt.hex()
    if len(edt) <= 4:
        return str(int.from_bytes(edt, "big"))
    return "0x" + edt.hex()


def _ref_unit(ref: str | None) -> str | None:
    """Unit for an MRA $ref definition name (e.g. number_0-99999999kWh -> kWh)."""
    if not ref:
        return None
    for suffix, unit in _REF_UNITS:
        if ref.endswith(suffix):
            return unit
    return None


def _curate_numeric(mra: Mra, eoj: Eoj, epc: int, name: str, spec: EntitySpec) -> None:
    """A measurement EPC whose MRA data links a coefficient EPC
    (0xE0 x 0xE2 for electricity, 0xE0 x 0xE1 for water) gains
    unit / device_class / state_class.

    With no coefficient link, fall back to the MRA number_*
    definition: if it declares unit and multiple they are authoritative
    fixed scaling (never invented). Observed: cumulative energy family at
    a HEMS gateway (number_0-999999.999kWh -> x0.001 kWh), gas at a
    water-heater gateway
    (number_0-999999.999m3 -> x0.001 m3), instantaneous power
    (int* W -> signed, device_class power). Definitions without a declared
    unit (or an unknown one) stay raw.
    """
    prop = mra.prop(eoj, epc) if hasattr(mra, "prop") else None
    data = getattr(prop, "data", None) or {}
    coef = data.get("coefficient")
    if isinstance(coef, list) and coef:
        try:
            spec.coefficient_from = int(str(coef[0]), 16)
        except ValueError:
            spec.coefficient_from = None
        unit = _ref_unit(data.get("$ref")) if spec.coefficient_from is not None else None
        if not unit:
            spec.coefficient_from = None
        else:
            _apply_unit_classes(unit, name, spec)
            spec.state_class = "total"
            return
    numeric = mra.numeric(prop) if (prop is not None and hasattr(mra, "numeric")) else None
    if numeric is None:
        return
    raw_unit, scale, signed = numeric
    unit = _REF_UNIT_MAP.get(raw_unit)
    if unit is None:
        return  # HA-known units only; anything else stays raw
    spec.unit = unit
    if scale is not None:
        spec.scale = scale
    spec.signed = signed
    if hasattr(mra, "number_table"):
        nt = mra.number_table(eoj, epc)
        if nt and nt["max"] >= nt["min"]:
            spec.num_min = nt["min"]
            spec.num_max = nt["max"]
    _apply_unit_classes(unit, name, spec)
    spec.state_class = _state_class_for(unit, name, spec)


_REF_UNIT_MAP = {
    "kWh": "kWh",
    "MWh": "MWh",
    "Wh": "Wh",
    "m3": "m³",
    "L": "L",
    "W": "W",
    "kW": "kW",
    "%": "%",
    "Celsius": "°C",
    "V": "V",
    "A": "A",
    "mA": "mA",
}


def _is_cumulative(unit: str, name: str, spec: EntitySpec) -> bool:
    if spec.coefficient_from is not None:
        return True
    if "積算" in name:
        return True
    if unit in ("kWh", "MWh", "m³"):
        return True
    return False


def _state_class_for(unit: str, name: str, spec: EntitySpec) -> str | None:
    if unit in ("kWh", "MWh", "Wh", "m³", "L"):
        return "total" if _is_cumulative(unit, name, spec) else "measurement"
    if unit in ("W", "kW", "%", "°C", "V", "A", "mA"):
        return "measurement"
    return None


def _apply_unit_classes(unit: str, name: str, spec: EntitySpec) -> None:
    """device_class from official MRA unit + EPC name (disambiguated for
    storage vs cumulative energy/volume, water/gas, and humidity)."""
    spec.unit = unit
    if unit in ("kWh", "MWh", "Wh"):
        spec.device_class = "energy" if _is_cumulative(unit, name, spec) else "energy_storage"
    elif unit == "m³":
        if "水" in name:
            spec.device_class = "water"
        elif "ガス" in name:
            spec.device_class = "gas"
    elif unit == "L":
        if _is_cumulative(unit, name, spec):
            if "水" in name:
                spec.device_class = "water"
        else:
            spec.device_class = "volume_storage"
    elif unit in ("W", "kW"):
        spec.device_class = "power"
    elif unit == "°C":
        spec.device_class = "temperature"
    elif unit == "%":
        if "湿度" in name:
            spec.device_class = "humidity"
    elif unit == "V":
        spec.device_class = "voltage"
    elif unit in ("A", "mA"):
        spec.device_class = "current"


def fmt_scaled(q: Decimal) -> str:
    """Decimal -> display string with the exact-trailing-zero rule: only a
    value that actually HAS a fractional part may have its zeros trimmed
    (an unconditional rstrip("0") would turn the integer 30 into "3")."""
    s = format(q, "f")
    if "." in s:
        s = s.rstrip("0").rstrip(".")
    return s or "0"


def scaled_sensor_value(
    mra: Mra | None,
    eoj: Eoj,
    spec: EntitySpec,
    edt: bytes,
    values: dict[int, bytes],
) -> str | None:
    """Measurement x coefficient (Decimal, no float drift). The factor comes
    from the coefficient EPC's current value looked up in its MRA enum
    (numericValue). Falls back to the spec-declared fixed scale / signed-ness.
    None = not resolvable -> caller keeps generic rendering."""
    if not edt:
        return None
    if spec.coefficient_from is not None and mra is not None:
        cbyte = values.get(spec.coefficient_from)
        if not cbyte:
            return None
        cprop = mra.prop(eoj, spec.coefficient_from)
        enum = (getattr(cprop, "data", None) or {}).get("enum") if cprop else None
        if not enum:
            return None
        cval = int.from_bytes(cbyte, "big")
        nv = None
        for ent in enum:
            try:
                if int(str(ent.get("edt")), 16) == cval:
                    nv = ent.get("numericValue")
                    break
            except (TypeError, ValueError):
                continue
        if nv is None:
            return None
        q = Decimal(int.from_bytes(edt, "big")) * Decimal(str(nv))
        return fmt_scaled(q)
    if spec.unit is None and spec.scale is None and not spec.signed:
        return None
    if len(edt) > 4:
        return None
    raw = int.from_bytes(edt, "big", signed=spec.signed)
    if spec.num_min is not None and spec.num_max is not None:
        if not spec.num_min <= raw <= spec.num_max:
            return None
    if spec.scale is None:
        return str(raw)
    q = Decimal(raw) * spec.scale
    return fmt_scaled(q)


def poll_tiers(mra: Mra | None, eoj: Eoj, supported: list[int]) -> tuple[list[int], list[int]]:
    """Split readable EPCs into (fast, slow) polling sets (§5.3 change-watch).

    The MRA ``access.inf`` flag says whether the class *guarantees* sending an
    INF notification when the value changes:
    - "required"   -> pushes on change; polling only needs a safety net (slow)
    - "optional"/"notApplicable" -> never guaranteed; Get is the *only* way to
      observe changes (e.g. 0xB3 air-con temperature set changed by the wall
      remote, 0xC0 air-pollution detect status, 0xE0 cumulative energy) -> fast
    - EPCs not in the MRA at all (vendor) -> slow, conservative on load.
    Static descriptor EPCs (versions/serials/IDs) never change and property
    maps never change -> never polled.
    """
    fast: list[int] = []
    slow: list[int] = []
    for epc in sorted(set(supported) - _NEVER_POLLED):
        prop = mra.prop(eoj, epc) if mra else None
        inf = (prop.access.get("inf") or "").lower() if prop else None
        if inf in ("optional", "notapplicable"):
            fast.append(epc)
        else:  # "required", unknown-to-MRA, or no MRA loaded
            slow.append(epc)
    return fast, slow


_NUM_UNIT_MAP = {"Celsius": "°C", "percent": "%"}


def _interactive_spec(
    mra: Mra,
    eoj: Eoj,
    epc: int,
    base_spec: EntitySpec,
    name: str,
) -> EntitySpec:
    """Turn a policy-allowed EPC into a select or number EntitySpec
    when MRA can fully describe its actionable option space. NEVER invents
    names: options are exactly the official MRA labels (+mechanical レベルN
    for level ranges), numbers exactly the number_* bounds. Anything not
    resolvable stays a sensor."""
    table = mra.enum_table(eoj, epc) if hasattr(mra, "enum_table") else None
    if table:
        # single-option enums join the list too (user request 2026-11-20
        # 11:5x "show option-only faces as a 1-entry list"): HA accepts a
        # one-option select, and one labeled row beats a blind hex box --
        # e.g. 0xD7/0xD9 積算リセット設定 (option: 0x00 "リセット"), the AC
        # 0xD0 ブザー (0x41 "ブザー音発生"). Transient action codes stay
        # unknown-state as before: the enum carries no idle-state label.
        labels = [lbl for _, lbl in table]
        if len(set(labels)) == len(labels) and all(len(b) == 1 for b, _ in table):
            spec = EntitySpec(kind="select", epc=epc, uid=base_spec.uid,
                              name=name, codes=dict(table))
            return spec
        # ambiguous/duplicate labels -> keep the safe read-only sensor rather
        # than shipping an option list the state payload cannot mirror
    num = mra.number_table(eoj, epc) if hasattr(mra, "number_table") else None
    if num and num["byte_len"] in (1, 2, 4) and num["max"] >= num["min"]:
        scale = Decimal(str(num["scale"]))
        spec = EntitySpec(kind="number", epc=epc, uid=base_spec.uid,
                          name=name, num_min=num["min"], num_max=num["max"],
                          num_scale=scale, num_signed=num["signed"],
                          num_len=num["byte_len"])
        unit = _NUM_UNIT_MAP.get(num["unit"] or "")
        if unit:
            spec.unit = unit
            if unit == "°C":
                spec.device_class = "temperature"
        return spec
    return base_spec


def entities_for_device(
    ip: str,
    eoj: Eoj,
    supported: list[int],
    write_policy: WritePolicy,
    mra: Mra | None,
    set_epcs: set[int] | None = None,
    values: dict[int, bytes] | None = None,
) -> list[EntitySpec]:
    """supported = readable EPCs the device definitively accepted (§16.4
    Get_SNA semantics already removed rejected ones upstream).

    set_epcs: the EPCs this device listed in its own Set(0x9E)/
    SetP(0x9F) property map, when it answered the map Get. Actionable
    entities additionally require the EPC to appear there -- the device's
    own map beats the class MRA. None (map-less node, e.g. a measured AC
    answered only the Inf map) falls back to the MRA accessRule alone.
    values: current EDT bytes, used to size the raw-write text
    entities (text vs sensor+raw_write flag); when an EPC is set-only and
    was never read, the width comes from the MRA schema's own ``size``.

    write_policy wildcard (user grant 2026-11-20, "everything whose Options
    include Set must be operable in HA"): a class entry containing "*"
    makes EVERY EPC in the device's own Set map writable -- switch/select/
    number when MRA can describe the option space, exact-hex text when it
    is a multi-byte struct/time/date/raw shape (width pinned from the read
    value or the MRA size), sensor+raw_write beyond 49 B. Set-map-only
    EPCs that were never readable still get an entity when the kind is
    derivable from MRA alone (options/state without a value); vendor EPCs
    with unknown width stay a read-only placeholder -- writing blind hex
    without a pinned width is not offered, ever."""
    star = write_policy.has_wildcard(eoj.group, eoj.klass)
    out: list[EntitySpec] = []
    for epc in sorted((set(supported) | (set_epcs or set())) - _MAP_EPCS):
        readable = epc in supported
        name = (mra.prop_name(eoj, epc) if mra else None) or f"EPC 0x{epc:02x}"
        spec = EntitySpec(kind="sensor", epc=epc, uid=entity_uid(ip, eoj, epc), name=name)
        if mra is not None and readable:
            _curate_numeric(mra, eoj, epc, name, spec)
        if star:
            # device-map authority: map present -> membership decides;
            # map-less row -> the MRA accessRule is the only authority
            writable = (epc in set_epcs) if set_epcs is not None else bool(
                mra is not None and hasattr(mra, "settable")
                and mra.settable(eoj, epc))
        else:
            writable = (write_policy.allowed(eoj.group, eoj.klass, epc)
                        and (set_epcs is None or epc in set_epcs))
        if writable and mra is not None:
            # authority ladder for the option-space kinds (2026-11-20):
            # the device's own Set map LISTING an EPC supersedes the class
            # MRA accessRule ("the device's own map beats the class MRA" --
            # some devices list an EPC in their Set map although the class
            # accessRule is silent); the accessRule stays the authority
            # only for map-less rows.
            if (set_epcs is not None and epc in set_epcs) or (
                    set_epcs is None and (not hasattr(mra, "settable")
                                          or mra.settable(eoj, epc))):
                on = mra.encode_label(eoj, epc, "ON")
                off = mra.encode_label(eoj, epc, "OFF")
                if on and off and len(on) == 1 and len(off) == 1:
                    spec = EntitySpec(kind="switch", epc=epc, uid=spec.uid, name=name,
                                      on_code=on, off_code=off)
                else:
                    spec = _interactive_spec(mra, eoj, epc, spec, name)
        if (writable and spec.kind == "sensor"
                and ((set_epcs is not None and epc in set_epcs)
                     or (set_epcs is None and mra is not None
                         and mra.prop(eoj, epc) is not None))):
            # exact-hex text/raw gate (vendor EPCs, MRA "object" types, and
            # any other settable prop the option-space ladder could not
            # classify): mapped rows use the DEVICE's own
            # Set map as the sole authority (MRA knows nothing vendor; no
            # map never unlocks VENDOR EPCs). Map-less rows may still get
            # text for MRA-DEFINED settable props -- the width then comes
            # from the official schema size alone (never guessed), e.g.
            # a measured AC's 0x92/0x96 (time_2_255, set optional). Width from
            # the observed EDT length wins over the schema size.
            vlen = len((values or {}).get(epc) or b"")
            width = vlen or None
            if mra is not None and mra.prop(eoj, epc) is not None:
                shape = mra.data_shape(eoj, epc) if hasattr(mra, "data_shape") else None
                if shape is not None and width is None:
                    width = shape[1]
            if width is not None and 1 <= width <= 49:
                spec = EntitySpec(kind="text", epc=epc, uid=spec.uid,
                                  name=name, hex_len=width)
            elif width is not None and width > 49:
                spec.raw_write = True
            # width unknown (vendor set-only, never read) -> stay a plain
            # placeholder sensor: shown in HA, but no blind write offered
        out.append(spec)
    return out


def vendor_field_specs(
    ip: str,
    eoj: Eoj,
    fields: list[dict],
    supported: set[int],
) -> list[EntitySpec]:
    """Operator-declared decomposition of a vendor EPC's raw block into
    read-only sub-field sensors (docs/architecture.md §7.3).

    The operator declares byte ranges + a label in config; the bridge only
    slices bytes -- it never infers units or meaning (no-fabrication rule).
    A field is built ONLY when its parent EPC is definitively readable
    (in ``supported``); a field on an unreadable EPC could never carry a
    value, so it stays absent rather than a dead entity. The uid and the
    state topic suffix (``f<off>_<len>``) keep the sub-field distinct from
    the parent raw entity that already shares the EPC."""
    out: list[EntitySpec] = []
    for f in fields:
        epc = f["epc"]
        if epc not in supported:
            continue
        off, ln, kind = f["offset"], f["length"], f["kind"]
        suffix = f"f{off:02d}_{ln:02d}"
        spec = EntitySpec(
            kind="sensor", epc=epc,
            uid=entity_uid(ip, eoj, epc) + f"_{suffix}",
            name=f["name"], derive=(epc, off, ln, kind),
            state_suffix=suffix)
        if f.get("unit"):
            spec.unit = f["unit"]
        out.append(spec)
    return out
