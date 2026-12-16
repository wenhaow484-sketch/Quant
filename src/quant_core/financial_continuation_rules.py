"""单科目复算条件。通过本地交叉计算不等于更正覆盖、当时可得或研究准入。"""

from __future__ import annotations

from datetime import date, timedelta

NAMES = {
    "roe": "parent_roe_ttm",
    "rev": "revenue_yoy",
    "lev": "liabilities_to_assets",
    "cash": "operating_cashflow_to_abs_profit_ytd",
    "roa": "consolidated_roa_ttm",
}
FORMULA = {
    "roe": "2*(parent+year_parent-prior_parent)/nullif(eq+prior_eq,0)",
    "rev": "(revenue-prior_revenue)/nullif(abs(prior_revenue),0)",
    "lev": "debt/nullif(assets,0)",
    "cash": "cashflow/nullif(abs(profit),0)",
    "roa": "2*(profit+year_profit-prior_profit)/nullif(assets+prior_assets,0)",
}
SHARED = [
    ("identity_ok AND anchor_id", "identity_unverified"),
    ("clock_ok", "invalid_disclosure_clock_or_age"),
    ("receipt_ok", "unverified_receipt"),
    ("part IN ('2026-06-30','2026-09-30')", "unsupported_main_period"),
    ("edition_ok", "ledger_conflict_or_missing_edition"),
    ("found", "no_matching_full_statement"),
    ("pair_match", "conflicting_edition_or_parent_amount"),
    ("main_date", "main_iar_missing_or_disagrees"),
    ("edition=disclosed", "revised_main_edition"),
    ("notice_date IS NULL OR notice_date>=day", "main_notice_hold"),
]
PRIOR = [
    ("prior_pub IS NOT NULL", "prior_report_missing"),
    ("prior_date", "prior_disclosure_missing_or_disagrees"),
    ("prior_versions", "prior_version_conflict"),
    ("prior_notice IS NULL OR prior_notice>=day", "prior_notice_hold"),
]
YEAR = [
    ("year_pub IS NOT NULL", "annual_report_missing"),
    ("year_date", "annual_disclosure_missing_or_disagrees"),
    ("year_versions", "annual_version_conflict"),
    ("year_notice IS NULL OR year_notice>=day", "annual_notice_hold"),
]
BALANCE = [
    ("balanced", "main_balance_not_reconciled"),
    ("clean_b", "main_balance_revision_or_missing"),
]
INCOME = [("clean_i", "main_income_revision_or_missing")]
EXTRA = {
    "roe": PRIOR
    + YEAR
    + BALANCE
    + INCOME
    + [
        (
            "verified_ttm AND abs(parent+year_parent-prior_parent-parent_profit_ttm_cny)<=0.035",
            "parent_earnings_not_verified",
        ),
        ("NOT borrowed OR ep_annual=year_pub", "annual_supplement_not_verified"),
        ("prior_balance", "prior_balance_not_reconciled"),
        ("eq_ok AND prior_eq_ok", "equity_missing_revised_or_disagrees"),
        ("parent_ok AND prior_parent_ok AND year_parent_ok", "parent_profit_missing_revised_or_disagrees"),
        ("eq>0 AND prior_eq>0", "nonpositive_equity"),
    ],
    "rev": [("kind='general_only'", "noncomparable_revenue_template")]
    + PRIOR
    + INCOME
    + [
        ("rev_ok AND prior_rev_ok", "revenue_missing_revised_or_disagrees"),
        ("prior_revenue<>0", "zero_prior_revenue"),
    ],
    "lev": BALANCE
    + [
        ("debt_ok AND assets_ok", "balance_missing_or_disagrees"),
        ("assets>0 AND debt>=0", "invalid_balance_domain"),
    ],
    "cash": INCOME
    + [
        ("clean_c", "main_cashflow_revision_or_missing"),
        ("cash_ok AND profit_ok", "cashflow_or_profit_missing_or_disagrees"),
        ("profit<>0", "zero_net_profit"),
    ],
    "roa": PRIOR
    + YEAR
    + BALANCE
    + INCOME
    + [
        ("prior_balance", "prior_balance_not_reconciled"),
        ("assets_ok AND prior_assets_ok", "assets_missing_revised_or_disagrees"),
        ("profit_ok AND prior_profit_ok AND year_profit_ok", "net_profit_missing_revised_or_disagrees"),
        ("assets>0 AND prior_assets>0", "nonpositive_assets"),
    ],
}


def reason_sql(key):
    guards = (
        SHARED
        + EXTRA[key]
        + [
            (f"isfinite(calc_{key})", "not_finite"),
            (
                f"NOT same_anchor OR old_{key} IS NULL OR abs(calc_{key}-old_{key})<=0.00000051",
                "anchor_difference_exceeds_tolerance",
            ),
        ]
    )
    terms = [f"WHEN ({rule}) IS NOT TRUE THEN '{reason}'" for rule, reason in guards]
    return "CASE " + " ".join(terms) + " ELSE 'local_recalculation_only' END"


def correction_limits(db):
    detail, notice = db.execute("""
        SELECT (SELECT max(DeclareDate::DATE) FROM AEC_FinErrCrrct),
               (SELECT max(DeclareDate::DATE) FROM AEC_FinResAnn)
    """).fetchall()[0]
    if (detail, notice) != (date(2026, 10, 31), date(2026, 11, 3)):
        raise ValueError("new_correction_window_needs_review")
    return dict(detail=str(detail), notice=str(notice))


def calculate(db):
    limits = correction_limits(db)
    raw, flags, fields = [], [], []
    for key, name in NAMES.items():
        raw.append(f"{FORMULA[key]} AS calc_{key}")
        flags.append(f"{reason_sql(key)} AS reason_{key}")
        fields.extend(
            [
                f"CASE WHEN reason_{key}='local_recalculation_only' THEN calc_{key} END AS candidate_{name}",
                f"reason_{key} AS reason_{name}",
                f"CASE WHEN same_anchor AND reason_{key} IN "
                f"('local_recalculation_only','anchor_difference_exceeds_tolerance') "
                f"THEN calc_{key}-old_{key} END AS anchor_difference_{name}",
            ]
        )
    # 报告和更正仅从次日有效。缺口是截至交易日前一天的证据缺口，独立于财务金额是否完整。
    db.execute(f"""
        CREATE TEMP TABLE review AS
        WITH formulas AS (SELECT *, {",".join(raw)} FROM evidence),
          checks AS (SELECT *, {",".join(flags)} FROM formulas)
        SELECT day AS trade_date,stock_code,security_id,ledger AS finance_sha256,part AS report_period,
            disclosed AS disclosure_date,edition AS report_version_date,prior_pub,year_pub,
            CASE WHEN year_date AND borrowed THEN 'dual_iar_plus_first_edition'
                 WHEN year_date AND NOT borrowed THEN 'panda_plus_dual_iar' ELSE 'unknown' END AS annual_clock,
            raw_batch_id,raw_ordinal,retrieved_at,finance_checked_at,receipts_before_0915,same_anchor,
            CASE WHEN notice_date<day THEN notice_date END AS main_notice_date,
            CASE WHEN prior_notice<day THEN prior_notice END AS prior_notice_date,
            CASE WHEN year_notice<day THEN year_notice END AS annual_notice_date,
            coalesce(nonfinancial<day,false) AS nonfinancial_notice,
            day-1>DATE '{limits["detail"]}' AS correction_detail_unknown,
            day-1>DATE '{limits["notice"]}' AS correction_notice_unknown,
            {",".join(fields)}
        FROM checks
    """)
    return limits


def _count(db, condition, where="true"):
    return db.execute(f"SELECT count(*) FROM review WHERE ({where}) AND ({condition})").fetchall()[0][0]


def summary(db, expected, through, limits):
    rows, sessions, days, ids, first, last = db.execute("""
        SELECT count(*), count(DISTINCT trade_date), count(DISTINCT (trade_date,stock_code)),
            count(DISTINCT (trade_date,security_id)), min(trade_date),max(trade_date) FROM review
    """).fetchall()[0]
    if rows != expected or rows == 0 or days != rows or ids != rows or str(last) != through:
        raise ValueError("continuation_denominator_or_key_mismatch")
    if db.execute("""
        SELECT count(*) FROM (
            (SELECT trade_date::DATE,stock_code,security_id FROM valuation
             EXCEPT ALL SELECT trade_date,stock_code,security_id FROM review)
            UNION ALL
            (SELECT trade_date,stock_code,security_id FROM review
             EXCEPT ALL SELECT trade_date::DATE,stock_code,security_id FROM valuation)
        )
    """).fetchall()[0][0]:
        raise ValueError("continuation_keys_changed")
    last_day = f"trade_date=DATE '{last}'"
    joint = " AND ".join(f"candidate_{name} IS NOT NULL" for name in NAMES.values())
    per_factor, reasons = {}, {}
    for name in NAMES.values():
        present = f"candidate_{name} IS NOT NULL"
        why = dict(db.execute(f"SELECT reason_{name},count(*) FROM review GROUP BY 1 ORDER BY 1").fetchall())
        count = _count(db, present)
        if sum(why.values()) != rows or why.get("local_recalculation_only", 0) != count:
            raise ValueError("unaccounted_financial_reason")
        reasons[name] = why
        per_factor[name] = dict(
            candidate=count,
            excluded=rows - count,
            usable=0,
            latest=_count(db, present, last_day),
            anchor_compared=_count(db, f"anchor_difference_{name} IS NOT NULL"),
            anchor_mismatch=why.get("anchor_difference_exceeds_tolerance", 0),
        )
    return dict(
        first=str(first),
        through=through,
        rows=rows,
        sessions=sessions,
        latest_rows=_count(db, last_day),
        factors=per_factor,
        joint_candidate=_count(db, joint),
        joint_usable=0,
        joint_excluded=rows - _count(db, joint),
        latest_joint_candidate=_count(db, joint, last_day),
        joint_annual_supplement=_count(db, "annual_clock='dual_iar_plus_first_edition'", joint),
        joint_panda_dates=_count(db, "annual_clock='panda_plus_dual_iar'", joint),
        correction_last_observed=limits,
        unknown_detail_rows=_count(db, "correction_detail_unknown"),
        unknown_notice_rows=_count(db, "correction_notice_unknown"),
        nonfinancial_notice_rows=_count(db, "nonfinancial_notice"),
        unobserved_since={
            key: str(date.fromisoformat(value) + timedelta(days=1)) for key, value in limits.items()
        },
        valuation_receipts_before_0915=_count(db, "receipts_before_0915"),
        research_ready=False,
        prospective=False,
        preopen_eligible=False,
    ), reasons
