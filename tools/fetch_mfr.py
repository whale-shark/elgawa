#!/usr/bin/env python3
"""Fetch the official ECHONET manufacturer code list (企業コード一覧).

Official source (both PDF and XLSX twins):
  https://echonet.jp/wp/wp-content/uploads/pdf/General/Echonet/
      ManufacturerCode/list_code.xlsx   (machine-readable: we use this)
      list_code.pdf                      (human-readable; no dependency-free
                                          PDF parser, so we never load it)

The bridge loads data/mfr/list_code.xlsx *at startup* (spec/mfr.py), so a
refresh is just: re-run this tool, restart the bridge. No rebuild, no
values baked into source.

Usage: python tools/fetch_mfr.py [--out data/mfr/list_code.xlsx]
"""
from __future__ import annotations

import argparse
import os
import sys
import urllib.request
from pathlib import Path

URL = ("https://echonet.jp/wp/wp-content/uploads/pdf/General/"
       "Echonet/ManufacturerCode/list_code.xlsx")
REPO = Path(__file__).resolve().parents[1]
DEFAULT_OUT = str(REPO / "data" / "mfr" / "list_code.xlsx")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--out", default=DEFAULT_OUT)
    args = ap.parse_args()

    os.makedirs(os.path.dirname(args.out) or ".", exist_ok=True)
    tmp = args.out + ".part"
    req = urllib.request.Request(URL, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=60) as r, open(tmp, "wb") as f:
        data = r.read()
        f.write(data)
    # sanity: xlsx is a zip container (PK header)
    with open(tmp, "rb") as f:
        head = f.read(2)
    if head != b"PK":
        print(f"refused: {args.out} is not a zip/xlsx container "
              f"(got {head!r}); previous file kept", file=sys.stderr)
        os.remove(tmp)
        return 1
    os.replace(tmp, args.out)
    print(f"wrote {args.out} ({len(data)} bytes)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
