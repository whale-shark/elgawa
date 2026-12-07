"""Mirror the bridge source into the HAOS add-on app folder.

The Supervisor builds ha-addons/elgawa/ as a standalone
build context, so the runtime bridge source and license must live inside it:

    src/elgawa/**  ->  ha-addons/elgawa/rootfs/opt/bridge/src/elgawa/**
    LICENSE        ->  ha-addons/elgawa/rootfs/opt/bridge/LICENSE

(__pycache__ excluded; byte-identical copies otherwise.)
Third-party reference datasets (data/mra, data/mfr) are intentionally NOT
mirrored or bundled into the container image; the bridge fetches them into
persistent storage at startup when absent.

Usage:
    python tools/addon_sync.py           # mirror
    python tools/addon_sync.py --check   # exit 1 if the mirror is stale
"""
from __future__ import annotations

import argparse
import hashlib
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
APP = ROOT / "ha-addons" / "elgawa" / "rootfs" / "opt" / "bridge"
PAIRS = [
    (ROOT / "src" / "elgawa", APP / "src" / "elgawa"),
]
FILE_PAIRS = [
    (ROOT / "LICENSE", APP / "LICENSE"),
]


def _files(src: Path) -> list[Path]:
    return sorted(p for p in src.rglob("*")
                  if p.is_file() and "__pycache__" not in p.parts
                  and p.suffix != ".pyc")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--check", action="store_true",
                    help="report drift, change nothing")
    args = ap.parse_args()

    drift = 0
    for src, dst in PAIRS:
        if not src.is_dir():
            print(f"addon_sync: missing source {src}", file=sys.stderr)
            return 2
        for f in _files(src):
            rel = f.relative_to(src)
            target = dst / rel
            data = f.read_bytes()
            cur = target.read_bytes() if target.is_file() else None
            if cur == data:
                continue
            drift += 1
            digest = hashlib.sha256(data).hexdigest()[:12]
            if args.check:
                print(f"stale: {rel} ({'missing' if cur is None else 'differs'}"
                      f", src sha {digest})", file=sys.stderr)
            else:
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(data)
    for src, target in FILE_PAIRS:
        if not src.is_file():
            print(f"addon_sync: missing source {src}", file=sys.stderr)
            return 2
        data = src.read_bytes()
        cur = target.read_bytes() if target.is_file() else None
        if cur == data:
            continue
        drift += 1
        digest = hashlib.sha256(data).hexdigest()[:12]
        if args.check:
            print(f"stale: {src.name} ({'missing' if cur is None else 'differs'}"
                  f", src sha {digest})", file=sys.stderr)
        else:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
    # deletions: files in the mirror with no source are removed on sync
    if not args.check:
        for src, dst in PAIRS:
            if not dst.is_dir():
                continue
            keep = {str((dst / f.relative_to(src)).as_posix())
                    for f in _files(src)}
            for p in [q for q in dst.rglob("*") if q.is_file()]:
                if p.as_posix() not in keep:
                    p.unlink()
    if args.check:
        if drift:
            print(f"addon_sync: {drift} file(s) out of date -- "
                  "run without --check", file=sys.stderr)
            return 1
        print("addon_sync: mirror is current")
        return 0
    total = sum(len(_files(s)) for s, _ in PAIRS) + len(FILE_PAIRS)
    print(f"addon_sync: mirrored {total} files into {APP}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
