"""用冻结证券日估算下一份普通股利润或股份登记证据能发挥作用的范围。"""
from pathlib import Path

import duckdb

from .bulk_month import fingerprint
from .csmar_indicator_history import checkpoint
from .lake import sha256
from .market_month import file_reference
from .style_coverage_filings import NAME
from .style_coverage_sources import bind
from .style_panel import save
from .style_review import StyleReview


def priorities(settings,panel):
    v=StyleReview(settings)
    r=v.r
    deps=dict(panel=panel,engine=sha256(Path(__file__)))
    folder=settings.reports/NAME/'priorities'/fingerprint(deps)
    def produce(out):
        files={k:out/(k+'.parquet') for k in ('totals','earnings_packages','market_windows','review_controls','component_gaps')}
        with duckdb.connect(config={'threads':3,'memory_limit':'2200MB'}) as con:
            bind(con,'candidates',[r.file(r.json(m)['outputs']['characteristics']) for m in r.json(panel)['months'].values()])
            con.execute("""CREATE TEMP VIEW needs AS SELECT *,verified_common>0 AND ordinary_ttm IS NULL
                AND parent_ttm_known IS NOT NULL AND on_time AS profit_ready,
                price_volume_valid AND size IS NULL AND simple_shares AND parity AND
                direct_reason IN ('share_regime_changed_or_cap_conflict','independent_anchor_unresolved') AS market_ready,
                size IS NOT NULL AND bp IS NOT NULL AND parent_roe_ttm IS NOT NULL AND revenue_yoy IS NOT NULL
                AND leverage IS NOT NULL AND cash_profit IS NOT NULL AND roa_ttm IS NOT NULL AS other_seven
                FROM candidates""")
            save(con,"""SELECT p.pool,count_if(profit_ready) AS market_parent_ready,
                count_if(profit_ready AND month(report_period)=12) AS direct_annual_earnings,
                count_if(profit_ready AND other_seven) AS also_completes_eight,
                count_if(verified_common IS NULL AND verified_book IS NOT NULL AND ordinary_ttm IS NOT NULL) AS market_for_both_ratios,
                count_if(verified_common IS NULL AND verified_book IS NOT NULL) AS market_for_bp,
                count_if(verified_common IS NOT NULL AND verified_book IS NULL) AS equity_for_bp,
                count_if(direct_reason='share_regime_changed_or_cap_conflict' AND size IS NULL) AS changed_shares,
                count_if(direct_reason='independent_anchor_unresolved' AND size IS NULL) AS independent_anchor,
                count_if(cap_proof='quarter_liabilities_reconciled_direct' AND old_size IS NULL AND size IS NOT NULL) AS quarter_size,
                count_if(old_bp IS NULL AND bp IS NOT NULL AND supplemental_book IS NOT NULL AND signed_v2 IS NULL
                      AND sector_book_member IS NOT NULL) AS sector_book_restored,
                count_if(cash_profit IS NOT NULL AND (loss_basis IS NULL OR cfo_basis IS NULL)) AS cash_signs_unclassified,
                count_if(loss_basis<0 AND cfo_basis=0 AND cash_profit=0) AS loss_zero_cfo,
                min(cash_profit) AS minimum_cash,max(cash_profit) AS maximum_cash,
                count_if(ordinary_ttm IS NOT NULL AND verified_common IS NULL) AS profit_without_market,
                count_if(ordinary_ttm IS NOT NULL AND abs(ordinary_ttm-parent_ttm_known)>=0.005) AS itemized_distribution_days
                FROM needs CROSS JOIN (VALUES('all'),('price_volume')) p(pool)
                WHERE pool='all' OR price_volume_valid GROUP BY pool ORDER BY pool""",files['totals'])
            save(con,"""SELECT security_id,report_period,month(report_period)=12 AS annual,
                count(*) AS eligible,count_if(other_seven) AS would_complete_eight,
                min(trade_date) AS first_signal,max(trade_date) AS last_signal,
                max(CASE WHEN month(report_period)=12 THEN (ordinary IS NULL)::INT ELSE
                    (ordinary IS NULL)::INT+(ordinary_fy IS NULL)::INT+(ordinary_py IS NULL)::INT END) AS missing_legs
                FROM needs WHERE price_volume_valid AND profit_ready GROUP BY ALL ORDER BY eligible DESC,security_id,report_period""",
                 files['earnings_packages'])
            save(con,"""WITH labels AS (SELECT security_id,trade_date,total_a_shares,market_ready,direct_reason,
                verified_book IS NOT NULL AS has_book,ordinary_ttm IS NOT NULL AS has_profit,
                row_number() OVER(PARTITION BY security_id ORDER BY trade_date)-
                row_number() OVER(PARTITION BY security_id,market_ready,direct_reason,total_a_shares ORDER BY trade_date) island
                FROM needs) SELECT security_id,direct_reason,total_a_shares,min(trade_date) first_day,max(trade_date) last_day,
                count(*) eligible,count_if(has_book) for_bp,count_if(has_profit) for_ep
                FROM labels WHERE market_ready GROUP BY security_id,direct_reason,total_a_shares,island
                ORDER BY eligible DESC,security_id,first_day""",files['market_windows'])
            inputs={'parent_roe_ttm':('parent','parent_fy','parent_py','equity','equity_py'),
                    'roa_ttm':('net','net_fy','net_py','asset','asset_py'),
                    'ep':('ordinary','ordinary_fy','ordinary_py'),'revenue_yoy':('income','income_py'),
                    'leverage':('asset','debt'),'cash_profit':('net','cash')}
            pieces=[]
            for factor,roles in inputs.items():
                for role in roles:
                    interim="AND month(report_period)<>12" if role.endswith(('_fy','_py')) and role.split('_')[0] in ('parent','net','ordinary') else ''
                    pieces.append(f"""SELECT '{factor}' AS factor,'{role}' AS component,price_volume_valid,
                        CASE WHEN report_period IS NULL THEN 'main_report_not_known'
                          WHEN raw_{role} IS NULL THEN 'mapped_amount_absent'
                          WHEN NOT on_time THEN 'main_clock' ELSE 'version_scope_or_disclosure' END AS reason,
                        count(*) n FROM needs WHERE {factor} IS NULL AND {role} IS NULL {interim} GROUP BY ALL""")
            save(con,'SELECT * FROM ('+' UNION ALL '.join(pieces)+') ORDER BY factor,component,reason,price_volume_valid',files['component_gaps'])
            # 审查反例及近期已知的更正都保留；结果仅存于本机。
            save(con,"""SELECT stock_code,trade_date,report_period,first_disclosure,report_age_days,direct_reason,book_reason,
                cap_proof,event_start,event_end,quarter_public,verified_a,verified_common,verified_book,
                raw_ordinary_ttm,ordinary_ttm,parent_ttm_known,ep,bp,loss_flag,cfo_basis,loss_basis,cash_profit,
                old_roa_ttm,roa_ttm FROM needs WHERE
                (stock_code IN ('603677.SH','603298.SH','000001.SZ') AND raw_ordinary_ttm IS NOT NULL)
                OR (stock_code='600519.SH' AND trade_date::DATE BETWEEN DATE '2024-04-01' AND DATE '2024-04-10')
                OR (stock_code='603309.SH' AND trade_date::DATE BETWEEN DATE '2024-10-15' AND DATE '2024-10-28')
                ORDER BY trade_date,stock_code""",files['review_controls'])
        return files,dict(basis='same frozen financing and capital keys',realized=False)
    checkpoint(settings,r,folder,deps,produce)
    return file_reference(settings,folder/'manifest.json')
