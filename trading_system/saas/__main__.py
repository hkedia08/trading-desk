"""Operator commands for the opt-in account layer.

    python -m trading_system.saas migrate       # create/upgrade the schema in SAAS_DATABASE_URL
    python -m trading_system.saas refresh-due   # run due opt-in research refreshes once (cron/serverless)
    python -m trading_system.saas metrics       # aggregate opted-in active/returning account counts (JSON)
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from typing import TextIO

from .config import DeploymentGuardError, SaasConfig


def main(argv: list[str] | None = None, out: TextIO | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m trading_system.saas")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("migrate", help="create or upgrade the account database schema")
    refresh = sub.add_parser("refresh-due", help="run due opt-in research refreshes once")
    refresh.add_argument("--limit", type=int, default=20)
    metrics = sub.add_parser("metrics", help="aggregate opt-in usage counts (no identities or research content)")
    metrics.add_argument("--days", type=int, default=28)
    args = parser.parse_args(argv)
    out = out or sys.stdout

    try:
        cfg = SaasConfig.from_env(os.environ)
    except DeploymentGuardError as exc:
        out.write(f"{exc}\n")
        return 2
    if cfg is None:
        out.write("Accounts are disabled or incompletely configured (see SAAS_* settings in docs/accounts.md).\n")
        return 2
    from .store import Store

    store = Store(cfg.database_url)
    version = store.migrate()
    if args.command == "migrate":
        out.write(f"schema version {version}\n")
    elif args.command == "refresh-due":
        from . import billing, email, research

        email_cfg = email.EmailConfig.from_env(os.environ)
        billing_cfg = billing.BillingConfig.from_env(os.environ)
        notifier = (
            research.make_digest_notifier(
                store, email.EmailSender(email_cfg), cfg.public_origin, billing_enabled=billing_cfg is not None,
            )
            if email_cfg is not None else None
        )
        processed = research.refresh_due(store, limit=max(1, args.limit), notifier=notifier)
        out.write(f"processed {processed} due refresh(es)\n")
    else:
        out.write(json.dumps(store.metrics_summary(max(1, min(args.days, 365))), indent=2) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
