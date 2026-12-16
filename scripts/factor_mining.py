"""Start, resume or inspect the local price-volume mining study."""
import argparse
import json

import _bootstrap
from quant_core.infra.cli import parse_command
from quant_core.config import load_settings
from quant_core.mining_labels import MiningLabels


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=('labels','panels','run','status','compare'))
    parser.add_argument('--horizons', type=int, nargs='+', default=[2,5,10,20])
    parser.add_argument('--start-month', default='0000-01', help='预计算的首月（含）')
    parser.add_argument('--end-month', default='9999-12', help='预计算的末月（含）')
    args = parse_command(parser, read_only=('status',))
    settings = load_settings()
    if args.action == 'labels':
        labels = MiningLabels(settings, args.horizons)
        for month in sorted(labels.months):
            if not args.start_month <= month <= args.end_month:
                continue
            labels.partition(month)
            print(month, flush=True)
    elif args.action == 'panels':
        from quant_core.mining_panel import MiningPanel
        panels = MiningPanel(settings)
        for month in sorted(panels.market['months']):
            if not args.start_month <= month <= args.end_month:
                continue
            panels.partition(month)
            print(month, flush=True)
    elif args.action=='status':
        from quant_core.factor_mining import read_status, release
        from quant_core.lab_store import LabStore
        pin,_=release(settings)
        status=read_status(settings)
        store=LabStore(settings)
        status['comparison_runs']=[
            {k:row[k] for k in ('id','name','state','progress')}
            for row in store.list() if row['spec']['mode']=='train' and any(f.startswith('mine_') for f in row['spec']['factors'])
            and store.get(row['id'])['pins'].get('factor_mining',{}).get('release')==pin]
        print(json.dumps(status,ensure_ascii=False,indent=2))
    elif args.action=='compare':
        from quant_core.mining_comparison import run_comparison
        run_comparison(settings)
    else:
        from quant_core.factor_mining import dispatch
        dispatch(settings, args.action, args.horizons)
        if args.action=='run':
            from quant_core.mining_followthrough import observe
            observe(settings)
            dispatch(settings,'compare',args.horizons)


if __name__ == '__main__':
    main()
