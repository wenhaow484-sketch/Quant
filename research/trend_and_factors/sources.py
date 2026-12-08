"""Build historical ChiNext partitions beside the previously frozen main-board observations."""
from __future__ import annotations

import argparse
from pathlib import Path
import sys

import numpy as np
import pandas as pd

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
OLD = ROOT / 'research' / 'small_capital_returns'
sys.path.insert(0, str(OLD))
from common import FLAGS, KEY, LAST, RECENT, STUDY, PublicationReader, data_api, fingerprint, json_new, load_settings, old_inputs, read_frame, read_json, sha256
from prepare import AUCTION, POOL, QUOTE, minute_caps, normalize, rolling, save_part
from quant_core.capacity_inputs import listed_sessions, listing_evidence
from quant_core.research_stats import validate_economic_formula
from quant_core.universe_rules import eligible_universe

OUT = ROOT / 'outputs' / 'trend_and_factors'
CACHE = ROOT / '.tmp' / 'trend_and_factors'
BASE = STUDY / 'b4e5e93396de174b'


def original(lane):
    pin = read_json(BASE / 'receipt.json')['inputs'][lane]
    path = ROOT / '.tmp' / 'small_capital_returns' / pin['dir'] / 'manifest.json'
    if sha256(path) != pin['sha256']:
        raise ValueError('上一版输入与已交付结果不一致')
    return path, read_json(path)


def growth(f):
    return f.loc[f.stock_code.str.fullmatch(r'30\d{4}\.SZ', na=False)].copy()


def auction(reader, refs):
    parts = []
    for d, ref in sorted(refs.items()):
        doc = reader.json(ref)
        f = normalize(data_api.read_pinned_parquet(reader.file(doc['data']), columns=[*KEY, 'stock_code', 'status', *AUCTION]))
        if len(f) != doc['expected'] or doc['trade_date'] != d or not f.trade_date.eq(d).all():
            raise ValueError('竞价核验失败 ' + d)
        f = growth(f)
        f.loc[~f.status.eq('traded'), AUCTION] = np.nan
        f.loc[f.status.eq('no_trade'), AUCTION[1:]] = 0.
        parts.append(f.drop(columns='status'))
    return pd.concat(parts, ignore_index=True) if parts else None


def source_month(reader, market, close, month, ref, minimal=False):
    cols = ['pre_close', 'limit_up', 'limit_down']
    quote = ['open', 'high', 'low', 'close', 'volume_shares', 'amount_cny']
    if month in market['months']:
        item = market['months'][month]
        f = growth(normalize(data_api.read_pinned_parquet(reader.file(item['data']), columns=[*KEY, 'stock_code', *([] if minimal else FLAGS+quote)])))
        core = item['source']['base_core']; native = []
        for file in reader.json(core['manifest'])['files']:
            if file['table'] == 'daily_prices':
                path = reader.file({'path':(Path(core['root']) / file['path']).as_posix(), 'sha256':file['sha256']})
                native.append(growth(normalize(data_api.read_pinned_parquet(path, columns=['stock_code', 'trade_date', *cols]))))
        f = f.merge(pd.concat(native), on=['stock_code','trade_date'], how='left', validate='one_to_one')
        if minimal:
            return f
        fin = ref['meta']['finance']
        if fin:
            names = {'vendor_log_market_cap':'size','parent_earnings_yield_ttm':'ep','ordinary_book_to_vendor_market_cap':'bp'}
            funds = normalize(data_api.read_pinned_parquet(reader.file(fin), columns=[*KEY, *names])).rename(columns=names)
            f = f.merge(funds, on=KEY, how='left', validate='one_to_one')
        else:
            f[['size','ep','bp']] = np.nan
        a = auction(reader, ref['meta']['auction'])
        if a is not None:
            f = f.merge(a, on=[*KEY,'stock_code'], how='left', validate='one_to_one')
        else:
            f[AUCTION] = np.nan
    else:
        a = auction(reader, ref['meta']['auction'])
        more = [] if minimal else [*FLAGS,*quote,'market_cap_cny','ep','bp','finance_checked','disclosure_date']
        parts = [growth(normalize(data_api.read_pinned_parquet(reader.file(close['days'][d]['data']),
                 columns=['stock_code','trade_date',*cols,*more]))) for d in ref['meta']['days']]
        f = pd.concat(parts).merge(a, on=['stock_code','trade_date'], how='left',validate='one_to_one')
        if f.security_id.isna().any():
            raise ValueError('盘后股日缺少已核对的身份')
        if not minimal:
            f['size'] = np.log(f.market_cap_cny.where(f.market_cap_cny.gt(0)))
            valid = f.finance_checked.eq(True) & pd.to_datetime(f.disclosure_date).lt(pd.to_datetime(f.trade_date))
            f.loc[~valid, ['ep','bp']] = np.nan
    return f


def build(lane):
    validate_economic_formula('-rolling_mean(amount_cny, 20)')
    dm, daily = original('daily'); mm, minute = original('minutes')
    reader = PublicationReader(load_settings()); prior = old_inputs()
    market = reader.json(prior['market']); close = reader.json(prior['closing'])
    code = {str(f.name):sha256(f) for f in (Path(__file__), OLD/'prepare.py', OLD/'common.py')}
    ident = {'lane':lane, 'main_daily':sha256(dm), 'main_minute':sha256(mm), 'code':code}
    root = CACHE / (lane + '-' + fingerprint(ident)[:16]); root.mkdir(parents=True, exist_ok=True)
    result = root / 'manifest.json'
    if result.is_file():
        doc = read_json(result)
        if doc['inputs'] != ident or any(sha256(root / v['file']) != v['sha256'] for v in doc['months'].values()):
            raise ValueError('创业板分区哈希错误')
        return result
    calendar, listed = listing_evidence(reader, market, '2026-10')
    days = pd.Index(sorted(set(calendar) | set(prior['calendar'])))
    tail = pd.DataFrame(); parts = {}
    for month, ref in daily['months'].items():
        if lane == 'minutes' and month not in minute['months']:
            continue
        f = source_month(reader, market, close, month, ref, minimal=lane=='minutes')
        if f.duplicated(KEY).any() or set(f.trade_date) != set(ref['meta']['days']):
            raise ValueError('创业板日期或身份不唯一 ' + month)
        if lane == 'minutes':
            refs = minute['months'][month]['meta']['minutes']; groups = dict(tuple(f.groupby('trade_date', sort=False)))
            out = pd.concat([minute_caps(reader,d,pin,groups[d]) for d,pin in sorted(refs.items()) if RECENT <= d <= LAST], ignore_index=True)
        else:
            f['session'] = days.get_indexer(f.trade_date)
            f['listed_sessions'] = listed_sessions(f,days,listed)
            f['mark_ok'] = (f.identity_warning.eq(False) & f.units_verified.eq(True) & f.is_suspended.eq(False)
                            & f.trade_status_native.astype(str).eq('0')).fillna(False)
            ok = f.mark_ok & f.close.gt(0) & f.volume_shares.gt(0) & f.amount_cny.gt(0)
            f['amt'] = f.amount_cny.where(ok)
            f['lr'] = np.log((f.close / f.pre_close.where(f.pre_close.gt(0))).where(ok))
            hist = pd.concat([tail, f[['security_id','session','amt','lr']]], ignore_index=True)
            stats = rolling(hist, f.session.min()); tail = hist.loc[hist.session.ge(f.session.max()-118)].copy()
            f = f.merge(stats, on=['security_id','session'], validate='one_to_one')
            f['eligible'] = eligible_universe(f,POOL) & f.r20.notna()
            f['is_st'] = ~f.is_st.eq(False).fillna(False)
            f.loc[f.auction_price.gt(0) & f.open.sub(f.auction_price).abs().gt(.005), AUCTION] = np.nan
            out = f[[*KEY,'session','stock_code','eligible','mark_ok','is_st',*QUOTE,*AUCTION,'avg_amount_20d_cny','r20','r120','vol60','ep','bp','size']]
        parts[month] = save_part(root,month,out.sort_values(KEY),{'base':ref['sha256'],'days':ref['meta']['days']})
        if month.endswith('-12'):
            print(lane, month, flush=True)
    json_new(result, {'inputs':ident, 'months':parts, 'months_hash':fingerprint(parts)})
    return result


if __name__ == '__main__':
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('lane', choices=('daily','minutes')); p.add_argument('--write', required=True, action='store_true')
    print(build(p.parse_args().lane), flush=True)
