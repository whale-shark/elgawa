"""Loader for the official ECHONET Machine Readable Appendix (MRA).

MRA is the machine-readable JSON of the "APPENDIX ECHONET 機器オブジェクト
詳細規定" published by the ECHONET Consortium (reference data;
(c) Kanagawa Institute of Technology, ECHONET Consortium).
Download page: https://echonet.jp/spec_mra_rr3/
Fetch + unpack into the workspace with: tools/fetch_mra.py
(the dataset itself is NOT committed to this repo).

Runtime is offline-first: MRA is consulted only when the unpacked dataset
is present (default: <repo>/data/mra/unpacked/MRA_v1.4.0, override with
env ELGAWA_MRA_DIR). The *device's own* property maps remain the
authoritative source for which EPCs a device supports; MRA supplies
official names, enum semantics and probe candidates.
"""
from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from pathlib import Path

from ..core.message import Eoj

_REPO_ROOT = Path(__file__).resolve().parents[3]
DEFAULT_DIR = _REPO_ROOT / "data" / "mra" / "unpacked" / "MRA_v1.4.0"

# property-map / node-list EPCs handled elsewhere; never probe/describe here
_SKIP_PROBE_EPCS = {0x9D, 0x9E, 0x9F}

# release ordering (A..latest): later letters win
_ORDER = {chr(c): i for i, c in enumerate(range(ord('A'), ord('Z') + 1))}


@dataclass
class MraProp:
    epc: int
    name_ja: str
    name_en: str
    short: str
    access: dict[str, str]
    data: dict
    release_from: str
    release_to: str


@dataclass
class MraClass:
    code: str  # '0x0130'
    name_ja: str
    name_en: str
    short: str
    props: list[MraProp] = field(default_factory=list)

    def entries(self, epc: int) -> list[MraProp]:
        return [p for p in self.props if p.epc == epc]

    def current(self, epc: int) -> MraProp | None:
        cands = self.entries(epc)
        if not cands:
            return None
        return max(
            cands,
            key=lambda p: (p.release_to == "latest", _ORDER.get(p.release_from, 99)),
        )

    def epc_set(self) -> set[int]:
        return {p.epc for p in self.props}


def _prop(raw: dict) -> MraProp:
    vr = raw.get("validRelease", {})
    acc = raw.get("accessRule", {})
    return MraProp(
        epc=int(raw["epc"], 16),
        name_ja=(raw.get("propertyName") or {}).get("ja", ""),
        name_en=(raw.get("propertyName") or {}).get("en", ""),
        short=raw.get("shortName", ""),
        access={k: v for k, v in acc.items()},
        data=raw.get("data") or {},
        release_from=vr.get("from", "A"),
        release_to=vr.get("to", "latest"),
    )


class Mra:
    def __init__(self, root: Path) -> None:
        self.root = root
        # release name from the dataset directory ("MRA_v1.4.0" -> "1.4.0");
        # the update-status entity reports this, never a guess
        v = release_ver(root.name)
        self.release = ".".join(map(str, v)) if v else "unknown"
        defs_path = root / "definitions" / "definitions.json"
        with open(defs_path, encoding="utf-8") as f:
            raw = json.load(f)
        self.definitions: dict[str, dict] = raw.get("definitions", {})
        self.super_class = self._load_class(root / "superClass" / "0x0000.json")
        self.node_profile = self._load_class(root / "nodeProfile" / "0x0EF0.json")
        self._files: dict[str, Path] = {}
        for f in (root / "devices").glob("*.json"):
            self._files[f.stem.lower()] = f
        self._classes: dict[str, MraClass] = {}
        meta = root / "metaData.json"
        if meta.exists():
            with open(meta, encoding="utf-8") as f:
                self.meta = json.load(f).get("metaData", {})
        else:
            self.meta = {}

    def _load_class(self, path: Path) -> MraClass:
        with open(path, encoding="utf-8") as f:
            d = json.load(f)
        return MraClass(
            code=d["eoj"].lower(),
            name_ja=(d.get("className") or {}).get("ja", ""),
            name_en=(d.get("className") or {}).get("en", ""),
            short=d.get("shortName", ""),
            props=[_prop(p) for p in d.get("elProperties", [])],
        )

    def device(self, eoj: Eoj) -> MraClass | None:
        code = f"0x{eoj.group:02x}{eoj.klass:02x}"
        if code in self._classes:
            return self._classes[code]
        path = self._files.get(code)
        if path is None:
            return None
        self._classes[code] = cls = self._load_class(path)
        return cls

    # -- lookups -----------------------------------------------------------
    def prop(self, eoj: Eoj, epc: int) -> MraProp | None:
        cls = self.device(eoj)
        p = cls.current(epc) if cls else None
        if p is None and self.super_class:
            p = self.super_class.current(epc)
        return p

    def prop_name(self, eoj: Eoj, epc: int) -> str | None:
        p = self.prop(eoj, epc)
        return (p.name_ja or p.name_en) if p else None

    def class_name(self, eoj: Eoj) -> str | None:
        cls = self.device(eoj)
        return (cls.name_ja or cls.name_en) if cls else None

    def _resolve(self, schema: dict, depth: int = 0):
        if depth > 6:
            return
        if "$ref" in schema:
            name = schema["$ref"].rsplit("/", 1)[-1]
            schema = self.definitions.get(name, {})
        yield schema
        for sub in schema.get("oneOf", []) or []:
            yield from self._resolve(sub, depth + 1)

    def describe(self, eoj: Eoj, epc: int, edt: bytes | None) -> str | None:
        """Return the official enum label (ja) matching a 1-byte EDT, else None."""
        if not edt or len(edt) != 1:
            return None
        p = self.prop(eoj, epc)
        if p is None:
            return None
        want = f"0x{edt[0]:02x}"
        for schema in self._resolve(p.data):
            for item in schema.get("enum", []) or []:
                if item.get("edt", "").lower() == want:
                    desc = (item.get("descriptions") or {}).get("ja") or \
                        (item.get("descriptions") or {}).get("en") or item.get("name", "")
                    return desc
        return None

    def encode_label(self, eoj: Eoj, epc: int, label: str) -> bytes | None:
        """Reverse of describe(): label (ja/en/name) -> EDT bytes, or None."""
        p = self.prop(eoj, epc)
        if p is None:
            return None
        want = label.strip().lower()
        for schema in self._resolve(p.data):
            for item in schema.get("enum", []) or []:
                d = item.get("descriptions") or {}
                cands = (str(d.get("ja", "")), str(d.get("en", "")), str(item.get("name", "")))
                if want in (c.lower() for c in cands):
                    edt = item.get("edt", "")
                    if edt:
                        return bytes.fromhex(edt.lower().removeprefix("0x"))
        return None

    # -- settable-entity support (select/number discovery) -----------------
    def settable(self, eoj: Eoj, epc: int) -> bool:
        """MRA accessRule says the class may accept SetC for this EPC."""
        p = self.prop(eoj, epc)
        return bool(p and p.access.get("set") in ("required", "optional",
                                                  "required_c"))

    def enum_table(self, eoj: Eoj, epc: int) -> list[tuple[bytes, str]] | None:
        """All actionable 1-byte representations of the MRA data schema:
        labeled enum entries (readOnly entries such as the 0xFD "undefined"
        state and the name-based 'other'/'undefined' codes are EXCLUDED --
        they are read-states, not settable options) plus level_* ranges
        (MRA gives base+count without naming the steps: we label them
        レベルN, a mechanical reading of the base -- inventing vendor level
        words (静/弱/強...) is forbidden, MRA does not carry them).
        None = nothing actionable (pure number schema / unknown EPC)."""
        p = self.prop(eoj, epc)
        if p is None:
            return None
        out: list[tuple[bytes, str]] = []
        seen: set[bytes] = set()
        for schema in self._resolve(p.data):
            for ent in schema.get("enum") or []:
                if ent.get("readOnly"):
                    continue
                if str(ent.get("name") or "").lower() in ("other", "undefined"):
                    continue
                raw = str(ent.get("edt") or "")
                try:
                    code = bytes.fromhex(raw.lower().removeprefix("0x"))
                except ValueError:
                    continue
                if len(code) != 1 or code in seen:
                    continue
                desc = ent.get("descriptions") or {}
                label = desc.get("ja") or desc.get("en") or ent.get("name") or ""
                if not label.strip():
                    continue
                seen.add(code)
                out.append((code, label.strip()))
            if schema.get("type") == "level":
                try:
                    base = int(str(schema.get("base")), 16)
                    count = int(schema.get("maximum"))
                except (TypeError, ValueError):
                    continue
                if not 1 <= count <= 16:
                    continue
                for i in range(count):
                    code = bytes([(base + i) & 0xFF])
                    if code in seen:
                        continue
                    seen.add(code)
                    out.append((code, f"レベル{i + 1}"))
        return out or None

    def number_table(self, eoj: Eoj, epc: int) -> dict | None:
        """MRA number_* definition for an EPC -> actionable SET bounds.
        Returns {"min","max","unit","scale","signed","byte_len"} with min/max
        in the RAW EDT integer space, or None when no number branch defines
        both bounds (a state_Undefined_FD sibling is ignored)."""
        p = self.prop(eoj, epc)
        if p is None:
            return None
        for schema in self._resolve(p.data):
            if schema.get("type") != "number":
                continue
            mn, mx = schema.get("minimum"), schema.get("maximum")
            if not isinstance(mn, int) or not isinstance(mx, int):
                continue
            fmt = str(schema.get("format") or "")
            signed = fmt.startswith("int") or mn < 0
            byte_len = 1
            if fmt in ("uint16", "int16"):
                byte_len = 2
            elif fmt in ("uint32", "int32"):
                byte_len = 4
            scale = schema.get("multiple")
            return {"min": mn, "max": mx,
                    "unit": schema.get("unit") if isinstance(
                        schema.get("unit"), str) else None,
                    "scale": scale if scale is not None else 1,
                    "signed": signed, "byte_len": byte_len}
        return None

    def data_shape(self, eoj: Eoj, epc: int) -> tuple[str, int | None] | None:
        """First resolved data schema of an EPC -> (type, size-in-bytes).
        Types seen in MRA v1.4.0: number/state/level/raw/time/date-time/
        object. Used to pin exact-hex text widths for set-only props that
        have never been read (size comes from the spec itself)."""
        p = self.prop(eoj, epc)
        if p is None:
            return None
        for schema in self._resolve(p.data):
            t = schema.get("type")
            if isinstance(t, str):
                raw = schema.get("size")
                try:
                    size: int | None = int(raw)
                except (TypeError, ValueError):
                    size = None
                return t, size
        return None

    def probe_candidates(self, eoj: Eoj, limit: int = 64) -> list[int]:
        """EPCs the class *may* support (get != notApplicable), spec-based.

        Used when the device did not answer property maps (map-less nodes) and
        for the opt-in map top-up probe (observed gateways under-report their
        Get map); the per-device result is persisted, so this is a one-time
        cost.
        """
        epcls: set[int] = set()
        for cls in (self.device(eoj), self.super_class):
            if cls is None:
                continue
            for epc in cls.epc_set():
                if epc in _SKIP_PROBE_EPCS:
                    continue
                p = cls.current(epc)
                if p and p.access.get("get") in ("required", "optional", "required_c"):
                    epcls.add(epc)
        return sorted(epcls)[:limit]

    def numeric(self, prop: MraProp) -> tuple[str, "Decimal | None", bool] | None:
        """Resolve a ``number_*`` schema (direct ``$ref`` or ``oneOf`` branch)
        to ``(unit, multiple, signed)``.

        The official MRA definition itself is the authority (its unit /
        multiple / format fields), used for fixed-scale / unit curation when
        the property carries no coefficient EPC link (e.g. cumulative energy
        ``number_0-999999.999kWh``, remaining hot water ``number_0-65533L``,
        or ``oneOf`` temperature sensors pairing ``number_-127-125Celsius``
        with ``state_UnmeasurableA_7E``).
        """
        for body in self._resolve(prop.data or {}):
            if body.get("type") != "number":
                continue
            unit = body.get("unit")
            if not isinstance(unit, str) or not unit:
                continue
            scale: Decimal | None = None
            mult = body.get("multiple")
            if mult is not None:
                try:
                    scale = Decimal(str(mult))
                except InvalidOperation:
                    scale = None
            fmt = str(body.get("format", ""))
            mn = body.get("minimum")
            signed = fmt.startswith("int") or (isinstance(mn, int) and mn < 0)
            return unit, scale, signed
        return None


_instance: Mra | None | bool = False  # False = not yet tried


def release_ver(name: str) -> tuple[int, ...] | None:
    """'MRA_v1.4.0' -> (1,4,0); anything unparsable -> None."""
    import re
    m = re.fullmatch(r"(?i)MRA_v(\d+(?:\.\d+)+)", name.strip())
    return tuple(int(x) for x in m.group(1).split(".")) if m else None


def _select(search_dirs: tuple) -> Mra | None:
    env = os.environ.get("ELGAWA_MRA_DIR")
    if env:
        root = Path(env)  # operator override: exactly this dir, as before
        return Mra(root) if (root / "devices").is_dir() else None
    # no override: choose the HIGHEST MRA_v<ver> dataset among the repo
    # data dir and any extra [mra] search_dirs. This is what makes a
    # downloaded update "apply at the next start" (spec.mra_update).
    best: tuple[tuple[int, ...], Path] | None = None
    for parent in (DEFAULT_DIR.parent, *(Path(p) for p in search_dirs)):
        if not parent.is_dir():
            continue
        for cand in parent.iterdir():
            key = release_ver(cand.name)
            if key is None or not (cand / "devices").is_dir():
                continue
            if best is None or key > best[0]:
                best = (key, cand)
    return Mra(best[1]) if best else None


def reset_cache() -> None:
    """Clear the lazy singleton so a newly downloaded dataset can be loaded."""
    global _instance
    _instance = False


def load(search_dirs: tuple = ()) -> Mra | None:
    """Lazy singleton: load the newest MRA dataset present, else None
    (offline-first: absent data or unreadable dataset never raises)."""
    global _instance
    if _instance is False:
        _instance = _select(tuple(search_dirs or ()))
    return _instance
