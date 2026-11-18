"""Build a three-momentum signal from dated supplier receipts and a frozen calendar."""
from contextlib import ExitStack
from dataclasses import replace
import hashlib

import duckdb
import numpy as np
import pandas as pd

from .bulk_dataset import IDENTITY_ALERTS
from .experiment_runner import key_bytes
from .experiment_samples import KEYS
from .interface_probe import PandaDataProbeProvider
from .lake import Lake, request_key
from .normalize import _optional_date
from .prediction_archive import aware
from .reference_quality import check_keys, read_raw
from .research_cache import _observations
from .research_dataset import KEY, build_universe, is_shsz_ashare


FACTORS=['mom_5','mom_10','mom_20']
STATE_FIELDS={'get_trade_list':[], 'get_suspended_list':['is_suspended'], 'get_st_list':['is_st']}


def state_requests(days):
    dates=days.strftime('%Y%m%d').tolist()
    requests=[('get_trade_list',dict(date=dates[i:i+3],exchange='SH')) for i in range(0,len(days),3)]
    for month in sorted(set(days.strftime('%Y-%m'))):
        part=days[days.strftime('%Y-%m')==month]
        params=dict(start_date=part[0].strftime('%Y%m%d'),end_date=part[-1].strftime('%Y%m%d'))
        requests.extend((method,params.copy()) for method in ('get_suspended_list','get_st_list'))
    return requests


def price_requests(days,symbols,*,ohlc=False):
    size=min(1000,20000//len(days))
    start,end=days[[0,-1]].strftime('%Y%m%d')
    def request(batch):
        fields=['symbol','date','open','high','low','close'] if ohlc else ['symbol','date','open','close']
        return ('get_stock_daily_post',dict(symbol=list(batch),start_date=start,end_date=end,
                    fields=fields,indicator='',st=True))
    batches=[request(symbols[i:i+size]) for i in range(0,len(symbols),size)]
    # 独立小批检查靠前、中间、尾部证券，防止供应商截断或分批重标度。
    audit=list(symbols[::max(1,len(symbols)//12)][:12])
    if audit and len(symbols)>len(audit):
        batches.append(request(audit))
    return batches


def validate_receipt_request(method, params):
    if method=='get_stock_detail':
        codes=params.get('symbol')
        if (set(params)=={'symbol','date','fields'} and params['fields']==['symbol','listed_date','de_listed_date']
                and isinstance(codes,list) and 0<len(codes)<=100 and len(set(codes))==len(codes)
                and all(is_shsz_ashare(code) for code in codes)):
            pd.to_datetime(params['date'],format='%Y%m%d',errors='raise')
            return
    elif method == 'get_trade_list':
        days=params.get('date')
        if (set(params) == {'date','exchange'} and params['exchange']=='SH' and isinstance(days,list)
                and 1<=len(days)<=3 and sorted(set(days))==days):
            pd.to_datetime(days,format='%Y%m%d',errors='raise')
            return
    elif method in ('get_stock_daily','get_stock_daily_post','get_st_list','get_suspended_list','get_trade_cal'):
        start,end=(pd.to_datetime(params[k],format='%Y%m%d') for k in ('start_date','end_date'))
        keys={'start_date','end_date'}
        if method=='get_trade_cal':
            if (set(params)==keys|{'exchange'} and params['exchange']=='SH' and start.month==1 and start.day==1
                    and end==pd.Timestamp(start.year,12,31)):
                return
        elif (0<=(end-start).days<=65 or (
                method=='get_stock_daily_post' and start<=end<=start+pd.DateOffset(years=5)
                and params.get('fields')==['symbol','date','open','high','low','close']
                and isinstance(params.get('symbol'),list)
                and len(params['symbol'])*((end-start).days+1)<=20000)):
            if method in ('get_st_list','get_suspended_list') and set(params)==keys:
                return
            codes=params.get('symbol')
            if (method in ('get_stock_daily','get_stock_daily_post') and set(params)==keys|{'symbol','fields','st','indicator'}
                    and (params['fields'] in (['symbol','date','open','close'],['symbol','date','open','high','low','close'])
                         or (method=='get_stock_daily' and params['fields']==
                             ['symbol','date','open','high','low','close','limit_up','limit_down','trade_status']))
                    and params['st'] is True
                    and params['indicator']=='' and isinstance(codes,list) and 0<len(codes)<=1000
                    and len(set(codes))==len(codes) and all(is_shsz_ashare(c) for c in codes)):
                return
    raise ValueError('outside_forward_input_scope')


class ForwardProvider(PandaDataProbeProvider):
    def __enter__(self):
        super().__enter__()
        self.meta['scope']='dated_forward_momentum_v1'
        self.max_calls=None
        return self

    def _params(self,method,params):
        validate_receipt_request(method,params)
        return {key: list(value) if isinstance(value,list) else value for key,value in params.items()}


class ReceiptSource:
    """Fetch only the bounded request list built by this producer. Reuse actual verified receipt time."""
    def __init__(self,settings,*,refresh=False):
        self.settings=replace(settings,catalog=settings.state/'forward_receipts_v1.duckdb')
        self.refresh=refresh

    def __enter__(self):
        self.stack=ExitStack()
        try:
            self.lake=self.stack.enter_context(Lake(self.settings))
            self.stack.enter_context(self.lake.writer())
            self.provider=None
            return self
        except BaseException:
            self.stack.close()
            raise

    def fetch(self,requests,*,allow_empty=False):
        rows=[]
        for method,params in requests:
            validate_receipt_request(method,params)
            record=self.lake.cached(method,params)
            if self.refresh or record is None or self.lake.load_meta(record)['empty_response']:
                if self.provider is None:
                    self.provider=self.stack.enter_context(ForwardProvider(self.settings))
                frame=self.provider.fetch(method,params)
                record=self.lake.save_raw(method,params,frame,self.provider.meta,self.provider.sensitive_values)
                if frame.empty and not allow_empty:
                    raise ValueError('empty_supplier_response_'+method)
            rows.append(record)
        return rows

    def __exit__(self,*exc):
        return self.stack.__exit__(*exc)


def observations(reader,records,requests,fields):
    if len(records)!=len(requests):
        raise ValueError('receipt_count_mismatch')
    parts=[]
    for record,(method,params) in zip(records,requests):
        raw,meta=read_raw(reader,record)
        if (meta['method']!=method or meta['params']!=params or record['batch_id']!=meta['batch_id']
                or meta['request_key']!=request_key(method,params)):
            raise ValueError('receipt_scope_mismatch')
        columns=fields[method]
        obs=_observations(raw,meta|{'evidence_id':meta['batch_id']},columns)
        check_keys(obs,KEY)
        if len(obs) and aware(meta['fetched_at']) < obs.trade_date.max().tz_localize('Asia/Shanghai')+pd.Timedelta(hours=15):
            raise ValueError('receipt_precedes_session_close')
        parts.append((method,obs))
    return parts


def get_pool(reader,days,records):
    requests=state_requests(days)
    observed=observations(reader,records,requests,STATE_FIELDS)
    tables={m:pd.concat([f for key,f in observed if key==m],ignore_index=True) for m in STATE_FIELDS}
    for method,table in tables.items():
        check_keys(table,KEY)
        if set(table.trade_date)!=set(days):
            raise ValueError('missing_session_'+method)
    traded=tables['get_trade_list']
    if (traded.assign(exchange=traded.stock_code.str[-2:]).groupby('trade_date').exchange.nunique()!=2).any():
        raise ValueError('missing_exchange')
    coverage=pd.DataFrame(dict(trade_date=days,trade_market_response=True,suspended_market_response=True))
    pool=build_universe(*(tables[m] for m in STATE_FIELDS),coverage,identity_alerts=IDENTITY_ALERTS)
    if pool.membership_overlap.any() or pool[['is_st','is_suspended']].isna().any().any() or pool.identity_warning.any():
        raise ValueError('incomplete_or_conflicting_daily_state')
    if any((pool.stock_code.eq(a['previous_code']) & pool.trade_date.ge(a['effective_date'])).any()
           for a in IDENTITY_ALERTS if a.get('previous_code')):
        raise ValueError('retired_code_in_pool')
    return pool


def identity_requests(reader,deployment,days,pool):
    with duckdb.connect() as con:
        ids=con.execute('SELECT stock_code,security_id FROM read_parquet(?) WHERE trade_date=CAST(? AS DATE)',
                        [str(reader.file(deployment['identity_panel'])),deployment['identity_date']]).df()
    check_keys(ids,['stock_code'])
    current=pool.loc[pool.trade_date.eq(days[-1]) & pool.entry_candidate & ~pool.is_st,'stock_code']
    absent=sorted(set(current)-set(ids.stock_code))
    history=pool.loc[pool.stock_code.isin(absent)].copy()
    history['tradable']=history.in_trade_list & ~history.is_suspended
    pivot=history.pivot(index='stock_code',columns='trade_date',values='tradable')
    full=complete_history(pivot,absent,days)
    required=full.index[full].tolist()
    requests=[('get_stock_detail',dict(symbol=required[i:i+100],date=days[-1].strftime('%Y%m%d'),
                  fields=['symbol','listed_date','de_listed_date'])) for i in range(0,len(required),100)]
    return ids,requests


def listed_identities(reader,deployment,days,requests,records):
    if len(requests)!=len(records):
        raise ValueError('listing_receipts_incomplete')
    result=[]
    for (method,params),record in zip(requests,records):
        raw,meta=read_raw(reader,record)
        if meta['method']!=method or meta['params']!=params or record['batch_id']!=meta['batch_id']:
            raise ValueError('listing_receipt_scope_mismatch')
        check_keys(raw,['symbol'])
        if set(raw.symbol)!=set(params['symbol']):
            raise ValueError('new_listing_identity_unverified')
        for row in raw.assign(de_listed_date=_optional_date(raw.de_listed_date)).itertuples():
            listed=pd.to_datetime(str(row.listed_date),format='mixed',errors='raise')
            if (not pd.Timestamp(deployment['identity_date'])<listed<=days[0] or
                    (pd.notna(row.de_listed_date) and pd.to_datetime(str(row.de_listed_date),format='mixed')<=days[-1])):
                raise ValueError('new_listing_identity_unverified')
            result.append(dict(stock_code=row.symbol,security_id=f'{row.symbol}@{listed:%Y%m%d}'))
    return pd.DataFrame(result,columns=['stock_code','security_id'])


def build_candidates(reader,deployment,days,decision,state_records,price_records,listing_records=()):
    pool=get_pool(reader,days,state_records)
    day=days[-1]
    entries=pool.loc[pool.trade_date.eq(day)&pool.entry_candidate&~pool.is_st,'stock_code'].sort_values()
    symbols=entries.tolist()
    if not symbols:
        raise ValueError('empty_entry_pool')
    reqs=price_requests(days,symbols)
    raw=observations(reader,price_records,reqs,{'get_stock_daily_post':['open','close']})
    batch_count=(len(symbols)-1)//min(1000,20000//len(days))+1
    prices=pd.concat([f for _,f in raw[:batch_count]],ignore_index=True)
    check_keys(prices,KEY)
    if len(raw)>batch_count:
        anchor=raw[-1][1]
        left=prices.loc[prices.stock_code.isin(reqs[-1][1]['symbol'])]
        for a in (left,anchor):
            check_keys(a,KEY)
        cols=KEY+['open','close']
        pd.testing.assert_frame_equal(left[cols].sort_values(KEY).reset_index(drop=True),
            anchor[cols].sort_values(KEY).reset_index(drop=True),check_dtype=False,check_exact=True)
    history=pool.loc[pool.stock_code.isin(symbols)].merge(prices[KEY+['close']],on=KEY,how='left',validate='one_to_one')
    history['close']=pd.to_numeric(history.close,errors='raise')
    trading=history.in_trade_list & ~history.is_suspended
    if (trading & (~np.isfinite(history.close) | history.close.le(0))).any():
        raise ValueError('missing_trading_close')
    matrix=history.pivot(index='stock_code',columns='trade_date',values='close').reindex(index=symbols,columns=days)
    membership=history.assign(tradable=trading).pivot(index='stock_code',columns='trade_date',values='tradable')
    usable=complete_history(membership,symbols,days)
    matrix=matrix.loc[usable]
    ids,needed=identity_requests(reader,deployment,days,pool)
    new_ids=listed_identities(reader,deployment,days,needed,listing_records)
    if not new_ids.empty:
        ids=pd.concat([ids,new_ids],ignore_index=True)
    frame=pd.DataFrame({f'mom_{h}':matrix.iloc[:,-1]/matrix.iloc[:,-1-h]-1 for h in (5,10,20)}).reset_index()
    frame=frame.merge(ids,on='stock_code',how='left',validate='one_to_one')
    if frame.empty or frame.security_id.isna().any() or frame.security_id.duplicated().any():
        raise ValueError('eligible_identity_requires_review')
    if not np.isfinite(frame[FACTORS]).all().all():
        raise ValueError('invalid_momentum')
    all_records=[*state_records,*price_records,*listing_records]
    times=[aware(reader.json(dict(path=r['manifest_path'],sha256=r['manifest_sha256']))['fetched_at']) for r in all_records]
    received=max(times)
    if received<day.tz_localize('Asia/Shanghai')+pd.Timedelta(hours=15):
        raise ValueError('signal_close_not_received')
    frame['trade_date']=day
    frame['feature_available_at']=received
    frame['earliest_decision_at']=decision
    frame=frame.sort_values(KEYS).reset_index(drop=True)
    meta=dict(entry_count=len(entries),candidate_count=len(frame),excluded_history=len(entries)-len(frame),
              candidate_keys_sha256=hashlib.sha256(key_bytes(frame)).hexdigest(),
              retrieval_range=[min(times).isoformat(),received.isoformat()],data_retrieved_at=received.isoformat())
    return frame[KEYS+FACTORS+['feature_available_at','earliest_decision_at']],meta


def complete_history(membership,symbols,days):
    # 可空布尔的 all() 会跳过缺失；上市前或退市后的空格须逐格排除。
    return membership.reindex(index=symbols,columns=days).eq(True).fillna(False).all(axis=1)


def receive_population(settings, reader, plan, days, decision, *, refresh=False):
    with ReceiptSource(settings,refresh=refresh) as provider:
        states = provider.fetch(state_requests(days))
        pool = get_pool(reader,days,states)
        current = pool.loc[pool.trade_date.eq(days[-1]) & pool.entry_candidate & ~pool.is_st]
        _, needed = identity_requests(reader,plan,days,pool)
        listings = provider.fetch(needed)
        prices = provider.fetch(price_requests(days,sorted(current.stock_code)))
    frame, stats = build_candidates(reader,plan,days,decision,states,prices,listings)
    return frame, stats, dict(state_receipts=states, price_receipts=prices, listing_receipts=listings)
