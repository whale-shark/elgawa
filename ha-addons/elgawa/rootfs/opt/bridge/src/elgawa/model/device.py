"""Device/node model for discovery and interview reports."""
from __future__ import annotations

from dataclasses import dataclass, field

from ..core.message import Eoj
from ..spec.edt import edt_describe
from ..spec.mra import load as load_mra
from ..spec.names import class_group_name, class_name, epc_name


@dataclass
class DeviceInfo:
    eoj: Eoj
    #: ordered EPC lists keyed by map kind ("inf", "set", "get")
    maps: dict[str, list[int]] = field(default_factory=dict)
    #: decoded current values (raw bytes) for getting-map EPCs
    values: dict[int, bytes] = field(default_factory=dict)
    #: EPC -> error note for EPCs we could not read
    errors: dict[int, str] = field(default_factory=dict)
    #: set when values were probed from the MRA spec (map-less node)
    probe_note: str | None = None
    #: map quality notes (truncated EDT, invalid content) per spec check
    map_note: str | None = None
    #: transport that the node actually answered on ("unicast"/"multicast")
    transport: str | None = None

    def to_json(self) -> dict:
        mra = load_mra()
        cls_ja = (mra.class_name(self.eoj) if mra else None) or class_name(
            self.eoj.group, self.eoj.klass
        )
        values = {}
        for epc, val in sorted(self.values.items()):
            name = (mra.prop_name(self.eoj, epc) if mra else None) or epc_name(epc)
            label = mra.describe(self.eoj, epc, val) if mra else None
            values[f"0x{epc:02x}"] = {
                "name": name,
                **({"label": label} if label else {}),
                **edt_describe(epc, val),
            }
        return {
            "eoj": f"0x{self.eoj.hex().upper()}",
            "class_group": f"0x{self.eoj.group:02x}",
            "class_group_name": class_group_name(self.eoj.group),
            "class": f"0x{self.eoj.klass:02x}",
            "class_name": cls_ja,
            "instance": f"0x{self.eoj.instance:02x}",
            "probe_note": self.probe_note,
            "map_note": self.map_note,
            "transport": self.transport,
            "maps": {
                k: [f"0x{e:02x}" for e in v] for k, v in self.maps.items()
            },
            "values": values,
            "errors": {
                f"0x{epc:02x}": note for epc, note in sorted(self.errors.items())
            },
        }


@dataclass
class NodeReport:
    ip: str
    port: int
    eojs: list[Eoj] = field(default_factory=list)
    devices: list[DeviceInfo] = field(default_factory=list)

    def to_json(self) -> dict:
        return {
            "ip": self.ip,
            "port": self.port,
            "eojs": [f"0x{e.hex().upper()}" for e in self.eojs],
            "devices": [d.to_json() for d in self.devices],
        }
