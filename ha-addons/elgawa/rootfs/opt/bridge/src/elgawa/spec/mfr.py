"""ECHONET manufacturer code table (企業コード一覧) loader.

Source: https://echonet.jp/wp/wp-content/uploads/pdf/General/Echonet/
ManufacturerCode/list_code.xlsx  (the PDF twin is human-readable only; we
parse the XLSX with stdlib zipfile + ElementTree -- no build-time baked-in
mapping, per user requirement the table is read from the file AT STARTUP).

Layout observed in the official 2024 file (sheet1):
  rows 1-4   title/header block ("コード№/16進数", "申請会社名", "備考")
  data rows  column A = 6-hex-digit company code ("0000AA"),
             column B = company name, column C = remark ("退会" etc.)

Device-side linkage: EPC 0x8A "会員ID/メーカコード" (MRA superClass,
raw_3, get required) is the official member-code carrier, resolved via
the official table. EPC 0x83 "識別番号" also embeds it
(byte1=0xFE, bytes2-4 = member code). Note: MRA names 0x82
規格Version情報 with byte 3 = ASCII spec-release letter
(e.g. "00004D00" = release 'M', "00004B00" = release 'K'), NOT a
3-byte company code. Not every
device implements 0x8A, so operator [devices] mfr_code/manufacturer stays
as override for those. This table is loaded at startup (no build-time
baking), per user requirement.

Refresh: python tools/fetch_mfr.py, then restart the bridge (startup load).
Path override: env ELGAWA_MFR_XLSX.
"""
from __future__ import annotations

import os
import urllib.request
import zipfile
import xml.etree.ElementTree as ET
from pathlib import Path

_NS = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
_REPO_ROOT = Path(__file__).resolve().parents[3]
DEFAULT_XLSX = _REPO_ROOT / "data" / "mfr" / "list_code.xlsx"
OFFICIAL_URL = (
    "https://echonet.jp/wp/wp-content/uploads/pdf/General/"
    "Echonet/ManufacturerCode/list_code.xlsx"
)
_UA = {"User-Agent": "Mozilla/5.0 (elgawa MFR fetch)"}

_singleton: dict[str, str] | None = None
_missing_logged = False


def default_path() -> Path:
    """Active path for the manufacturer code table (ELGAWA_MFR_XLSX or default)."""
    return Path(os.environ.get("ELGAWA_MFR_XLSX") or DEFAULT_XLSX)


def reset_cache() -> None:
    """Clear the startup singleton so a newly fetched table can be loaded."""
    global _singleton, _missing_logged
    _singleton = None
    _missing_logged = False


def http_get(url: str, timeout: float) -> bytes:
    req = urllib.request.Request(url, headers=_UA)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def default_url(url: str | None = None) -> str:
    """Active URL for the manufacturer code table (ELGAWA_MFR_URL > arg > official)."""
    return (os.environ.get("ELGAWA_MFR_URL") or url or OFFICIAL_URL).strip()


def download(
    dest: str | os.PathLike | None = None,
    *,
    get=http_get,
    url: str | None = None,
    timeout: float = 60.0,
) -> Path:
    """Download the official manufacturer code xlsx atomically.

    Validates the ZIP/XLSX magic header (PK) before replacing the target file.
    """
    target = Path(dest) if dest is not None else default_path()
    data = get(default_url(url), timeout)
    if data[:2] != b"PK":
        raise ValueError(
            f"refused: {target} is not a zip/xlsx container (got {data[:2]!r})"
        )
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_suffix(target.suffix + ".part")
    tmp.write_bytes(data)
    os.replace(tmp, target)
    return target


def ensure_available(
    dest: str | os.PathLike | None = None,
    *,
    get=http_get,
    url: str | None = None,
    timeout: float = 60.0,
) -> bool:
    """Fetch the manufacturer code table if it does not exist locally yet.

    Returns True when a download was performed, False when already present.
    Raises on network/validation failure so callers can log and continue
    offline.
    """
    target = Path(dest) if dest is not None else default_path()
    if target.is_file():
        return False
    download(target, get=get, url=url, timeout=timeout)
    reset_cache()
    return True


def parse_mfr_table(rows: list[list[str]]) -> dict[str, str]:
    """Rows (list of cell strings) -> {6-hex code: company name}.

    A row counts only when a cell is exactly 6 hex digits AND the cell
    immediately to its right is a non-empty name (the official layout is
    code, then name, then remark). Title/header rows and rows whose name
    cell is empty are skipped.
    """
    out: dict[str, str] = {}
    for row in rows:
        for i, cell in enumerate(row):
            c = cell.strip()
            if (len(c) == 6 and all(ch in "0123456789abcdefABCDEF"
                                    for ch in c)):
                name = row[i + 1].strip() if i + 1 < len(row) else ""
                if name:
                    out.setdefault(c.upper(), name)
                break
    return out


def _text_skipping_ruby(el) -> str:
    """Concatenate <t> runs but skip <rPh> subtrees -- official company-name
    cells carry furigana, and naive concatenation duplicates it into the
    visible name (company name + phonetic ruby reading)."""
    out: list[str] = []
    for ch in el:
        if ch.tag == _NS + "rPh":
            continue
        if ch.tag == _NS + "t":
            out.append(ch.text or "")
        else:
            out.append(_text_skipping_ruby(ch))
    return "".join(out)


def _sheet_rows(z: zipfile.ZipFile) -> list[list[str]]:
    shared: list[str] = []
    if "xl/sharedStrings.xml" in z.namelist():
        root = ET.fromstring(z.read("xl/sharedStrings.xml"))
        for si in root.findall(f"{_NS}si"):
            shared.append(_text_skipping_ruby(si))
    sheet = next((n for n in z.namelist()
                  if n.startswith("xl/worksheets/sheet")), None)
    if sheet is None:
        raise ValueError("no worksheet in xlsx")
    root = ET.fromstring(z.read(sheet))
    rows: list[list[str]] = []
    for r in root.findall(f".//{_NS}row"):
        cells: dict[int, str] = {}
        for c in r.findall(f"{_NS}c"):
            ref = c.get("r") or ""
            col = 0
            for ch in ref:
                if ch.isalpha():
                    col = col * 26 + (ord(ch.upper()) - 64)
                else:
                    break
            t = c.get("t")
            v = c.find(f"{_NS}v")
            if t == "inlineStr":
                val = _text_skipping_ruby(c.find(f"{_NS}is") or c)
            elif v is None:
                val = ""
            elif t == "s":
                val = shared[int(v.text)]
            else:
                val = v.text or ""
            cells[col] = val
        if cells:
            width = max(cells)
            rows.append([cells.get(i + 1, "") for i in range(width)])
    return rows


def load(path: str | os.PathLike | None = None) -> dict[str, str]:
    """Parse the xlsx into {6-hex code: name} (no caching; see load_cached)."""
    p = Path(path or os.environ.get("ELGAWA_MFR_XLSX") or DEFAULT_XLSX)
    with zipfile.ZipFile(p) as z:
        return parse_mfr_table(_sheet_rows(z))


def load_cached() -> dict[str, str]:
    """Startup-load singleton: parsed ONCE per process; a missing/unreadable
    file is a soft miss (no manufacturer metadata, bridge keeps working)."""
    global _singleton, _missing_logged
    if _singleton is None:
        try:
            _singleton = load()
        except (OSError, ValueError, ET.ParseError, KeyError):
            import logging
            if not _missing_logged:
                _missing_logged = True
                logging.getLogger("elgawa.mfr").info(
                    "manufacturer code table not loaded (run "
                    "tools/fetch_mfr.py; env ELGAWA_MFR_XLSX "
                    "overrides the default path)")
            _singleton = {}
    return _singleton


def name_by_code(edt: bytes) -> str | None:
    """3-byte member-code EDT (EPC 0x8A raw_3, or bytes 2-4 of the 0x83
    識別番号) -> company name (%06X table key).

    Any other length -- notably the 4-byte 0x82 value (規格Version情報,
    ASCII release letter 'M'/'K' in byte 3) -- is NOT a member code and
    returns None."""
    if not edt or len(edt) != 3:
        return None
    return name_by_hex(int.from_bytes(edt, "big"))


def name_by_hex(code: str | int) -> str | None:
    """Member id ("0xAA", "AA", "0000AA", or int 170) -> company name."""
    if isinstance(code, int):
        key = f"{code & 0xFFFFFF:06X}"
    else:
        s = code.strip().lower()
        if s.startswith("0x"):
            s = s[2:]
        try:
            key = f"{int(s, 16) & 0xFFFFFF:06X}"
        except ValueError:
            return None
    return load_cached().get(key)
