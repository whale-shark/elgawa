"""MRA dataset version-check + auto-download support (user spec 2026-11-21).

Facts this rests on (measured 2026-11-21, not assumed):
  * The official download page https://echonet.jp/spec_mra_rr3/ IS the
    index: it listed exactly one zip href (MRA_v1.4.0.zip) at check time.
    There is no separate version-index API -- scraping the page for
    MRA_v*.zip hrefs and taking the highest is the honest mechanism.
  * Dataset zips unpack to MRA_v<ver>/ directories whose metaData.json
    carries a separate in-content "dataVersion" (the appendix document
    version, e.g. 1.3.2 inside MRA_v1.4.0). We compare ONLY the release
    naming (MRA_v*), never dataVersion, and report both honestly.

Policy (deliberate):
  * Offline-first is unchanged. Every network failure here is logged and
    surfaced to HA; it never affects the running bridge.
  * A newer dataset is DOWNLOADED, never hot-swapped: mapping data changes
    mid-run would churn every discovery payload. spec.mra.load() picks the
    highest MRA_v* dataset at next start, so a restart applies it (in the
    add-on that is one click in the Supervisor UI).
  * stdlib only (urllib/zipfile), like the rest of the bridge.
"""
from __future__ import annotations

import hashlib
import io
import json
import os
import re
import urllib.request
import zipfile
from pathlib import Path

from .mra import DEFAULT_DIR, release_ver

PAGE_URL = "https://echonet.jp/spec_mra_rr3/"
_UA = {"User-Agent": "Mozilla/5.0 (elgawa MRA version check)"}

# official page hrefs are site-relative; capture both href and version
_HREF_RE = re.compile(
    r'href=["\'](?P<href>[^"\']*?MRA_v(?P<ver>\d+(?:\.\d+)+)\.zip)["\']',
    re.IGNORECASE,
)


def default_dest_root() -> Path:
    """Where datasets live when [mra] download_dir is unset (repo data/mra)."""
    return DEFAULT_DIR.parent.parent


def parse_latest(
    html: str,
    *,
    page_url: str = PAGE_URL,
    pattern: str | None = None,
) -> tuple[str, str] | None:
    """Highest MRA_v*.zip link on the page -> ('1.4.0', absolute url) or
    None when the page carries no dataset link (layout changed / offline
    cached page). No guesswork: None means we truly do not know."""
    from urllib.parse import urljoin
    rx = re.compile(pattern, re.IGNORECASE) if pattern else _HREF_RE
    best: tuple[tuple[int, ...], str] | None = None
    for m in rx.finditer(html):
        key = release_ver(f"MRA_v{m.group('ver')}")
        if key is None:
            continue
        url = urljoin(page_url, m.group("href"))
        if best is None or key > best[0]:
            best = (key, url)
    if best is None:
        return None
    return (".".join(map(str, best[0])), best[1])


def http_get(url: str, timeout: float) -> bytes:
    req = urllib.request.Request(url, headers=_UA)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def fetch_latest(
    get=http_get,
    page_url: str | None = None,
    timeout: float = 15.0,
    *,
    zip_url: str | None = None,
    href_pattern: str | None = None,
) -> tuple[str, str] | None:
    """Check the official page for the newest dataset release. Raises on
    network errors (caller surfaces them); returns None when the page has
    no parseable dataset link.

    If ``zip_url`` (or env ``ELGAWA_MRA_ZIP_URL``) is set, HTML scraping is
    bypassed and that URL is returned directly (escape hatch for upstream
    HTML changes). ``page_url`` and ``href_pattern`` fall back to env
    ``ELGAWA_MRA_PAGE_URL`` / ``ELGAWA_MRA_HREF_PATTERN`` and built-in
    defaults."""
    direct = (zip_url if zip_url is not None
              else os.environ.get("ELGAWA_MRA_ZIP_URL", "")).strip()
    if direct:
        m = re.search(r"MRA_v(\d+(?:\.\d+)+)\.zip", direct, re.IGNORECASE)
        ver = m.group(1) if m else "0.0.0"
        return (ver, direct)
    target_page = (page_url if page_url is not None
                   else os.environ.get("ELGAWA_MRA_PAGE_URL", "")).strip() or PAGE_URL
    pat = (href_pattern if href_pattern is not None
           else os.environ.get("ELGAWA_MRA_HREF_PATTERN", "")).strip() or None
    return parse_latest(
        get(target_page, timeout).decode("utf-8", "replace"),
        page_url=target_page,
        pattern=pat,
    )


def local_versions(parent_dir: Path) -> dict[str, Path]:
    """{version: dir} for complete unpacked datasets under parent_dir."""
    out: dict[str, Path] = {}
    if not parent_dir.is_dir():
        return out
    for cand in parent_dir.iterdir():
        key = release_ver(cand.name)
        if key is None or not (cand / "devices").is_dir():
            continue
        out[".".join(map(str, key))] = cand
    return out


def download_extract(url: str, dest_root: Path, get=http_get,
                     timeout: float = 120.0) -> tuple[str, str, int]:
    """Fetch one official zip, unpack under dest_root/unpacked/, and write
    dest_root/VERSION.json (same record shape as tools/fetch_mra.py).
    Returns (version, sha256, bytes). Raises on any fetch/zip problem --
    nothing is half-applied: the unpack dir is only left behind complete,
    and local_versions() only counts dirs that have a devices/ subtree."""
    data = get(url, timeout)
    digest = hashlib.sha256(data).hexdigest()
    m = re.search(r"MRA_v(\d+(?:\.\d+)+)\.zip", url, re.IGNORECASE)
    ver = m.group(1) if m else "?"
    dest_root.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(io.BytesIO(data)) as zf:
        zf.extractall(dest_root / "unpacked")
    meta_path = next((dest_root / "unpacked").glob("*/metaData.json"), None)
    meta = {}
    if meta_path:
        meta = json.load(open(meta_path, encoding="utf-8")).get("metaData", {})
    (dest_root / "VERSION.json").write_text(json.dumps({
        "url": url,
        "sha256": digest,
        "bytes": len(data),
        "metaData": meta,
    }, ensure_ascii=False, indent=2), encoding="utf-8")
    return ver, digest, len(data)
