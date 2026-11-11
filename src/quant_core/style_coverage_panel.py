"""固定八项研究指标的补证面板。只读候选、财报和同日市值，不读取标签。"""
from pathlib import Path

import duckdb
import pandas as pd

from .bulk_month import fingerprint
from .csmar_financial import read
from .csmar_indicator_history import checkpoint
from .lake import json_new, sha256, utc_now
from .locking import exclusive_file_lock
from .market_month import file_reference
from .style_cap_panel import PINS
from .style_coverage_filings import NAME
from .style_coverage_sources import PROTOCOL,bind
from .style_panel import KEY,ORDER,save
from .style_review import StyleReview

FACTORS=('size','bp','ep','parent_roe_ttm','revenue_yoy','leverage','cash_profit','roa_ttm')
FOUR=('revenue_yoy','leverage','cash_profit','roa_ttm')
GROUPS={'financial_four':FOUR,'size_bp_ep':FACTORS[:3],'all_eight':FACTORS}
CLOCK="first_disclosure<trade_date::DATE AND report_age_days BETWEEN 0 AND 250 AND publication_status<>'actual_publication_conflict'"
RECOVERABLE="""('component_unavailable','revision_coverage_unknown','missing_actual_dependency_date',
    'missing_final_value','unverified_event_scope_or_relation','same_day_or_unordered_versions',
    'unknown_original_amount','unlinked_correction_date','unclosed_amount_chain','missing_correction_date')"""


def ttm(name,prefix=''):
    return f"CASE WHEN month(report_period)=12 THEN {prefix}{name} ELSE {prefix}{name}+{prefix}{name}_fy-{prefix}{name}_py END"


def values(con):
    con.execute(f"""CREATE TEMP TABLE inputs AS SELECT g.*,f.file_row_number AS ordinal,
        f.roa_ttm old_roa_ttm,f.revenue_yoy old_revenue_yoy,f.leverage old_leverage,f.cash_profit old_cash_profit,
        f.parent_roe_ttm old_parent_roe_ttm,g.size old_size,g.bp old_bp,f.profit_common/nullif(g.market_common,0) old_ep,
        f.consolidated_profit_ytd,f.ocf_ytd,f.parent_profit_ttm,f.previous_parent_equity,f.parent_detail,
        f.roa_ttm_reason,f.revenue_yoy_reason,f.leverage_reason,f.cash_profit_reason,f.parent_roe_ttm_reason,
        f.assets old_assets,f.liabilities old_debt,f.revenue_ytd old_income,f.prior_revenue old_income_py,
        f.parent_public_day,f.roa_ttm_public_day,f.revenue_yoy_public_day,f.leverage_public_day,f.cash_profit_public_day,
        s.* EXCLUDE(security_id,period,state_day),q.implied_shares checked_shares,q.version_id quarter_version,
        q.fi_member quarter_member,q.public_day quarter_public,q.last_day quarter_last,
        e.kind event_kind,e.sha256 event_sha_v3,e.shares_a event_a,e.valid_from event_start,e.valid_through event_end,
        b.displayed_ordinary,b.ordinary_proof,b.disclosed AS balance_disclosed,b.parent AS statement_parent,b.a_clean,
        sb.ordinary AS sector_ordinary,sb.disclosed AS sector_disclosed,sb.member AS sector_book_member,sb.row_offset AS sector_book_offset,
        ({CLOCK.replace('first_disclosure','g.first_disclosure').replace('trade_date','g.trade_date').replace('report_age_days','g.report_age_days').replace('publication_status','g.publication_status')}) AS on_time
        FROM g JOIN f USING({KEY}) LEFT JOIN quarter_checks q ON q.symbol=left(g.stock_code,6)
        AND q.period=g.basis_day AND q.disclosed<g.trade_date::DATE AND (q.last_day IS NULL OR g.trade_date::DATE<=q.last_day)
        LEFT JOIN events e ON e.code=g.stock_code AND g.security_id=g.stock_code AND g.trade_date::DATE BETWEEN e.valid_from::DATE AND e.valid_through::DATE
        LEFT JOIN books b ON b.symbol=left(g.stock_code,6) AND b.period=g.report_period
        LEFT JOIN sector_books sb ON sb.symbol=left(g.stock_code,6) AND sb.period=g.report_period AND sb.kind=g.kind
        ASOF LEFT JOIN states s ON g.security_id=s.security_id AND g.state_day=s.state_day AND g.report_period=s.period AND g.trade_date::DATE>=s.tick""")
    con.execute("""CREATE TEMP VIEW judged AS SELECT *,
        total_a_shares=total_shares AND total_a_shares>0 AND preferred_shares=0 AND NOT coalesce(preferred_flag,false)
        AND NOT coalesce(stated_preferred,false) AND NOT starts_with(stock_code,'689') AS simple_shares,
        direct_cap>0 AND isfinite(direct_cap) AND fresh AND abs(direct_cap/(plain_close*nullif(total_a_shares,0))-1)<=0.00001 AS parity,
        CASE WHEN event_kind='A_only_rights' AND event_a=total_a_shares AND fresh AND event_a>0 AND direct_cap>0
                  THEN 'filing_A_shares_times_close'
             WHEN simple_shares AND parity AND direct_reason IN ('share_regime_changed_or_cap_conflict','independent_anchor_unresolved','no_public_market_anchor')
                  AND event_a=total_a_shares THEN 'filing_reconciled_direct'
             WHEN simple_shares AND parity AND direct_reason='independent_anchor_unresolved' AND checked_shares>0
                  AND abs(direct_cap/(plain_close*checked_shares)-1)<=0.00001 THEN 'quarter_liabilities_reconciled_direct' END cap_proof,
        coalesce(book_value,CASE WHEN on_time AND book_reason='nonpositive_ordinary_equity' THEN signed_common END) AS signed_v2,
        CASE WHEN on_time AND kind='general_only' AND proof_equity AND equity=statement_parent AND a_clean
                  AND balance_disclosed<trade_date::DATE AND ordinary_proof IS NOT NULL THEN displayed_ordinary::DOUBLE
             WHEN on_time AND sector_disclosed<trade_date::DATE AND coalesce(equity,parent_equity)=sector_ordinary
                  THEN sector_ordinary::DOUBLE END supplemental_book,
        on_time AND kind='general_only' AS financial_clock,
        coalesce(old_cash_profit,CASE WHEN on_time AND consolidated_profit_ytd<0 THEN ocf_ytd/abs(consolidated_profit_ytd) END) def_cash_profit
        FROM inputs""")
    con.execute(f"""CREATE TEMP VIEW amounts AS SELECT *,
        coalesce(market_a,CASE WHEN cap_proof='filing_A_shares_times_close' THEN plain_close*event_a
                              WHEN cap_proof IS NOT NULL THEN direct_cap END) verified_a,
        coalesce(market_common,CASE WHEN cap_proof IN ('filing_reconciled_direct','quarter_liabilities_reconciled_direct')
                              THEN direct_cap END) verified_common,
        coalesce(signed_v2,supplemental_book) verified_book,
        CASE WHEN on_time THEN {ttm('ordinary')} END ordinary_ttm,
        {ttm('parent')} parent_ttm,{ttm('net')} net_ttm,{ttm('parent','raw_')} raw_parent_ttm,
        {ttm('net','raw_')} raw_net_ttm,{ttm('ordinary','raw_')} raw_ordinary_ttm,
        coalesce(parent_profit_ttm,CASE WHEN financial_clock THEN {ttm('parent')} END) parent_ttm_known,
        coalesce(consolidated_profit_ytd,CASE WHEN financial_clock THEN net END) loss_basis,
        coalesce(ocf_ytd,CASE WHEN financial_clock THEN cash END) cfo_basis,
        coalesce(old_income,CASE WHEN financial_clock THEN income END) revenue_current,
        coalesce(old_income_py,CASE WHEN financial_clock THEN income_py END) revenue_previous
        FROM judged""")
    con.execute(f"""CREATE TEMP TABLE result AS SELECT * EXCLUDE(size,bp,file_row_number),
        coalesce(old_size,ln(CASE WHEN verified_a>0 THEN verified_a END)) size,
        coalesce(old_bp,CASE WHEN verified_book>0 THEN verified_book/nullif(verified_common,0) END) bp_positive,
        coalesce(old_bp,verified_book/nullif(verified_common,0)) bp,
        coalesce(old_ep,ordinary_ttm/nullif(verified_common,0)) ep,
        coalesce(old_cash_profit,def_cash_profit,CASE WHEN financial_clock AND
            (cash_profit_reason IN {RECOVERABLE} OR cash_profit_reason='zero_or_disallowed_negative_denominator')
            AND (proof_net OR proof_cash) THEN cfo_basis/nullif(abs(loss_basis),0) END) cash_profit,
        coalesce(old_parent_roe_ttm,CASE WHEN financial_clock AND parent_roe_ttm_reason IN {RECOVERABLE}
            AND equity>0 AND equity_py>0 AND (proof_equity OR proof_equity_py OR proof_parent OR proof_parent_py OR proof_parent_fy)
            THEN 2*parent_ttm/(equity+equity_py) END) parent_roe_ttm,
        coalesce(old_revenue_yoy,CASE WHEN financial_clock AND revenue_yoy_reason IN {RECOVERABLE}
            AND (proof_income OR proof_income_py) THEN (income-income_py)/nullif(abs(income_py),0) END) revenue_yoy,
        coalesce(old_leverage,CASE WHEN financial_clock AND leverage_reason IN {RECOVERABLE} AND asset>0 AND debt>=0
            AND (proof_asset OR proof_debt) THEN debt/asset END) leverage,
        coalesce(old_roa_ttm,CASE WHEN financial_clock AND roa_ttm_reason IN {RECOVERABLE}
            AND asset>0 AND asset_py>0 AND (proof_net OR proof_net_fy OR proof_net_py OR proof_asset OR proof_asset_py)
            THEN 2*net_ttm/(asset+asset_py) END) roa_ttm,
        coalesce(old_bp,signed_v2/nullif(market_common,0)) def_bp,
        loss_basis<0 loss_flag,revenue_current-revenue_previous revenue_change_cny,
        verified_book<0 book_negative,equity<=0 OR equity_py<=0 nonpositive_roe_equity
        FROM amounts""")


def build_panel(settings,source,states,events):
    v=StyleReview(settings)
    r=v.r
    cap=read(PINS)
    dep=dict(v1=v.pins['panel'],v2=cap['panel'],sources=source,states=states,events=events,
             cap_sources=cap['sources'],policy=sha256(PROTOCOL),engine=sha256(Path(__file__)))
    root=settings.mart/NAME/'panel'/fingerprint(dep)
    ev=r.json(r.json(events)['outputs']['intervals'])
    columns=['code','kind','sha256','shares_a','valid_from','valid_through']
    frame=pd.DataFrame([row for row in ev if row['admitted']],columns=columns)
    shared={key:r.file(ref) for key,ref in {
        'quarter_checks':r.json(source)['outputs']['quarter_checks'],'sector_books':r.json(source)['outputs']['sector_books'],
        'states':r.json(states)['outputs']['states'],'books':r.json(cap['sources'])['outputs']['statements']}.items()}
    months={}
    with exclusive_file_lock(settings.state/'style-coverage-v3-panel.lock'):
        for month,v2_ref in r.json(cap['panel'])['months'].items():
            fref=v.month(month)['raw_characteristics']
            gref=r.json(v2_ref)['outputs']['characteristics']
            def produce(out):
                with duckdb.connect(config={'threads':3,'memory_limit':'1800MB'}) as con:
                    for name,path in shared.items():
                        bind(con,name,[path])
                    for name,ref in [('f',fref),('g',gref)]:
                        con.read_parquet(str(r.file(ref)),file_row_number=True).create_view(name)
                    con.register('events',frame)
                    n,u,bad=con.execute(f"""SELECT count(*),count(DISTINCT(f.security_id,f.trade_date)),
                        count_if(f.file_row_number IS DISTINCT FROM g.file_row_number OR f.price_volume_valid IS DISTINCT FROM g.price_volume_valid)
                        FROM f FULL JOIN g USING({KEY})""").fetchone()
                    if n!=u or bad:
                        raise ValueError('V1/V2 candidate identity, ordering or volume gate differs')
                    values(con)
                    check=con.execute("""SELECT count(*),count(DISTINCT(security_id,trade_date)),count_if(price_volume_valid),
                        count_if(bp IS NOT NULL AND NOT on_time),count_if(ep IS NOT NULL AND NOT on_time),
                        count_if(old_cash_profit IS NOT NULL AND old_cash_profit IS DISTINCT FROM cash_profit),
                        count_if(verified_common IS NOT NULL AND market_common IS NULL AND cap_proof='filing_A_shares_times_close'),
                        count_if(ep IS NOT NULL AND (ordinary_ttm IS NULL OR verified_common<=0)),
                        count_if(old_size IS NOT NULL AND old_size IS DISTINCT FROM size) FROM result""").fetchone()
                    if check[0]!=n or check[1]!=n or any(check[3:]):
                        raise ValueError(('coverage integrity',month,check))
                    path=out/'characteristics.parquet'
                    save(con,'FROM result ORDER BY '+ORDER,path)
                    return dict(characteristics=path),dict(rows=n,price_volume=check[2])
            folder=root/month
            checkpoint(settings,r,folder,dict(**dep,month=month,v1_month=fref,v2_month=gref),produce)
            months[month]=file_reference(settings,folder/'manifest.json')
            if month.endswith(('06','12')):
                print('八项面板',month,flush=True)
        target=root/'manifest.json'
        if not target.exists():
            json_new(target,dict(kind=NAME,dependencies=dep,months=months,created_at=utc_now()))
        if read(target)['months']!=months:
            raise ValueError('month refs differ from the release')
    return file_reference(settings,target)
