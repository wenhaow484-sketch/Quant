"""Read only the dated market receipts required by committed paper accounts."""
import math

import duckdb
import numpy as np
import pandas as pd

from .forward_inputs import get_pool, observations, state_requests
from .normalize import _optional_date
from .post_open_core import consistent_same_bar_adjustment
from .prediction_archive import actual_now, aware
from .reference_quality import check_keys, read_raw


OHLC = ['open', 'high', 'low', 'close']
EXEC_FIELDS = OHLC + ['limit_up', 'limit_down', 'trade_status']


def finite(value):
    return float(value) if pd.notna(value) and math.isfinite(float(value)) else None


class MarketReceipts:
    def __init__(self, provider, reader, deployment):
        self.provider, self.reader, self.deployment = provider, reader, deployment
        self.references = []

    def fetch(self, requests, *, allow_empty=False):
        records = self.provider.fetch(requests, allow_empty=allow_empty)
        for row in records:
            ref = dict(path=row['manifest_path'], sha256=row['manifest_sha256'])
            if aware(self.reader.json(ref)['fetched_at']) > aware(actual_now()):
                raise ValueError('future_market_receipt')
            if ref not in self.references:
                self.references.append(ref)
        return records

    def prices(self, method, fields, start, end, codes, *, allow_empty=False):
        size = min(500, 20000//((end-start).days+1))
        batches = [codes[i:i+size] for i in range(0, len(codes), size)]
        requests = [(method, dict(symbol=batch, start_date=start.strftime('%Y%m%d'),
                     end_date=end.strftime('%Y%m%d'), fields=['symbol','date',*fields], indicator='', st=True))
                    for batch in batches]
        parts = observations(self.reader, self.fetch(requests, allow_empty=allow_empty), requests, {method:fields})
        frame = pd.concat([part for _, part in parts], ignore_index=True)
        check_keys(frame, ['stock_code','trade_date'])
        return frame.set_index(['stock_code','trade_date'])

    def prior_closes(self, day, codes):
        frame = self.prices('get_stock_daily', ['open','close'], day, day, codes)
        return {code: finite(value) for (code, _), value in frame.close.items()}

    def identities(self, day, codes):
        with duckdb.connect() as con:
            ids = con.execute('SELECT stock_code,security_id FROM read_parquet(?) WHERE trade_date=? AND stock_code IN (SELECT unnest(?))',
                 [str(self.reader.file(self.deployment['identity_panel'])), self.deployment['identity_date'], codes]).fetchall()
        anchored = dict(ids)
        cutoff = pd.Timestamp(self.deployment['identity_date'])
        requests = [('get_stock_detail', dict(symbol=codes[i:i+100], date=day.strftime('%Y%m%d'),
                     fields=['symbol','listed_date','de_listed_date'])) for i in range(0, len(codes), 100)]
        result = {}
        for request, record in zip(requests, self.fetch(requests, allow_empty=True), strict=True):
            raw, meta = read_raw(self.reader, record)
            if meta['method'] != request[0] or meta['params'] != request[1]:
                raise ValueError('shadow_listing_scope_changed')
            if raw.empty:
                continue
            check_keys(raw, ['symbol'])
            if not set(raw.symbol) <= set(request[1]['symbol']):
                raise ValueError('shadow_listing_outside_request')
            for row in raw.assign(de_listed_date=_optional_date(raw.de_listed_date)).itertuples():
                listed = pd.to_datetime(str(row.listed_date), format='mixed', errors='coerce')
                if pd.isna(listed) or listed > day:
                    continue
                if pd.notna(row.de_listed_date) and row.de_listed_date <= day:
                    continue
                result[row.symbol] = (anchored.get(row.symbol) if listed <= cutoff else
                                      f'{row.symbol}@{listed:%Y%m%d}')
        return result

    def market_bars(self, day, prior, codes, anchors):
        """普通价格约束订单，后复权同日 OHLC 验比例，持仓上次估值复查跨日尺度。"""
        if not codes:
            return {}
        dates = pd.DatetimeIndex([day])
        requests = state_requests(dates)
        pool = get_pool(self.reader, dates, self.fetch(requests)).set_index('stock_code')
        identities = self.identities(day, codes)
        ordinary = self.prices('get_stock_daily', EXEC_FIELDS, day, day, codes, allow_empty=True)
        post = self.prices('get_stock_daily_post', OHLC, day, day, codes, allow_empty=True)
        # 只接受含可信旧标记且不跨供应商请求上限的同批后复权序列。
        groups = {}
        for code in codes:
            first = min([prior, *[when for when, _ in anchors.get(code, [])]])
            if day <= first + pd.DateOffset(years=5):
                groups.setdefault(first, []).append(code)
        bars = {}
        for first, group in groups.items():
            series = self.prices('get_stock_daily_post', OHLC, first, day, group, allow_empty=True)
            for code in group:
                key = (code, day)
                if code not in pool.index or key not in ordinary.index or key not in post.index or key not in series.index:
                    continue
                state, plain = pool.loc[code], ordinary.loc[key]
                adjusted = post.loc[key, OHLC].to_numpy(float)
                native = plain[OHLC].to_numpy(float)
                consistent = (np.isfinite(adjusted).all() and np.isfinite(native).all()
                    and (adjusted > 0).all() and (native > 0).all()
                    and np.array_equal(adjusted, series.loc[key, OHLC].to_numpy(float))
                    and consistent_same_bar_adjustment(adjusted[None,:], native[None,:])[0])
                for when, expected in anchors.get(code, []):
                    observed = finite(series.loc[(code, when), 'close']) if (code, when) in series.index else None
                    consistent = consistent and observed is not None and math.isclose(expected, observed, rel_tol=1e-9)
                status = str(plain.trade_status)
                bars[code] = dict(security_id=identities.get(code), identity_warning=bool(state.identity_warning)
                                  or identities.get(code) is None, is_st=bool(state.is_st),
                                  is_suspended=bool(state.is_suspended), trade_status_native='0' if status=='0.0' else status,
                                  open=finite(plain.open), open_post=finite(adjusted[0]), close_post=finite(adjusted[-1]),
                                  open_post_verified=bool(consistent), limit_up=finite(plain.limit_up),
                                  limit_down=finite(plain.limit_down))
        return bars
