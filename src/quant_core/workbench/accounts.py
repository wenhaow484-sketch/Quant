"""Bounded, parameterized projections of published account artifacts."""

from ..workbench_api import query_parquet as parquet, readonly_connection


def phase_rows(path, phase, *, ordered=False):
    where, params = ("", []) if phase == "全部" else ("WHERE phase=?", [int(phase)])
    return parquet(path, where=where, params=params, order="ORDER BY date" if ordered else "")


def rankings(path):
    return parquet(path, order="ORDER BY date")


def metrics(path):
    return parquet(path, order="ORDER BY phase")


def benchmark_totals(path):
    return parquet(path, where="WHERE period='all'")


def candidates(path, day):
    return parquet(path, where="WHERE trade_date=CAST(? AS DATE)", params=[day])


def common_days(reader, accounts, phase):
    paths = [str(reader.file(a["outputs"]["nav"])) for a in accounts]
    with readonly_connection() as con:
        return con.execute(
            """SELECT DISTINCT a.date FROM read_parquet(?) a JOIN read_parquet(?) b
            USING(date,phase) WHERE a.phase=? ORDER BY a.date""",
            [*paths, int(phase)],
        ).df()


def holdings(files, phase, day):
    with readonly_connection() as con:
        return [
            set(
                con.execute(
                    "SELECT stock_code FROM read_parquet(?) WHERE phase=? AND date=?", [file, phase, day]
                ).fetchnumpy()["stock_code"]
            )
            for file in files
        ]


def rank_changes(paths, day):
    with readonly_connection() as con:
        return con.execute(
            """SELECT a.stock_code 股票,a.rank 左组排名,b.rank 右组排名
            FROM read_parquet(?) a JOIN read_parquet(?) b USING(security_id,trade_date)
            WHERE a.trade_date=? AND a.rank<>b.rank ORDER BY abs(a.rank-b.rank) DESC,a.stock_code LIMIT 50""",
            [*paths, day],
        ).df()


def style_contribution(reader, refs, dim, phase):
    if phase == "全部":
        table = parquet(reader.file(refs["summary"]), where="WHERE dimension=?", params=[dim])
    else:
        table = parquet(
            reader.file(refs["daily"]),
            select="bucket,component,sum(amount) AS basis_points",
            where="WHERE dimension=? AND phase=? GROUP BY bucket,component",
            params=[dim, phase],
        )
        table["basis_points"] *= 10000 / refs["days"]
    return table


def position_exposure(reader, stats, bounds, phase, dim):
    phase_filter = "" if phase == "全部" else " AND phase=?"
    params = bounds if phase == "全部" else [*bounds, phase]
    positions = parquet(
        reader.file(stats["stats"]),
        select="date,avg(market_value/equity) invested,"
        "avg(positions) positions,avg(top5) top5,avg(stock_hhi) hhi,median(median_cap_cny) cap",
        where="WHERE date BETWEEN ? AND ?" + phase_filter + " GROUP BY date ORDER BY date",
        params=params,
    )
    weights = parquet(
        reader.file(stats["weights"]),
        select="bucket,sum(equity_weight) AS weight",
        where="WHERE dimension=? AND date BETWEEN ? AND ?" + phase_filter + " GROUP BY bucket",
        params=[dim, *params],
    )
    return positions, weights


def contribution_by_stock(reader, v, phase):
    if phase == "全部":
        stocks = parquet(reader.file(v["stocks"]))
    else:
        cols = ",".join(
            f"sum({a})*10000/{int(v['days'])} AS {a}"
            for a in ("common", "xgb_only", "hash_only", "cost", "net")
        )
        stocks = parquet(
            reader.file(v["details"]),
            select="security_id,last(stock_code ORDER BY date) stock_code," + cols,
            where="WHERE phase=? GROUP BY security_id",
            params=[phase],
        )
    return stocks


def contribution_details(reader, v, phase, report, symbol):
    filters = "WHERE security_id=?"
    params = [symbol]
    if phase != "全部":
        filters += " AND phase=?"
        params.append(phase)
    details = parquet(reader.file(v["details"]), where=filters, params=params, order="ORDER BY date,phase")
    orders = []
    for name, ref in report["order_refs"].items():
        orders.append(parquet(reader.file(ref), where=filters, params=params).assign(method=name))
    return details, orders
