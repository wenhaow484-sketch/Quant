"""在同一冻结证券日上按时点连接 V7 金额。旧值、顺序、回退与新增来源分别保存。"""
from pathlib import Path

import duckdb

from .bulk_month import fingerprint
from .csmar_financial import read
from .csmar_indicator_history import checkpoint
from .lake import json_new,sha256
from .locking import exclusive_file_lock
from .market_month import file_reference
from .ml_coverage_queue import (NAME,PERIODS,ROLES,SLOTS,V4,V5,V6,baseline,bind_ref,bind_shared,prior_releases)
from .ml_finance_panel import FEATURE_NAMES
from .ml_finance_periods import ttm_sql
from .ml_finance_plan import TTM_FACTORS
from .ml_finance_panel import ratio
from .replay_inputs import FrozenReader
from .style_panel import KEY,save

GROUPS={**{name:(name,) for name in FEATURE_NAMES},'valuation':('size','bp','ep'),
        'financial_four':('roa_ttm','revenue_yoy','leverage','cash_profit'),'all_eight':tuple(FEATURE_NAMES)}


def use_proofs(c):
    # 旧组成期不套 250 天。准入由主报告时钟、历史组成期的报表范围与证据自身的有效区间决定。
    tags=[]
    for role,(term,offset) in ROLES.items():
        ref=PERIODS[offset]
        needed=' OR '.join('b.old_'+f+' IS NULL' for f,slots in SLOTS.items() if role in slots)
        null=f'b.{role} IS NULL'
        if role=='net0':
            null='(b.net0 IS NULL OR b.cash_net IS NULL)'
        annual=" AND month(b.report_period)<>12" if role in ('parent4','parent_fy','net4','net_fy') else ''
        tags.append(f"('{role}','{term}',{ref},{null} AND ({needed}){annual})")
    c.execute(f"""CREATE OR REPLACE TEMP TABLE uses AS WITH possible AS (
        SELECT b.ord,b.security_id,b.report_period,b.h0_tick,b.signal_day,b.first_disclosure,b.read_current,b.equity,
        v.role,v.term,v.part,p.amt,p.pub,p.last_signal_day,p.route,p.member,p.locator,p.witness,b.net0,b.cash_net
        FROM base b CROSS JOIN LATERAL (VALUES {','.join(tags)}) v(role,term,part,needed)
        JOIN proofs p ON p.security_id=b.security_id AND p.part=v.part AND p.term=v.term
        AND p.pub<b.signal_day AND (p.last_signal_day IS NULL OR b.signal_day<=p.last_signal_day)
        WHERE b.general AND v.needed)
        SELECT u.* FROM possible u LEFT JOIN pieces k ON (k.security_id,k.period,k.tick,k.role)=
        (u.security_id,u.report_period,u.h0_tick,u.role) LEFT JOIN book_source z ON u.role='book'
        AND z.symbol=left(u.security_id,6) AND z.period=u.report_period AND z.a_member=u.member AND z.a_offset::VARCHAR=u.locator
        WHERE ((u.role='book' AND z.disclosed=u.pub AND u.first_disclosure=u.pub AND (u.equity IS NULL OR abs(u.equity-z.parent)<0.005))
        OR (u.role<>'book' AND u.read_current AND k.compatible AND k.part=u.part AND (k.amount IS NULL OR abs(k.amount-u.amt)<0.005)
        AND (k.route IS DISTINCT FROM 'same_day_amount_conflict' OR u.pub>=k.starts)
        AND (k.route IS DISTINCT FROM 'version_expired' OR u.pub+1>=k.starts)))
        AND (u.role<>'net0' OR ((u.cash_net IS NULL OR abs(u.cash_net-u.amt)<0.005)
          AND (u.net0 IS NULL OR abs(u.net0-u.amt)<0.005)))
        AND NOT EXISTS (SELECT 1 FROM scope_guards g WHERE g.security_id=u.security_id AND u.signal_day>g.pub
          AND (g.period=u.report_period OR g.period=u.part) AND (g.wide_scope OR u.term='parent_profit'))""")
    if c.sql('SELECT count(*)-count(DISTINCT(ord,role)) FROM uses').fetchall()[0][0]:
        raise ValueError('overlapping field version or duplicate report-state role')


def calculate(c):
    columns=','.join(f"max(amt) FILTER(WHERE role='{role}') {role}" for role in ROLES)
    c.execute(f'CREATE OR REPLACE TEMP VIEW additions AS SELECT ord,{columns} FROM uses GROUP BY ord')
    role_columns=','.join(f'coalesce(b.{k},s.{k}::DOUBLE) AS {k}' for k in ROLES)
    anynew=lambda keys: ' OR '.join('s.'+x+' IS NOT NULL' for x in keys)
    c.execute(f"""CREATE OR REPLACE TEMP VIEW amounts AS SELECT b.* REPLACE ({role_columns},
        coalesce(b.cash_net,s.net0::DOUBLE) AS cash_net,coalesce(b.cap,CASE WHEN m.decision='same_code_positive_revision'
        THEN m.direct_cap END) AS cap),({anynew(SLOTS['ep'])}) parent_proof,({anynew(SLOTS['roa_ttm'][:3])}) net_proof,
        s.equity IS NOT NULL OR s.equity_py IS NOT NULL equity_proof,
        s.assets IS NOT NULL OR s.assets_py IS NOT NULL asset_proof,s.income IS NOT NULL OR s.income_py IS NOT NULL income_proof,
        s.liabilities IS NOT NULL debt_proof,s.book IS NOT NULL book_proof,
        s.ocf IS NOT NULL OR s.net0 IS NOT NULL cash_proof,
        m.decision='same_code_positive_revision' cap_proof FROM base b LEFT JOIN additions s USING(ord)
        LEFT JOIN market m ON (m.security_id,m.stock_code,m.signal_day)=(b.security_id,b.stock_code,b.signal_day)""")
    def ttm(prefix):
        return ttm_sql(prefix)[0].replace('month(period)','month(report_period)')
    c.execute(f"""CREATE OR REPLACE TEMP VIEW calc AS SELECT *,coalesce(parent_ttm,CASE WHEN general AND read_current
        AND parent_proof AND NOT parent_block THEN {ttm('parent')} END) parent_final,
        coalesce(net_ttm,CASE WHEN general AND read_current AND net_proof THEN {ttm('net')} END) net_final
        FROM amounts""")
    expressions={
        'size':'CASE WHEN cap_proof AND cap>0 THEN ln(cap) END',
        'bp':'CASE WHEN timely AND (book_proof OR cap_proof) AND cap>0 THEN book/cap END',
        'ep':'CASE WHEN timely AND cap>0 AND (parent_proof OR cap_proof) THEN parent_final/cap END',
        'parent_roe_ttm':"CASE WHEN general AND read_current AND NOT parent_block AND NOT equity_block AND (parent_proof OR equity_proof) THEN "+
                          ratio('parent_final','equity','equity_py')+' END',
        'roa_ttm':"CASE WHEN general AND read_current AND (net_proof OR asset_proof) THEN "+ratio('net_final','assets','assets_py')+' END',
        'revenue_yoy':'CASE WHEN general AND read_current AND income_proof THEN (income-income_py)/nullif(abs(income_py),0) END',
        'leverage':'CASE WHEN general AND assets>0 AND liabilities>=0 AND (asset_proof OR debt_proof) THEN liabilities/assets END',
        'cash_profit':'CASE WHEN general AND read_current AND (cash_proof OR ok5) THEN ocf/nullif(abs(cash_net),0) END',
    }
    values=','.join(f'coalesce(old_{f},{expr}) AS {f}' for f,expr in expressions.items())
    c.execute(f'CREATE OR REPLACE TEMP TABLE scored AS SELECT *,{values} FROM calc')


def reason(f):
    clock="WHEN NOT timely THEN coalesce(m.decision,'report_clock_or_identity') "
    cap="WHEN cap IS NULL THEN 'zero_or_invalid_direct_market_cap' "
    if f=='size':
        return "'zero_or_invalid_direct_market_cap'"
    if f=='bp':
        return "CASE "+cap+clock+"WHEN equity IS NULL THEN 'dated_parent_equity_missing' ELSE 'ordinary_equity_scope_or_version' END"
    ttm="WHEN parent_final IS NULL THEN 'parent_ttm_incomplete' "
    reasons={
        'ep':cap+clock+"WHEN parent_block THEN 'comparison_version_conflict' "+ttm,
        'parent_roe_ttm':clock+"WHEN equity<=0 OR equity_py<=0 THEN 'nonpositive_equity' WHEN parent_block OR equity_block THEN 'comparison_version_conflict' "+ttm+"WHEN equity IS NULL OR equity_py IS NULL THEN 'equity_endpoint_missing' ",
        'roa_ttm':clock+"WHEN assets<=0 OR assets_py<=0 THEN 'nonpositive_assets' WHEN net_final IS NULL THEN 'consolidated_ttm_incomplete' WHEN assets IS NULL OR assets_py IS NULL THEN 'asset_endpoint_missing' ",
        'revenue_yoy':clock+"WHEN NOT general THEN 'financial_revenue_comparability' WHEN income_py=0 THEN 'zero_revenue_base' WHEN income_py IS NULL THEN 'prior_revenue_missing' WHEN income IS NULL THEN 'current_revenue_missing' ",
        'leverage':clock+"WHEN assets<=0 OR liabilities<0 THEN 'invalid_balance_domain' WHEN assets IS NULL THEN 'dated_assets_missing' WHEN liabilities IS NULL THEN 'dated_liabilities_missing' ",
        'cash_profit':clock+"WHEN cash_net=0 THEN 'zero_profit' WHEN cash_net IS NULL THEN 'dated_consolidated_profit_missing' WHEN ocf IS NULL THEN 'dated_ocf_missing' ",
    }
    return "CASE "+reasons[f]+"ELSE 'scope_or_version_not_resolved' END"


def monthly(c,r,panels,m,out):
    baseline(c,r,panels,m)
    old=r.json(panels[2]['months'][m])
    bind_ref(c,r,'fallback',old['outputs']['ttm_fallbacks'])
    use_proofs(c)
    calculate(c)
    paths={k:out/(k+'.parquet') for k in ('model_features','parent_amounts','financial_inputs','ttm_fallbacks','delta','component_use','reasons')}
    cols=','.join(f"s.{f} AS {col}" for f,col in FEATURE_NAMES.items())
    save(c,f"""SELECT o.* EXCLUDE(file_row_number) REPLACE ({cols},coalesce(o.loss_flag,
        CASE WHEN s.general AND s.cash_net IS NOT NULL THEN s.cash_net<0 END) AS loss_flag)
        FROM old o JOIN scored s ON s.ord=o.file_row_number ORDER BY s.ord""",paths['model_features'])
    save(c,f"""SELECT p.* REPLACE (s.parent_final AS parent_profit_ttm_cny,
        CASE WHEN p.parent_profit_ttm_cny IS NULL AND s.parent_final IS NOT NULL THEN 'v7_dated_components' ELSE p.source END AS source,
        (p.recovered_numerator OR (p.parent_profit_ttm_cny IS NULL AND s.parent_final IS NOT NULL)) AS recovered_numerator)
        FROM parent p JOIN scored s USING({KEY}) ORDER BY ord""",paths['parent_amounts'])
    reusable={'net_final':'consolidated_profit_ttm_cny','cash_net':'consolidated_profit_ytd_cny','ocf':'operating_cashflow_ytd_cny',
              'income':'revenue_ytd_cny','income_py':'prior_revenue_ytd_cny','assets':'assets_end_cny','assets_py':'assets_prior_end_cny',
              'liabilities':'liabilities_end_cny','equity':'parent_equity_end_cny','equity_py':'parent_equity_prior_end_cny'}
    amounts=','.join(f'CASE WHEN general AND read_current THEN {k} END AS {v}' for k,v in reusable.items())
    save(c,f"""SELECT {KEY},price_volume_valid,report_period,first_disclosure,report_age_days,h0_tick AS source_state_day,
        kind,parent_final AS parent_profit_ttm_cny,{amounts},CASE WHEN timely THEN book END AS ordinary_book_cny,
        cap AS vendor_positive_market_cap_cny,raw_cap AS source_market_cap_cny FROM scored ORDER BY ord""",paths['financial_inputs'])
    back=[]
    for f in TTM_FACTORS:
        for col in c.table('fallback').columns:
            if col==f+'_with_fallback':
                back.append(f'coalesce(s.{f},b.{f}_back_value) AS {col}')
            elif col.startswith(f+'_'):
                back.append(f'CASE WHEN s.{f} IS NULL THEN b.{col} END AS {col}')
    save(c,f"SELECT b.* REPLACE ({','.join(back)}) FROM fallback b JOIN scored s USING({KEY}) ORDER BY ord",paths['ttm_fallbacks'])
    save(c,"""SELECT ord,security_id,role,part,term,pub,route FROM uses ORDER BY ord,role""",paths['component_use'])
    changed=' OR '.join(f'(old_{f} IS NULL AND {f} IS NOT NULL)' for f in FEATURE_NAMES)
    values=','.join(f'CASE WHEN old_{f} IS NULL THEN {f} END {f}' for f in FEATURE_NAMES)
    save(c,f"""SELECT ord,{KEY},report_period,first_disclosure,h0_tick,cap,cap_batch,book,parent_final,net_final,
        parent_ttm AS inherited_parent_ttm,net_ttm AS inherited_net_ttm,{','.join(k for k in ROLES if k!='book')},
        cash_net,{values} FROM scored WHERE {changed} OR (parent_ttm IS NULL AND parent_final IS NOT NULL)
        OR (net_ttm IS NULL AND net_final IS NOT NULL) ORDER BY ord""",paths['delta'])
    groups=','.join(f"('{f}',s.{f} IS NULL,{reason(f)})" for f in FEATURE_NAMES)
    save(c,f"""SELECT g.factor,g.why,count(*)::BIGINT AS n,count_if(price_volume_valid)::BIGINT eligible FROM scored s
        LEFT JOIN clocks m ON (m.security_id,m.stock_code,m.signal_day)=(s.security_id,s.stock_code,s.signal_day)
        CROSS JOIN LATERAL (VALUES {groups}) g(factor,missing,why) WHERE g.missing GROUP BY ALL ORDER BY ALL""",paths['reasons'])
    stats={k:old['statistics'][k] for k in ('rows','price_volume')}
    stats['coverage']=[]
    for pool,cond in [('all','true'),('price_volume','price_volume_valid')]:
        expressions=[]
        for names in GROUPS.values():
            before=' AND '.join('old_'+f+' IS NOT NULL' for f in names)
            after=' AND '.join(f+' IS NOT NULL' for f in names)
            expressions.extend([f'count_if({before})',f'count_if({after})',f'count_if(({before}) AND NOT ({after}))'])
        observed=c.sql('SELECT count(*),'+','.join(expressions)+' FROM scored WHERE '+cond).fetchall()[0]
        den=stats['price_volume' if pool=='price_volume' else 'rows']
        if observed[0]!=den: raise ValueError('fixed sample denominator changed')
        for j,f in enumerate(GROUPS):
            before,after,exited=[int(x or 0) for x in observed[1+3*j:4+3*j]]
            if exited: raise ValueError('unexpected removal: '+f)
            stats['coverage'].append(dict(pool=pool,factor=f,before=before,after=after,added=after-before,denominator=den))
    return paths,stats


def build(settings,pins):
    from .style_cap_panel import PINS as CAP
    r=FrozenReader(settings)
    panels=prior_releases(r)
    ev=r.json(pins['evidence'])
    if any(ev['dependencies'][k]!=pins[k] for k in ('plan','collection','cells','basis')):
        raise ValueError('evidence belongs to different frozen inputs')
    deps=dict(previous=read(V6)['panel'],base=read(V4)['panel'],v5=read(V5)['panel'],evidence=pins['evidence'],
              engine=sha256(Path(__file__)),rules={n:sha256(Path(__file__).with_name(n+'.py')) for n in
                ('ml_coverage_queue','ml_finance_panel','ml_finance_periods')})
    root=settings.mart/NAME/'panel'/fingerprint(deps)
    months={}
    with exclusive_file_lock(settings.state/'ml-coverage-v7-panel.lock'), duckdb.connect(config={'threads':3,'memory_limit':'2200MB'}) as c:
        bind_shared(c,r,panels)
        for tbl,key in [('proofs','proofs'),('market','market_audit'),('clocks','clock_audit')]:
            bind_ref(c,r,tbl,ev['outputs'][key])
        bind_ref(c,r,'pieces',r.json(read(V4)['periods'])['outputs']['components'])
        bind_ref(c,r,'book_source',r.json(read(CAP)['sources'])['outputs']['statements'])
        v=r.json(read(V6)['versions'])['outputs']
        bind_ref(c,r,'comparison',v['comparison_guards'])
        bind_ref(c,r,'assessed',v['assessment'])
        c.execute("""CREATE TEMP TABLE scope_guards AS SELECT security_id,part period,pub,scope_change wide_scope FROM comparison
            UNION SELECT security_id,review_period,pub,scope_change FROM comparison
            UNION SELECT security_id,part,first_day,true FROM assessed WHERE initial_decision='two_accounting_bases'""")
        for month,ref in panels[2]['months'].items():
            folder=root/month
            checkpoint(settings,r,folder,dict(run=fingerprint(deps),month=month,previous=ref),
                       lambda out:monthly(c,r,panels,month,out))
            months[month]=file_reference(settings,folder/'manifest.json')
        path=root/'manifest.json'
        payload=dict(kind=NAME,dependencies=deps,months=months)
        if not path.exists(): json_new(path,payload)
        if read(path)!=payload: raise ValueError('release manifest does not match verified months')
    return file_reference(settings,path)
