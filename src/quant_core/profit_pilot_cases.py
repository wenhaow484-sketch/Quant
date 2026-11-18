"""Read-only, fixed-top-50 case closure over published sparse pilot outputs."""
import json
from pathlib import Path

import duckdb

from .bulk_month import fingerprint
from .csmar_indicator_history import checkpoint
from .lake import json_new, sha256
from .market_month import file_reference
from .ml_complete_queue import bind_ref
from .ml_finance_panel import FEATURE_NAMES
from .profit_pilot import merged_month, numbered
from .profit_pilot_queue import historical_components, select_baseline
from .published_experiments import PublicationReader
from .style_panel import save

REASONS=('no_approved_fy_evidence','outside_publication_interval','other_profit_components_missing',
         'admission_not_passed','asset_equity_endpoint_blocked','other_factor_blocked')


def aggregate_cases(con):
    """case_days is one frozen qualified pure-profit security-day per selected case."""
    if con.execute('SELECT count(*)-count(DISTINCT(security_id,trade_date)) FROM case_days').fetchall()[0][0]:
        raise ValueError('Duplicate case baseline security-day')
    if con.execute('SELECT count(*) FROM case_days WHERE joint_before').fetchall()[0][0]:
        raise ValueError('A pure-profit baseline day was already complete')
    con.execute('''CREATE OR REPLACE TEMP TABLE case_daily AS SELECT *,
        CASE WHEN joint_after THEN 'complete'
          WHEN parent_remaining='no_approved_fy_evidence' OR net_remaining='no_approved_fy_evidence' THEN 'no_approved_fy_evidence'
          WHEN parent_remaining='outside_publication_interval' OR net_remaining='outside_publication_interval' THEN 'outside_publication_interval'
          WHEN parent_remaining='other_profit_components_missing' OR net_remaining='other_profit_components_missing' THEN 'other_profit_components_missing'
          WHEN parent_remaining='admission_not_passed' OR net_remaining='admission_not_passed' THEN 'admission_not_passed'
          WHEN endpoint_blocked THEN 'asset_equity_endpoint_blocked' ELSE 'other_factor_blocked' END remaining_reason
        FROM case_days''')
    metrics=['parent_gap','net_gap','parent_ttm_added','net_ttm_added','ep_before','ep_after','roe_before','roe_after',
             'roa_before','roa_after','ep_added','roe_added','roa_added','joint_before','joint_after']
    sums=','.join(f'count_if({key})::BIGINT {key}_days' for key in metrics)
    reason_counts=','.join(f"count_if(remaining_reason='{reason}')::BIGINT {reason}_days" for reason in REASONS)
    con.execute(f'''CREATE OR REPLACE TEMP TABLE pilot_cases AS SELECT rank,security_id,report_period,
        count(*) baseline_days,min(trade_date) first_day,max(trade_date) last_day,{sums},{reason_counts},
        count_if(NOT joint_after)::BIGINT remaining_days,
        count_if(endpoint_blocked)::BIGINT coexisting_endpoint_blocked_days,
        min(trade_date) FILTER(WHERE parent_ttm_added) parent_ttm_first_day,
        max(trade_date) FILTER(WHERE parent_ttm_added) parent_ttm_last_day,
        min(trade_date) FILTER(WHERE net_ttm_added) net_ttm_first_day,
        max(trade_date) FILTER(WHERE net_ttm_added) net_ttm_last_day,
        min(trade_date) FILTER(WHERE joint_after) joint_first_day,max(trade_date) FILTER(WHERE joint_after) joint_last_day,
        string_agg(DISTINCT nullif(parent_route,''),'|' ORDER BY nullif(parent_route,'')) parent_sources,
        string_agg(DISTINCT nullif(net_route,''),'|' ORDER BY nullif(net_route,'')) net_sources
        FROM case_daily GROUP BY 1,2,3 ORDER BY rank''')


def publish_cases(settings,panel_ref):
    """Publish a separate local case manifest; never recompute or change the pilot.

    Returns a warehouse-relative path/SHA manifest. Case counts are restricted to
    the original qualified pure-profit days; expanded rows cannot enter its denominator.
    """
    reader=PublicationReader(settings)
    panel=reader.json(panel_ref)
    deps=panel['dependencies']
    baseline_ref=deps['panel']
    baseline=reader.json(baseline_ref)
    supplement=reader.json(panel['outputs']['months'])
    if baseline['dependencies']['stage']!='complete' or set(supplement)!=set(baseline['months']):
        raise ValueError('Case review requires complete same-month V9 and pilot outputs')
    review=reader.json(deps['filings']); structured=reader.json(deps['structured'])
    dependencies=dict(panel=panel_ref,v9=baseline_ref,top50=review['outputs']['pilot_selection'],
                      structured=deps['structured'],filings=deps['filings'],engine=sha256(Path(__file__)))
    folder=settings.reports/'profit_pilot_v1/cases'/fingerprint(dependencies)
    def produce(out):
        with duckdb.connect(config={'threads':2,'memory_limit':'1GB'}) as con:
            files=[str(reader.file(reader.json(ref)['outputs']['gap_decisions'])) for ref in baseline['months'].values()]
            con.read_parquet(files,union_by_name=True).create_view('gaps')
            bind_ref(con,reader,'top50',review['outputs']['pilot_selection'])
            select_baseline(con,50)
            if con.execute('SELECT count(*) FROM ((FROM top50 EXCEPT FROM pilot_selection) UNION ALL '
                           '(FROM pilot_selection EXCEPT FROM top50))').fetchall()[0][0]:
                raise ValueError('Case review differs from frozen top-50 selection')
            bind_ref(con,reader,'batch_fy',structured['outputs']['approved_fy'])
            bind_ref(con,reader,'original_fy',review['outputs']['filing_approved_fy'])
            columns='sid,part,term,pub,last_day,amt,route,witness'
            con.execute(f'CREATE TEMP VIEW approved_fy AS SELECT {columns} FROM batch_fy UNION ALL SELECT {columns} FROM original_fy')
            initialized=False
            for month,ref in sorted(baseline['months'].items()):
                m=reader.json(ref)
                merged_month(con,reader,ref,supplement[month])
                numbered(con,reader,'financial_inputs',m['outputs']['financial_inputs'])
                for name in ('amount_delta','repair_amounts'):
                    bind_ref(con,reader,name,m['outputs'][name])
                bind_ref(con,reader,'context',reader.json(m['dependencies']['queue'])['outputs']['context'])
                historical_components(con)
                bind_ref(con,reader,'updates',reader.json(supplement[month])['outputs']['profit_amount_updates'])
                if con.execute('SELECT count(*)-count(DISTINCT(ord,family)) FROM updates').fetchall()[0][0]:
                    raise ValueError('Repeated accepted TTM update')
                if con.execute('''SELECT count(*) FROM updates u LEFT JOIN financial_inputs f ON
                    (u.ord,u.security_id,u.stock_code,u.trade_date,u.report_period)=
                    (f.ord,f.security_id,f.stock_code,f.trade_date,f.report_period)
                    WHERE f.ord IS NULL OR u.old_final IS NOT NULL OR NOT coalesce(isfinite(u.new_final),false)
                      OR abs(u.new_final-(u.current_amount+u.fy_amount-u.prior_amount))>
                         1e-10*greatest(1,abs(u.new_final))''').fetchall()[0][0]:
                    raise ValueError('TTM evidence does not reconcile to the frozen key or its three components')
                if con.execute('''SELECT count(*) FROM pilot_changes p JOIN financial_inputs f USING(ord)
                    LEFT JOIN updates u ON u.ord=p.ord AND u.family=CASE WHEN p.factor='roa_ttm' THEN 'consolidated' ELSE 'parent' END
                    CROSS JOIN LATERAL(SELECT CASE p.factor WHEN 'ep' THEN f.vendor_positive_market_cap_cny
                      WHEN 'parent_roe_ttm' THEN CASE WHEN f.parent_equity_end_cny>0 AND f.parent_equity_prior_end_cny>0
                        THEN (f.parent_equity_end_cny+f.parent_equity_prior_end_cny)/2 END
                      WHEN 'roa_ttm' THEN CASE WHEN f.assets_end_cny>0 AND f.assets_prior_end_cny>0
                        THEN (f.assets_end_cny+f.assets_prior_end_cny)/2 END END denominator) d
                    WHERE u.ord IS NULL OR NOT coalesce(d.denominator>0,false)
                      OR abs(p.new_value-u.new_final/d.denominator)>1e-11*greatest(1,abs(p.new_value))''').fetchall()[0][0]:
                    raise ValueError('Case factor values do not reproduce from their accepted TTM and original denominator')
                joint_before=' AND '.join('isfinite(b.'+col+')' for col in FEATURE_NAMES.values())
                joint_after=' AND '.join('isfinite(a.'+col+')' for col in FEATURE_NAMES.values())
                endpoints='''(NOT coalesce(isfinite(a.parent_roe_ttm),false) AND
                    (f.parent_equity_end_cny IS NULL OR f.parent_equity_prior_end_cny IS NULL
                     OR f.parent_equity_end_cny<=0 OR f.parent_equity_prior_end_cny<=0)) OR
                    (NOT coalesce(isfinite(a.consolidated_roa_ttm),false) AND (f.assets_end_cny IS NULL
                     OR f.assets_prior_end_cny IS NULL OR f.assets_end_cny<=0 OR f.assets_prior_end_cny<=0))'''
                reasons=[]
                for family,prefix,term in [('parent','parent','parent_profit'),('consolidated','net','profit')]:
                    final='parent_profit_ttm_cny' if prefix=='parent' else 'consolidated_profit_ttm_cny'
                    alias='up' if prefix=='parent' else 'un'
                    exists=f"p.sid=f.security_id AND p.term='{term}' AND p.part=make_date(year(f.report_period)-1,12,31)"
                    reasons.append(f"CASE WHEN isfinite(f.{final}) OR {alias}.ord IS NOT NULL THEN 'complete' "
                        f"WHEN NOT EXISTS(SELECT 1 FROM approved_fy p WHERE {exists}) THEN 'no_approved_fy_evidence' "
                        f"WHEN NOT EXISTS(SELECT 1 FROM approved_fy p WHERE {exists} AND p.pub<f.trade_date::DATE "
                        "AND (p.last_day IS NULL OR p.last_day>=f.trade_date::DATE)) THEN 'outside_publication_interval' "
                        f"WHEN NOT coalesce(isfinite(c.{prefix}0) AND isfinite(c.{prefix}4),false) THEN 'other_profit_components_missing' "
                        f"ELSE 'admission_not_passed' END {prefix}_remaining")
                query=f'''SELECT s.rank,f.security_id,f.stock_code,f.trade_date,f.report_period,d.parent_gap,d.net_gap,
                    up.ord IS NOT NULL parent_ttm_added,un.ord IS NOT NULL net_ttm_added,
                    isfinite(b.parent_earnings_yield_ttm) ep_before,isfinite(a.parent_earnings_yield_ttm) ep_after,
                    isfinite(b.parent_roe_ttm) roe_before,isfinite(a.parent_roe_ttm) roe_after,
                    isfinite(b.consolidated_roa_ttm) roa_before,isfinite(a.consolidated_roa_ttm) roa_after,
                    a.parent_earnings_yield_ttm IS NOT NULL AND b.parent_earnings_yield_ttm IS NULL ep_added,
                    a.parent_roe_ttm IS NOT NULL AND b.parent_roe_ttm IS NULL roe_added,
                    a.consolidated_roa_ttm IS NOT NULL AND b.consolidated_roa_ttm IS NULL roa_added,
                    coalesce(({joint_before}),false) joint_before,coalesce(({joint_after}),false) joint_after,
                    coalesce(({endpoints}),false) endpoint_blocked,
                    coalesce(up.route,'') parent_route,coalesce(un.route,'') net_route,
                    up.witness parent_witness,un.witness net_witness,
                    up.pub parent_publication,up.last_day parent_valid_through,
                    un.pub net_publication,un.last_day net_valid_through,{','.join(reasons)}
                    FROM financial_inputs f JOIN month_components c ON c.ord=f.ord
                    JOIN top50 s ON (s.security_id,s.report_period)=(f.security_id,f.report_period)
                    JOIN pure_profit_days d ON (d.security_id,d.stock_code,d.trade_date,d.report_period)=
                      (f.security_id,f.stock_code,f.trade_date,f.report_period)
                    JOIN base_features b ON (b.ord,b.security_id,b.stock_code,b.trade_date)=
                      (f.ord,f.security_id,f.stock_code,f.trade_date)
                    JOIN pilot_features a ON (a.ord,a.security_id,a.stock_code,a.trade_date)=
                      (f.ord,f.security_id,f.stock_code,f.trade_date)
                    LEFT JOIN updates up ON (up.ord,up.family)=(f.ord,'parent')
                    LEFT JOIN updates un ON (un.ord,un.family)=(f.ord,'consolidated')
                    WHERE f.price_volume_valid AND d.price_volume_valid'''
                if not initialized:con.execute('CREATE TEMP TABLE case_days AS '+query)
                else:con.execute('INSERT INTO case_days '+query)
                initialized=True
            aggregate_cases(con)
            cases=con.execute('SELECT count(*),sum(baseline_days),sum(joint_after_days),sum(remaining_days) FROM pilot_cases').fetchall()[0]
            expected=con.execute('SELECT count(*),sum(eligible_days) FROM top50').fetchall()[0]
            if cases[:2]!=expected or cases[2]+cases[3]!=cases[1]:
                raise ValueError('Case denominators differ from frozen ranking')
            paths={name:out/(name+'.parquet') for name in ('pilot_cases','case_daily')}
            for name,path in paths.items():save(con,'FROM '+name+' ORDER BY '+('rank' if name=='pilot_cases' else 'rank,trade_date'),path)
            cursor=con.execute('SELECT * FROM pilot_cases ORDER BY rank')
            columns=[column[0] for column in cursor.description]
            records=[dict(zip(columns,row)) for row in cursor.fetchall()]
            path=out/'cases.json'
            json_new(path,json.loads(json.dumps(records,default=str)))
            paths['cases_json']=path
            return paths,dict(cases=cases[0],baseline_days=cases[1],joint_complete=cases[2],remaining=cases[3])
    checkpoint(settings,reader,folder,dependencies,produce)
    return file_reference(settings,folder/'manifest.json')
