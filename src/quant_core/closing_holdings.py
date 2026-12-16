"""Dated, user-entered holdings in the private workbench; ranks never change positions."""
from datetime import date
import json
import re

import duckdb
import pandas as pd

from .lab_studies import exists
from .infra.artifacts import utc_now
from .research_dataset import is_shsz_ashare
from .stock_pools import allowed, FULL
from . import closing_selection, closing_update
from .closing_freshness import publication_freshness


def parse_codes(text):
    codes = []
    for token in re.split(r'[\s,，、;；]+', text.strip().upper()):
        if not token:
            continue
        code = token
        if re.fullmatch(r'[0-9]{6}', code):
            code += '.SH' if code.startswith('6') else '.SZ'
        if not is_shsz_ashare(code):
            raise ValueError('请输入沪深普通 A 股的六位代码，可带 .SH 或 .SZ 后缀。')
        if code not in codes:
            codes.append(code)
    return sorted(codes)


def holdings_as_of(store, day):
    with store.connection() as con:
        if not exists(con, 'closing_holdings'):
            return None
        item = con.execute('SELECT * FROM closing_holdings WHERE effective_day<=? '
                           'ORDER BY effective_day DESC, id DESC LIMIT 1', (day,)).fetchone()
    return dict(item) | {'codes': json.loads(item['codes'])} if item else None


def save_holdings(store, day, text, previous_id, *, pool=FULL):
    if date.fromisoformat(day).isoformat() != day:
        raise ValueError('持仓生效日期无效')
    codes = parse_codes(text)
    # A submitted form may have been opened before 20:30 or before a newer publication.
    # Re-read both pointers and the calendar at write time; do not trust a rendered button.
    try:
        close = closing_update.latest(store.settings)
        archive = closing_selection.latest(store.settings, pool)
    except (KeyError, TypeError, ValueError, OSError, duckdb.Error) as exc:
        raise ValueError('当前行情或榜单发布无法核验，持仓未保存。') from exc
    freshness = publication_freshness(store.settings, close, archive)
    if day != freshness['editable_day']:
        raise ValueError(f"不能登记 {day} 的持仓。{freshness['message']}")
    with store.connection(True) as con:
        con.execute('CREATE TABLE IF NOT EXISTS closing_holdings (id INTEGER PRIMARY KEY, '
                    'effective_day TEXT NOT NULL, recorded_at TEXT NOT NULL, codes TEXT NOT NULL)')
        # A stale editor cannot overwrite a more recent registration. Empty codes mean confirmed cash.
        saved = con.execute('''INSERT INTO closing_holdings(effective_day, recorded_at, codes)
            SELECT ?,?,? WHERE COALESCE((SELECT id FROM closing_holdings WHERE effective_day<=?
            ORDER BY effective_day DESC,id DESC LIMIT 1),0)=?''',
            (day, utc_now(), json.dumps(codes), day, previous_id)).rowcount
        if saved != 1:
            raise ValueError('持仓已在另一页面变更，请刷新后核对再保存。')


def compare_holdings(snapshot, ranks, previous=None, pool=FULL):
    if snapshot is None:
        return []
    current = ranks.set_index('stock_code')
    prior = previous.set_index('security_id') if previous is not None else None
    prior_codes = previous.set_index('stock_code')['rank'] if previous is not None else None
    if not current.index.is_unique or (prior is not None and (not prior.index.is_unique or not prior_codes.index.is_unique)):
        raise ValueError('持仓对照的排名证券重复')
    rows = []
    for code in snapshot['codes']:
        if not allowed(code, pool):
            rows.append(dict(stock_code=code, rank=None, previous=None, state='outside_permission', reason='outside_permission'))
            continue
        item = current.loc[code] if code in current.index else None
        rank = int(item['rank']) if item is not None and pd.notna(item['rank']) else None
        number = None
        if item is not None and prior is not None and item.security_id in prior.index:
            number = prior.at[item.security_id, 'rank']
        elif item is None and prior_codes is not None:
            number = prior_codes.get(code)
        before = int(number) if pd.notna(number) else None
        if rank is None:
            state = 'unranked'
        elif rank <= 4:
            state = 'inside'
        else:
            state = 'fell_out' if before and before <= 4 else 'outside'
        rows.append(dict(stock_code=code, previous=before, rank=rank, state=state,
                         reason=str(item.status) if item is not None else 'absent_from_pool'))
    return rows


def holding_report(store, archive, signal, review):
    from .closing_selection import read_day, read_ranks
    snapshot = holdings_as_of(store, signal['signal_date'])
    if not snapshot or not snapshot['codes']:
        return snapshot, []
    previous = None
    if review:
        prior, _ = read_day(store.settings, archive, review['signal_date'])
        previous = read_ranks(store.settings, prior)
    return snapshot, compare_holdings(snapshot, read_ranks(store.settings, signal), previous, archive.get('pool', FULL))
