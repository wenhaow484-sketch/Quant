"""Dated repairs to already populated prior-year closing assets, separate from coverage gains."""
from .ml_complete_queue import bind_ref, read, RELEASE as V9
from .ml_disclosure_queue import V4, V6
from .ml_disclosure_evidence import REPAIR
from .style_coverage_sources import bind


def assets_repairs(con,reader,queue_ref,companions_ref):
    companion=reader.json(companions_ref)
    if companion['dependencies']['queue']!=queue_ref:
        raise ValueError('Asset audit and queue differ')
    hist=reader.json(read(V4)['history'])
    catalog=reader.json(hist['dependencies']['catalog'])
    pins=read(V9)
    for name,ref in [('asset_ledger',companion['outputs']['edition_ledger']),('asset_events',catalog['events']),
                     ('asset_facts',hist['outputs']['facts']),('asset_journal',hist['dependencies']['journal']),
                     ('asset_guards',reader.json(read(REPAIR)['core'])['outputs']['field_events']),
                     ('asset_wide',reader.json(read(V6)['versions'])['outputs']['comparison_guards']),
                     ('asset_decisions',reader.json(pins['evidence'])['outputs']['decisions'])]:
        bind_ref(con,reader,name,ref)
    financial=reader.json(reader.json(pins['evidence'])['dependencies']['financial'])
    bind(con,'asset_editions',[reader.file(x['file']) for x in financial['partitions']])
    # Regular reports can restate both opening and closing. Only the exact consolidated closing rows are used.
    con.execute("""CREATE TEMP TABLE asset_review AS SELECT DISTINCT sid,report_period,part,source_pub AS pub,amt AS old_amount,
        panda_amt AS amt,version_id,src_member,src_start,max(hi) AS horizon FROM asset_ledger
        WHERE role='assets_py' AND template='general_only' AND native_amt=panda_amt AND amt<>panda_amt
          AND comparison='baseline_differs_from_prior_dual_source_edition'
        GROUP BY sid,report_period,part,source_pub,amt,panda_amt,version_id,src_member,src_start;
        CREATE TEMP TABLE asset_versions AS SELECT security_id sid,report_end::DATE part,announced_on::DATE pub,
            total_assets::DECIMAL(32,2) amt,version_id,count(*) OVER(PARTITION BY security_id,report_end,announced_on) copies,
            (security_id=stock_code AND balance_check='pass' AND same_day_contents=1 AND reported_unit IN
             ('元','unspecified_by_supplier') AND reported_currency IN ('CNY','unspecified_by_supplier')
             AND accounting_standard IN ('PRC_CAS','unspecified_by_supplier')) IS TRUE clean,if_adjusted adj
            FROM asset_editions p WHERE EXISTS(SELECT 1 FROM asset_review k WHERE k.sid=p.security_id AND k.part=p.report_end);
        CREATE TEMP TABLE corrected_assets AS WITH confirmed AS (
          SELECT k.*,e.ann_locator,e.AnnouncementID,e.src_member AS event_member,e.src_start AS event_start,
            p.version_id initial_version,f.witness AS chain_witness
          FROM asset_review k JOIN asset_events e ON (e.security_id,e.stated_period,e.event_day)=(k.sid,k.part,k.pub)
            AND e.before_yuan=k.old_amount AND e.after_yuan=k.amt AND e.before_yuan+e.adjustment_yuan=e.after_yuan
          JOIN asset_facts f ON (f.security_id,f.part,f.term,f.pub,f.starts)=(k.sid,k.part,'assets',k.pub,k.pub+1)
            AND f.route='csmar_closed_correction_chain' AND f.amount::DECIMAL(32,2)=k.amt
          JOIN asset_versions p ON p.sid=k.sid AND p.part=k.part AND p.pub=e.original_notice_day AND p.amt=k.old_amount
            AND p.clean AND p.copies=1 AND p.adj=0
          JOIN asset_versions n ON (n.sid,n.part,n.pub,n.version_id)=(k.sid,k.part,k.pub,k.version_id)
            AND n.clean AND n.copies=1 AND n.adj=0 AND n.amt=k.amt
          WHERE e.AccountingSubjectCode='A001000000' AND e.AccountingSubject='资产总计'
            AND e.statement_scope='consolidated' AND e.state_role='A' AND e.column_role='closing'
            AND e.ReportObject='1' AND e.SubjectType='2' AND e.amount_status='exact'
            AND e.link_status IN ('matched_id','matched_composite') AND e.CorrectionDescription='1'
            AND e.ann_locator IS NOT NULL AND e.AnnouncementID IS NOT NULL AND e.original_notice_day<k.pub
            AND NOT EXISTS(SELECT 1 FROM asset_events t WHERE t.security_id=k.sid AND
                (t.stated_period=k.part OR t.stated_period IS NULL AND try_cast(t.CorrectionYear AS INT)=year(k.part))
                AND (t.AccountingSubjectCode='A001000000' OR nullif(t.AccountingSubjectCode,'') IS NULL)
                AND (t.event_day IS NULL OR t.event_day=k.pub AND t.column_role='closing' AND t.state_role='A'
                AND t.AccountingSubjectCode='A001000000' AND t.after_yuan IS DISTINCT FROM k.amt))
            AND NOT EXISTS(SELECT 1 FROM asset_wide z WHERE z.security_id=k.sid AND z.scope_change
                AND (z.part IN(k.part,k.report_period) OR z.review_period IN(k.part,k.report_period))
                AND (z.pub IS NULL OR z.pub<=k.pub))
            AND NOT EXISTS(SELECT 1 FROM asset_journal j WHERE j.security_id=k.sid AND
                j.report_period=year(k.part)::VARCHAR||'q'||quarter(k.part)::VARCHAR AND j.field='total_assets'
                AND (j.disclosure_date IS NULL OR j.disclosure_date::DATE=k.pub) AND
                (j.status<>'valid' OR j.value::DECIMAL(32,2) IS DISTINCT FROM k.amt))
            AND NOT EXISTS(SELECT 1 FROM asset_guards j WHERE j.security_id=k.sid AND j.field='total_assets'
                AND j.report_period=year(k.part)::VARCHAR||'q'||quarter(k.part)::VARCHAR
                AND (j.day IS NULL OR j.day::DATE=k.pub) AND nullif(j.field_guard,'') IS NOT NULL)
            AND NOT EXISTS(SELECT 1 FROM asset_decisions z WHERE (z.sid,z.part,z.term,z.pub)=(k.sid,k.part,'assets',k.pub)
                AND (z.amt<>k.amt OR z.decision<>'accepted'))),
        bounded AS (SELECT p.*,
            least(horizon,(SELECT min(t.event_day) FROM asset_events t WHERE t.security_id=p.sid
              AND (t.stated_period=p.part OR t.stated_period IS NULL AND try_cast(t.CorrectionYear AS INT)=year(p.part))
              AND (t.AccountingSubjectCode='A001000000' OR nullif(t.AccountingSubjectCode,'') IS NULL) AND t.event_day>p.pub),
              (SELECT min(z.pub) FROM asset_versions z WHERE (z.sid,z.part)=(p.sid,p.part) AND z.pub>p.pub AND
              (z.amt IS DISTINCT FROM p.amt OR NOT z.clean OR z.copies<>1)),
              (SELECT min(z.starts-1) FROM asset_facts z WHERE (z.security_id,z.part,z.term)=(p.sid,p.part,'assets')
                AND z.starts>p.pub+1 AND z.amount::DECIMAL(32,2) IS DISTINCT FROM p.amt),
              (SELECT min(z.pub) FROM asset_decisions z WHERE (z.sid,z.part,z.term)=(p.sid,p.part,'assets') AND z.pub>p.pub
                AND (z.amt<>p.amt OR z.decision<>'accepted')),
              (SELECT min(z.pub) FROM asset_wide z WHERE z.security_id=p.sid AND z.scope_change AND z.pub>p.pub
                AND (z.part IN(p.part,p.report_period) OR z.review_period IN(p.part,p.report_period))),
              (SELECT min(j.disclosure_date::DATE) FROM asset_journal j WHERE j.security_id=p.sid AND
                j.report_period=year(p.part)::VARCHAR||'q'||quarter(p.part)::VARCHAR AND j.field='total_assets'
                AND j.disclosure_date::DATE>p.pub),
              (SELECT min(j.day::DATE) FROM asset_guards j WHERE j.security_id=p.sid AND j.field='total_assets'
                AND j.report_period=year(p.part)::VARCHAR||'q'||quarter(p.part)::VARCHAR
                AND j.day::DATE>p.pub AND nullif(j.field_guard,'') IS NOT NULL)) AS last_day
            FROM confirmed p)
        SELECT DISTINCT sid,report_period,part,pub,last_day,old_amount,amt,'corrected_prior_closing_assets' route,
            concat_ws('|',AnnouncementID,ann_locator,event_member||'@'||event_start::VARCHAR,initial_version,version_id,
            src_member||'@'||src_start::VARCHAR,chain_witness) witness FROM bounded WHERE last_day>pub""")
    if con.execute("""SELECT count(*) FROM (SELECT sid,part,report_period,pub FROM corrected_assets
        GROUP BY ALL HAVING count(*)>1)""").fetchone()[0]:
        raise ValueError('Competing closing-asset corrections')


def apply_month(con):
    """Apply only to rows still carrying the old amount after publication. Never patch the original release."""
    con.execute("""CREATE OR REPLACE TEMP TABLE endpoint_revisions AS SELECT f.ord,f.security_id,f.stock_code,f.trade_date,
        f.price_volume_valid,f.report_period,f.first_disclosure,e.part,e.pub,e.last_day,e.witness,e.route,
        'assets_prior_end_cny' AS field,f.assets_prior_end_cny AS old_value,e.amt::DOUBLE AS new_value
        FROM financial_inputs f JOIN corrected_assets e ON (e.sid,e.report_period)=(f.security_id,f.report_period)
        AND e.part=last_day(f.report_period-INTERVAL '1 year') AND f.assets_prior_end_cny::DECIMAL(32,2)=e.old_amount
        WHERE f.kind='general_only' AND f.security_id=f.stock_code AND f.first_disclosure<f.trade_date AND
        f.trade_date::DATE-f.report_period BETWEEN 0 AND 250 AND e.pub<f.trade_date AND f.trade_date<=e.last_day;
        CREATE OR REPLACE TEMP TABLE roa_revisions AS SELECT m.ord,m.security_id,m.stock_code,m.trade_date,
        m.price_volume_valid,p.report_period,p.part,p.pub,p.last_day,p.witness,p.route,'roa_ttm' AS factor,
        m.consolidated_roa_ttm AS old_value,f.consolidated_profit_ttm_cny AS numerator,
        (f.assets_end_cny+p.old_value)/2 AS old_denominator,(f.assets_end_cny+p.new_value)/2 AS denominator,
        f.consolidated_profit_ttm_cny/((f.assets_end_cny+p.new_value)/2) AS new_value
        FROM endpoint_revisions p JOIN financial_inputs f USING(ord,security_id,stock_code,trade_date,report_period)
        JOIN model_features m USING(ord,security_id,stock_code,trade_date) WHERE m.consolidated_roa_ttm IS NOT NULL""")
    if con.execute("""SELECT EXISTS(SELECT ord FROM endpoint_revisions GROUP BY 1 HAVING count(*)>1) OR EXISTS
        (SELECT 1 FROM roa_revisions WHERE numerator IS NULL OR NOT coalesce(isfinite(new_value),false)
         OR denominator<=0 OR old_denominator<=0 OR abs(old_value-numerator/old_denominator)>1e-12)
        OR EXISTS(SELECT 1 FROM endpoint_revisions p JOIN financial_inputs f USING(ord) JOIN roa_revisions r USING(ord)
            WHERE p.old_value<=0 OR p.new_value<=0 OR f.assets_end_cny<=0)""").fetchone()[0]:
        raise ValueError('Existing ROA cannot be reconciled to its original numerator and endpoints')
    con.execute("""CREATE OR REPLACE TEMP TABLE revision_inputs AS SELECT f.* REPLACE(
        coalesce(e.new_value,f.assets_prior_end_cny) AS assets_prior_end_cny) FROM financial_inputs f
        LEFT JOIN endpoint_revisions e USING(ord,security_id,stock_code,trade_date,report_period);
        CREATE OR REPLACE TEMP TABLE revision_features AS SELECT f.* REPLACE(
        coalesce(r.new_value,f.consolidated_roa_ttm) AS consolidated_roa_ttm) FROM model_features f
        LEFT JOIN roa_revisions r USING(ord,security_id,stock_code,trade_date)""")
