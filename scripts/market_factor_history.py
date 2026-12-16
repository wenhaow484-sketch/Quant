"""Publish historical market factors from accepted local evidence."""
import argparse
import json

import _bootstrap
from quant_core.infra.cli import parse_command
from quant_core.config import load_settings
from quant_core.market_factor_store import current_market,sync_market


if __name__=='__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action',choices=('sync','follow','task-follow','start-follow','status','market-only','verify'))
    parser.add_argument('--source-updates-only', action='store_true', help='源发布未变化时沿用历史行情因子版本')
    args = parse_command(parser, read_only=('status', 'verify'))
    if args.source_updates_only and args.action not in ('sync', 'market-only'):
        parser.error('--source-updates-only 只适用于 sync 或 market-only')
    settings = load_settings()
    if args.action=='status':
        ref,body = current_market(settings)
        print(json.dumps({'release':ref,'months':len(body['months']) if body else 0}))
    elif args.action=='verify':
        from quant_core.market_factor_audit import compare_frozen
        result = compare_frozen(settings)
        print(json.dumps(result,allow_nan=False))
        raise SystemExit(0 if result['passed'] else 2)
    elif args.action in ('follow','task-follow'):
        from quant_core.market_factor_follow import follow
        follow(settings,standby=args.action=='task-follow')
    elif args.action=='start-follow':
        from quant_core.market_factor_follow import start_follow
        print(json.dumps(start_follow(settings)))
    else:
        ref = sync_market(settings, source_updates_only=args.source_updates_only)
        print(json.dumps({'market_release':ref}),flush=True)
        if args.action=='sync':
            from quant_core.market_formula_store import sync_formulas
            sync_formulas(settings,ref)
