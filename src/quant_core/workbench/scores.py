"""Projection of pinned signals for one stock or one session."""

from quant_core.backtest_contract import BacktestContract
from quant_core.security_day import CONNECTION
from quant_core.top4_ranking import rank_candidates
from quant_core.workbench_api import readonly_connection


def score_days(files):
    paths = [path for path, digest in files]
    with readonly_connection(config=CONNECTION) as con:
        dates = con.execute("SELECT DISTINCT trade_date FROM read_parquet(?) ORDER BY 1", [paths]).fetchall()
    return [str(day)[:10] for (day,) in dates]


def frozen_daily_ranks(files, day, contract):
    paths = [path for path, digest in files]
    with readonly_connection(config=CONNECTION) as con:
        candidates = con.execute(
            "SELECT stock_code,security_id,trade_date,score AS xgb FROM read_parquet(?) WHERE trade_date=?",
            [paths, day],
        ).df()
    return rank_candidates(candidates, "xgb", BacktestContract.from_record(contract))[
        ["stock_code", "rank", "score"]
    ]


def score_table(files, day, code):
    paths = [path for path, digest in files]
    with readonly_connection(config=CONNECTION) as con:
        return con.execute(
            "SELECT stock_code, rank, score FROM read_parquet(?) "
            "WHERE trade_date=? AND (?='' OR stock_code=?) ORDER BY rank LIMIT 50",
            [paths, day, code, code],
        ).df()


def daily_factor(path, key, stage, h):
    with readonly_connection() as con:
        return con.execute(
            "SELECT date, ic, rank_ic, pairs FROM read_parquet(?) WHERE factor=? AND stage=? AND horizon=? ORDER BY date",
            [str(path), key, stage, h],
        ).df()
