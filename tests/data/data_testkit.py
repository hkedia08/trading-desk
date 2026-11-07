"""Offline test kit for data-layer tests (fake HTTP session, fixtures, bar builders)."""

from __future__ import annotations

from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import pandas as pd

from trading_system.data.http import HttpClient, RetryPolicy

FIXTURES = Path(__file__).parent / "fixtures"
NETWORK_ENV = "TRADING_SYSTEM_NETWORK_TESTS"


def fixture_bytes(name: str) -> bytes:
    return (FIXTURES / name).read_bytes()


def fixture_text(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


@dataclass
class FakeResponse:
    status_code: int = 200
    content: bytes = b""
    headers: dict[str, str] = field(default_factory=dict)


Responder = FakeResponse | Exception | Callable[[str, Any], "FakeResponse"]


class FakeSession:
    """Routes ``get`` calls by URL substring. A list value is consumed in order
    (last item repeats); an Exception instance is raised; callables get (url, params)."""

    def __init__(self, routes: dict[str, Responder | Sequence[Responder]] | None = None) -> None:
        self.routes: dict[str, list[Responder]] = {
            key: list(value) if isinstance(value, (list, tuple)) else [value] for key, value in (routes or {}).items()
        }
        self.calls: list[dict[str, Any]] = []

    def add(self, pattern: str, *responses: Responder) -> None:
        self.routes[pattern] = list(responses)

    def get(self, url: str, *, params: Any = None, headers: Any = None, timeout: Any = None) -> FakeResponse:
        self.calls.append({"url": url, "params": params, "headers": headers, "timeout": timeout})
        return self._route(url, params)

    def post(self, url: str, *, data: Any = None, headers: Any = None, timeout: Any = None) -> FakeResponse:
        self.calls.append({"url": url, "data": data, "headers": headers, "timeout": timeout, "method": "POST"})
        return self._route(url, data)

    def _route(self, url: str, params: Any) -> FakeResponse:
        for pattern, queue in self.routes.items():
            if pattern in url:
                responder = queue.pop(0) if len(queue) > 1 else queue[0]
                if isinstance(responder, Exception):
                    raise responder
                if callable(responder) and not isinstance(responder, FakeResponse):
                    return responder(url, params)
                return responder
        return FakeResponse(404, b"not found")

    def urls(self) -> list[str]:
        return [call["url"] for call in self.calls]


def fake_http(session: FakeSession, *, name: str = "test", retry: RetryPolicy | None = None,
              **kwargs: Any) -> HttpClient:
    sleeps: list[float] = []
    client = HttpClient(name=name, session=session, min_interval=0.0, retry=retry or RetryPolicy(),
                        sleep=sleeps.append, **kwargs)
    client.sleeps = sleeps  # type: ignore[attr-defined]
    return client


def fixed_now(value: datetime) -> Callable[[], datetime]:
    return lambda: value


def utc(*args: int) -> datetime:
    return datetime(*args, tzinfo=UTC)  # type: ignore[misc]


def build_xlsx(sheets: dict[str, list[list[Any]]]) -> bytes:
    """Minimal XLSX writer (shared strings for text, numbers as numeric cells) for reader tests."""
    import io
    import zipfile
    from xml.sax.saxutils import escape

    strings: list[str] = []
    index: dict[str, int] = {}

    def col(i: int) -> str:
        name = ""
        i += 1
        while i:
            i, rem = divmod(i - 1, 26)
            name = chr(65 + rem) + name
        return name

    sheet_xml = []
    for rows in sheets.values():
        out = []
        for r, row in enumerate(rows, start=1):
            cells = []
            for c, value in enumerate(row):
                ref = f"{col(c)}{r}"
                if isinstance(value, (int, float)) and not isinstance(value, bool):
                    cells.append(f'<c r="{ref}"><v>{value}</v></c>')
                elif value not in ("", None):
                    if value not in index:
                        index[value] = len(strings)
                        strings.append(value)
                    cells.append(f'<c r="{ref}" t="s"><v>{index[value]}</v></c>')
            out.append(f'<row r="{r}">{"".join(cells)}</row>')
        sheet_xml.append('<?xml version="1.0" encoding="UTF-8"?><worksheet xmlns="http://schemas.openxmlformats.org/'
                         f'spreadsheetml/2006/main"><sheetData>{"".join(out)}</sheetData></worksheet>')
    main = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
    rel = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
    workbook = (f'<?xml version="1.0" encoding="UTF-8"?><workbook xmlns="{main}" xmlns:r="{rel}"><sheets>'
                + "".join(f'<sheet name="{escape(name)}" sheetId="{i + 1}" r:id="rId{i + 1}"/>'
                          for i, name in enumerate(sheets)) + "</sheets></workbook>")
    rels = ('<?xml version="1.0" encoding="UTF-8"?><Relationships xmlns="http://schemas.openxmlformats.org/'
            'package/2006/relationships">'
            + "".join(f'<Relationship Id="rId{i + 1}" Type="{rel}/worksheet" Target="worksheets/sheet{i + 1}.xml"/>'
                      for i in range(len(sheets))) + "</Relationships>")
    shared = (f'<?xml version="1.0" encoding="UTF-8"?><sst xmlns="{main}">'
              + "".join(f"<si><t>{escape(s)}</t></si>" for s in strings) + "</sst>")
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("[Content_Types].xml", '<?xml version="1.0"?><Types/>')
        archive.writestr("xl/workbook.xml", workbook)
        archive.writestr("xl/_rels/workbook.xml.rels", rels)
        archive.writestr("xl/sharedStrings.xml", shared)
        for i, xml in enumerate(sheet_xml):
            archive.writestr(f"xl/worksheets/sheet{i + 1}.xml", xml)
    return buf.getvalue()


def make_bars(dates: Iterable[date | str], closes: Sequence[float], *, opens: Sequence[float] | None = None,
              adj: Sequence[float] | None = None, volume: Sequence[float] | float = 1_000.0,
              spread: float = 0.01) -> pd.DataFrame:
    """Build a contract-conformant bar frame (high/low bracket open/close by ``spread``)."""
    index = pd.DatetimeIndex([pd.Timestamp(d) for d in dates], name="date")
    close = pd.Series(list(closes), index=index, dtype="float64")
    open_ = pd.Series(list(opens) if opens is not None else list(closes), index=index, dtype="float64")
    vol = pd.Series(volume if isinstance(volume, (int, float)) else list(volume), index=index, dtype="float64")
    frame = pd.DataFrame({
        "open": open_, "high": pd.concat([open_, close], axis=1).max(axis=1) * (1 + spread),
        "low": pd.concat([open_, close], axis=1).min(axis=1) * (1 - spread), "close": close,
        "adj_close": pd.Series(list(adj) if adj is not None else list(closes), index=index, dtype="float64"),
        "volume": vol,
    })
    return frame
