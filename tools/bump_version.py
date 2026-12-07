"""Update all elgawa version declarations together to a new SemVer string.

Updated files:
  - pyproject.toml               ([project].version)
  - src/elgawa/__init__.py       (__version__)
  - ha-addons/elgawa/config.yaml (version)

Usage:
    python tools/bump_version.py 1.1.0
"""
from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SEMVER_RE = re.compile(r"^\d+\.\d+\.\d+(?:-[0-9A-Za-z.-]+)?$")


def _replace_once(path: Path, pattern: str, repl: str) -> None:
    text = path.read_text(encoding="utf-8")
    new_text, count = re.subn(pattern, repl, text, count=1, flags=re.M)
    if count != 1:
        raise ValueError(f"{path}: expected 1 version match, found {count}")
    path.write_text(new_text, encoding="utf-8", newline="\n")


def bump_versions(version: str, root: Path = ROOT) -> None:
    if not SEMVER_RE.match(version):
        raise ValueError(f"invalid SemVer: {version!r} (expected X.Y.Z)")
    _replace_once(
        root / "pyproject.toml",
        r'^(version\s*=\s*")[^"]+(")',
        rf"\g<1>{version}\g<2>",
    )
    _replace_once(
        root / "src" / "elgawa" / "__init__.py",
        r'^(__version__\s*=\s*")[^"]+(")',
        rf"\g<1>{version}\g<2>",
    )
    _replace_once(
        root / "ha-addons" / "elgawa" / "config.yaml",
        r'^(version:\s*")[^"]+(")',
        rf"\g<1>{version}\g<2>",
    )


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Bump elgawa version across all manifests")
    ap.add_argument("version", help="SemVer string, e.g. 1.1.0 (leading 'v' is stripped)")
    args = ap.parse_args(argv)
    ver = args.version.lstrip("v")
    try:
        bump_versions(ver)
    except (OSError, ValueError) as exc:
        print(f"bump_version: {exc}", file=sys.stderr)
        return 1
    print(f"bump_version: updated all manifests to {ver}")
    print(f"Next: python tools/version_check.py && git commit && git tag v{ver} && git push origin main --tags")
    return 0


if __name__ == "__main__":
    sys.exit(main())
