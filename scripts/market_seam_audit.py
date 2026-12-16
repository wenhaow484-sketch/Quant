"""Publish a fixed-population before/after audit of historical market seams."""
import argparse
import json
import re

import _bootstrap
from quant_core.infra.cli import parse_command
from quant_core.config import load_settings
from quant_core.market_factor_store import KIND, current_market
from quant_core.market_seam_audit import publish_audit


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--month',help='Limit the report to one originally published early month.')
    parser.add_argument('--after',help='Pinned market release SHA-256. Defaults to current at start.')
    args = parse_command(parser)
    settings = load_settings()
    if args.after:
        if not re.fullmatch('[0-9a-f]{64}',args.after):
            parser.error('--after requires a complete lowercase SHA-256')
        ref = dict(path=f'reports/{KIND}/releases/{args.after}.json',sha256=args.after)
    else:
        ref,_ = current_market(settings)
        if ref is None:
            parser.error('no published market release')
    receipt, run = publish_audit(settings,ref,selected_month=args.month)
    print(json.dumps(dict(report=receipt,market=ref,months=len(run['months']),totals=run['totals'],
                          remaining=run['remaining'],
                          new_months=run['added_market_months_outside_fixed_population']),ensure_ascii=False))


if __name__=='__main__':
    main()
