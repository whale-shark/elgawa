"""HTTP server + JSON API for the elgawa web console (stdlib only).

Routes (all JSON unless stated; errors as {"error": ...}):
  GET  /                console page (index.html next to this file)
  GET  /api/summary     bridge status: counts, mqtt, MRA state, guards
  GET  /api/devices     adopted device rows
  GET  /api/device      one row + full EPC table (names, values, writables)
  GET  /api/audit       recent SetC audit entries (registry)
  GET  /api/log         log ring (limit, after)
  GET  /api/events      SSE stream: backlog + live log records
  GET  /api/mra         MRA update state (same JSON the HA entity shows)
  POST /api/scan        manual rescan (guards may skip -- see log)
  POST /api/refresh     refresh one {key} or all
  POST /api/set         {key, epc, value} -> _handle_set(source="web")
  POST /api/mra/check   re-check/download the MRA dataset

The physical-impact safety rules are unchanged here: SET frames are
ONLY sent when a human pressed the button in this page (audit source=web);
scan/refresh ride the existing freshness guards (60 s fresh skip etc.).
"""
from __future__ import annotations

import asyncio
import json
import logging
import queue
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from ..mapping.entities import render_value
from .. import __version__
from .logsink import RingSink

LOG = logging.getLogger("elgawa.web")
_INDEX = (Path(__file__).with_name("index.html")).read_bytes()
_SET_KINDS = ("switch", "select", "number", "text")


def _hex(b: bytes | None) -> str | None:
    return None if b is None else "0x" + b.hex()


class WebServer:
    def __init__(self, app, cfg, sink: RingSink, httpd: ThreadingHTTPServer,
                 thread: threading.Thread, stop: threading.Event) -> None:
        self.app = app
        self.cfg = cfg
        self.sink = sink
        self.httpd = httpd
        self.thread = thread
        self.stop = stop

    @property
    def port(self) -> int:
        return int(self.httpd.server_address[1])

    def shutdown(self) -> None:
        self.stop.set()
        self.httpd.shutdown()
        self.thread.join(timeout=5)
        logging.getLogger().removeHandler(self.sink)
        LOG.info("web console stopped")


def start_web(app, cfg) -> WebServer:  # noqa: C901 (wiring only)
    sink = RingSink(cfg.web.ring)
    level = getattr(logging, cfg.logging.level.upper(), logging.INFO)
    sink.setLevel(level)
    logging.getLogger().addHandler(sink)
    stop = threading.Event()

    httpd = _Server((cfg.web.host, cfg.web.port), _make_handler(app, sink, stop))
    httpd.daemon_threads = True
    thread = threading.Thread(target=httpd.serve_forever,
                             name="elgawa-web", daemon=True)
    thread.start()
    LOG.info("web console listening on http://%s:%d",
             cfg.web.host, httpd.server_address[1])
    return WebServer(app, cfg, sink, httpd, thread, stop)


class _Server(ThreadingHTTPServer):
    allow_reuse_address = True

    def handle_error(self, request, client_address):  # noqa: D401
        # The UI polls every 2 s and SSE reconnects — aborted/closed sockets
        # are ROUTINE here. socketserver's default prints a full traceback per
        # one, which buries the bridge's own log lines (we lost an inf
        # observation to exactly this on 2026-11-25). Debug-level only; real
        # handler errors already return {"error":...} responses.
        exc = sys.exc_info()[1]
        if isinstance(exc, (ConnectionAbortedError, ConnectionResetError,
                            BrokenPipeError, TimeoutError)):
            LOG.debug("web client %s went away: %s", client_address, exc)
        else:
            LOG.exception("web handler error for %s", client_address)


def _make_handler(app, sink: RingSink, stop: threading.Event) -> type:
    class H(_Handler):
        pass
    H.app = app
    H.sink = sink
    H.stop_evt = stop
    return H


class _Handler(BaseHTTPRequestHandler):
    # bound by _make_handler
    app = None
    sink: RingSink
    stop_evt: threading.Event

    # ------------------------------------------------------------- helpers
    def log_message(self, fmt, *args):  # keep the log tab free of access noise
        LOG.debug("http %s", fmt % args)

    def _json(self, obj, code: int = 200) -> None:
        data = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def _err(self, code: int, msg: str) -> None:
        self._json({"error": msg}, code)

    def _body(self) -> dict:
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            n = 0
        if not n:
            return {}
        try:
            data = json.loads(self.rfile.read(n).decode("utf-8"))
            return data if isinstance(data, dict) else {}
        except (ValueError, UnicodeDecodeError):
            return {}

    def _run(self, coro, timeout: float = 150.0):
        """Bridge back onto the bridge loop; honest 503 when not running."""
        loop = getattr(self.app, "_loop", None)
        if loop is None or not loop.is_running():
            raise _NotRunning()
        fut = asyncio.run_coroutine_threadsafe(coro, loop)
        return fut.result(timeout=timeout)

    # -------------------------------------------------------------- routes
    def do_GET(self) -> None:
        u = urlparse(self.path)
        q = parse_qs(u.query)
        try:
            if u.path == "/":
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(_INDEX)))
                self.end_headers()
                self.wfile.write(_INDEX)
            elif u.path == "/api/summary":
                self._json(self._summary())
            elif u.path == "/api/devices":
                self._json({"devices": [self._row(d)
                                        for d in sorted(self.app.devices.values(),
                                                       key=lambda d: d["ip"])]})
            elif u.path == "/api/device":
                d = self._lookup(q)
                if d is None:
                    return self._err(404, "unknown device key")
                self._json(self._detail(d))
            elif u.path == "/api/audit":
                limit = min(int((q.get("limit") or ["50"])[0]), 500)
                rows = self.app.registry.recent_audit(limit=limit)
                self._json({"audit": list(reversed(rows))})
            elif u.path == "/api/log":
                after = int((q.get("after") or ["0"])[0])
                limit = min(int((q.get("limit") or ["300"])[0]), 1000)
                self._json({"entries": self.sink.since(after, limit)})
            elif u.path == "/api/mra":
                self._json(json.loads(self.app._mra_state_json()))
            elif u.path == "/api/events":
                self._sse()
            else:
                self._err(404, "no such endpoint")
        except _NotRunning:
            self._err(503, "bridge loop not running yet")
        except BrokenPipeError:
            pass
        except Exception as exc:  # console must never kill the bridge
            LOG.exception("web GET %s failed", u.path)
            try:
                self._err(500, f"internal: {exc}")
            except (BrokenPipeError, OSError):
                pass

    def do_POST(self) -> None:
        u = urlparse(self.path)
        body = self._body()
        try:
            if u.path == "/api/scan":
                self._run(self.app._cmd_rescan())
                self._json({"requested": True,
                            "note": "freshness guards may skip; see log"})
            elif u.path == "/api/refresh":
                key = (body.get("key") or "").strip()
                if key:
                    d = self._by_key(key)
                    if d is None:
                        return self._err(404, "unknown device key")
                    self._run(self.app._cmd_refresh(d["ip"], d["eoj"].hex()))
                else:
                    self._run(self.app._cmd_refresh_all())
                self._json({"requested": True,
                            "note": "60s freshness guard may skip; see log"})
            elif u.path == "/api/set":
                self._set(body)
            elif u.path == "/api/mra/check":
                if self.app.mra_check_in_progress:
                    return self._err(409, "check already in progress")
                self._run_detached(self.app._mra_check("web"))
                self._json({"requested": True,
                            "note": "result appears in the MRA state"})
            else:
                self._err(404, "no such endpoint")
        except _NotRunning:
            self._err(503, "bridge loop not running yet")
        except Exception as exc:
            LOG.exception("web POST %s failed", u.path)
            try:
                self._err(500, f"internal: {exc}")
            except (BrokenPipeError, OSError):
                pass

    def _run_detached(self, coro) -> None:
        loop = getattr(self.app, "_loop", None)
        if loop is None or not loop.is_running():
            raise _NotRunning()
        asyncio.run_coroutine_threadsafe(coro, loop)

    # ------------------------------------------------------------- builders
    def _by_key(self, key: str):
        if "|" not in key:
            return None
        ip, eoj_hex = key.split("|", 1)
        return self.app.devices.get(f"{ip}|{eoj_hex}")

    def _lookup(self, q) -> dict | None:
        key = (q.get("key") or [""])[0]
        return self._by_key(key)

    def _summary(self) -> dict:
        app = self.app
        devs = list(app.devices.values())
        online = sum(1 for d in devs if d.get("online"))
        try:
            mra_state = json.loads(app._mra_state_json())
        except Exception:
            mra_state = {}
        now = time.time()
        return {
            "name": "elgawa",
            "version": __version__,
            "role": "ECHONET Lite 2 bridge web console",
            "base_topic": app.base,
            "devices_total": len(devs),
            "devices_online": online,
            "mqtt_connected": bool(app.mqtt.connected),
            "mqtt_host": f"{app.cfg.mqtt.host}:{app.cfg.mqtt.port}",
            "write_policy_default": app.cfg.write_policy.default,
            "mra": mra_state,
            "guards": {
                "rescan_seconds_left": max(
                    0.0, app.MANUAL_ALL_MIN_S - (now - app._last_rescan)),
                "refresh_all_seconds_left": max(
                    0.0, app.MANUAL_ALL_MIN_S - (now - app._last_refresh_all)),
                "refresh_busy": app._refresh_busy or app._scan_busy,
            },
            "server_time": now,
        }

    def _row(self, d: dict) -> dict:
        app = self.app
        ov = app._quirks(d["ip"], d["eoj"].hex())
        meta = app._device_meta(d["ip"], d["eoj"])
        return {
            "key": f"{d['ip']}|{d['eoj'].hex()}",
            "ip": d["ip"],
            "eoj": d["eoj"].hex(),
            "class": app._class_label(d["eoj"]),
            "name": meta.get("name"),
            "room": ov.get("room") or "",
            "manufacturer": meta.get("manufacturer"),
            "model": meta.get("model"),
            "transport": d.get("transport"),
            "transport_pinned": bool(d.get("transport_pinned")),
            "online": bool(d.get("online")),
            "last_success": d.get("last_success"),
            "values": len(d.get("values") or {}),
            "supported": len(d.get("supported") or []),
            "cards": [k for k in ("climate", "fan") if d.get(k)],
        }

    def _detail(self, d: dict) -> dict:
        app = self.app
        row = self._row(d)
        epcs = []
        specs = {s.epc: s for s in d.get("entities") or []}
        policy = app.cfg.write_policy
        eoj = d["eoj"]
        for epc in sorted(d.get("supported") or []):
            spec = specs.get(epc)
            raw = (d.get("values") or {}).get(epc)
            item = {
                "epc": f"0x{epc:02x}",
                "name": spec.name if spec else f"EPC 0x{epc:02x}",
                "kind": spec.kind if spec else "unknown",
                "value": render_value(app.mra, eoj, epc, raw),
                "raw": _hex(raw),
            }
            writable = False
            if spec is not None:
                allowed = policy.allowed(eoj.group, eoj.klass, epc)
                if (spec.kind in _SET_KINDS or getattr(spec, "raw_write", False)) and allowed:
                    writable = True
                item["writable"] = writable
                if spec.kind == "switch" and writable:
                    item["options"] = ["ON", "OFF"]
                elif spec.kind == "select" and writable:
                    item["options"] = [lbl for _, lbl in
                                       sorted(getattr(spec, "codes", {}).items(),
                                              key=lambda kv: kv[0])]
                elif spec.kind == "number" and writable:
                    for a in ("num_min", "num_max", "unit"):
                        v = getattr(spec, a, None)
                        if v is not None:
                            item[a] = v
                if getattr(spec, "raw_write", False) and allowed:
                    item["raw_write"] = True
            else:
                item["writable"] = False
            epcs.append(item)
        row["epcs"] = epcs
        return row

    def _set(self, body: dict) -> None:
        key = (body.get("key") or "").strip()
        epc_s = (body.get("epc") or "").strip()
        value = body.get("value")
        d = self._by_key(key)
        if d is None or "|" not in key:
            return self._err(404, "unknown device key")
        if not isinstance(value, str) or not value.strip():
            return self._err(400, "value must be a non-empty string")
        try:
            epc = int(epc_s, 16)
        except ValueError:
            return self._err(400, "epc must be hex like 0x80")
        ip, eoj_hex = key.split("|", 1)
        self._run(self.app._handle_set(ip, eoj_hex, f"{epc:02x}",
                                       value.strip().encode("utf-8"),
                                       source="web"))
        # honest result: the audit row this SET just wrote (same gate as HA)
        result = None
        for r in self.app.registry.recent_audit(limit=10):
            if r["ip"] == ip and r["eoj"] == eoj_hex and r["epc"] == epc:
                result = r
                break
        self._json({"audit": result})

    # -------------------------------------------------------------- SSE
    def _sse(self) -> None:
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "keep-alive")
        self.end_headers()

        def w(s: str) -> None:
            self.wfile.write(s.encode("utf-8"))
            self.wfile.flush()

        w("retry: 1500\n\n")
        for e in self.sink.since(limit=80):
            w("event: log\ndata: " + json.dumps(e, ensure_ascii=False) + "\n\n")
        q = self.sink.subscribe()
        try:
            while not self.stop_evt.is_set():
                try:
                    entry = q.get(timeout=10)
                except queue.Empty:
                    w(": ping\n\n")
                    continue
                w("event: log\ndata: " + json.dumps(entry, ensure_ascii=False) + "\n\n")
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass
        finally:
            self.sink.unsubscribe(q)


class _NotRunning(Exception):
    pass
