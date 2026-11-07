"""Join the sparse source trace to every frozen signal key and separate two kinds of midrank change."""
from collections import Counter
import math

import pandas as pd

from .financial_factors import MAX_REPORT_AGE


def metrics():
    out={'candidates':'count(*)','b_selected':'count_if(b_selected)','b_prior_pattern':'count_if(b_prior_pattern)',
         'b_held':'count_if(b_held)','joint_old':'count_if(profit_old IS NOT NULL AND cash_old IS NOT NULL)',
         'joint_new':'count_if(profit_new IS NOT NULL AND cash_new IS NOT NULL)',
         'changed_either':'count_if(profit_old IS DISTINCT FROM profit_new OR cash_old IS DISTINCT FROM cash_new)'}
    for f in ('profit','cash'):
        x,y=f+'_old',f+'_new'
        out.update({f+'_old_valid':f'count({x})',f+'_new_valid':f'count({y})',
            f+'_both':f'count_if({x} IS NOT NULL AND {y} IS NOT NULL)',
            f+'_read_component':f'count_if({f}_used_bad)',f+'_used_valid':f'count_if({f}_used_bad AND {x} IS NOT NULL)',
            f+'_prior_pattern_valid':f'count_if({f}_used_prior_pattern AND {x} IS NOT NULL)',
            f+'_required_held':f'count_if({f}_required_held)',f+'_restored':f'count_if({x} IS NULL AND {y} IS NOT NULL)',
            f+'_newly_isolated':f'count_if({x} IS NOT NULL AND {y} IS NULL)',
            f+'_changed_value':f'count_if({x} IS NOT NULL AND {y} IS NOT NULL AND {x}<>{y})'})
    return ','.join(v+' AS '+k for k,v in out.items())


def rank_effect(con,f):
    # Absolute average ordinal ranks (ascending). Separate pure amount reranking from entrants/exits.
    def rank(v,where):
        return f'(rank() OVER(PARTITION BY trade_date,{where} ORDER BY {v})+(count(*) OVER(PARTITION BY trade_date,{where},{v})-1)/2.)'
    x,y=f+'_old',f+'_new'
    common=f'({x} IS NOT NULL AND {y} IS NOT NULL)'
    sql=f"""WITH r AS (SELECT trade_date,{x} x,{y} y,
          {rank(x,x+' IS NOT NULL')} AS x_full,{rank(y,y+' IS NOT NULL')} AS y_full,
          {rank(x,common)} AS x_common,{rank(y,common)} AS y_common FROM paired),
        d AS (SELECT x,y,y_full-x_full AS pool_delta,y_common-x_common AS paired_delta FROM r WHERE x IS NOT NULL AND y IS NOT NULL)
        SELECT count(*) pairs,count_if(x<>y) values_changed,count_if(paired_delta<>0) common_rank_changed,
          count_if(pool_delta<>0) admitted_rank_changed,count_if(pool_delta<>paired_delta) membership_rank_effect,
          coalesce(max(abs(paired_delta)),0) max_common_shift,coalesce(max(abs(pool_delta)),0) max_full_shift,
          coalesce(max(abs(x-y)),0) max_abs_value_change FROM d"""
    return con.execute(sql).df().iloc[0].to_dict()


def trace_panel(con,reader,mart,events):
    if len(mart['months'])!=70: raise ValueError('changed frozen denominator')
    con.execute("SET TimeZone='Asia/Shanghai'")
    con.register('timeline',events)
    struct='security_id,day,report_period,report_end,b_selected,b_prior_pattern,b_held,known_periods,possible_periods,source_documents'
    extra=','.join(c for c in events.columns if c.startswith(('profit_','cash_')))
    con.execute("CREATE OR REPLACE TEMP TABLE ev AS SELECT "+struct+','+extra+
        ", (day::DATE+1)::TIMESTAMP AT TIME ZONE 'Asia/Shanghai' AS available FROM timeline")
    sums=metrics(); monthly=[]; by_type=[]; by_report=[]; reasons=[]; changes=[]; ranks=[]; trace_by_issuer=[]
    for month,ref in sorted(mart['months'].items()):
        con.read_parquet(str(reader.file(ref))).create_view('anchor',replace=True)
        select=['a.security_id','a.stock_code','a.trade_date','a.stage','a.report_period','a.report_age_days','a.sampling_stratum',
                'e.day IS NOT NULL AS traced','e.known_periods','e.possible_periods','e.source_documents',
                'coalesce(e.b_selected,false) b_selected','coalesce(e.b_prior_pattern,false) b_prior_pattern',
                'coalesce(e.b_held,false) b_held','e.report_period AS trace_period']
        for f in ('profit','cash'):
            for n in ('used_bad','used_prior_pattern','required_held'):
                select.append(f'coalesce(e.{f}_{n},false) AS {f}_{n}')
            stale=f'(a.report_age_days>{MAX_REPORT_AGE})'
            for lane in ('old','new'):
                select.append(f'CASE WHEN e.day IS NULL THEN a.supplier_{f} WHEN {stale} THEN NULL ELSE e.{f}_{lane} END AS {f}_{lane}')
                select.append(f"""CASE WHEN e.day IS NULL THEN a.supplier_{f}_status WHEN {stale} AND e.{f}_{lane}_status='valid'
                  THEN 'stale_report' ELSE e.{f}_{lane}_status END AS {f}_{lane}_status""")
            select.extend([f'a.supplier_{f} AS anchor_{f}',f'a.supplier_{f}_status AS anchor_{f}_status',
                           f'e.{f}_old_sources',f'e.{f}_new_sources'])
        con.execute('CREATE OR REPLACE TEMP TABLE paired AS SELECT '+','.join(select)+
            ' FROM anchor a ASOF LEFT JOIN ev e ON a.security_id=e.security_id AND a.feature_available_at>=e.available')
        mismatch=con.execute("""SELECT count(*)-count(distinct(security_id,trade_date)),
          count_if(traced AND report_period IS DISTINCT FROM trace_period),
          count_if(anchor_profit IS DISTINCT FROM profit_old OR anchor_cash IS DISTINCT FROM cash_old
                   OR anchor_profit_status IS DISTINCT FROM profit_old_status OR anchor_cash_status IS DISTINCT FROM cash_old_status),
          count(*)-(SELECT count(*) FROM anchor) FROM paired""").fetchone()
        if any(mismatch): raise ValueError(f'PIT replay, frozen keys or reasons mismatch in {month}: {mismatch}')
        def group(keys, where=''):
            return [r|dict(month=month) for r in con.execute('SELECT '+(keys+',' if keys else '')+sums+
                                      ' FROM paired '+where+' GROUP BY ALL').df().to_dict('records')]
        monthly.extend(group('stage'))
        by_type.extend(group('sampling_stratum'))
        by_report.extend(group("coalesce(report_period,'unknown') AS latest_report_period"))
        trace_by_issuer.extend(group('security_id,report_period','WHERE traced'))
        for f in ('profit','cash'):
            reasons.extend(dict(month=month,factor=f,before=x,after=y,rows=n) for x,y,n in
                 con.execute(f'SELECT {f}_old_status,{f}_new_status,count(*) FROM paired GROUP BY ALL').fetchall())
            n=con.execute(f'SELECT count(*) FROM paired WHERE {f}_old IS DISTINCT FROM {f}_new').fetchone()[0]
            ranks.append(dict(month=month,factor=f,**(rank_effect(con,f) if n else dict(
                pairs=con.execute('SELECT count('+f+'_old) FROM paired').fetchone()[0],values_changed=0,common_rank_changed=0,
                admitted_rank_changed=0,membership_rank_effect=0,max_common_shift=0,max_full_shift=0,max_abs_value_change=0))))
        changes.extend(con.execute('''SELECT * EXCLUDE(anchor_profit,anchor_cash,anchor_profit_status,anchor_cash_status)
                   FROM paired WHERE profit_old IS DISTINCT FROM profit_new OR cash_old IS DISTINCT FROM cash_new
                   ORDER BY trade_date,security_id''').df().to_dict('records'))
    totals=Counter()
    for r in monthly:
        totals.update({k:int(v) for k,v in r.items() if k not in ('stage','month')})
    totals['changed_issuers']=len({r['security_id'] for r in changes})
    return dict(summary=dict(totals),monthly=monthly,by_type=by_type,by_report=by_report,issuer_month=trace_by_issuer,
                status_transitions=reasons,ranks=ranks,changed_keys=changes)
