"""冻结 ML 财务指标 V4 的发布和只读查询。"""
import argparse
from datetime import date
import json
from pathlib import Path
import re
import sys

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'src'))

import duckdb
from quant_core.infra.cli import parse_command
from quant_core.config import load_settings
from quant_core.csmar_financial import read
from quant_core.ml_finance_gaps import diagnose
from quant_core.ml_finance_history import build_history
from quant_core.ml_finance_panel import FEATURE_NAMES,build_panel
from quant_core.ml_finance_periods import build_periods
from quant_core.ml_finance_plan import PINS,build_plan
from quant_core.ml_finance_results import build_summary
from quant_core.ml_finance_verify import verify
from quant_core.replay_inputs import FrozenReader
from quant_core.style_coverage_sources import bind

QUERIES={'summary':('coverage','summary'),'monthly':('coverage','monthly'),'missing':('coverage','missing'),
         'flags':('coverage','flags'),'examples':('coverage','cases'),'lags':('coverage','fallback_lags'),
         'gaps':('gaps','component_gaps'),'blocked':('gaps','blocked_examples'),'sources':('gaps','source_usage')}


def export(reader,pins,out):
    with duckdb.connect() as con:
        def frame(group,name):
            return con.read_parquet(str(reader.file(reader.json(pins[group])['outputs'][name]))).df()
        months=frame('coverage','monthly').sort_values(['month','pool','factor'])
        summary={'version':'ml_finance_v4','features':FEATURE_NAMES,
                 'hashes':{k:pins[k]['sha256'] for k in ('history','periods','panel','coverage','gaps')}}
        for group,tables in [('coverage',('summary','missing','flags','fallback_lags')),
                             ('gaps',('component_gaps','report_inventory','source_usage','evidence_counts')),
                             ('history',('roa_inventory',)),('periods',('roa_inventory',))]:
            for name in tables:
                data=frame(group,name)
                summary[group+'_'+name]=json.loads(data.to_json(orient='records',force_ascii=False,double_precision=12))
    out.mkdir(parents=True,exist_ok=True)
    for name,body in [('ml_finance_v4_monthly.csv',months.to_csv(index=False,float_format='%.12g',lineterminator='\n')),
                      ('ml_finance_v4_summary.json',json.dumps(summary,ensure_ascii=False,indent=2,allow_nan=False)+'\n')]:
        target=out/name
        if target.exists() and target.read_bytes()!=body.encode('utf8'):
            raise ValueError('aggregate output exists with a different version: '+name)
        if not target.exists():
            with target.open('x',encoding='utf8',newline='\n') as h:
                h.write(body)


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    builds=['build-plan','build-history','build-periods','build-panel','build-summary','build-gaps']
    parser.add_argument('action',choices=[*builds,'verify','export','card','components',*QUERIES])
    parser.add_argument('--pool',choices=['all','price_volume'],default='price_volume')
    parser.add_argument('--month')
    parser.add_argument('--code')
    parser.add_argument('--date',type=date.fromisoformat)
    parser.add_argument('--period',type=date.fromisoformat)
    parser.add_argument('--output-dir',type=Path)
    args=parse_command(parser, read_only=('card', 'components', 'verify', *QUERIES))
    settings=load_settings();r=FrozenReader(settings)
    if args.action=='build-plan':
        print(build_plan(settings))
        return
    p=read(PINS)
    jobs={'build-history':lambda:build_history(settings,p['plan']),
          'build-periods':lambda:build_periods(settings,p['plan'],p['history']),
          'build-panel':lambda:build_panel(settings,p['periods']),'build-summary':lambda:build_summary(settings,p['panel']),
          'build-gaps':lambda:diagnose(settings,p['panel'],p['periods'],p['history']),'verify':lambda:verify(settings,p)}
    if args.action in jobs:
        print(json.dumps(jobs[args.action](),ensure_ascii=False,indent=2))
        return
    if args.action=='export':
        if args.output_dir is None:
            parser.error('export requires --output-dir')
        export(r,p,args.output_dir)
        return
    with duckdb.connect(config={'threads':2,'memory_limit':'1200MB'}) as con:
        if args.action in ('card','components'):
            if not args.date or not args.code or not re.fullmatch(r'\d{6}\.(?:SH|SZ)',args.code):
                parser.error('a dated lookup requires --code and --date')
            month=args.date.strftime('%Y-%m')
            ref=r.json(p['panel'])['months'].get(month)
            if ref is None:
                parser.error('date outside the release')
            if args.action=='card':
                outputs=r.json(ref)['outputs']
                for n in ('audit','ttm_fallbacks'):
                    bind(con,n,[r.file(outputs[n])])
                sql="""SELECT a.stock_code,a.trade_date,a.report_period,a.first_disclosure,a.share_scope_note,
                    a.vendor_market_cap_cny,a.book_cny,a.parent_amount,a.net_amount,a.eq_end,a.eq_prior,a.asset_end,a.asset_prior,
                    a.income_ytd,a.prior_income_ytd,a.revenue_change_cny,a.ocf_ytd,a.net_ytd,a.loss_flag,"""
                sql+=','.join('a.'+v for v in FEATURE_NAMES)+""",b.* EXCLUDE(security_id,stock_code,trade_date,report_period)
                    FROM audit a JOIN ttm_fallbacks b USING(security_id,stock_code,trade_date)
                    WHERE stock_code=? AND trade_date::DATE=?"""
                print(con.execute(sql,[args.code,args.date]).df().to_string(index=False))
            else:
                if not args.period:
                    parser.error('components requires --period')
                bind(con,'parts',[r.file(r.json(p['periods'])['outputs']['components'])])
                print(con.execute("""SELECT role,part,term,amount,pub,route,member,locator FROM parts WHERE security_id=? AND period=?
                    AND tick<=? AND through_day>=? QUALIFY tick=max(tick) OVER() ORDER BY role""",
                    [args.code,args.period,args.date,args.date]).df().to_string(index=False))
            return
        group,name=QUERIES[args.action]
        bind(con,'results',[r.file(r.json(p[group])['outputs'][name])])
        conditions=[];params=[]
        if 'pool' in con.table('results').columns:
            conditions.append('pool=?');params.append(args.pool)
        if args.month and args.action=='monthly':
            conditions.append('month=?');params.append(args.month)
        sql='FROM results'+(' WHERE '+' AND '.join(conditions) if conditions else '')+' ORDER BY ALL'
        print(con.execute(sql,params).df().to_string(index=False))


if __name__=='__main__':
    main()
