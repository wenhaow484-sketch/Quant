"""Preflight the available opening dates from the selected published prediction."""
from bisect import bisect_right, bisect_left
from functools import lru_cache
from types import SimpleNamespace

import duckdb

from .lab_data import frozen_scores
from .infra.publication import PublicationReader
from .published_experiments import research_sources


@lru_cache(maxsize=64)
def signal_edge(parts, first):
    # 调用方先核验每个分区，缓存键同时含路径与内容摘要。
    paths = [path for path, _ in parts]
    with duckdb.connect() as con:
        sql = 'SELECT '+('min' if first else 'max')+'(trade_date) FROM read_parquet(?)'
        value = con.execute(sql, [paths]).fetchone()[0]
    if value is None:
        raise ValueError('预测边界分区没有信号日')
    return str(value)[:10]


def opening_dates(store, source):
    reader = PublicationReader(store.settings)
    sources = research_sources()
    if source.startswith('local/'):
        _, run, case = source.split('/')
        pred = store.result(run)['results'][int(case)]['prediction']
    else:
        pred = frozen_scores(SimpleNamespace(reader=reader, pins={'price': sources}), source)
    parts = pred['parts']
    edges = []
    for month, first in ((min(parts), True), (max(parts), False)):
        checked = tuple((str(reader.file(ref)), ref['sha256']) for ref in parts[month])
        edges.append(signal_edge(checked, first))
    inputs = reader.json(sources['price_volume_v1']['comparison'])['configuration']['inputs']
    acceptance = reader.json(inputs['acceptance'])
    if not acceptance.get('pass'):
        raise ValueError('预测所属交易日历尚未验收')
    days = sorted(r['trade_date'][:10] for m in acceptance['monthly'].values() for r in m['daily_coverage'])
    # 当日收盘预测供下一交易日开盘使用。
    return days, days[bisect_right(days,edges[0]):bisect_right(days,edges[1])+1]


def validate_interval(calendar, available, start, stop):
    selected = calendar[bisect_left(calendar,start):bisect_right(calendar,stop)]
    if not selected:
        raise ValueError('所选回测区间没有已发布的交易日')
    if not available or selected[0] < available[0] or selected[-1] > available[-1]:
        raise ValueError('回测交易日超出所选预测可用范围，请调整回测开始和结束日期')
