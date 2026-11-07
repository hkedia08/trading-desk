"""Minimal, dependency-free XLSX reader (values only) for official exchange spreadsheets.

Only what the NSE ``delisted.xlsx`` needs: shared strings, inline strings, numbers and booleans per sheet.
Formulas yield their cached value. Defensive limits: the archive must be a real ZIP, every XML part is
size-capped (zip-bomb guard), a full expat pass rejects any DOCTYPE before parsing (no entity expansion,
no external entities), and columns (Excel's 16,384) and cells per sheet are capped.
"""

from __future__ import annotations

import io
import re
import xml.etree.ElementTree as ET
import xml.parsers.expat
import zipfile
from datetime import date, timedelta

from .errors import SchemaError

MAX_PART_BYTES = 50 * 1024 * 1024
MAX_COLUMNS = 16_384        # Excel's XFD limit
MAX_CELLS = 5_000_000
_NS = {"m": "http://schemas.openxmlformats.org/spreadsheetml/2006/main",
       "r": "http://schemas.openxmlformats.org/officeDocument/2006/relationships",
       "pr": "http://schemas.openxmlformats.org/package/2006/relationships"}
_CELL_REF = re.compile(r"^([A-Z]+)(\d+)$")
_EXCEL_EPOCH = date(1899, 12, 30)


def _read_part(archive: zipfile.ZipFile, name: str) -> bytes:
    try:
        info = archive.getinfo(name)
    except KeyError as exc:
        raise SchemaError(f"XLSX part {name} missing") from exc
    if info.file_size > MAX_PART_BYTES:
        raise SchemaError(f"XLSX part {name} is {info.file_size} bytes; refusing (limit {MAX_PART_BYTES})")
    data = archive.read(name)
    if len(data) > MAX_PART_BYTES:
        raise SchemaError(f"XLSX part {name} inflated beyond {MAX_PART_BYTES} bytes; refusing")
    _reject_doctype(data, name)
    return data


def _reject_doctype(data: bytes, name: str) -> None:
    """Full expat pass that fails on any DOCTYPE (so no entity declarations can reach the parser)."""

    def refuse(*_: object) -> None:
        raise SchemaError(f"XLSX part {name} declares a DOCTYPE; refusing to parse")

    parser = xml.parsers.expat.ParserCreate()
    parser.StartDoctypeDeclHandler = refuse
    try:
        parser.Parse(data, True)
    except xml.parsers.expat.ExpatError as exc:
        raise SchemaError(f"XLSX part {name} is not well-formed XML: {exc}") from exc


def _parse(data: bytes) -> ET.Element:
    # Every part went through _reject_doctype: no DTD, hence no entity expansion or external entities.
    return ET.fromstring(data)  # noqa: S314


def _column_index(ref: str) -> int:
    match = _CELL_REF.match(ref)
    if not match:
        raise SchemaError(f"bad XLSX cell reference {ref!r}")
    index = 0
    for char in match.group(1):
        index = index * 26 + (ord(char) - 64)
        if index > MAX_COLUMNS:
            raise SchemaError(f"XLSX cell reference {ref!r} beyond column {MAX_COLUMNS}")
    return index - 1


def _text(node: ET.Element) -> str:
    return "".join(t.text or "" for t in node.iter(f"{{{_NS['m']}}}t"))


def read_xlsx(content: bytes) -> dict[str, list[list[str]]]:
    """Return ``{sheet_name: rows}``; each row is a list of cell strings (``""`` for blanks)."""
    if not content.startswith(b"PK\x03\x04"):
        head = content[:200].lower()
        kind = "HTML" if b"<html" in head or b"<!doctype" in head else "non-ZIP data"
        raise SchemaError(f"expected an XLSX workbook, got {kind}")
    try:
        archive = zipfile.ZipFile(io.BytesIO(content))
    except zipfile.BadZipFile as exc:
        raise SchemaError(f"corrupt XLSX: {exc}") from exc
    with archive:
        shared: list[str] = []
        if "xl/sharedStrings.xml" in archive.namelist():
            root = _parse(_read_part(archive, "xl/sharedStrings.xml"))
            shared = [_text(si) for si in root.findall("m:si", _NS)]
        workbook = _parse(_read_part(archive, "xl/workbook.xml"))
        rels = _parse(_read_part(archive, "xl/_rels/workbook.xml.rels"))
        targets = {rel.get("Id"): rel.get("Target", "") for rel in rels.findall("pr:Relationship", _NS)}
        out: dict[str, list[list[str]]] = {}
        for sheet in workbook.findall("m:sheets/m:sheet", _NS):
            name = sheet.get("name") or f"sheet{len(out) + 1}"
            target = targets.get(sheet.get(f"{{{_NS['r']}}}id"), "")
            if not target:
                raise SchemaError(f"XLSX sheet {name!r} has no relationship target")
            path = target.lstrip("/") if target.startswith("/") else f"xl/{target}"
            root = _parse(_read_part(archive, path))
            rows: list[list[str]] = []
            total_cells = 0
            for row in root.findall("m:sheetData/m:row", _NS):
                cells: dict[int, str] = {}
                for position, cell in enumerate(row.findall("m:c", _NS)):
                    ref = cell.get("r")
                    column = _column_index(ref) if ref else position
                    kind = cell.get("t", "n")
                    value_node = cell.find("m:v", _NS)
                    raw = value_node.text if value_node is not None and value_node.text is not None else ""
                    if kind == "s":
                        try:
                            value = shared[int(raw)]
                        except (ValueError, IndexError) as exc:
                            raise SchemaError(f"bad shared-string index {raw!r} in sheet {name!r}") from exc
                    elif kind == "inlineStr":
                        inline = cell.find("m:is", _NS)
                        value = _text(inline) if inline is not None else ""
                    else:
                        value = raw
                    cells[column] = value.strip()
                if cells:
                    width = max(cells) + 1
                    total_cells += width
                    if total_cells > MAX_CELLS:
                        raise SchemaError(f"XLSX sheet {name!r} exceeds {MAX_CELLS} cells; refusing")
                    rows.append([cells.get(i, "") for i in range(width)])
            out[name] = rows
        return out


def excel_serial_to_date(value: str | float) -> date:
    """Convert an Excel (1900 date system) serial number to a date."""
    serial = float(value)
    if not 1 <= serial < 2_958_466:
        raise ValueError(f"not an Excel date serial: {value!r}")
    return _EXCEL_EPOCH + timedelta(days=int(serial))
