"""SQLite-backed persistence for the bridge (device registry + audit log)."""
from __future__ import annotations

from .registry import Registry

__all__ = ["Registry"]
