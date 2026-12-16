"""Bounded drilldowns for the operations workspace."""

from ..workbench_api import readonly_connection, query_parquet


def lhb_summary(settings):
    from ..lhb_catalog import db_path, status

    if not db_path(settings).is_file():
        return None
    return status(settings, include_coverage=True)


def lhb_details(settings, summary, *, day=None, symbol=None):
    from ..datasets.lhb import query

    dates = summary["days"]
    return query(settings, day=day, symbol=symbol, first=dates[-1], last=dates[0], refs=summary["refs"])


def financial_days(reader, item):
    return query_parquet(reader.file(item["outputs"]["daily"]), order="ORDER BY trade_date")


def financial_gaps(reader, item, day):
    with readonly_connection() as con:
        return con.execute(
            """
          SELECT stock_code AS 证券代码, security_id AS 证券身份, market_cap AS 同日市值,
                 report_period AS 报告期, announced_on AS 供应商公告日, last_retrieved_at AS 实际接收,
                 total_assets-total_equity-total_liabilities AS 资产勾稽差额
          FROM read_parquet(?) WHERE trade_date=CAST(? AS DATE) AND
              (identity_unverified OR market_cap IS NULL OR NOT isfinite(market_cap) OR market_cap<=0 OR
               report_period IS NULL OR same_day_conflict OR net_profit IS NULL OR parent_profit IS NULL OR
               total_assets IS NULL OR operating_cashflow IS NULL OR parent_equity IS NULL OR
               abs(total_assets-total_equity-total_liabilities)>.031)
          ORDER BY security_id LIMIT 100
        """,
            [str(reader.file(item["outputs"]["identity_days"])), day],
        ).df()


EVIDENCED = {"已确认停牌", "已有空值依据"}


def triage(report):
    """Keep category counts separate from distinct security counts."""
    reviewed: list[dict] = []
    pending: list[dict] = []
    for issue in report["issues"]:
        (reviewed if issue["category"] in EVIDENCED else pending).append(issue)
    pending.sort(key=lambda row: (row["day"], row["domain"]), reverse=True)
    return dict(
        day=report["day"],
        reviewed=len(reviewed),
        pending=pending,
        today=sum(row["day"] == report["day"] for row in pending),
    )


def archived_prices(settings, day):
    import pandas as pd
    from quant_core.data_api import read_pinned_parquet
    from quant_core.market_factor_store import current_market
    from quant_core.infra.publication import PublicationReader

    _, market = current_market(settings)
    month = (market or {}).get("months", {}).get(day[:7])
    if not month or day not in month["calendar"]:
        return None
    ref = month["data"]
    source = PublicationReader(settings).file(ref)
    fields = (
        "trade_date",
        "stock_code",
        "close",
        "open",
        "high",
        "low",
        "volume_shares",
        "amount_cny",
        "open_post",
        "close_post",
        "trade_status_native",
        "is_st",
        "is_suspended",
    )
    frame = read_pinned_parquet(source, columns=fields)
    rows = frame.loc[pd.to_datetime(frame.trade_date).eq(pd.Timestamp(day))]
    return rows, ref


def provisional_on_day(settings, day, release):
    """Count only quotes matched to the selected day and its exact publication."""
    from ..datasets.auction import auction_source
    from ..infra.database import memory_database

    if not release.get("screen_ref"):
        return 0
    sql, args = auction_source(settings, {day: release})
    with memory_database() as db:
        count = db.execute(f"select count(*) from ({sql}) where status='screen_provisional'", args).fetchone()
        if count is None:
            raise ValueError("缺少竞价汇总")
        return count[0]
