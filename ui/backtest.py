"""Frozen backtest queries. Presentation filters never alter the simulation."""
from itertools import product

import pandas as pd

from ui.data import PAGE_SIZE


STRATEGIES = {
    "xgb": "XGBoost", "momentum": "20日正向动量", "reversal": "20日反向动量",
    "equal_momentum": "三周期动量", "equal_weight4": "无信号四股对照",
}
COST_FIELDS = ("commission", "minimum", "stamp", "slippage")
FILL_FIELDS = ("liquidity", "limit_buffer")


def scenario_options(review, fields):
    return list(dict.fromkeys(tuple(config[key] for key in fields)
                              for config in review["execution"].values()))


def frozen_scenario(review, draft):
    if draft["top_n"] != 4 or draft["hold_days"] != review["hold_market_days"]:
        return None
    scenarios = [name for name, config in review["execution"].items()
                 if all(config[key] == draft[key] for key in COST_FIELDS + FILL_FIELDS)]
    return scenarios[0] if len(scenarios) == 1 else None


def phase_stats(research, strategies, scenario):
    reports = research.review["backtest"]
    attributed = {(x["strategy"], x["phase"]): x for x in
                  (research.attribution or {}).get("path_summary", [])} if scenario == "base" else {}
    rows = []
    for strategy, phase in product(strategies, range(21)):
        if phase >= len(reports[strategy].get(scenario, [])):
            continue
        item = reports[strategy][scenario][phase]
        detail = attributed.get((strategy, phase), {})
        rows.append({
            "strategy": strategy, "phase": phase, "total_return": item["total_return"],
            "max_drawdown": item["max_drawdown"], "costs": item["costs"],
            "positions_with_blocked_sale": item["positions_with_blocked_sale"],
            "last_locked_value": item["last_locked_value"],
            "confirmed_delisting_lots": detail.get("by_outcome", {}).get(
                "delisted_recovery_unknown", {}).get("count", 0) if detail else None,
            "worst_five_share_of_losses": detail.get("worst_five_share_of_losses"),
        })
    return pd.DataFrame(rows)


def nav(research, strategies, scenario, phase, start, end):
    initial = research.review["initial_cash"]
    return research.query("nav", """
        WITH frozen AS (SELECT * FROM read_parquet(?)), path AS (
            SELECT *, equity / ? AS nav, equity / ? - 1 AS cumulative_return,
              equity / greatest(?, max(equity) OVER w) - 1 AS drawdown,
              sum(costs) OVER w AS cumulative_cost,
              lag(date) OVER w AS previous_date
            FROM frozen WHERE strategy IN (SELECT unnest(?)) AND scenario=? AND phase=?
            WINDOW w AS (PARTITION BY strategy ORDER BY date ROWS UNBOUNDED PRECEDING)
        ) SELECT * FROM path WHERE date BETWEEN ? AND ? ORDER BY strategy,date
    """,
        [research.output("review", "nav.parquet")],
        parameters=(initial, initial, initial, list(strategies), scenario, phase, start, end))


def nav_bounds(research, strategies, scenario):
    rows = research.query("nav_bounds", """
        SELECT min(date) AS first, max(date) AS last FROM read_parquet(?)
        WHERE strategy IN (SELECT unnest(?)) AND scenario=?
        """, [research.output("review", "nav.parquet")], parameters=(list(strategies), scenario))
    return rows.iloc[0]


def day_records(research, name, strategy, scenario, phase, days):
    if name not in ("orders", "holdings"):
        raise ValueError("无效回测账本")
    return research.query(name, """
        SELECT * FROM read_parquet(?) WHERE strategy=? AND scenario=? AND phase=?
          AND date IN (SELECT unnest(?)) ORDER BY date,stock_code
        """, [research.output("review", f"{name}.parquet")],
        parameters=(strategy, scenario, phase, days))


def day_contributions(holdings, orders, day):
    """Closing marks less prior marks plus the day's frozen fill cash flow."""
    marks = holdings.assign(
        contribution=holdings.value.where(holdings.date.dt.date.eq(day), -holdings.value)
    )[["security_id", "stock_code", "contribution"]]
    fills = orders.loc[orders.status.eq("simulated")].copy()
    fills["contribution"] = fills.gross.where(fills.side.eq("sell"), -fills.gross) - fills.fee - fills.slippage
    return (pd.concat([marks, fills[marks.columns]], ignore_index=True)
            .groupby("security_id", as_index=False).agg(stock_code=("stock_code", "last"),
                                                       contribution=("contribution", "sum")))


def lots(research, strategies, phase, start, end, *, code="", outcome="", cycle=None,
         order="loss", page=0):
    direction = {"loss": "ASC", "gain": "DESC"}[order]
    filters = ["strategy IN (SELECT unnest(?))", "entry_date BETWEEN ? AND ?"]
    values = [list(strategies), start, end]
    for key, value in (("phase", phase), ("stock_code", code), ("outcome", outcome), ("entry_date", cycle)):
        if value is not None and value != "":
            filters.append(f"{key}=?")
            values.append(value)
    return research.query("trade_attribution", f"""
        SELECT stock_code,net_pnl,outcome,strategy,phase,entry_date,due_date,sale_date,cost,
          date_diff('day',entry_date,coalesce(sale_date,terminal_day)) AS held_calendar_days,
          * EXCLUDE (stock_code,net_pnl,outcome,strategy,phase,entry_date,due_date,sale_date,cost),
          CASE WHEN sale_date IS NOT NULL THEN sale_value END AS recovered_value
        FROM read_parquet(?) WHERE {' AND '.join(filters)}
        ORDER BY net_pnl {direction}, strategy,phase,entry_date,stock_code LIMIT ? OFFSET ?
        """, [research.output("attribution", "trade_attribution")],
        parameters=(*values, PAGE_SIZE + 1, page * PAGE_SIZE))


def trade_orders(research, lot):
    return research.query("trade_orders", """
        SELECT o.*, b.official_status
        FROM read_parquet(?) o LEFT JOIN read_parquet(?) b
          USING(strategy,scenario,phase,security_id,due_date,date,side)
        WHERE o.strategy=? AND o.scenario='base' AND o.phase=? AND o.security_id=? AND o.due_date=?
          AND (o.side='sell' OR o.date=?) ORDER BY o.date,o.side
        """, [research.output("review", "orders.parquet")],
        [research.output("attribution", "blocked_sales")],
        parameters=(lot.strategy, int(lot.phase), lot.security_id, lot.due_date, lot.entry_date))


def stock_orders(research, code, strategy, phase, scenario, start, end, page=0):
    return research.query("stock_orders", """
        SELECT * FROM read_parquet(?) WHERE stock_code=? AND strategy=? AND phase=?
          AND scenario=? AND date BETWEEN ? AND ? ORDER BY date,side,due_date LIMIT ? OFFSET ?
        """, [research.output("review", "orders.parquet")],
        parameters=(code, strategy, phase, scenario, start, end, PAGE_SIZE + 1, page * PAGE_SIZE))
