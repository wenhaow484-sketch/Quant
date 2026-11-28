"""沪深盘后行情和财务更新。plan 和 status 只读。"""
import argparse
import json
import sys

import _bootstrap
from quant_core.closing_update import _session_groups, latest, plan, run
from quant_core.config import load_settings


def show(value):
    print(json.dumps(value, ensure_ascii=False, allow_nan=False), flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('command', choices=['plan', 'status', 'receive-quotes', 'update'])
    parser.add_argument('--through', help='截至已收盘日期，默认北京时间最近收盘日')
    parser.add_argument('--retry-day', help='明确复核一个已发布交易日')
    parser.add_argument('--recheck-from', help='从指定交易日起以当前规则复核，以新版本发布')
    args = parser.parse_args()
    settings = load_settings()
    if args.command == 'plan':
        task = plan(settings, through=args.through)
        show({k: task[k] for k in ('tracking_from', 'through', 'new', 'pending')})
        return 0
    if args.command == 'receive-quotes':
        from quant_core.closing_quotes import collect_quotes_range
        task = plan(settings, through=args.through, write_calendar=True)
        for _, days in _session_groups(task['new'], task['dates']):
            show(dict(stage='receiving_quotes', first=days[0], last=days[-1]))
            received = collect_quotes_range(settings, days)
            show(dict(stage='quotes_received', rows={d: len(value[0]) for d, value in received.items()}))
        return 0
    release = (run(settings, through=args.through, retry_day=args.retry_day, recheck_from=args.recheck_from, notify=show)
               if args.command == 'update' else latest(settings))
    if not release:
        show({'status': '尚无盘后发布'})
        return 0
    result = dict(as_of=release['as_of'], sessions=len(release['dates']), latest_day=release['summary'][-1],
                  pending=[s['trade_date'] for s in release['summary'] if s['retry_pending']])
    show(result)
    return 0


if __name__ == '__main__':
    sys.exit(main())
