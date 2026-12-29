"""``python -m trading_system holdings-sync kite``: write a canonical INR holdings CSV locally.

Two sources, both producing the same validated file (``holdings-INR-YYYY-MM-DD.csv``):

* live (default): one read-only ``GET /portfolio/holdings`` using the account owner's own Kite Connect
  session, supplied in ``TS_KITE_API_KEY`` / ``TS_KITE_ACCESS_TOKEN`` or typed at a hidden prompt;
* ``--from-json FILE --asof YYYY-MM-DD``: an offline holdings JSON the owner already saved (no network, no
  credential); the date is required because a saved file carries no trustworthy snapshot date.
"""

from __future__ import annotations

import argparse
import getpass
import json
import os
import sys
import tempfile
from collections.abc import Callable, Mapping
from datetime import date, datetime
from pathlib import Path
from typing import TextIO
from zoneinfo import ZoneInfo

from .canonical import HoldingsError, canonical_csv
from .kite import (
    ACCESS_TOKEN_ENV,
    API_KEY_ENV,
    MAX_RESPONSE_BYTES,
    Credentials,
    KiteSyncError,
    SyncResult,
    Transport,
    fetch_holdings,
    holdings_list,
    map_holdings,
    urllib_transport,
)

IST = ZoneInfo("Asia/Kolkata")
DISCLOSURE = ("Read-only is enforced by Trading Desk, not by Kite: your access token can also trade. "
              "This command makes one GET /portfolio/holdings request, stores nothing and never sends orders.")


def add_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("broker", choices=["kite"], help="supported broker (Zerodha Kite Connect)")
    parser.add_argument("--from-json", type=Path, default=None,
                        help="offline: map a saved Kite holdings JSON instead of calling Kite (no credential)")
    parser.add_argument("--out-dir", type=Path, default=Path(), help="directory for the CSV (default: current)")
    parser.add_argument("--asof", type=date.fromisoformat, default=None,
                        help="snapshot date YYYY-MM-DD; required with --from-json (the date the file was saved), "
                             "otherwise defaults to today in India; never in the future")
    parser.add_argument("--exclude-unsupported", action="store_true",
                        help="leave out non-equity instruments (bonds, gold bonds, rights) and list them, "
                             "instead of refusing the whole snapshot")
    parser.add_argument("--overwrite", action="store_true", help="replace an existing CSV for the same date")


def _credentials(environ: Mapping[str, str], prompt: Callable[[str], str] | None) -> Credentials:
    api_key = environ.get(API_KEY_ENV, "").strip()
    token = environ.get(ACCESS_TOKEN_ENV, "").strip()
    if not (api_key and token):
        if prompt is None:
            raise KiteSyncError(f"Set {API_KEY_ENV} and {ACCESS_TOKEN_ENV} for this process, or run in an "
                                "interactive terminal to be prompted. Credentials are never accepted as arguments.")
        api_key = api_key or prompt("Kite API key (hidden): ").strip()
        token = token or prompt("Kite access token (hidden): ").strip()
    return Credentials(api_key, token)


def _load_json(path: Path) -> list[object]:
    try:
        with path.open("rb") as handle:
            raw = handle.read(MAX_RESPONSE_BYTES + 1)
    except OSError as exc:
        raise KiteSyncError(f"Cannot read {path.name} ({type(exc).__name__}).") from None
    if len(raw) > MAX_RESPONSE_BYTES:
        raise KiteSyncError("Holdings JSON exceeds the 4 MiB limit; nothing exported.")
    try:
        payload = json.loads(raw.decode("utf-8-sig"))
    except (UnicodeDecodeError, json.JSONDecodeError, RecursionError):
        raise KiteSyncError("Holdings file is not valid UTF-8 JSON; nothing exported.") from None
    return holdings_list(payload)


def _write(path: Path, content: str, *, overwrite: bool) -> None:
    if not overwrite:
        try:
            with path.open("x", encoding="utf-8", newline="") as handle:
                handle.write(content)
        except FileExistsError:
            raise KiteSyncError(f"{path.name} already exists; pass --overwrite to replace it.") from None
        return
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as handle:
            handle.write(content)
        tmp.replace(path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def _money(value: object) -> str:
    return f"INR {value:,.2f}"


def run(args: argparse.Namespace, out: TextIO, *, environ: Mapping[str, str] | None = None,
        now: Callable[[], datetime] | None = None, transport: Transport = urllib_transport,
        prompt: Callable[[str], str] | None = None) -> int:
    env = os.environ if environ is None else environ
    today = (now() if now else datetime.now(IST)).astimezone(IST).date()
    asof = args.asof or today
    try:
        if args.from_json is not None and args.asof is None:
            raise KiteSyncError("--from-json needs --asof YYYY-MM-DD: the date the file was saved from Kite. "
                                "A saved file carries no trustworthy snapshot date.")
        if asof > today:
            raise KiteSyncError("--asof must not be in the future.")
        if not args.out_dir.is_dir():
            raise KiteSyncError("--out-dir must be an existing directory.")
        if args.from_json is not None:
            items = _load_json(args.from_json)
        else:
            if prompt is None and environ is None and sys.stdin.isatty():
                prompt = getpass.getpass
            credentials = _credentials(env, prompt)
            out.write(DISCLOSURE + "\n")
            items = fetch_holdings(credentials, transport)
        result: SyncResult = map_holdings(items, asof=asof, today=today,
                                          exclude_unsupported=args.exclude_unsupported)
        path = args.out_dir / result.snapshot.filename
        _write(path, canonical_csv(result.snapshot), overwrite=args.overwrite)
    except (KiteSyncError, HoldingsError) as exc:
        out.write(f"holdings sync failed: {exc}\n")
        return 1
    except OSError as exc:
        out.write(f"holdings sync failed: cannot write the CSV ({type(exc).__name__}); nothing exported.\n")
        return 1
    snap = result.snapshot
    out.write(f"Wrote {path} ({len(snap.holdings)} settled holdings, INR, as of {snap.asof.isoformat()}).\n")
    out.write(f"Invested {_money(snap.invested)}; value {_money(snap.value)} at Kite last prices "
              "(local file; contains financial data, keep it private).\n")
    for line in result.notes:
        out.write(f"note: {line}\n")
    for line in result.excluded:
        out.write(f"excluded: {line}\n")
    return 0
