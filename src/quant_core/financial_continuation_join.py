"""按日匹配主报告、上年同期、上年年报及 CSMAR 交叉证据。仅覆盖固定的 2026 年四季度观察窗。"""

from __future__ import annotations


def _comparisons(db):
    # 比较期的全部版本必须早于最早交易日。将来若出现跨区间更正，整组隔离，不能取末版。
    db.execute("""
        CREATE TEMP TABLE cmp AS
        WITH core AS (
            SELECT stock_code, security_id, report_period AS q, report_end::DATE AS part,
                min(announced_on)::DATE first_pub, max(announced_on)::DATE last_pub,
                count(DISTINCT announced_on)=count(*) AND min(if_adjusted)=0 AS distinct_editions,
                list_sort(list((strftime(announced_on,'%Y%m%d'), if_adjusted::INT,
                    parent_profit::DECIMAL(30,2),parent_equity::DECIMAL(30,2)))) editions,
                min(parent_equity) eq, min(parent_profit) parent, min(total_assets) assets,
                min(net_profit) profit, min(revenue) revenue,
                count(*)=count(parent_equity) AND count(DISTINCT parent_equity)=1 eq_stable,
                count(*)=count(parent_profit) AND count(DISTINCT parent_profit)=1 parent_stable,
                count(*)=count(total_assets) AND count(DISTINCT total_assets)=1 assets_stable,
                count(*)=count(net_profit) AND count(DISTINCT net_profit)=1 profit_stable,
                count(*)=count(revenue) AND count(DISTINCT revenue)=1 rev_stable,
                count(*)=count_if(balance_check='pass') balanced
            FROM prior_reports WHERE report_period IN ('2025q2','2025q3','2025q4') GROUP BY ALL
        ), receipts AS (
            SELECT ledger, symbol AS stock_code, quarter AS q,
                list_sort(list((date, if_adjusted::INT, is_n_income_attr_p::DECIMAL(30,2),
                    bs_total_hldr_eqy_exc_min_int::DECIMAL(30,2)))) editions,
                NOT bool_or(coalesce(unverified_equity,false) OR coalesce(unverified_profit,false)) AS stable
            FROM filings WHERE quarter IN ('2025q2','2025q3','2025q4') GROUP BY ALL
        ), disclosure AS (
            SELECT ledger, symbol AS stock_code, strptime(end_date,'%Y%m%d')::DATE AS part,
                min(strptime(actual_disclosure_date,'%Y%m%d'))::DATE AS actual,
                count(DISTINCT actual_disclosure_date) AS choices, count(*) records
            FROM dates WHERE end_date IN ('20250630','20250930','20251231') GROUP BY ALL
        )
        SELECT p.* EXCLUDE(editions), r.ledger, d.actual,
            d.choices=1 AND d.actual=p.first_pub AS panda_date,
            d.records IS NULL AS no_record,
            p.editions=r.editions AND p.distinct_editions AND r.stable AND
                p.last_pub<(SELECT min(trade_date) FROM valuation) AS reconciled
        FROM core p JOIN receipts r USING(stock_code,q)
        LEFT JOIN disclosure d ON p.stock_code=d.stock_code AND r.ledger=d.ledger AND p.part=d.part
    """)


def _csmar(db):
    db.execute("""
        CREATE TEMP TABLE fs AS
        SELECT r.Stkcd AS code, r.Accper::DATE AS part, r.Annodt::DATE AS published,
            r.Annodt=d.Actudt AND r.Annodt>=r.Accper AS agreed,
            i.IfCorrect='0' AS clean_i, b.IfCorrect='0' AS clean_b, c.IfCorrect='0' AS clean_c,
            b.A003100000 AS eq, b.A001000000 AS assets, b.A002000000 AS debt, b.A003000000 AS te,
            i.B001101000 AS revenue, i.B002000000 AS profit, i.B002000101 AS parent,
            c.C001000000 AS cashflow
        FROM IAR_Rept r JOIN IAR_Forecdt d USING(Stkcd,Accper)
        LEFT JOIN FS_Combas b ON r.Stkcd=b.Stkcd AND r.Accper=b.Accper AND b.Typrep='A'
        LEFT JOIN FS_Comins i ON r.Stkcd=i.Stkcd AND r.Accper=i.Accper AND i.Typrep='A'
        LEFT JOIN FS_Comscfd c ON r.Stkcd=c.Stkcd AND r.Accper=c.Accper AND c.Typrep='A'
        WHERE r.Accper IN ('2025-06-30','2025-09-30','2025-12-31','2026-06-30','2026-09-30');
        CREATE TEMP TABLE notices AS
        SELECT Symbol AS code,
            min(DeclareDate::DATE) FILTER(WHERE contains(Accper,'2025')) AS noted_25,
            min(DeclareDate::DATE) FILTER(WHERE contains(Accper,'2026')
                OR (DeclareDate>'2026-10-31' AND Accper IS NULL)) AS noted_26,
            min(DeclareDate::DATE) FILTER(WHERE DeclareDate>'2026-10-31' AND CorrectionType='2') nonfinancial
        FROM AEC_FinResAnn GROUP BY 1;
        CREATE TEMP TABLE corrections AS
        SELECT Symbol AS code, try_cast(CorrectionAccouPeri AS DATE) AS part, CorrectionYear AS yr,
            min(DeclareDate::DATE) AS changed
        FROM AEC_FinErrCrrct
        WHERE CorrectionYear IN ('2025','2026') OR CorrectionAccouPeri>='2025-06-30' GROUP BY ALL;
        CREATE MACRO same_cent(x,y) AS (x::DECIMAL(30,2)=y::DECIMAL(30,2))
    """)


def _clocks(db):
    db.execute("""
        CREATE TEMP TABLE days AS
        SELECT trade_date::DATE AS day, security_id, stock_code, left(stock_code,6) AS code,
            finance_sha256 AS ledger, report_period::DATE AS part, report_version_date::DATE AS edition,
            disclosure_date::DATE AS disclosed, ep_annual_csmar_date::DATE AS ep_annual,
            known_identity AND starts_with(security_id,stock_code) AS identity_ok,
            receipt_matches AND NOT retry_pending AND ep_matches AND bp_matches AS receipt_ok,
            report_clock_ok AND report_period<=(disclosure_date::DATE)
              AND disclosure_date<=report_version_date AND report_version_date<trade_date
              AND date_diff('day',report_period,trade_date) BETWEEN 0 AND 250 AS clock_ok,
            isfinite(parent_earnings_yield_ttm) AND c.verified
                AND parent_earnings_yield_ttm=c.ep AS verified_ttm, c.parent_profit_ttm_cny,
            receipts_before_0915, finance_checked_at
        FROM valuation LEFT JOIN (
            SELECT trade_date,stock_code,parent_profit_ttm_cny,ep,finance_checked AS verified
            FROM closing_days
        ) c USING(trade_date,stock_code);
        CREATE TEMP TABLE version_rows AS
        SELECT ledger, symbol AS stock_code,
            CASE quarter WHEN '2026q3' THEN DATE '2026-09-30' ELSE DATE '2026-06-30' END AS part,
            strptime(date,'%Y%m%d')::DATE AS edition, if_adjusted AS adj,
            is_n_income_attr_p AS parent, bs_total_hldr_eqy_exc_min_int AS eq,
            coalesce(unverified_profit,false) OR coalesce(unverified_equity,false) AS conflict,
            count(*) OVER(PARTITION BY ledger,symbol,quarter,date) AS copies,
            min(strptime(date,'%Y%m%d')::DATE) OVER(PARTITION BY ledger,symbol,quarter) first_day,
            lead(strptime(date,'%Y%m%d')::DATE) OVER(PARTITION BY ledger,symbol,quarter ORDER BY date) next_pub
        FROM filings WHERE quarter IN ('2026q2','2026q3')
        QUALIFY row_number() OVER(PARTITION BY ledger,symbol,quarter,date ORDER BY if_adjusted)=1;
        CREATE TEMP TABLE anchor AS
        SELECT o.security_id,o.stock_code,o.trade_date,a.report_period,a.first_disclosure,a.kind,
            o.parent_roe_ttm AS old_roe, o.revenue_yoy AS old_rev, o.liabilities_to_assets AS old_lev,
            o.operating_cashflow_to_abs_profit_ytd AS old_cash, o.consolidated_roa_ttm AS old_roa
        FROM old_features o JOIN old_calendar a USING(security_id,stock_code,trade_date)
        WHERE o.trade_date=(SELECT max(trade_date) FROM old_features)
    """)


def join_evidence(db):
    _comparisons(db)
    _csmar(db)
    _clocks(db)
    db.execute("""
        CREATE TEMP TABLE evidence AS
        WITH warning AS (
            SELECT d.code, d.part,
                min(e.changed) FILTER(WHERE e.part=d.part OR (e.part IS NULL AND e.yr='2026')) main_change,
                min(e.changed) FILTER(WHERE e.part=d.part-INTERVAL '1 year'
                    OR (e.part IS NULL AND e.yr='2025')) prior_change,
                min(e.changed) FILTER(WHERE e.part='2025-12-31'
                    OR (e.part IS NULL AND e.yr='2025')) year_change
            FROM (SELECT DISTINCT code,part FROM days) d LEFT JOIN corrections e USING(code) GROUP BY 1,2
        ), main AS (
            SELECT *, count(*) OVER(PARTITION BY stock_code,security_id,report_end,announced_on) AS copies
            FROM main_reports WHERE report_period IN ('2026q2','2026q3')
            QUALIFY row_number() OVER(PARTITION BY stock_code,security_id,report_end,announced_on
                ORDER BY version_id)=1
        )
        SELECT d.*, a.kind, a.old_roe,a.old_rev,a.old_lev,a.old_cash,a.old_roa,
            a.trade_date IS NOT NULL AS anchor_id,
            a.report_period=d.part AND a.first_disclosure=d.disclosed AND d.edition<a.trade_date AS same_anchor,
            v.copies=1 AND v.adj=0 AND NOT v.conflict AND v.first_day=d.disclosed
               AND (v.next_pub IS NULL OR v.next_pub>=d.day) AS edition_ok,
            m.stock_code IS NOT NULL AS found, m.copies=1 AND m.parent_profit=v.parent
                AND m.parent_equity=v.eq AS pair_match,
            m.balance_check='pass' AS balanced,
            m.parent_equity AS eq, m.parent_profit AS parent, m.total_assets AS assets,
            m.total_liabilities AS debt, m.revenue AS revenue, m.operating_cashflow AS cashflow,
            m.net_profit AS profit, m.raw_batch_id, m.raw_ordinal, m.retrieved_at,
            s.agreed AND s.published=d.disclosed AS main_date, s.clean_i, s.clean_b, s.clean_c,
            same_cent(s.eq,m.parent_equity) AS eq_ok, same_cent(s.parent,m.parent_profit) AS parent_ok,
            same_cent(s.assets,m.total_assets) AS assets_ok, same_cent(s.debt,m.total_liabilities)
                AND same_cent(s.te,m.total_equity) AS debt_ok,
            same_cent(s.profit,m.net_profit) AS profit_ok, same_cent(s.revenue,m.revenue) AS rev_ok,
            same_cent(s.cashflow,m.operating_cashflow) AS cash_ok,
            p.first_pub AS prior_pub, y.first_pub AS year_pub, p.reconciled AS prior_versions,
            y.reconciled AS year_versions,
            p.panda_date AND ps.agreed AND ps.published=p.first_pub AS prior_date,
            ys.agreed AND ys.published=y.first_pub AND (y.panda_date OR y.no_record) AS year_date,
            y.no_record AS borrowed, p.balanced AS prior_balance,
            p.eq AS prior_eq, p.parent AS prior_parent, p.assets AS prior_assets,
            p.profit AS prior_profit, p.revenue AS prior_revenue,
            y.parent AS year_parent, y.profit AS year_profit,
            p.eq_stable AND ps.clean_b AND same_cent(ps.eq,p.eq) AS prior_eq_ok,
            p.parent_stable AND ps.clean_i AND same_cent(ps.parent,p.parent) AS prior_parent_ok,
            p.assets_stable AND ps.clean_b AND same_cent(ps.assets,p.assets) AS prior_assets_ok,
            p.profit_stable AND ps.clean_i AND same_cent(ps.profit,p.profit) AS prior_profit_ok,
            p.rev_stable AND ps.clean_i AND same_cent(ps.revenue,p.revenue) AS prior_rev_ok,
            y.parent_stable AND ys.clean_i AND same_cent(ys.parent,y.parent) AS year_parent_ok,
            y.profit_stable AND ys.clean_i AND same_cent(ys.profit,y.profit) AS year_profit_ok,
            n.nonfinancial, least(n.noted_26,w.main_change) AS notice_date,
            least(n.noted_25,w.prior_change) AS prior_notice, w.year_change AS year_notice
        FROM days d
        LEFT JOIN anchor a ON a.stock_code=d.stock_code AND a.security_id=d.security_id
        LEFT JOIN version_rows v ON v.stock_code=d.stock_code AND v.ledger=d.ledger
            AND v.part=d.part AND v.edition=d.edition
        LEFT JOIN main m ON m.stock_code=d.stock_code AND m.security_id=d.security_id
            AND m.report_end=d.part AND m.announced_on=d.edition AND m.if_adjusted=v.adj
        LEFT JOIN cmp p ON p.stock_code=d.stock_code AND p.security_id=d.security_id
            AND p.ledger=d.ledger AND p.part=d.part-INTERVAL '1 year'
        LEFT JOIN cmp y ON y.stock_code=d.stock_code AND y.security_id=d.security_id
            AND y.ledger=d.ledger AND y.part='2025-12-31'
        LEFT JOIN fs s ON d.code=s.code AND d.part=s.part
        LEFT JOIN fs ps ON d.code=ps.code AND p.part=ps.part
        LEFT JOIN fs ys ON d.code=ys.code AND y.part=ys.part
        LEFT JOIN warning w ON d.code=w.code AND d.part=w.part
        LEFT JOIN notices n ON d.code=n.code
    """)
