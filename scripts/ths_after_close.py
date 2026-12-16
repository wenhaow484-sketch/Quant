"""Collect today's THS index publications independently of the four existing daily datasets."""
from datetime import datetime
import json

import _bootstrap
from quant_core.infra.cli import ExplicitArgumentParser
from quant_core.ths_after_close import quotes, run, collect_closed_day as collect_closed_day
from quant_core.config import load_settings
from quant_core.ths_index_provider import ThsIndexProvider


def main():
    p = ExplicitArgumentParser(description=__doc__)
    p.add_argument("--config")
    p.add_argument("--day")
    p.add_argument("--queued-market", type=int, default=0)
    p.add_argument("--queued-basic", type=int, default=0)
    p.add_argument("--write", required=True, action="store_true")
    args = p.parse_args()
    if min(args.queued_market, args.queued_basic) < 0:
        p.error("negative reserve")
    now = datetime.now(quotes.CHINA)
    with ThsIndexProvider() as provider:
        result = run(load_settings(args.config), provider, args.day or now.date().isoformat(),
                     now, args.queued_market, args.queued_basic)
    print(json.dumps(result, ensure_ascii=False, default=str))
    return 0 if result["status"] in {"daily_verified", "exchange_closed", "outside_current_postclose"} else 3


if __name__ == "__main__":
    raise SystemExit(main())
