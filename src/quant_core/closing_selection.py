"""Freeze the admitted low-amount ranking at each close and mark yesterday's list."""
import json
from functools import lru_cache
from pathlib import Path

import duckdb
import numpy as np
import pandas as pd

from . import closing_update
from .datasets.daily import anchor_ids, apply_identity
from .config import PROJECT_ROOT
from .forward_campaign import auction_cutoff, close_available
from .lab_store import digest
from .infra.hashing import sha256
from .infra.artifacts import utc_now
from .locking import exclusive_file_lock
from .infra.parquet import save_partition
from .infra.publication import update_pointer, write_object
from .market_formula import INTERPRETER_SHA256, compile_formula, evaluate_formula
from .infra.publication import PublicationReader
from .stock_pools import FULL, MAIN, LABELS, pool_ranks


KIND = 'low_amount_closing_v1'
FACTOR = 'mine_traded_money'
PIN = PROJECT_ROOT / 'research/factors/factor_mining_release_20261122.json'
SIGNAL_COLUMNS = ['stock_code', 'trade_date', 'entry_candidate', 'identity_warning', 'is_st',
                  'is_suspended', 'trade_status_native', 'units_verified', 'amount_cny']
PRICE_COLUMNS = ['stock_code', 'trade_date', 'identity_warning', 'is_suspended', 'trade_status_native',
                 'open', 'close', 'pre_close', 'limit_up', 'volume_shares']


def _folder(settings, pool):
    if pool not in LABELS:
        raise ValueError('未知盘后股票池')
    base = settings.reports / KIND
    return base if pool == FULL else base / pool


def latest(settings, pool=FULL):
    path = _folder(settings, pool) / 'current.json'
    if not path.exists():
        return None
    ref = json.loads(path.read_bytes())
    archive = PublicationReader(settings).json(ref)
    if (archive['kind'] != KIND or archive.get('pool', FULL) != pool or not archive['days']
            or archive['as_of'] != max(archive['days'])):
        raise ValueError('盘后选股发布清单无效')
    return archive | {'release': ref}


def rank_close(formula, window, sessions):
    """The same formula interpreter, eligibility and exact-tie order as the single-factor study."""
    if len(sessions) != formula.lookback + 1:
        raise ValueError('成交额回看窗口不足')
    frame = window.assign(entry_candidate=(window.entry_candidate.eq(True) & window.is_st.eq(False)
                          & window.is_suspended.eq(False) & window.identity_warning.eq(False)).fillna(False))
    values = evaluate_formula(formula, frame, sessions)
    ranks = values.loc[values.trade_date.eq(pd.Timestamp(sessions[-1])),
                       ['security_id', 'stock_code', 'value', 'status']].rename(columns={'value': 'score'})
    ranks = ranks.sort_values(['score', 'security_id'], ascending=[False, True], ignore_index=True)
    if ranks.empty or ranks.stock_code.duplicated().any():
        raise ValueError('盘后排名证券日无效')
    ranks['rank'] = pd.Series(np.arange(1, len(ranks) + 1), dtype='Int64').where(ranks.score.notna())
    ranks['mean_amount_cny'] = np.exp(-ranks.score)
    return ranks


def mark_previous(top, bars):
    """Price observations for the original picks; suspended/missing/identity-mismatched names keep their places."""
    if bars.stock_code.duplicated().any():
        raise ValueError('收益报价证券重复')
    has_sid_col = 'security_id' in bars.columns
    quotes = bars.set_index('stock_code')
    rows = []
    for pick in top:
        code = pick['stock_code']
        pick_sid = pick.get('security_id')
        row = dict(stock_code=code, rank=pick['rank'], intraday=None, daily=None, quote_state='missing')
        if code in quotes.index:
            bar = quotes.loc[code]
            sid_mismatch = (
                pick_sid is not None
                and has_sid_col
                and (pd.isna(bar.security_id) or str(bar.security_id) != str(pick_sid))
            )
            if sid_mismatch or pd.isna(bar.identity_warning) or bar.identity_warning:
                row['quote_state'] = 'identity_pending'
            elif pd.isna(bar.is_suspended) or pd.isna(bar.trade_status_native):
                row['quote_state'] = 'status_pending'
            elif bar.is_suspended or bar.trade_status_native != '0':
                row['quote_state'] = 'suspended'
            elif pd.isna(bar.volume_shares) or bar.volume_shares <= 0:
                row['quote_state'] = 'volume_pending'
            else:
                for key, base in [('intraday', bar.open), ('daily', bar.pre_close)]:
                    if pd.notna(base) and np.isfinite(base) and base > 0 and pd.notna(bar.close) and np.isfinite(bar.close) and bar.close > 0:
                        row[key] = float(bar.close / base - 1)
                row['quote_state'] = 'quoted' if row['intraday'] is not None and row['daily'] is not None else 'price_pending'
                if pd.notna(bar.open) and pd.notna(bar.limit_up) and bar.limit_up > 0 and bar.open >= bar.limit_up - .000001:
                    row['quote_state'] = 'limit_up_open'
        rows.append(row)
    summary = {}
    for key in ('intraday', 'daily'):
        valid = [r[key] for r in rows if r[key] is not None]
        summary[key] = dict(valid=len(valid), mean=float(np.mean(valid)) if valid else None,
                            advances=sum(v > 0 for v in valid))
    return dict(rows=rows, summary=summary)


def _read(reader, ref, columns=None):
    projection = '*' if columns is None else ','.join('"' + str(c).replace('"', '""') + '"' for c in columns)
    with duckdb.connect() as con:
        return con.execute(
            f'SELECT {projection} FROM read_parquet(?, hive_partitioning=false)',
            [str(reader.file(ref))],
        ).df()


class ClosingInputs:
    def __init__(self, settings, close, task):
        self.reader = PublicationReader(settings)
        self.close = close
        pins = json.loads(PIN.read_bytes())
        admission = self.reader.json(pins['admission'])
        if FACTOR not in admission['admitted'] or admission['protocol']['market'] != pins['market']:
            raise ValueError('低成交金额缺少已入库版本')
        expression = admission['factors'][FACTOR]['expression']
        self.formula = compile_formula(expression)
        if expression != '-log(rolling_mean(amount_cny,20))':
            raise ValueError('低成交金额公式与本期盘后排名契约不同')
        self.contract = dict(factor=FACTOR, admission=pins['admission'], expression=expression,
                             interpreter=INTERPRETER_SHA256, producer=sha256(Path(__file__)))
        market = self.reader.json(close['baseline'])
        self.history = {d: part['data'] for part in market['months'].values() for d in part['calendar']
                        if d < close['tracking_from']}
        self.sessions = sorted(self.history) + task['dates']
        if not self.history:
            raise ValueError('盘后排名缺少历史行情锚点')
        anchor_day = max(self.history)
        self.anchor = self.history[anchor_day]
        anchor = _read(self.reader, self.anchor, ['trade_date', 'stock_code', 'security_id', 'identity_warning'])
        anchor = anchor.loc[anchor.trade_date.eq(pd.Timestamp(anchor_day)) & anchor.identity_warning.eq(False)]
        self.ids = anchor.set_index('stock_code').security_id
        if not self.ids.index.is_unique or self.ids.isna().any():
            raise ValueError('盘后排名身份锚点不唯一或缺失')
        self.daily = lru_cache(maxsize=self.formula.lookback + 2)(self._daily)
        self.month = lru_cache(maxsize=3)(self._month)

    def _daily(self, day):
        entry = self.close['days'].get(day)
        if entry is None:
            raise ValueError('盘后排名缺少交易日行情 ' + day)
        frame = _read(self.reader, entry['data'], SIGNAL_COLUMNS)
        if len(frame) != entry['summary']['securities'] or not frame.trade_date.eq(pd.Timestamp(day)).all():
            raise ValueError('排名输入与盘后名单不符 ' + day)
        # Use the accepted market's stable identities across the boundary. New ordinary codes
        # follow the market contract; a missing session always breaks the rolling window.
        frame['security_id'] = frame.stock_code.map(self.ids).fillna(frame.stock_code)
        frame['post_chain'] = None  # The amount-only formula has no adjusted-price dependency.
        return frame

    def _month(self, month):
        day = next(d for d in self.history if d.startswith(month))
        return _read(self.reader, self.history[day], SIGNAL_COLUMNS + ['security_id', 'post_chain'])

    def ranking(self, day):
        end = self.sessions.index(day) + 1
        dates = self.sessions[max(0, end - self.formula.lookback - 1):end]
        sources, frames = {}, []
        for d in dates:
            if d in self.history:
                month = self.month(d[:7])
                frames.append(month.loc[month.trade_date.eq(pd.Timestamp(d))])
                sources[d[:7]] = self.history[d]
            else:
                frames.append(self.daily(d))
                sources[d] = self.close['days'][d]['data']
        if any(f.empty for f in frames):
            raise ValueError('排名输入缺少完整交易日 ' + day)
        ranks = rank_close(self.formula, pd.concat(frames, ignore_index=True), dates)
        return ranks, dict(window=dates, partitions=sources, identity_anchor=self.anchor)


def _following(settings, day, calendar_ref):
    year = int(day[:4])
    for y in (year, year + 1):
        try:
            sessions, _ = closing_update._calendar(settings, calendar_ref, y, False)
        except ValueError as exc:
            if str(exc) == f'closing_calendar_not_received_{year + 1}':
                return None
            raise
        later = sessions[sessions > pd.Timestamp(day)]
        if len(later):
            return later[0].date().isoformat()
    return None


def _freeze(settings, inputs, day, next_day, calendar):
    ranks, sources = inputs.ranking(day)
    sources.update(calendar=calendar, contract=inputs.contract)
    path = settings.mart / KIND / day / (digest(sources) + '.parquet')
    data = save_partition(settings, ranks, path)
    return _seal(settings, FULL, day, next_day, sources, data, ranks, inputs.close['published_at'])


def _seal(settings, pool, day, next_day, sources, data, ranks, available):
    top = ranks.loc[ranks['rank'].le(10), ['rank', 'stock_code', 'security_id', 'score', 'mean_amount_cny']]
    stamp = utc_now()
    if pd.Timestamp(stamp) < close_available(day) or pd.Timestamp(stamp) < pd.Timestamp(available):
        raise ValueError('行情发布或收盘时间晚于实际生成时间')
    deadline = auction_cutoff(next_day) if next_day else None
    timing = ('calendar_pending' if deadline is None else
              'before_open' if pd.Timestamp(stamp) < deadline else 'reconstructed')
    signal = dict(signal_date=day, sealed_at=stamp, next_session=next_day, timing=timing, sources=sources,
                  rows=len(ranks), ranked=int(ranks.score.notna().sum()), top=top.to_dict('records'), data=data)
    if pool != FULL:
        signal['pool'] = pool
    return write_object(settings, _folder(settings, pool) / 'signals', signal)


def _review(reader, folder, day, previous_day, signal_ref, quotes_ref):
    signal = reader.json(signal_ref)
    if signal['signal_date'] != previous_day or signal['next_session'] not in (None, day):
        raise ValueError('待评价名单与上一交易日不一致')
    bars = _read(reader, quotes_ref)
    if signal.get('sources', {}).get('identity_anchor'):
        bars = apply_identity(bars, anchor_ids(reader, signal['sources']['identity_anchor']))
    bars = bars[PRICE_COLUMNS + (['security_id'] if 'security_id' in bars else [])]
    if bars.empty or not bars.trade_date.eq(pd.Timestamp(day)).all():
        raise ValueError('昨日榜单的评价行情日期无效')
    result = mark_previous(signal['top'], bars)
    result.update(trade_date=day, signal_date=previous_day, signal=signal_ref, quotes=quotes_ref,
                  sealed_before_open=pd.Timestamp(signal['sealed_at']) < auction_cutoff(day))
    return write_object(reader.settings, folder / 'reviews', result)


def publish(settings, *, through=None):
    """Use received data only. Publish missed dates in order. Never replace an issued list."""
    folder = settings.reports / KIND
    with exclusive_file_lock(folder / 'publish.lock', timeout=10):
        task = closing_update.plan(settings, through=through)
        close = closing_update.latest(settings)
        if not close or not task['dates'] or task['dates'][-1] not in close['days']:
            raise ValueError('最近已收盘交易日的行情尚未发布')
        old = latest(settings)
        entries = dict(old['days']) if old else {}
        calendar = task['dates']
        # Bootstrap just yesterday and today. Once active, catch up every exchange session.
        start = min(entries) if entries else calendar[max(0, len(calendar) - 2)]
        inputs = None
        reader = PublicationReader(settings)
        for i, day in enumerate(calendar):
            if day < start:
                continue
            if day not in close['days']:
                raise ValueError('盘后排名缺少交易日行情 ' + day)
            entry = dict(entries.get(day, {}))
            if 'signal' not in entry:
                inputs = inputs or ClosingInputs(settings, close, task)
                cal = task['calendars'][day[:4]]
                following = calendar[i+1] if i+1 < len(calendar) else _following(settings, day, cal)
                entry['signal'] = _freeze(settings, inputs, day, following, cal)
            previous_day = calendar[i-1] if i else None
            prior = entries.get(previous_day, {}).get('signal')
            quotes = close['days'][day]['data']
            if prior and (entry.get('evaluated_quotes') != quotes or not entry.get('review')):
                entry['review'] = _review(reader, folder, day, previous_day, prior, quotes)
                entry['evaluated_quotes'] = quotes
            if entry != entries.get(day):
                entries[day] = entry
                value = dict(kind=KIND, as_of=max(entries), days=entries)
                update_pointer(folder / 'current.json', write_object(settings, folder / 'releases', value))
        return latest(settings)


def publish_pools(settings, *, through=None, pool='both'):
    if pool not in (*LABELS, 'both'):
        raise ValueError('未知盘后股票池')
    full = publish(settings, through=through)
    if pool == FULL:
        return {FULL: full}
    folder = _folder(settings, MAIN)
    reader = PublicationReader(settings)
    close = closing_update.latest(settings)
    with exclusive_file_lock(folder / 'publish.lock', timeout=10):
        old = latest(settings, MAIN)
        days = dict(old['days']) if old else {}
        calendar = sorted(close['days'])
        for i, day in enumerate(calendar):
            if day not in full['days'] or (through and day > through):
                continue
            entry = dict(days.get(day, {}))
            if 'signal' not in entry:
                parent = full['days'][day]['signal']
                signal = reader.json(parent)
                ranks = pool_ranks(_read(reader, signal['data']), MAIN)
                sources = signal['sources'] | dict(full_signal=parent, pool=MAIN, pool_contract='shsz_ordinary_except_star_v1')
                path = settings.mart / KIND / MAIN / day / (digest(sources) + '.parquet')
                data = save_partition(settings, ranks, path)
                entry['signal'] = _seal(settings, MAIN, day, signal['next_session'], sources, data, ranks, signal['sealed_at'])
            previous = calendar[i-1] if i else None
            prior = days.get(previous, {}).get('signal')
            quotes = close['days'][day]['data']
            if prior and (entry.get('evaluated_quotes') != quotes or not entry.get('review')):
                entry['review'] = _review(reader, folder, day, previous, prior, quotes)
                entry['evaluated_quotes'] = quotes
            if days.get(day) != entry:
                days[day] = entry
                archive = dict(kind=KIND, pool=MAIN, as_of=max(days), days=days)
                update_pointer(folder/'current.json', write_object(settings, folder/'releases', archive))
        scoped = latest(settings, MAIN)
    return {MAIN: scoped, FULL: full} if pool == 'both' else {MAIN: scoped}


def read_day(settings, archive, day):
    reader = PublicationReader(settings)
    entry = archive['days'][day]
    signal = reader.json(entry['signal'])
    if signal['signal_date'] != day or signal.get('pool', FULL) != archive.get('pool', FULL):
        raise ValueError('盘后榜单日期不一致')
    review = reader.json(entry['review']) if entry.get('review') else None
    if review and (review['trade_date'] != day or archive['days'][review['signal_date']]['signal'] != review['signal']):
        raise ValueError('昨日榜单评价绑定的版本不一致')
    return signal, review


def read_ranks(settings, signal):
    return _read(PublicationReader(settings), signal['data'], ['stock_code', 'security_id', 'rank', 'status'])
