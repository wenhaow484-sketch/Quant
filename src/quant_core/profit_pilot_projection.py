"""Sparse, guarded profit-FY projections over an immutable V9 month.

Required views: model_features/financial_inputs(with ord), pilot_components,
top50(rank/security_id/report_period), context, amount_delta, gaps, pieces, guards9, approved_fy.
pilot_components must come from profit_pilot_queue.historical_components, so its
current/prior amounts already reflect the explicit V9 repair flags.
"""
from .ml_finance_panel import FEATURE_NAMES


def project_month(con, *, original_routes=()):
    """Build sparse accepted amount/factor changes; never update input relations.

    Original routes are an explicit positive list supplied by the field reviewer.
    The batch route is fixed; unknown routes cannot affect the projection.
    """
    con.execute('CREATE OR REPLACE TEMP TABLE projection_routes(route VARCHAR,category VARCHAR)')
    con.execute("INSERT INTO projection_routes VALUES ('annual_profit_dated_package','batch')")
    for route in sorted(set(original_routes)):
        if route == 'annual_profit_dated_package' or not isinstance(route,str) or not route:
            raise ValueError('Invalid original-evidence route')
        con.execute("INSERT INTO projection_routes VALUES (?,'original')",[route])
    for table in ('model_features','financial_inputs','context','amount_delta','pilot_components'):
        if con.execute(f'SELECT count(*)-count(DISTINCT ord) FROM {table}').fetchall()[0][0]:
            raise ValueError('Duplicate month ordinal in '+table)
    if con.execute('SELECT count(*)-count(DISTINCT(security_id,report_period)) FROM top50').fetchall()[0][0]:
        raise ValueError('Duplicate frozen top-50 company-period')
    mismatch=con.execute('''SELECT count(*) FROM model_features m FULL JOIN financial_inputs f USING(ord)
        WHERE (m.security_id,m.stock_code,m.trade_date,m.price_volume_valid) IS DISTINCT FROM
              (f.security_id,f.stock_code,f.trade_date,f.price_volume_valid)''').fetchall()[0][0]
    if mismatch:
        raise ValueError('Model features and financial inputs do not share exact frozen keys')
    con.execute('''CREATE OR REPLACE TEMP TABLE profit_admission AS SELECT f.*,c.h0_tick,c.parent_block,c.equity_block,
        c.read_current OR d.new_clock IS NOT NULL read_current,
        coalesce((c.report_period=f.report_period AND c.timely) OR d.new_clock IS NOT NULL,false) timely,
        p.parent0,p.parent_fy,p.parent4,p.net0,p.net_fy,p.net4,
        p.baseline_pure_profit_day is_pure,rank.rank IS NOT NULL is_top50
        FROM financial_inputs f JOIN pilot_components p
          ON (f.security_id,f.stock_code,f.trade_date,f.report_period)=(p.security_id,p.stock_code,p.trade_date,p.report_period)
        LEFT JOIN top50 rank ON (f.security_id,f.report_period)=(rank.security_id,rank.report_period)
        JOIN context c ON (f.ord,f.security_id,f.stock_code,f.trade_date)=(c.ord,c.security_id,c.stock_code,c.trade_date)
        LEFT JOIN amount_delta d ON (f.ord,f.security_id,f.stock_code,f.trade_date,f.report_period)=
            (d.ord,d.security_id,d.stock_code,d.trade_date,d.report_period)
        WHERE f.kind='general_only' AND f.first_disclosure<f.trade_date::DATE
          AND f.trade_date::DATE-f.report_period BETWEEN 0 AND 250
          AND (c.report_period=f.report_period OR d.new_clock IS NOT NULL)
          AND (f.security_id=f.stock_code OR d.new_clock IS NOT NULL)
          AND (d.new_clock IS NULL OR d.first_disclosure=f.first_disclosure)''')
    con.execute('''CREATE OR REPLACE TEMP TABLE profit_eligible_evidence AS SELECT a.ord,a.security_id,a.stock_code,
        a.trade_date,a.report_period,a.first_disclosure,a.price_volume_valid,a.is_pure,a.is_top50,
        x.family,x.role,x.current_amount,x.prior_amount,x.old_final,p.part,p.pub,p.last_day,p.amt fy_amount,
        p.route,p.witness,t.category,a.equity_block,
        x.current_amount+p.amt-x.prior_amount new_final
        FROM profit_admission a CROSS JOIN LATERAL(VALUES
          ('parent','parent_fy','parent_profit',a.parent0,a.parent_fy,a.parent4,a.parent_profit_ttm_cny),
          ('consolidated','net_fy','profit',a.net0,a.net_fy,a.net4,a.consolidated_profit_ttm_cny))
          x(family,role,term,current_amount,old_fy,prior_amount,old_final)
        JOIN approved_fy p ON p.sid=a.security_id AND p.term=x.term
          AND p.part=make_date(year(a.report_period)-1,12,31)
        JOIN projection_routes t ON t.route=p.route
        LEFT JOIN pieces k ON k.security_id=a.security_id AND k.period=a.report_period
            AND k.tick=a.h0_tick AND k.role=x.role
        WHERE a.timely AND (a.read_current OR a.kind='general_only') AND month(a.report_period)<>12
          AND x.old_final IS NULL AND x.old_fy IS NULL
          AND isfinite(x.current_amount) AND isfinite(x.prior_amount) AND isfinite(p.amt)
          AND p.pub>=p.part AND p.pub<a.trade_date::DATE AND (p.last_day IS NULL OR p.last_day>=a.trade_date::DATE)
          AND nullif(p.witness,'') IS NOT NULL AND (x.family<>'parent' OR NOT a.parent_block)
          AND (k.role IS NULL OR k.compatible)
          AND (k.amount IS NULL OR abs(k.amount-p.amt)<.005 OR p.pub>k.pub)
          AND (k.route IS DISTINCT FROM 'same_day_amount_conflict' OR p.pub>=k.starts)
          AND (k.route IS DISTINCT FROM 'version_expired' OR p.pub+1>=k.starts)
          AND NOT EXISTS(SELECT 1 FROM guards9 z WHERE z.security_id=a.security_id
            AND z.period IN(a.report_period,p.part) AND z.pub<a.trade_date::DATE
            AND (z.wide OR x.family='parent'))''')
    if con.execute('''SELECT count(*) FROM(SELECT ord,family FROM profit_eligible_evidence
        GROUP BY 1,2 HAVING count(DISTINCT fy_amount)>1)''').fetchall()[0][0]:
        raise ValueError('Conflicting approved FY values on the same security-day/family')
    # Equivalent duplicated witnesses may coexist; keep all witness locations.
    con.execute('''CREATE OR REPLACE TEMP TABLE profit_amount_updates AS SELECT ord,security_id,stock_code,
        trade_date,report_period,first_disclosure,price_volume_valid,is_pure,is_top50,family,role,part,
        current_amount,prior_amount,old_final,fy_amount,new_final,max(pub) pub,min(last_day) last_day,
        string_agg(DISTINCT route,'|' ORDER BY route) route,string_agg(DISTINCT witness,'|' ORDER BY witness) witness,
        bool_or(category='batch') has_batch,bool_or(category='original') has_original,
        CASE WHEN bool_or(category='batch') THEN 'batch' ELSE 'original' END category
        FROM profit_eligible_evidence GROUP BY ALL''')
    con.execute(f'''CREATE OR REPLACE TEMP TABLE profit_factor_changes AS SELECT u.*,x.factor,x.old_value,
        u.new_final numerator,x.denominator,u.new_final/x.denominator new_value
        FROM profit_amount_updates u JOIN financial_inputs f USING(ord)
        JOIN model_features m ON (u.ord,u.security_id,u.stock_code,u.trade_date)=
          (m.ord,m.security_id,m.stock_code,m.trade_date) JOIN profit_admission a ON a.ord=u.ord
        CROSS JOIN LATERAL(VALUES
          ('ep','parent',m.{FEATURE_NAMES['ep']},f.vendor_positive_market_cap_cny,'parent_ttm_incomplete',true),
          ('parent_roe_ttm','parent',m.{FEATURE_NAMES['parent_roe_ttm']},
            CASE WHEN f.parent_equity_end_cny>0 AND f.parent_equity_prior_end_cny>0
              THEN (f.parent_equity_end_cny+f.parent_equity_prior_end_cny)/2 END,'parent_ttm_incomplete',NOT a.equity_block),
          ('roa_ttm','consolidated',m.{FEATURE_NAMES['roa_ttm']},
            CASE WHEN f.assets_end_cny>0 AND f.assets_prior_end_cny>0
              THEN (f.assets_end_cny+f.assets_prior_end_cny)/2 END,'consolidated_ttm_incomplete',true))
          x(factor,family,old_value,denominator,expected_reason,scope_ok)
        WHERE x.family=u.family AND x.old_value IS NULL AND x.denominator>0 AND isfinite(x.denominator)
          AND isfinite(u.new_final) AND x.scope_ok
          AND EXISTS(SELECT 1 FROM gaps g WHERE (g.ord,g.security_id,g.stock_code,g.trade_date,g.report_period,g.factor)=
            (u.ord,u.security_id,u.stock_code,u.trade_date,u.report_period,x.factor)
            AND g.reason=x.expected_reason AND g.disposition<>'recovered')''')
    if con.execute('SELECT count(*)-count(DISTINCT(ord,factor)) FROM profit_factor_changes').fetchall()[0][0]:
        raise ValueError('Duplicate sparse factor projection')
    replacements=','.join(f'coalesce(p.{factor},m.{column}) AS {column}' for factor,column in FEATURE_NAMES.items()
                          if factor in ('ep','parent_roe_ttm','roa_ttm'))
    con.execute('''CREATE OR REPLACE TEMP VIEW profit_projected_features AS WITH p AS (
        SELECT ord,max(new_value) FILTER(WHERE factor='ep') ep,
          max(new_value) FILTER(WHERE factor='parent_roe_ttm') parent_roe_ttm,
          max(new_value) FILTER(WHERE factor='roa_ttm') roa_ttm FROM profit_factor_changes GROUP BY ord)
        SELECT m.* REPLACE('''+replacements+''') FROM model_features m LEFT JOIN p USING(ord)''')


def coverage_summary(con, month):
    """Same-key monthly counts; classification counts are not additive across factors."""
    groups={**{key:(key,) for key in FEATURE_NAMES},'all_eight':tuple(FEATURE_NAMES)}
    rows=[]
    for pool,where in [('all','true'),('price_volume','m.price_volume_valid')]:
        for factor,members in groups.items():
            before=' AND '.join('isfinite(m.'+FEATURE_NAMES[k]+')' for k in members)
            after=' AND '.join('isfinite(p.'+FEATURE_NAMES[k]+')' for k in members)
            den,b,a,added,exited=con.execute(f'''SELECT count(*),count_if({before}),count_if({after}),
                count_if(({after}) AND NOT coalesce(({before}),false)),
                count_if(({before}) AND NOT coalesce(({after}),false))
                FROM model_features m JOIN profit_projected_features p USING(ord) WHERE {where}''').fetchall()[0]
            rows.append(dict(month=month,pool=pool,factor=factor,denominator=den,before=b or 0,after=a or 0,
                             added=added or 0,exited=exited or 0))
    classifications=con.execute('''SELECT factor,is_top50,is_pure,category,count(*) all_days,
        count_if(price_volume_valid) eligible_days FROM profit_factor_changes GROUP BY 1,2,3,4 ORDER BY 1,2,3,4''').fetchall()
    before=' AND '.join('isfinite(m.'+col+')' for col in FEATURE_NAMES.values())
    after=' AND '.join('isfinite(p.'+col+')' for col in FEATURE_NAMES.values())
    classifications += con.execute(f'''WITH origins AS (SELECT ord,bool_or(is_top50) is_top50,
        bool_or(is_pure) is_pure,CASE WHEN bool_or(category='original') THEN 'original' ELSE 'batch' END category
        FROM profit_factor_changes GROUP BY ord)
        SELECT 'all_eight',o.is_top50,o.is_pure,o.category,count(*),count_if(m.price_volume_valid)
        FROM model_features m JOIN profit_projected_features p USING(ord) JOIN origins o USING(ord)
        WHERE ({after}) AND NOT coalesce(({before}),false) GROUP BY 2,3,4 ORDER BY 2,3,4''').fetchall()
    return rows,classifications
