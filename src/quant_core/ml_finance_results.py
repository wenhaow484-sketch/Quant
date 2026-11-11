"""固定分母的归因与逐月覆盖。主期、双来源均值和回退分别计数。"""
from pathlib import Path

import duckdb
import pandas as pd

from .bulk_month import fingerprint
from .csmar_financial import read
from .csmar_indicator_history import checkpoint
from .lake import sha256
from .locking import exclusive_file_lock
from .market_month import file_reference
from .ml_finance_plan import FACTORS,NS,POLICY,TTM_FACTORS
from .replay_inputs import FrozenReader
from .style_coverage_sources import bind
from .style_panel import save

GROUPS={'market_three':('size','bp','ep'),'all_eight':FACTORS}
STAGES=('v3','formula','history','current','optional')
TRANSITIONS=(('v3','formula','formula'),('formula','history','history'),('history','current','mean'),
             ('current','optional','fallback'),('v3','current','total'))


def field(stage,f):
    if stage in ('v3','formula'):
        return stage+'_'+f
    if stage=='history' and f=='roa_ttm':
        return "coalesce(direct_roa,CASE WHEN pair_route='ordered_revision' AND on_time THEN pair_value END)"
    if stage=='optional' and f in TTM_FACTORS:
        return f'coalesce({f},{f}_back_value)'
    return f


def missing_reason(f):
    cap="CASE WHEN vendor_market_cap_cny IS NULL THEN 'market_cap_missing' WHEN vendor_market_cap_cny=0 THEN 'market_cap_zero' ELSE 'market_cap_invalid' END"
    if f=='size':
        return cap
    clocks="""WHEN report_period IS NULL OR first_disclosure IS NULL THEN 'no_disclosed_target'
              WHEN report_age_days>250 THEN 'main_report_over_250'
              WHEN on_time IS DISTINCT FROM true THEN 'main_disclosure_or_identity'"""
    if f=='bp':
        return f"CASE WHEN usable_cap IS NULL THEN {cap} ELSE book_reason END"
    if f=='ep':
        return f"CASE WHEN usable_cap IS NULL THEN {cap} {clocks} ELSE 'parent_ttm_incomplete' END"
    reasons={
        'parent_roe_ttm':"WHEN eq_end<=0 OR eq_prior<=0 THEN 'nonpositive_parent_equity' WHEN parent_amount IS NULL THEN 'parent_ttm_incomplete' WHEN eq_end IS NULL OR eq_prior IS NULL THEN 'parent_equity_endpoint_missing'",
        'roa_ttm':"WHEN asset_end<=0 OR asset_prior<=0 THEN 'nonpositive_assets' WHEN net_amount IS NULL THEN 'consolidated_ttm_incomplete' WHEN asset_end IS NULL OR asset_prior IS NULL THEN 'asset_endpoint_missing'",
        'cash_profit':"WHEN net_ytd=0 THEN 'zero_profit' WHEN net_ytd IS NULL THEN 'dated_consolidated_profit_missing' WHEN ocf_ytd IS NULL THEN 'dated_ocf_missing'",
        'revenue_yoy':"WHEN kind<>'general_only' THEN 'financial_revenue_basis_unverified' WHEN prior_income_ytd=0 THEN 'zero_prior_revenue' WHEN prior_income_ytd IS NULL THEN 'prior_ytd_revenue_missing' WHEN income_ytd IS NULL THEN 'current_ytd_revenue_missing'",
        'leverage':"WHEN asset_end<=0 THEN 'nonpositive_assets' WHEN debt_end<0 THEN 'negative_liabilities' WHEN asset_end IS NULL THEN 'dated_assets_missing' WHEN debt_end IS NULL THEN 'dated_liabilities_missing'",
    }
    return f"CASE {clocks} {reasons[f]} ELSE 'scope_version_or_comparability' END"


def count_days(con):
    con.execute("""CREATE TEMP VIEW pools AS SELECT *,p.pool,p.pool='all' OR price_volume_valid AS included
        FROM audit CROSS JOIN (VALUES ('all'),('price_volume')) p(pool)""")
    days=[];reasons=[]
    for name,keys in {**{f:(f,) for f in FACTORS},**GROUPS}.items():
        masks={s:' AND '.join(f'({field(s,k)}) IS NOT NULL' for k in keys) for s in STAGES}
        cols=[f'count_if(included AND ({e})) AS {s}' for s,e in masks.items()]
        for before,after,route in TRANSITIONS:
            cols.extend([f'count_if(included AND NOT ({masks[before]}) AND ({masks[after]})) AS {route}_added',
                         f'count_if(included AND ({masks[before]}) AND NOT ({masks[after]})) AS {route}_exited'])
        days.append(con.sql(f"SELECT trade_date,pool,'{name}' AS factor,count_if(included) AS denominator,"+
                            ','.join(cols)+' FROM pools GROUP BY trade_date,pool').df())
        if name in FACTORS:
            reasons.append(con.sql(f"""SELECT pool,'{name}' factor,{missing_reason(name)} reason,count(*) AS n,
                 count_if(({field('optional',name)}) IS NULL) after_fallback FROM pools
                 WHERE included AND {name} IS NULL GROUP BY ALL""").df())
    return pd.concat(days),pd.concat(reasons)


def aggregate(daily,group):
    data=daily.copy()
    for stage in STAGES:
        data[stage+'_days100']=(data[stage]>=100).astype(int)
    keys=['denominator',*STAGES,*[k+'_days100' for k in STAGES]]
    for _,_,route in TRANSITIONS:
        keys.extend([route+'_added',route+'_exited'])
    frame=data.groupby(group,as_index=False)[keys].sum()
    for col in keys:
        frame[col]=frame[col].astype('int64')
    for s in STAGES:
        frame[s+'_rate']=frame[s]/frame.denominator.replace(0,float('nan'))
    for b,a,n in TRANSITIONS:
        frame[n+'_net']=frame[a]-frame[b]
        if not (frame[n+'_net']==frame[n+'_added']-frame[n+'_exited']).all():
            raise ValueError('gross counts inconsistent: '+n)
    return frame


def build_summary(settings,panel):
    r=FrozenReader(settings)
    deps=dict(panel=panel,policy=sha256(POLICY),engine=sha256(Path(__file__)))
    folder=settings.reports/NS/'coverage'/fingerprint(deps)
    def produce(out):
        daily=[];reasons=[]
        with duckdb.connect(config={'threads':3,'memory_limit':'1600MB'}) as con:
            refs=r.json(panel)['months']
            for m,ref in refs.items():
                bind(con,'audit',[r.file(r.json(ref)['outputs']['audit'])])
                days,why=count_days(con)
                daily.append(days.assign(month=m));reasons.append(why.assign(month=m))
                con.execute('DROP VIEW pools')
            d=pd.concat(daily);rr=pd.concat(reasons)
            monthly=aggregate(d,['month','pool','factor']);total=aggregate(d,['pool','factor'])
            pooled=rr.groupby(['pool','factor','reason'],as_index=False)[['n','after_fallback']].sum()
            for row in total.itertuples(index=False):
                if row.denominator!=read(POLICY)['denominators'][row.pool]:
                    raise ValueError('wrong frozen denominator')
                if row.factor in FACTORS:
                    rs=pooled[(pooled.pool==row.pool)&(pooled.factor==row.factor)]
                    if rs.n.sum()!=row.denominator-row.current or rs.after_fallback.sum()!=row.denominator-row.optional:
                        raise ValueError(('reason counts',row.pool,row.factor))
                if row.pool=='price_volume' and row.factor in read(POLICY)['base_check']:
                    if row.formula!=read(POLICY)['base_check'][row.factor]:
                        raise ValueError('formula baseline mismatch: '+row.factor)
            paths={k:out/(k+'.parquet') for k in ('summary','monthly','daily','missing','monthly_missing','flags','cases','fallback_lags')}
            for k,frame in [('summary',total),('monthly',monthly),('daily',d),('missing',pooled),('monthly_missing',rr)]:
                con.register('frame',frame)
                save(con,'FROM frame',paths[k])
                con.unregister('frame')
            bind(con,'full_panel',[r.file(r.json(ref)['outputs']['audit']) for ref in refs.values()])
            checks={'raw_cap_zero':'vendor_market_cap_cny=0','mixed_share_scope':"share_scope_note='mixed_share_classes'",
                    'negative_bp':'bp<0','zero_bp':'bp=0','negative_ep':'ep<0','zero_ep':'ep=0',
                    'negative_roe':'parent_roe_ttm<0','negative_roa':'roa_ttm<0','leverage_above_one':'leverage>1',
                    'loss':'loss_flag','unknown_loss':'loss_flag IS NULL','zero_ytd_profit':'net_ytd=0',
                    'zero_base_revenue':'prior_income_ytd=0','known_revenue_delta':'revenue_change_cny IS NOT NULL',
                    'parent_ttm_before':'v3_parent_amount IS NOT NULL AND on_time','parent_ttm_after':'parent_amount IS NOT NULL',
                    'new_parent_total':'v3_parent_amount IS NULL AND parent_amount IS NOT NULL',
                    'new_net_ttm':'v3_net_amount IS NULL AND net_amount IS NOT NULL AND on_time',
                    'parent_four_only':"v3_parent_amount IS NULL AND parent_amount IS NOT NULL AND h0_parent_route='four_quarters'",
                    'net_four_only':"v3_net_amount IS NULL AND net_amount IS NOT NULL AND h0_net_route='four_quarters'",
                    'parent_four_agrees':'read_current AND h0_parent_four IS NOT NULL AND h0_parent_four=h0_parent_ttm',
                    'net_four_agrees':'read_current AND h0_net_four IS NOT NULL AND h0_net_four=h0_net_ttm',
                    'direct_roa_available':'direct_roa IS NOT NULL','mean_roa':"roa_selection='two_published_roas'",
                    'ordered_roa':"roa_selection='ordered_revision'",
                    'different_vendor_size':'v3_size IS NOT NULL AND abs(size-v3_size)>0.000000001',
                    'different_bp_on_common':'v3_bp IS NOT NULL AND abs(bp-v3_bp)>0.000000001',
                    'different_ep_on_common':'v3_ep IS NOT NULL AND abs(ep-v3_ep)>0.000000001'}
            save(con,'SELECT p.pool,'+','.join(f'count_if({e}) AS {k}' for k,e in checks.items())+
                 """ FROM full_panel CROSS JOIN (VALUES ('all'),('price_volume')) p(pool)
                     WHERE pool='all' OR price_volume_valid GROUP BY p.pool ORDER BY p.pool""",paths['flags'])
            arms=[]
            for f in TTM_FACTORS:
                arms.append(f"""SELECT p.pool,'{f}' factor,report_period-{f}_back_period AS lag_days,
                    min(signal_day-{f}_back_period) min_age,max(signal_day-{f}_back_period) max_age,count(*) n
                    FROM full_panel CROSS JOIN (VALUES ('all'),('price_volume')) p(pool)
                    WHERE {f}_back_value IS NOT NULL AND (pool='all' OR price_volume_valid) GROUP BY ALL""")
            save(con,'SELECT * FROM ('+' UNION ALL '.join(arms)+') s ORDER BY pool,factor,lag_days',paths['fallback_lags'])
            examples=[]
            for f in FACTORS:
                for route,b,a in [('formula','v3','formula'),('current_history','formula','history'),
                                  ('average','history','current'),('older_report','current','optional')]:
                    if route=='older_report' and f not in TTM_FACTORS:
                        continue
                    actual=f'{f}_back_period' if route=='older_report' else 'report_period'
                    used_day=f'{f}_back_disclosed' if route=='older_report' else 'first_disclosure'
                    used_tick=f'{f}_back_tick' if route=='older_report' else 'h0_tick'
                    sources={'parent_amount':'parent_ttm','net_amount':'net_ttm','eq_end':'equity',
                             'eq_prior':'equity_py','asset_end':'assets','asset_prior':'assets_py'}
                    used=','.join((f'CASE {f}_offset WHEN 1 THEN h1_{col} WHEN 2 THEN h2_{col} END'
                                   if route=='older_report' else key)+' AS '+key for key,col in sources.items())
                    examples.append(f"""(SELECT '{f}' factor,'{route}' route,security_id,stock_code,trade_date,report_period,
                        {actual} used_period,{used_day} used_disclosure,{used_tick} version_tick,
                        signal_day-({actual}) age_days,vendor_market_cap_cny,{used},book_cny,income_ytd,prior_income_ytd,ocf_ytd,net_ytd,
                        ({field(a,f)}) AS value FROM full_panel WHERE price_volume_valid AND ({field(b,f)}) IS NULL AND
                        ({field(a,f)}) IS NOT NULL ORDER BY trade_date,stock_code LIMIT 2)""")
            save(con,' UNION ALL '.join(examples),paths['cases'])
            return paths,dict(months=len(refs),monthly_rows=len(monthly),pools=2,factors=len(FACTORS))
    with exclusive_file_lock(settings.state/'ml-finance-v4-summary.lock'):
        checkpoint(settings,r,folder,deps,produce)
    return file_reference(settings,folder/'manifest.json')
