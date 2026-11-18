"""Run the two pre-registered early-history samples using the existing month producer."""
import argparse
import json
from dataclasses import replace
import duckdb
import numpy as np
import pandas as pd

import _bootstrap
from quant_core.config import load_settings
from quant_core.history_plan import make_history_plan, save_history_plan
from quant_core.history_runner import open_history, resume_history, run_history
from quant_core.market_month import (DiscoverySession,file_reference,immutable_report,make_market_price_plan,
                                    read_json_reference)
from quant_core.bulk_month import MonthProvider
from quant_core.identity_alias import OLD, ALIAS, make_resolution
from quant_core.lake import Lake
from quant_core.locking import exclusive_file_lock
from quant_core.market_period import month_bounds
from quant_core.replay_inputs import FrozenReader


def review(settings,period):
    from quant_core.cross_storage import read_core_reference
    from quant_core.post_open_core import build_open_core
    ident=period.replace('-','')
    with duckdb.connect(str(settings.state/f'history_{ident}_{ident}_v1.duckdb'),read_only=True) as con:
        chosen=json.loads(con.execute('SELECT selection FROM history_months WHERE period=?',[period]).fetchone()[0])
        calls=con.execute('SELECT count(*) FROM collection_calls').fetchone()[0]
    reader=FrozenReader(settings)
    core=chosen['core_reference']
    tables,q=read_core_reference(settings,core)
    refs=[]
    size=0
    for source in {v['batch_id']:v for v in q['inputs']}.values():
        meta=reader.json(dict(path=source['manifest_path'],sha256=source['manifest_sha256']))
        size+=reader.file(dict(path=meta['parquet_path'],sha256=meta['parquet_sha256'])).stat().st_size
        if meta['method']=='get_stock_daily_post':
            refs.append(dict(method=meta['method'],params=meta['params'],record={
                k:meta[k] for k in ('batch_id','request_key','method','fetched_at')}|
                {k:source[k] for k in ('manifest_path','manifest_sha256')}))
    _,opened=build_open_core(settings,core,refs)
    data=tables['daily_prices'].merge(tables['status_daily'][['stock_code','trade_date','is_st','is_suspended']],
                                      on=['stock_code','trade_date'],validate='one_to_one')
    trading=data.loc[data.is_st.eq(False)&data.is_suspended.eq(False)&data.pre_close.gt(0)]
    if period=='2020-08':
        gem=trading.loc[trading.stock_code.str.startswith('300')]
        samples=[('GEM_before_Aug24',gem.loc[gem.trade_date.lt('2020-08-24')],.10),
                 ('GEM_since_Aug24',gem.loc[gem.trade_date.ge('2020-08-24')],.20)]
    else:
        samples=[('ordinary_non_ST',trading,.10)]
    limits={}
    for name,rows,rate in samples:
        ok=(abs(rows.limit_up-rows.pre_close*(1+rate))<=.005001)&(abs(rows.limit_down-rows.pre_close*(1-rate))<=.005001)
        limits[name]=dict(rows=len(rows),both_limits_match=int(ok.sum()),other_or_missing=int((~ok).sum()))
    result=dict(period=period,core=core,price_plan=chosen['price_plan'],exchange_days=len(q['daily_coverage']),
        stocks=q['historical_stock_count'],rows=q['expected_security_days'],missing=q['missing_key_counts'],
        known_later_delisted=len(q['known_later_delisted_coverage']),identity_warnings=q['identity_warning_rows'],
        verified_open=opened['verified_open_rows'],open_pass=opened['financial_pass'],suspended=int(data.is_suspended.eq(True).sum()),
        history_business_calls=calls,core_input_parquet_bytes=size,price_limits=limits,research_ready=False)
    target=immutable_report(settings,'selection_pilot_review',result)
    print(json.dumps(dict(report=file_reference(settings,target),**result),ensure_ascii=False))


def verify_alias(settings, bootstrap_ref, allow_http):
    bootstrap=read_json_reference(settings,bootstrap_ref)
    discovery=DiscoverySession(settings,bootstrap,max_new_calls=0,authorize_new_requests=False).run()
    plan,_=make_market_price_plan(settings,bootstrap,discovery,settings.warehouse/bootstrap_ref['path'])
    parent=file_reference(settings,immutable_report(settings,'market_month_prices',plan))
    start,end=month_bounds(plan['period'])
    refs=[]
    scoped=replace(settings,catalog=settings.state/'selection_identity_probes.duckdb')
    with exclusive_file_lock(scoped.catalog.with_suffix('.lock')), Lake(scoped) as lake, MonthProvider(settings,plan,allow_http=allow_http) as provider:
        for code in (OLD,ALIAS):
            for method,fields in [('get_stock_daily',[]),('get_stock_daily_post',plan['post_fields'])]:
                params=dict(symbol=[code],start_date=start,end_date=end,st=True,indicator='',fields=fields)
                provider.approve(dict(method=method,params=params))
                record=lake.cached(method,params)
                if not record:
                    raw=provider.fetch(method,params)
                    record=lake.save_raw(method,params,raw,provider.meta,provider.sensitive_values)
                refs.append(dict(kind='lake',record=record,method=method,params=params))
    official=dict(path='reports/official_identity_evidence_460375370f6fb5f6148a8ae2c2eab607478dd81ba9d1bc433244073fd590371f.json',
                  sha256='ba11dd267f259280e72e1d18acf337f096d72450e683073c0e65f7ef1d30b575')
    resolution=make_resolution(settings,parent,official,refs)
    return file_reference(settings,immutable_report(settings,'selection_pilot_alias',resolution))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('period', choices=['2018-10', '2020-08'])
    parser.add_argument('--write', action='store_true')
    parser.add_argument('--https-only', action='store_true')
    parser.add_argument('--review', action='store_true')
    args = parser.parse_args()
    settings = load_settings()
    if args.review:
        review(settings,args.period)
        return
    # 重用已核验的单位与生命周期证据，两个月分别登记，不加入旧 70 个月发布。
    seed_hash = '654bca6df4a3777c473ed5455d6b860e7f9ea2c561910e95b89e3a27f4e3802c'
    original = read_json_reference(settings, dict(path=f'reports/history_seeds_{seed_hash}.json',
         sha256='2b6f39cf96e5b2f6867985f2910a61e2801be0a5e51d9d51c336a6f7217896ce'))
    seeds = {key: original[key] for key in ('unit_contract','lifecycle_evidence')}
    plan = make_history_plan(settings, seeds, start=args.period, end=args.period)
    if not args.write:
        print(plan['history_id'],plan['fingerprint'])
        return
    path = save_history_plan(settings, plan)
    job = 'month:' + args.period
    with open_history(settings, plan) as store:
        before=store.jobs()[job]
    if before['state']=='PAUSED' and before['reason']=='confirmed_code_backfill':
        reference=verify_alias(settings,before['payload']['bootstrap'],not args.https_only)
        resume_history(settings,plan,job,identity_resolution=reference)
    result = run_history(settings, plan, selected_jobs=[job], post_open=True, allow_http=not args.https_only)
    with open_history(settings, plan) as store:
        status = store.jobs()[job]
    print(json.dumps(dict(plan=path.name,state=status['state'],stop=result.get('stopped_reason')),ensure_ascii=False))
    if status['state'] not in ('COMPLETED','REUSED'):
        raise SystemExit(2)


if __name__ == '__main__':
    main()
