"""Entry points:
  python -m homedata_learner serve                      the API (the container's default command)
  python -m homedata_learner synth-sql [--start D] [--days N] [--seed S]   SQL for the CI database
  python -m homedata_learner backtest-synth [--model M]  backtest on made-up data, print totals
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
from datetime import date, datetime, timedelta

from zoneinfo import ZoneInfo

from .config import TZ_NAME, Params
from .models import DEFAULT_MODEL, get_model


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="homedata_learner")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("serve")
    s = sub.add_parser("synth-sql")
    s.add_argument("--start", default="2026-10-01")
    s.add_argument("--days", type=int, default=56)
    s.add_argument("--seed", type=int, default=7)
    b = sub.add_parser("backtest-synth")
    b.add_argument("--model", default=DEFAULT_MODEL)
    b.add_argument("--days", type=int, default=56)
    args = ap.parse_args(argv)

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    tz = ZoneInfo(TZ_NAME)

    if args.cmd == "serve":
        from .api import App, serve
        from .store import PgStore, conninfo_from_env

        params = Params()
        token = None
        token_file = os.environ.get("LEARNER_API_TOKEN_FILE")
        if token_file and os.path.exists(token_file):
            with open(token_file, encoding="utf-8") as f:
                token = f.read().strip() or None
        app = App(PgStore(conninfo_from_env(dict(os.environ)), params, tz), params, tz, token=token)
        logging.getLogger().info("API token %s", "required" if token else "not configured (internal network only)")
        serve(app, os.environ.get("LEARNER_HOST", "0.0.0.0"), int(os.environ.get("LEARNER_PORT", "8080")))
        return 0

    from .synth import generate, to_sql

    if args.cmd == "synth-sql":
        _, rows = generate(date.fromisoformat(args.start), args.days, seed=args.seed, tz=tz)
        sys.stdout.write(to_sql(rows))
        return 0

    if args.cmd == "backtest-synth":
        from .predict import backtest

        start = date(2026, 10, 1)
        archive, _ = generate(start, args.days, tz=tz)
        now = datetime.combine(start + timedelta(days=args.days + 1), datetime.min.time(), tzinfo=tz)
        r = backtest(archive, get_model(args.model), start, start + timedelta(days=args.days - 1), now, Params(), tz)
        print(json.dumps({"model": r["model"], "totals": r["totals"], "skipped_days": r["skipped_days"]}, indent=2))
        return 0
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
