"""HAOS add-on support -- options.json -> runtime config.toml.

The Supervisor stores the operator's add-on options as JSON at
/data/options.json. This module renders the bridge's TOML from them:

  config_toml   the full site config (same file the standalone bridge
                runs with; see config/config.toml). It is the single
                source of truth -- no lossy option-by-option mapping.

Then two installation-level values are FORCED for the add-on layout,
overriding whatever the site config said:

  storage.db_path   /data/registry.sqlite3  (Supervisor private data dir,
                persistent across add-on updates and covered by backups)
  mqtt.host / port  if the site config leaves them empty/missing, the
                Supervisor service alias for the MQTT broker add-on is
                used ("core-mosquitto":1883). The manifest declares
                services: [mqtt:need], so the broker is up before us.

Comments from the source TOML are NOT preserved (the option is the
source of truth; keep the commented file in your own repo and paste it
here -- see docs/haos-addon.md).
"""
from __future__ import annotations

import json
import tomllib
from typing import Any

DB_PATH = "/data/registry.sqlite3"
ADDON_MRA_DIR = "/data/mra"
MQTT_SERVICE_HOST = "core-mosquitto"
MQTT_SERVICE_PORT = 1883

# shipped as the add-on option default: minimum honest config --
# read-only (deny), service-discovered broker, no devices pinned.
DEFAULT_CONFIG_TOML = """\
# ECHONET Lite Bridge site config (this box's appliances).
# Paste the commented standalone config.toml here if you have one;
# storage.db_path and (if empty) mqtt.host are replaced at startup.
[mqtt]
base_topic = "elgawa"
discovery_prefix = "homeassistant"

[write_policy]
default = "deny"
"""


class ConfigInputError(ValueError):
    """the operator's config_toml option did not parse."""


def _emit_value(v: Any) -> str:
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, str):
        return json.dumps(v, ensure_ascii=False)
    if isinstance(v, (int, float)):
        return repr(v)
    if isinstance(v, dict):
        inner = ", ".join(f"{_key(k)} = {_emit_value(val)}" for k, val in v.items())
        return "{" + inner + "}"
    if isinstance(v, list):
        return "[" + ", ".join(_emit_value(x) for x in v) + "]"
    raise TypeError(f"unsupported TOML value type: {type(v)!r}")


def _is_array_of_tables(v: Any) -> bool:
    return isinstance(v, list) and bool(v) and all(isinstance(x, dict) for x in v)


def _emit(data: dict, prefix: list[str], out: list[str]) -> None:
    sub: list[tuple[str, dict]] = []
    aot: list[tuple[str, list[dict]]] = []
    for k, v in data.items():
        if isinstance(v, dict):
            if v:
                sub.append((k, v))
                continue
            out.append(f"{_key(k)} = {{}}")  # empty inline table
            continue
        if _is_array_of_tables(v):
            aot.append((k, v))
            continue
        out.append(f"{_key(k)} = {_emit_value(v)}")
    for k, v in sub:
        header = ".".join(prefix + [_key(k)])
        out.append("")
        out.append(f"[{header}]")
        _emit(v, prefix + [_key(k)], out)
    for k, items in aot:
        header = ".".join(prefix + [_key(k)])
        for item in items:
            out.append("")
            out.append(f"[[{header}]]")
            _emit(item, prefix + [_key(k)], out)


def _key(k: str) -> str:
    if k and (k[0].isalpha() or k[0] == "_") and \
            all(c.isalnum() or c in "_-" for c in k):
        return k
    return json.dumps(k, ensure_ascii=False)


def emit_toml(data: dict) -> str:
    out: list[str] = []
    _emit(data, [], out)
    return "\n".join(out) + "\n"


def render_config(options: dict) -> str:
    """options.json content -> runtime config.toml text.

    Raises ConfigInputError for a syntactically invalid config_toml and
    TypeError for value shapes TOML cannot represent."""
    raw = options.get("config_toml") or DEFAULT_CONFIG_TOML
    try:
        data = tomllib.loads(raw)
    except tomllib.TOMLDecodeError as exc:
        raise ConfigInputError(f"config_toml option: {exc}") from exc
    data.setdefault("mqtt", {})
    if not str(data["mqtt"].get("host", "")).strip():
        data["mqtt"]["host"] = MQTT_SERVICE_HOST
    data["mqtt"].setdefault("port", MQTT_SERVICE_PORT)
    data.setdefault("storage", {})
    data["storage"]["db_path"] = DB_PATH
    data.setdefault("logging", {}).setdefault("level", "INFO")
    # MRA reference dataset: per repo policy the © third-party dataset is
    # NOT committed or bundled in the container image. At startup the bridge
    # fetches it into persistent /data/mra when absent, and checks for newer
    # releases when auto_update is enabled.
    m = data.setdefault("mra", {})
    m.setdefault("download_dir", ADDON_MRA_DIR)
    m.setdefault("search_dirs", [f"{ADDON_MRA_DIR}/unpacked"])
    m.setdefault("auto_update", True)
    # The elgawa console is the add-on's own face (host_network means
    # the browser reaches http://<ha-host>:8080 directly). Site [web] values
    # always win -- setdefault only.
    w = data.setdefault("web", {})
    w.setdefault("enabled", True)
    w.setdefault("host", "0.0.0.0")
    w.setdefault("port", 8080)
    text = emit_toml(data)
    tomllib.loads(text)  # self-check: what we emit must parse
    return text


async def cmd_addon_config(args) -> int:  # mirrors the other cmd_* entry points
    config_in = getattr(args, "config_in", "") or ""
    if config_in:
        try:
            with open(config_in, encoding="utf-8") as fh:
                options = {"config_toml": fh.read()}
        except FileNotFoundError:
            print(f"addon-config: config file not found: {config_in}", flush=True)
            return 2
    else:
        try:
            with open(args.options, encoding="utf-8") as fh:
                options = json.load(fh)
        except FileNotFoundError:
            options = {}
    try:
        text = render_config(options)
    except (ConfigInputError, TypeError) as exc:
        print(f"addon-config: {exc}", flush=True)
        return 2
    if args.out:
        with open(args.out, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(text)
        print(f"addon-config: wrote {args.out} "
              f"(db={DB_PATH}, mqtt service default "
              f"{MQTT_SERVICE_HOST} unless host set in config_toml)")
    else:
        print(text, end="")
    return 0
