"""Null-only annual-FY/companion overlay, with separately reviewed revisions.

Original artifacts stay immutable. Approved existing-asset/ROA revisions are
applied by annual_recovery_revisions and stored separately from new coverage.
"""
from pathlib import Path

import duckdb

from .bulk_month import fingerprint
from .csmar_indicator_history import checkpoint
from .lake import json_new,sha256
from .locking import exclusive_file_lock
from .market_month import file_reference
from .ml_complete_queue import bind_ref,read
from .ml_disclosure_queue import V4,V6
from .ml_finance_panel import FEATURE_NAMES
from .profit_pilot import RELEASE as PILOT,merged_month,numbered
from .profit_pilot_queue import historical_components
from .published_experiments import PublicationReader
from .style_panel import save

FIELDS={'income':'revenue_ytd_cny','income_py':'prior_revenue_ytd_cny',
        'equity':'parent_equity_end_cny','equity_py':'parent_equity_prior_end_cny',
        'assets':'assets_end_cny','assets_py':'assets_prior_end_cny','cash_net':'consolidated_profit_ytd_cny'}
FINALS={'parent':'parent_profit_ttm_cny','net':'consolidated_profit_ttm_cny'}
DEPENDENCIES={'ep':('parent_profit_ttm_cny',),
 'parent_roe_ttm':('parent_profit_ttm_cny','parent_equity_end_cny','parent_equity_prior_end_cny'),
 'roa_ttm':('consolidated_profit_ttm_cny','assets_end_cny','assets_prior_end_cny'),
 'revenue_yoy':('revenue_ytd_cny','prior_revenue_ytd_cny'),
 'leverage':('assets_end_cny','liabilities_end_cny'),
 'cash_profit':('consolidated_profit_ytd_cny','operating_cashflow_ytd_cny')}
SAFE_REASONS={'ep':('parent_ttm_incomplete',),'parent_roe_ttm':('parent_ttm_incomplete','equity_endpoint_missing'),
 'roa_ttm':('consolidated_ttm_incomplete','asset_endpoint_missing','dated_assets_missing'),
 'revenue_yoy':('prior_revenue_missing','current_revenue_missing'),
 'leverage':('dated_assets_missing','dated_liabilities_missing'),
 'cash_profit':('dated_consolidated_profit_missing','dated_ocf_missing')}


def project_month(con):
    """Input: model_features/financial_inputs with ord, month_components, context,
    amount_delta, pieces, guards9, gaps, scope, profit_evidence, companion_evidence,
    endpoint_blocks (exact unresolved old-amount/date/role segments).
    All source evidence is already approved; this function additionally enforces
    row-time, exact main-period, role, template, components and V9 admission.
    """
    for table in ('model_features','financial_inputs','month_components','context','amount_delta'):
        if con.execute(f'SELECT count(*)-count(DISTINCT ord) FROM {table}').fetchall()[0][0]:
            raise ValueError('Duplicate annual-recovery ordinal in '+table)
    if con.execute('''SELECT count(*) FROM model_features m FULL JOIN financial_inputs f USING(ord)
      WHERE (m.security_id,m.stock_code,m.trade_date,m.price_volume_valid) IS DISTINCT FROM
      (f.security_id,f.stock_code,f.trade_date,f.price_volume_valid)''').fetchall()[0][0]:
        raise ValueError('Annual-recovery baseline key mismatch')
    con.execute('''CREATE OR REPLACE TEMP TABLE admission AS SELECT f.*,c.h0_tick,c.parent_block,c.equity_block,
      c.read_current OR d.new_clock IS NOT NULL read_current,
      coalesce((c.report_period=f.report_period AND c.timely) OR d.new_clock IS NOT NULL,false) timely,
      p.parent0,p.parent_fy,p.parent4,p.net0,p.net_fy,p.net4
      FROM financial_inputs f JOIN month_components p ON p.ord=f.ord
      JOIN context c ON (f.ord,f.security_id,f.stock_code,f.trade_date)=(c.ord,c.security_id,c.stock_code,c.trade_date)
      LEFT JOIN amount_delta d ON (f.ord,f.security_id,f.stock_code,f.trade_date,f.report_period)=
          (d.ord,d.security_id,d.stock_code,d.trade_date,d.report_period)
      WHERE EXISTS(SELECT 1 FROM scope s WHERE s.sid=f.security_id AND s.carrier=f.report_period)
        AND f.first_disclosure<f.trade_date::DATE AND f.trade_date::DATE-f.report_period BETWEEN 0 AND 250
        AND (c.report_period=f.report_period OR d.new_clock IS NOT NULL)
        AND (f.security_id=f.stock_code OR d.new_clock IS NOT NULL)
        AND (d.new_clock IS NULL OR d.first_disclosure=f.first_disclosure)''')
    slots=','.join(f"('{role}','{field}','{'revenue' if role.startswith('income') else 'parent_equity' if role.startswith('equity') else 'profit' if role=='cash_net' else 'assets'}',"
                  +( "last_day(a.report_period-INTERVAL '1 year')" if role.endswith('_py') else 'a.report_period')
                  +f',a.{field})' for role,field in FIELDS.items())
    # Companion proofs are applicable only to their explicitly reviewed main report.
    con.execute(f'''CREATE OR REPLACE TEMP TABLE selected_companions AS SELECT a.ord,a.security_id,a.stock_code,
      a.trade_date,a.report_period,a.price_volume_valid,x.field,x.role,x.term,p.part,x.old_value,p.amt new_value,
      p.pub,p.last_day,p.route,p.witness,NULL::DOUBLE current_amount,NULL::DOUBLE fy_amount,NULL::DOUBLE prior_amount,
      false same_report_other_term
      FROM admission a CROSS JOIN LATERAL(VALUES {slots}) x(role,field,term,part,old_value)
      JOIN companion_evidence p ON (p.sid,p.report_period,p.role,p.part,p.term,p.template)=
        (a.security_id,a.report_period,x.role,x.part,x.term,a.kind)
      LEFT JOIN pieces k ON k.security_id=a.security_id AND k.period=a.report_period AND k.tick=a.h0_tick
        AND k.role=CASE WHEN x.role='cash_net' THEN 'net0' ELSE x.role END
      WHERE a.timely AND (a.read_current OR a.kind='general_only') AND x.old_value IS NULL AND isfinite(p.amt)
        AND p.pub>=p.carrier AND p.carrier>=p.part AND p.pub<a.trade_date::DATE
        AND (p.last_day IS NULL OR p.last_day>=a.trade_date::DATE) AND nullif(p.witness,'') IS NOT NULL
        AND nullif(p.route,'') IS NOT NULL
        AND (a.kind='general_only' AND (k.role IS NULL OR k.compatible)
          OR p.entity IS NOT NULL AND k.compatible AND k.entity=p.entity AND k.kind=a.kind)
        AND (k.amount IS NULL OR abs(k.amount-p.amt)<.005 OR p.pub>k.pub)
        AND (k.route IS DISTINCT FROM 'same_day_amount_conflict' OR p.pub>=k.starts)
        AND (k.route IS DISTINCT FROM 'version_expired' OR p.pub+1>=k.starts)
        AND NOT EXISTS(SELECT 1 FROM guards9 z WHERE z.security_id=a.security_id
          AND z.period IN(a.report_period,p.part) AND z.pub<a.trade_date::DATE AND z.wide)''')
    profits=[]
    for family,term in [('parent','parent_profit'),('net','profit')]:
        field=FINALS[family]
        profits.append(f'''SELECT a.ord,a.security_id,a.stock_code,a.trade_date,a.report_period,a.price_volume_valid,'{field}' AS field,
          '{family}_fy' AS role,'{term}' AS term,p.part,a.{field} old_value,
          a.{family}0+p.amt-a.{family}4 new_value,p.pub,p.last_day,p.route,p.witness,
          a.{family}0 current_amount,p.amt fy_amount,a.{family}4 prior_amount,
          NOT EXISTS(SELECT 1 FROM scope s WHERE (s.sid,s.part,s.carrier,s.term)=
            (p.sid,p.part,a.report_period,p.term)) same_report_other_term
          FROM admission a JOIN profit_evidence p ON p.sid=a.security_id AND p.term='{term}'
            AND p.part=make_date(year(a.report_period)-1,12,31)
          LEFT JOIN pieces k ON k.security_id=a.security_id AND k.period=a.report_period
            AND k.tick=a.h0_tick AND k.role='{family}_fy'
          WHERE a.kind='general_only' AND a.timely AND (a.read_current OR a.kind='general_only')
            AND month(a.report_period)<>12 AND a.{field} IS NULL AND a.{family}_fy IS NULL
            AND isfinite(a.{family}0) AND isfinite(a.{family}4) AND isfinite(p.amt)
            AND isfinite(a.{family}0+p.amt-a.{family}4)
            AND p.pub>=p.part AND p.pub<a.trade_date::DATE AND (p.last_day IS NULL OR p.last_day>=a.trade_date::DATE)
            AND nullif(p.witness,'') IS NOT NULL AND nullif(p.route,'') IS NOT NULL {'AND NOT a.parent_block' if family=='parent' else ''}
            AND EXISTS(SELECT 1 FROM scope s WHERE (s.sid,s.part,s.carrier)=(p.sid,p.part,a.report_period))
            AND (k.role IS NULL OR k.compatible)
            AND (k.amount IS NULL OR abs(k.amount-p.amt)<.005 OR p.pub>k.pub)
            AND (k.route IS DISTINCT FROM 'same_day_amount_conflict' OR p.pub>=k.starts)
            AND (k.route IS DISTINCT FROM 'version_expired' OR p.pub+1>=k.starts)
            AND NOT EXISTS(SELECT 1 FROM guards9 z WHERE z.security_id=a.security_id
              AND z.period IN(a.report_period,p.part) AND z.pub<a.trade_date::DATE
              AND (z.wide OR '{family}'='parent'))''')
    con.execute('CREATE OR REPLACE TEMP TABLE candidates AS FROM selected_companions UNION ALL '+' UNION ALL '.join(profits))
    if con.execute('''SELECT count(*) FROM(SELECT ord,field FROM candidates GROUP BY 1,2
      HAVING count(DISTINCT new_value)>1)''').fetchall()[0][0]:
        raise ValueError('Conflicting annual-recovery field evidence')
    con.execute('''CREATE OR REPLACE TEMP TABLE amount_changes AS SELECT ord,security_id,stock_code,trade_date,
      report_period,price_volume_valid,field,role,term,part,old_value,new_value,current_amount,fy_amount,prior_amount,same_report_other_term,
      max(pub) pub,min(last_day) last_day,string_agg(DISTINCT route,'|' ORDER BY route) route,
      string_agg(DISTINCT witness,'|' ORDER BY witness) witness FROM candidates GROUP BY ALL''')
    fields=[*FIELDS.values(),*FINALS.values()]
    piv=','.join(f"max(new_value) FILTER(WHERE field='{field}') {field}" for field in fields)
    fill=','.join(f'coalesce(f.{field},p.{field}) AS {field}' for field in fields)
    con.execute('CREATE OR REPLACE TEMP VIEW projected_inputs AS WITH p AS(SELECT ord,'+piv+
      ' FROM amount_changes GROUP BY ord) SELECT f.* REPLACE('+fill+') FROM financial_inputs f LEFT JOIN p USING(ord)')
    calculations={
      'ep':('f.parent_profit_ttm_cny','f.vendor_positive_market_cap_cny','NOT a.parent_block'),
      'parent_roe_ttm':('f.parent_profit_ttm_cny',"CASE WHEN f.parent_equity_end_cny>0 AND f.parent_equity_prior_end_cny>0 THEN (f.parent_equity_end_cny+f.parent_equity_prior_end_cny)/2 END",'NOT a.parent_block AND NOT a.equity_block'),
      'roa_ttm':('f.consolidated_profit_ttm_cny',"CASE WHEN f.assets_end_cny>0 AND f.assets_prior_end_cny>0 THEN (f.assets_end_cny+f.assets_prior_end_cny)/2 END",'true'),
      'revenue_yoy':('f.revenue_ytd_cny-f.prior_revenue_ytd_cny','abs(f.prior_revenue_ytd_cny)',"a.kind='general_only'"),
      'leverage':('f.liabilities_end_cny','f.assets_end_cny','f.liabilities_end_cny>=0'),
      'cash_profit':('f.operating_cashflow_ytd_cny','abs(f.consolidated_profit_ytd_cny)','true')}
    endpoint_conflict="""EXISTS(SELECT 1 FROM endpoint_blocks l WHERE l.sid=f.security_id
      AND l.report_period=f.report_period AND l.template=f.kind AND l.role='assets_py' AND l.term='assets'
      AND l.part=last_day(f.report_period-INTERVAL '1 year') AND l.month=strftime(f.trade_date,'%Y-%m')
      AND f.trade_date::DATE BETWEEN l.lo AND l.hi AND l.amt IS NOT NULL
      AND f.assets_prior_end_cny::DECIMAL(32,2)=l.amt)"""
    n,d,g=calculations['roa_ttm']
    calculations['roa_ttm']=(n,d,f'NOT ({endpoint_conflict})')
    queries=[]
    for factor,(num,den,gate) in calculations.items():
        allowed=','.join("'"+x+"'" for x in SAFE_REASONS[factor])
        deps=','.join("'"+x+"'" for x in DEPENDENCIES[factor])
        queries.append(f'''SELECT f.ord,f.security_id,f.stock_code,f.trade_date,f.report_period,f.price_volume_valid,'{factor}' AS factor,
          m.{FEATURE_NAMES[factor]} old_value,({num}) numerator,({den}) denominator,({num})/({den}) new_value,
          bool_or(e.same_report_other_term) same_report_other_term,
          max(e.pub) pub,min(e.last_day) last_day,string_agg(DISTINCT e.route,'|' ORDER BY e.route) route,
          string_agg(DISTINCT e.witness,'|' ORDER BY e.witness) witness
          FROM projected_inputs f JOIN admission a USING(ord) JOIN model_features m ON m.ord=f.ord
          JOIN amount_changes e ON e.ord=f.ord AND e.field IN ({deps})
          WHERE m.{FEATURE_NAMES[factor]} IS NULL AND ({gate}) AND ({den})>0 AND isfinite(({den}))
            AND isfinite(({num})) AND isfinite(({num})/({den}))
            AND EXISTS(SELECT 1 FROM gaps g WHERE g.ord=f.ord AND g.factor='{factor}' AND g.reason IN ({allowed})
              AND g.disposition<>'recovered') GROUP BY ALL''')
    con.execute('CREATE OR REPLACE TEMP TABLE factor_changes AS '+' UNION ALL '.join(queries))
    if con.execute('SELECT count(*)-count(DISTINCT(ord,factor)) FROM factor_changes').fetchall()[0][0]:
        raise ValueError('Duplicate annual factor projection')
    con.execute('''CREATE OR REPLACE TEMP TABLE flag_changes AS SELECT f.ord,f.security_id,f.stock_code,
      f.trade_date,f.report_period,f.price_volume_valid,'loss_flag' AS flag,m.loss_flag old_value,
      f.consolidated_profit_ytd_cny<0 new_value,e.pub,e.last_day,e.route,e.witness
      FROM projected_inputs f JOIN model_features m USING(ord) JOIN amount_changes e ON e.ord=f.ord
      WHERE e.field='consolidated_profit_ytd_cny' AND e.role='cash_net' AND m.loss_flag IS NULL
        AND isfinite(f.consolidated_profit_ytd_cny)''')
    factors=list(calculations)
    pivot=','.join(f"max(new_value) FILTER(WHERE factor='{k}') {k}" for k in factors)
    replacements=','.join(f'coalesce(m.{FEATURE_NAMES[k]},p.{k}) AS {FEATURE_NAMES[k]}' for k in factors)
    replacements+=',coalesce(m.loss_flag,z.new_value) AS loss_flag'
    con.execute('CREATE OR REPLACE TEMP VIEW projected_features AS WITH p AS(SELECT ord,'+pivot+
      ' FROM factor_changes GROUP BY ord) SELECT m.* REPLACE('+replacements+') FROM model_features m LEFT JOIN p USING(ord) LEFT JOIN flag_changes z USING(ord)')
    dynamic={
      'ep':"CASE WHEN f.parent_profit_ttm_cny IS NULL THEN 'parent_ttm_incomplete' END",
      'parent_roe_ttm':"CASE WHEN f.parent_equity_end_cny<=0 OR f.parent_equity_prior_end_cny<=0 THEN 'nonpositive_equity' WHEN f.parent_profit_ttm_cny IS NULL THEN 'parent_ttm_incomplete' WHEN f.parent_equity_end_cny IS NULL OR f.parent_equity_prior_end_cny IS NULL THEN 'equity_endpoint_missing' END",
      'roa_ttm':f"CASE WHEN {endpoint_conflict} THEN 'asset_endpoint_edition_unresolved' WHEN f.assets_end_cny<=0 OR f.assets_prior_end_cny<=0 THEN 'nonpositive_assets' WHEN f.consolidated_profit_ttm_cny IS NULL THEN 'consolidated_ttm_incomplete' WHEN f.assets_end_cny IS NULL OR f.assets_prior_end_cny IS NULL THEN 'asset_endpoint_missing' END",
      'revenue_yoy':"CASE WHEN f.prior_revenue_ytd_cny=0 THEN 'zero_revenue_base' WHEN f.prior_revenue_ytd_cny IS NULL THEN 'prior_revenue_missing' WHEN f.revenue_ytd_cny IS NULL THEN 'current_revenue_missing' END",
      'leverage':"CASE WHEN f.assets_end_cny<=0 THEN 'nonpositive_assets' WHEN f.assets_end_cny IS NULL THEN 'dated_assets_missing' WHEN f.liabilities_end_cny IS NULL THEN 'dated_liabilities_missing' WHEN f.liabilities_end_cny<0 THEN 'negative_liabilities' END",
      'cash_profit':"CASE WHEN f.consolidated_profit_ytd_cny=0 THEN 'zero_profit' WHEN f.consolidated_profit_ytd_cny IS NULL THEN 'dated_consolidated_profit_missing' WHEN f.operating_cashflow_ytd_cny IS NULL THEN 'dated_ocf_missing' END"}
    remaining=[]
    for factor,formula in dynamic.items():
        allowed=','.join("'"+x+"'" for x in SAFE_REASONS[factor])
        remaining.append(f'''SELECT f.ord,f.security_id,f.stock_code,f.trade_date,f.report_period,f.price_volume_valid,g.factor,g.reason old_reason,
          CASE WHEN g.reason IN ({allowed}) THEN coalesce(({formula}),g.reason) ELSE g.reason END reason
          FROM projected_inputs f JOIN projected_features m USING(ord) JOIN gaps g ON g.ord=f.ord
          WHERE g.factor='{factor}' AND g.disposition<>'recovered' AND NOT coalesce(isfinite(m.{FEATURE_NAMES[factor]}),false)
            AND EXISTS(SELECT 1 FROM scope s WHERE s.sid=f.security_id AND s.carrier=f.report_period)''')
    con.execute('CREATE OR REPLACE TEMP TABLE remaining_reasons AS '+' UNION ALL '.join(remaining))


def publish_projection(settings,queue_ref,profit_ref,companions_ref):
    from .annual_recovery_revisions import assets_repairs,apply_month
    reader=PublicationReader(settings);release=read(PILOT)
    if release.get('published') is not True:raise ValueError('Annual recovery requires the accepted pilot baseline')
    baseline_ref=release['panel'];pilot=reader.json(baseline_ref)
    v9=reader.json(pilot['dependencies']['panel']);prior=reader.json(pilot['outputs']['months'])
    if len(v9['months'])!=70 or set(prior)!=set(v9['months']):
        raise ValueError('Annual recovery requires all 70 matching frozen baseline months')
    queue=reader.json(queue_ref);profit=reader.json(profit_ref);companions=reader.json(companions_ref)
    if queue['dependencies']['pilot']!=baseline_ref or queue['dependencies']['v9']!=pilot['dependencies']['panel']:
        raise ValueError('Annual queue does not belong to the current accepted pilot baseline')
    if any(item['dependencies'].get('queue')!=queue_ref for item in (profit,companions)):
        raise ValueError('Annual evidence is bound to a different queue')
    pieces_ref=reader.json(read(V4)['periods'])['outputs']['components']
    versions_ref=read(V6)['versions']
    deps=dict(queue=queue_ref,profit=profit_ref,companions=companions_ref,baseline=baseline_ref,
      pieces=pieces_ref,guard_versions=versions_ref,engine=sha256(Path(__file__)),
      implementation={name:sha256(Path(__file__).with_name(name+'.py')) for name in
                      ('profit_pilot','profit_pilot_queue','annual_recovery_revisions')})
    folder=settings.mart/'annual_recovery_v1'/fingerprint(deps)
    with exclusive_file_lock(settings.state/'annual_recovery_v1-projection.lock'),duckdb.connect(config={'threads':2,'memory_limit':'1GB'}) as con:
        bind_ref(con,reader,'scope',queue['outputs']['scope'])
        bind_ref(con,reader,'pending_all',queue['outputs']['pending'])
        bind_ref(con,reader,'profit_evidence',profit['outputs']['approved_fy'])
        bind_ref(con,reader,'companion_evidence',companions['outputs']['approved'])
        if 'endpoint_blocks' in companions['outputs']:
            bind_ref(con,reader,'endpoint_blocks',companions['outputs']['endpoint_blocks'])
        else:
            bind_ref(con,reader,'edition_ledger',companions['outputs']['edition_ledger'])
            con.execute("""CREATE TEMP VIEW endpoint_blocks AS FROM edition_ledger
              WHERE comparison='baseline_differs_from_prior_dual_source_edition' AND role='assets_py'""")
        bind_ref(con,reader,'pieces',pieces_ref)
        versions=reader.json(versions_ref)['outputs']
        bind_ref(con,reader,'scope_events',versions['comparison_guards']);bind_ref(con,reader,'v6_review',versions['assessment'])
        con.execute('''CREATE TEMP TABLE guards9 AS SELECT security_id,part period,pub,scope_change wide FROM scope_events
          UNION SELECT security_id,review_period,pub,scope_change FROM scope_events
          UNION SELECT security_id,part,first_day,true FROM v6_review WHERE initial_decision='two_accounting_bases' ''')
        assets_repairs(con,reader,queue_ref,companions_ref)
        # historical_components only needs the pure flags for attribution; full target scope is fixed by the queue.
        con.execute('''CREATE TEMP TABLE pure_profit_days(security_id VARCHAR,stock_code VARCHAR,trade_date TIMESTAMP,
          report_period DATE,parent_gap BOOLEAN,net_gap BOOLEAN)''')
        months={}
        for month,ref in sorted(v9['months'].items()):
            manifest=reader.json(ref);outputs=manifest['outputs']
            def produce(out):
                merged_month(con,reader,ref,prior[month])
                con.execute('CREATE OR REPLACE TEMP VIEW model_features AS FROM pilot_features')
                numbered(con,reader,'v9_inputs',outputs['financial_inputs'])
                bind_ref(con,reader,'pilot_amounts',reader.json(prior[month])['outputs']['profit_amount_updates'])
                con.execute('''CREATE OR REPLACE TEMP VIEW financial_inputs AS WITH p AS(SELECT ord,security_id,stock_code,trade_date,report_period,
                  max(new_final) FILTER(WHERE family='parent') parent_final,
                  max(new_final) FILTER(WHERE family='consolidated') net_final FROM pilot_amounts GROUP BY ALL)
                  SELECT f.* REPLACE(coalesce(f.parent_profit_ttm_cny,p.parent_final) AS parent_profit_ttm_cny,
                    coalesce(f.consolidated_profit_ttm_cny,p.net_final) AS consolidated_profit_ttm_cny)
                  FROM v9_inputs f LEFT JOIN p USING(ord,security_id,stock_code,trade_date,report_period)''')
                for name in ('amount_delta','repair_amounts'):
                    bind_ref(con,reader,name,outputs[name])
                con.execute("CREATE OR REPLACE TEMP TABLE gaps AS SELECT *,'unresolved' disposition FROM pending_all WHERE month_key=?",[month])
                bind_ref(con,reader,'context',reader.json(manifest['dependencies']['queue'])['outputs']['context'])
                apply_month(con)
                con.execute('CREATE OR REPLACE TEMP VIEW financial_inputs AS FROM revision_inputs')
                con.execute('CREATE OR REPLACE TEMP VIEW model_features AS FROM revision_features')
                con.execute('CREATE OR REPLACE TEMP TABLE pilot_selection AS SELECT DISTINCT sid security_id,carrier report_period FROM scope')
                historical_components(con);project_month(con)
                paths={name:out/(name+'.parquet') for name in
                  ('factor_changes','amount_changes','flag_changes','remaining_reasons','endpoint_revisions','roa_revisions')}
                for name,path in paths.items():
                    order='ord' if name in ('endpoint_revisions','roa_revisions') else 'ord,'+(
                        'field' if name=='amount_changes' else 'flag' if name=='flag_changes' else 'factor')
                    save(con,'FROM '+name+' ORDER BY '+order,path)
                return paths,{name:con.execute('SELECT count(*) FROM '+name).fetchall()[0][0] for name in paths}
            dest=folder/month
            checkpoint(settings,reader,dest,dict(run=fingerprint(deps),month=month,v9=ref,pilot=prior[month]),produce)
            months[month]=file_reference(settings,dest/'manifest.json')
        def index(out):
            path=out/'months.json';json_new(path,months)
            return {'months':path},dict(months=len(months))
        checkpoint(settings,reader,folder,deps,index)
    return file_reference(settings,folder/'manifest.json')
