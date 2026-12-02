#!/usr/bin/env python3
"""Fetch + unpack the official ECHONET Machine Readable Appendix (MRA).

Official page: https://echonet.jp/spec_mra_rr3/
The MRA JSON is reference data published by the ECHONET Consortium
(c) Kanagawa Institute of Technology, ECHONET Consortium. It is NOT
committed to this repo; run this tool to materialise it under data/mra/.

How to keep it current:
  * Check the official page ("Machine Readable Appendix Release R rev.3" +
    the download section on https://echonet.jp/spec_g/) for a newer zip.
  * Bump PINNED_URL below, then re-run:  python tools/fetch_mra.py
  * The bridge picks up the new dataset automatically when the unpacked
    directory name referenced by ELGAWA_MRA_DIR (default below)
    matches the new version, e.g.:
      set ELGAWA_MRA_DIR=data/mra/unpacked/MRA_v1.5.0
"""
from __future__ import annotations

import hashlib
import io
import json
import sys
import urllib.request
import zipfile
from pathlib import Path

PINNED_URL = ("https://echonet.jp/wp/wp-content/uploads/pdf/General/"
              "Standard/MRA/MRA_v1.4.0.zip")
REPO = Path(__file__).resolve().parents[1]
DEST_DIR = REPO / "data" / "mra"


def main() -> int:
    url = sys.argv[1] if len(sys.argv) > 1 else PINNED_URL
    zip_name = url.rsplit("/", 1)[-1]
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=60) as r:
        data = r.read()
    digest = hashlib.sha256(data).hexdigest()
    DEST_DIR.mkdir(parents=True, exist_ok=True)
    (DEST_DIR / zip_name).write_bytes(data)
    with zipfile.ZipFile(io.BytesIO(data)) as zf:
        zf.extractall(DEST_DIR / "unpacked")
    meta_path = next((DEST_DIR / "unpacked").glob("*/metaData.json"))
    meta = json.load(open(meta_path, encoding="utf-8")).get("metaData", {})
    (DEST_DIR / "VERSION.json").write_text(json.dumps({
        "url": url,
        "sha256": digest,
        "bytes": len(data),
        "metaData": meta,
    }, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"fetched {zip_name} ({len(data)} bytes, sha256={digest[:16]}…)")
    print(f"meta: {meta}")
    print(f"dataset: {meta_path.parent}")
    print("set ELGAWA_MRA_DIR if the unpacked dir name differs "
          "from the default (spec/mra.py DEFAULT_DIR)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
