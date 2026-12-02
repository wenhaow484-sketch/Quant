"""沪深盘后数据更新、低成交金额排名及昨日榜单评价。plan 和 status 只读。"""
import argparse
import json
import sys

import _bootstrap
from quant_core.closing_update import _session_groups, latest, plan, run
from quant_core.config import load_settings
from quant_core.stock_names import annotate, names_for_display, publish_names
from quant_core.stock_pools import MAIN, FULL, LABELS


def show(value):
    print(json.dumps(value, ensure_ascii=False, allow_nan=False), flush=True)


def selection_status(settings, archive, through=None):
    if not archive:
        return {'status': '尚无盘后榜单'}
    from quant_core.closing_holdings import holding_report
    from quant_core.closing_selection import read_day
    from quant_core.lab_store import LabStore
    day = max((d for d in archive['days'] if not through or d <= through), default=None)
    if day is None:
        return {'status': '所选截止日尚无盘后榜单'}
    signal, review = read_day(settings, archive, day)
    holdings, checks = holding_report(LabStore(settings), archive, signal, review)
    names = names_for_display(settings)
    def notes(records):
        return [r | {'display':annotate(r['stock_code'],names)} for r in records]
    return dict(pool=LABELS[archive.get('pool', FULL)],signal_date=signal['signal_date'], next_session=signal['next_session'], sealed_at=signal['sealed_at'], timing=signal['timing'],
                ranked=signal['ranked'], top=[r['stock_code'] for r in signal['top']],
                top_display=[annotate(r['stock_code'],names) for r in signal['top']],
                holdings_effective=holdings['effective_day'] if holdings else None, holdings=notes(checks),
                previous_date=review['signal_date'] if review else None,
                previous_mark=review['summary'] if review else None,
                previous_rows=notes(review['rows']) if review else [],
                previous_sealed_before_open=review['sealed_before_open'] if review else None)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('command', choices=['plan', 'status', 'receive-quotes', 'update', 'predict'])
    parser.add_argument('--through', help='截至已收盘日期，默认北京时间最近收盘日')
    parser.add_argument('--retry-day', help='明确复核一个已发布交易日')
    parser.add_argument('--recheck-from', help='从指定交易日起以当前规则复核，以新版本发布')
    parser.add_argument('--pool',choices=['both',MAIN,FULL],default='both',help='盘后排名范围，默认两份')
    args = parser.parse_args()
    settings = load_settings()
    if args.command == 'predict':
        from quant_core.closing_selection import publish_pools
        archives = publish_pools(settings, through=args.through, pool=args.pool)
        publish_names(settings)
        show({k:selection_status(settings,v,args.through) for k,v in archives.items()})
        return 0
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
    if args.command == 'status':
        import duckdb
        from quant_core.closing_selection import latest as latest_selection
        from quant_core.published_experiments import PublicationReader
        pools = [MAIN,FULL] if args.pool=='both' else [args.pool]
        result['selections'] = {k:selection_status(settings,latest_selection(settings,k),args.through) for k in pools}
        result['selection'] = result['selections'][pools[0]]
        names = names_for_display(settings)
        path = PublicationReader(settings).file(release['days'][release['as_of']]['data'])
        with duckdb.connect() as db:
            codes = [row[0] for row in db.execute('SELECT stock_code FROM read_parquet(?)', [str(path)]).fetchall()]
        result['display_names'] = dict(date=release['as_of'],matched=sum(bool(names.get(c)) for c in codes),
                                       total=len(codes),historical_matched=sum(map(bool,names.values())),historical_total=len(names))
    show(result)
    return 0


if __name__ == '__main__':
    sys.exit(main())
