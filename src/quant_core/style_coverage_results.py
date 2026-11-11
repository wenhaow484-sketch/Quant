"""同键、同分母覆盖验收。只比较金额、特征、缺失和来源，不访问收益。"""
from pathlib import Path

import duckdb
import pandas as pd

from .bulk_month import fingerprint
from .csmar_financial import read
from .csmar_indicator_history import checkpoint
from .lake import json_new,sha256
from .market_month import file_reference
from .style_coverage_filings import NAME
from .style_coverage_panel import FACTORS,GROUPS
from .style_coverage_sources import PROTOCOL,bind
from .style_panel import save
from .style_review import StyleReview

INPUTS={
    'size':('direct_cap IS NOT NULL','isfinite(direct_cap) AND direct_cap>0'),
    'bp':('direct_cap IS NOT NULL AND coalesce(signed_common,verified_book) IS NOT NULL',
          'direct_cap>0 AND coalesce(signed_common,verified_book) IS NOT NULL'),
    'ep':('direct_cap IS NOT NULL AND raw_ordinary_ttm IS NOT NULL','direct_cap>0 AND raw_ordinary_ttm IS NOT NULL'),
    'cash_profit':('raw_cash IS NOT NULL AND raw_net IS NOT NULL','raw_cash IS NOT NULL AND raw_net<>0'),
    'parent_roe_ttm':('raw_parent_ttm IS NOT NULL AND raw_equity IS NOT NULL AND raw_equity_py IS NOT NULL',
                      'raw_parent_ttm IS NOT NULL AND raw_equity>0 AND raw_equity_py>0'),
    'revenue_yoy':('raw_income IS NOT NULL AND raw_income_py IS NOT NULL','raw_income IS NOT NULL AND raw_income_py<>0'),
    'leverage':('raw_asset IS NOT NULL AND raw_debt IS NOT NULL','raw_asset>0 AND raw_debt>=0'),
    'roa_ttm':('raw_net_ttm IS NOT NULL AND raw_asset IS NOT NULL AND raw_asset_py IS NOT NULL',
               'raw_net_ttm IS NOT NULL AND raw_asset>0 AND raw_asset_py>0'),
}

NAMES={'size':'Size','bp':'带符号 BP','ep':'EP','parent_roe_ttm':'归母 ROE TTM','revenue_yoy':'营收同比',
       'leverage':'资产负债率','cash_profit':'现金流／绝对利润','roa_ttm':'合并 ROA TTM'}
BASE={
    'size':(5114631,4896778),'bp':(4812018,4637514),'ep':(0,0),'cash_profit':(5293984,5137196),
    'financial_four':(4007797,3890000),
}
DEFINITION={'cash_profit':(6692977,6363711),'bp':(4847976,4646444),'financial_four':(5083637,4841432)}


def basis(factor):
    return 'def_'+factor if factor in ('bp','cash_profit') else 'old_'+factor


def mask(keys,stage):
    if stage in ('raw','formula'):
        i=int(stage=='formula')
        # 取旧发布认可的原生 FI / 专表来源，或本次独立读取的字段/金额。
        # 不以本版最终有效列反推原始字段已经齐全。
        dated={'size':('verified_a IS NOT NULL','verified_a>0'),
               'bp':('verified_common IS NOT NULL AND verified_book IS NOT NULL','verified_common>0 AND verified_book IS NOT NULL'),
               'ep':('verified_common IS NOT NULL AND ordinary_ttm IS NOT NULL','verified_common>0 AND ordinary_ttm IS NOT NULL'),
               'revenue_yoy':('income IS NOT NULL AND income_py IS NOT NULL','income IS NOT NULL AND income_py<>0'),
               'leverage':('asset IS NOT NULL AND debt IS NOT NULL','asset>0 AND debt>=0'),
               'cash_profit':('cfo_basis IS NOT NULL AND loss_basis IS NOT NULL','cfo_basis IS NOT NULL AND loss_basis<>0'),
               'parent_roe_ttm':('parent_ttm IS NOT NULL AND equity IS NOT NULL AND equity_py IS NOT NULL',
                                 'parent_ttm IS NOT NULL AND equity>0 AND equity_py>0'),
               'roa_ttm':('net_ttm IS NOT NULL AND asset IS NOT NULL AND asset_py IS NOT NULL',
                          'net_ttm IS NOT NULL AND asset>0 AND asset_py>0')}
        return ' AND '.join(f'(({INPUTS[k][i]}) OR ({dated[k][i]}) OR old_{k} IS NOT NULL)' for k in keys)
    prefix={'before':'old_','after':'','definition':None}[stage]
    return ' AND '.join((basis(k) if prefix is None else prefix+k)+' IS NOT NULL' for k in keys)


def reason(f):
    market="CASE WHEN direct_cap IS NULL THEN 'market_raw_missing' WHEN direct_cap<=0 THEN 'market_raw_zero_or_negative' ELSE direct_reason END"
    if f=='size':
        return market
    if f in ('bp','ep'):
        component='verified_book' if f=='bp' else 'ordinary_ttm'
        mis=("book_reason" if f=='bp' else """CASE WHEN NOT coalesce(on_time,false) THEN 'ordinary_disclosure_or_age'
             WHEN parent_ttm_known IS NULL AND raw_parent_ttm IS NULL THEN 'ttm_components_absent'
             WHEN parent_ttm_known IS NULL THEN 'ttm_disclosure_or_version_unresolved'
             ELSE 'ordinary_allocation_undocumented' END""")
        return f"CASE WHEN {component} IS NULL THEN {mis} ELSE {market} END"
    return {
        'cash_profit':"""CASE WHEN loss_basis=0 THEN 'zero_net_profit' WHEN loss_basis IS NULL THEN 'net_profit_unknown/'||coalesce(cash_profit_reason,'unknown')
              ELSE 'cfo_or_version/'||coalesce(cash_profit_reason,'unknown') END""",
        'revenue_yoy':"""CASE WHEN revenue_previous=0 THEN 'zero_revenue_base' ELSE coalesce(revenue_yoy_reason,'unknown') END""",
        'parent_roe_ttm':"""CASE WHEN coalesce(equity,parent_equity)<=0 OR coalesce(equity_py,previous_parent_equity)<=0 THEN 'nonpositive_parent_equity'
              WHEN parent_ttm_known IS NULL THEN 'ttm_components_or_version' ELSE coalesce(parent_roe_ttm_reason,'unknown') END""",
        'leverage':"""CASE WHEN coalesce(asset,old_assets)<=0 THEN 'nonpositive_assets' WHEN coalesce(debt,old_debt)<0 THEN 'negative_liabilities_to_verify'
              ELSE coalesce(leverage_reason,'unknown') END""",
        'roa_ttm':"""CASE WHEN asset<=0 OR asset_py<=0 THEN 'nonpositive_assets' ELSE coalesce(roa_ttm_reason,'unknown') END""",
    }[f]


def measure(con):
    con.execute("""CREATE TEMP VIEW pools AS SELECT *,p.pool,(pool='all' OR price_volume_valid) included
        FROM result CROSS JOIN (VALUES ('all'),('price_volume')) p(pool)""")
    daily=[]
    for factor,keys in {**{k:(k,) for k in FACTORS},**GROUPS}.items():
        expr={s:mask(keys,s) for s in ('before','definition','after','raw','formula')}
        cols=', '.join(f'count_if(included AND ({e})) AS "{k}"' for k,e in expr.items())
        before,defined,after=expr['before'],expr['definition'],expr['after']
        daily.append(con.execute(f"""SELECT trade_date,pool,'{factor}' factor,count_if(included) denominator,{cols},
            count_if(included AND NOT ({before}) AND ({after}) AND ({defined})) definition_added,
            count_if(included AND NOT ({before}) AND ({after}) AND NOT ({defined})) evidence_added,
            count_if(included AND ({before}) AND NOT ({after})) exited FROM pools GROUP BY trade_date,pool""").df())
    reasons=[]
    for f in FACTORS:
        reasons.append(con.execute(f"""SELECT pool,'{f}' factor,{reason(f)} reason,count(*) AS n
            FROM pools WHERE included AND {f} IS NULL GROUP BY ALL""").df())
    flags={
        'loss_outflow':'loss_basis<0 AND cfo_basis<0 AND cash_profit IS NOT NULL','loss_inflow':'loss_basis<0 AND cfo_basis>0 AND cash_profit IS NOT NULL',
        'profit_outflow':'loss_basis>0 AND cfo_basis<0 AND cash_profit IS NOT NULL','profit_inflow':'loss_basis>0 AND cfo_basis>0 AND cash_profit IS NOT NULL',
        'zero_cfo':'cfo_basis=0 AND loss_basis<>0 AND cash_profit=0','zero_profit':'loss_basis=0',
        'loss_unknown':'loss_flag IS NULL','extreme_cash_ratio':'abs(cash_profit)>100','small_profit_cny':'abs(loss_basis) BETWEEN 0.000001 AND 10000 AND cash_profit IS NOT NULL',
        'extreme_and_small':'abs(cash_profit)>100 AND abs(loss_basis)<=10000','negative_bp':'bp<0','zero_bp':'bp=0',
        'negative_ep':'ep<0','zero_ep':'ep=0','negative_roe':'parent_roe_ttm<0','negative_roa':'roa_ttm<0','leverage_above_one':'leverage>1',
        'revenue_zero_basis':'revenue_previous=0','raw_market_rows':'direct_cap IS NOT NULL','positive_market':'direct_cap>0',
        'ordinary_equals_parent':'ordinary_ttm IS NOT NULL AND abs(ordinary_ttm-parent_ttm_known)<0.005',
        'ordinary_differs_parent':'ordinary_ttm IS NOT NULL AND abs(ordinary_ttm-parent_ttm_known)>=0.005',
        'ep_parent_proxy_only':'direct_cap>0 AND raw_parent_ttm IS NOT NULL','ordinary_missing_ttm_amount':'ordinary_ttm IS NULL AND raw_parent_ttm IS NULL',
        'ordinary_missing_ttm_version':'ordinary_ttm IS NULL AND raw_parent_ttm IS NOT NULL AND parent_ttm_known IS NULL',
        'ordinary_missing_allocation':'ordinary_ttm IS NULL AND parent_ttm_known IS NOT NULL',
        'quarter_added_size':"old_size IS NULL AND size IS NOT NULL AND cap_proof='quarter_liabilities_reconciled_direct'",
        'event_added_size':"old_size IS NULL AND size IS NOT NULL AND cap_proof LIKE 'filing_%'",
        'mixed_added_size':"old_size IS NULL AND size IS NOT NULL AND cap_proof='filing_A_shares_times_close'",
        'raw_report_stale':'report_age_days>250','unverified_disclosure':'first_disclosure IS NULL OR first_disclosure>=trade_date::DATE',
        'ordinary_book_missing':"verified_book IS NULL AND book_reason='nonordinary_equity_unresolved'",
        'special_structure':"direct_reason='special_or_unclear_share_scope'",
    }
    for k,fin in [('bp','verified_book'),('ep','ordinary_ttm')]:
        for a,m in [('present','IS NOT NULL'),('missing','IS NULL')]:
            for b,f in [('present','IS NOT NULL'),('missing','IS NULL')]:
                flags[f'{k}_market_{a}_numerator_{b}']=f'verified_common {m} AND {fin} {f}'
    math={'cash_profit':'loss_basis=0','revenue_yoy':'revenue_previous=0','leverage':'coalesce(asset,old_assets)=0',
          'parent_roe_ttm':'coalesce(equity,parent_equity)+coalesce(equity_py,previous_parent_equity)=0',
          'roa_ttm':'coalesce(asset,old_assets)+asset_py=0'}
    sign={'parent_roe_ttm':'coalesce(equity,parent_equity)<=0 OR coalesce(equity_py,previous_parent_equity)<=0',
          'roa_ttm':'coalesce(asset,old_assets)<=0 OR asset_py<=0','leverage':'coalesce(asset,old_assets)<0'}
    for f in FACTORS:
        zero='coalesce(('+math.get(f,'false')+'),false)'
        contract='coalesce(('+sign.get(f,'false')+'),false)'
        stale='coalesce(report_age_days>250,false)' if f!='size' else 'false'
        flags[f+'_math_undefined']=f'{f} IS NULL AND {zero}'
        flags[f+'_sign_excluded']=f'{f} IS NULL AND NOT {zero} AND {contract}'
        flags[f+'_age_excluded']=f'{f} IS NULL AND NOT {zero} AND NOT {contract} AND {stale}'
        flags[f+'_evidence_ceiling']=f'{f} IS NULL AND NOT {zero} AND NOT {contract} AND NOT {stale}'
    counts=con.execute('SELECT pool,'+','.join(f'count_if(included AND ({e})) AS {k}' for k,e in flags.items())+
                       ' FROM pools GROUP BY pool').df()
    return pd.concat(daily),pd.concat(reasons),counts


def summarize(frame,groups):
    frame=frame.copy()
    for col in ('before','after'):
        frame[col+'_days100']=(frame[col]>=100).astype(int)
    out=frame.groupby(groups,as_index=False)[['denominator','raw','formula','before','definition','after','definition_added',
        'evidence_added','exited','before_days100','after_days100']].sum()
    out['added']=out.definition_added+out.evidence_added
    out['net']=out.after-out.before
    if not (out.net==out.added-out.exited).all():
        raise ValueError('entry/exit reconciliation')
    for col in ('before','after'):
        out[col+'_rate']=out[col]/out.denominator.replace(0,float('nan'))
    out['gain_pp']=(out.after_rate-out.before_rate)*100
    return out


def validate(total,monthly,reason_counts,flags):
    pools=('all','price_volume')
    for i,pool in enumerate(pools):
        tab=total[total.pool==pool].set_index('factor')
        n=read(PROTOCOL)['denominators'][pool]
        if not (tab.denominator==n).all() or len(monthly[monthly.pool==pool])!=70*(len(FACTORS)+len(GROUPS)):
            raise ValueError('frozen sample changed')
        for f,counts in BASE.items():
            if tab.loc[f,'before']!=counts[i]:
                raise ValueError(('before',pool,f,tab.loc[f,'before'],counts[i]))
        for f,counts in DEFINITION.items():
            if tab.loc[f,'definition']!=counts[i]:
                raise ValueError(('definition',pool,f,tab.loc[f,'definition'],counts[i]))
        if not ((tab.raw>=tab.formula)&(tab.formula>=tab.after)).all() or tab.exited.sum():
            raise ValueError('hierarchy or unexpected exit')
        fl=flags[flags.pool==pool].iloc[0]
        for f in ('ep','bp'):
            cells=[k for k in flags if k.startswith(f+'_market_')]
            if sum(fl[k] for k in cells)!=n or fl[f+'_market_present_numerator_present']!=tab.loc[f,'after']:
                raise ValueError('numerator/denominator cross-tab')
        for f in FACTORS:
            rs=reason_counts[(reason_counts.pool==pool)&(reason_counts.factor==f)]
            if rs.n.sum()!=n-tab.loc[f,'after']:
                raise ValueError(('missing reasons',f))


def build_results(settings,panel):
    v=StyleReview(settings)
    r=v.r
    dep=dict(panel=panel,engine=sha256(Path(__file__)),policy=sha256(PROTOCOL))
    folder=settings.reports/NAME/'coverage'/fingerprint(dep)
    def produce(out):
        daily,reasons,flags=[],[],[]
        examples=[]
        for m,ref in r.json(panel)['months'].items():
            path=r.file(r.json(ref)['outputs']['characteristics'])
            with duckdb.connect(config={'threads':3,'memory_limit':'1400MB'}) as con:
                bind(con,'result',[path])
                d,rs,fl=measure(con)
                daily.append(d.assign(month=m));reasons.append(rs.assign(month=m));flags.append(fl.assign(month=m))
                for f in FACTORS:
                    examples.append(con.execute(f"""SELECT '{f}' factor,stock_code,trade_date,report_period,first_disclosure,
                        verified_a,verified_common,verified_book,ordinary_ttm,parent_ttm_known,loss_basis,cfo_basis,cap_proof,
                        verified_book<0 book_negative,event_sha_v3,quarter_member,tick,{f} value
                        FROM result WHERE price_volume_valid AND old_{f} IS NULL AND {f} IS NOT NULL
                        ORDER BY trade_date,stock_code LIMIT 1""").df())
        dd=pd.concat(daily);rs=pd.concat(reasons);fl=pd.concat(flags)
        ss=summarize(dd,['pool','factor']);mm=summarize(dd,['month','pool','factor'])
        rr=rs.groupby(['pool','factor','reason'],dropna=False,as_index=False).n.sum()
        ff=fl.drop(columns='month').groupby('pool',as_index=False).sum()
        validate(ss,mm,rr,ff)
        files={}
        for k,df in {'summary':ss,'monthly':mm,'daily':dd,'missing':rr,'monthly_missing':rs,
                     'flags':ff,'monthly_flags':fl,'examples':pd.concat(examples)}.items():
            path=out/(k+'.parquet')
            with duckdb.connect() as con:
                con.register('frame',df)
                save(con,'FROM frame',path)
            files[k]=path
        return files,dict(candidate_days=6939945,price_volume_days=6566854,months=70,baseline_assertions='passed')
    checkpoint(settings,r,folder,dep,produce)
    return file_reference(settings,folder/'manifest.json')
