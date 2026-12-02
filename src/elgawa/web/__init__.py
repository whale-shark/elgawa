"""elgawa web console (built-in, stdlib only).

Provides a device list, EPC explorer, log stream, and manual scan in a browser
without Home Assistant. This package implements that as a ThreadingHTTPServer
whose handlers bridge back onto the bridge event loop via
run_coroutine_threadsafe; SET rides the SAME SetC gate + audit as the MQTT
path (source="web" in the audit for honest attribution).
"""
from .server import WebServer, start_web

__all__ = ["WebServer", "start_web"]
