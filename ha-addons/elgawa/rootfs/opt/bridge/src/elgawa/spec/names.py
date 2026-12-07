"""Fallback display names when the official MRA dataset is absent.

Primary human-readable class and property names are loaded at runtime from
the official Machine Readable Appendix (MRA) JSON (see :mod:`elgawa.spec.mra`
and ``tools/fetch_mra.py``). To avoid bundling third-party reference tables
in the repository, this module only formats raw hexadecimal codes when MRA
is unavailable or a code is not defined in the loaded dataset.
"""
from __future__ import annotations


def class_group_name(code: int) -> str:
    return f"クラスグループ(0x{code:02x})"


def class_name(group: int, code: int) -> str:
    return f"クラス(0x{group:02x}{code:02x})"


def epc_name(epc: int) -> str:
    return f"EPC(0x{epc:02x})"
