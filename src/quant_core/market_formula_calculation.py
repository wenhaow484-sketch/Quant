"""Inputs, windowing and metrics defining the semantics of a formula month.

Draft handling, job dispatch and publication code live outside this computation.
"""

import re

import duckdb
import pandas as pd

from .market_formula import FLAGS, KEYS, evaluate_formula


def _context(manifest, period, lookback):
    if period not in manifest["months"] or not re.fullmatch(r"[0-9]{4}-[0-9]{2}", period):
        raise ValueError("所选月份尚未发布行情")
    cursor = pd.Period(period, freq="M")
    inputs, days = [], []
    remaining = lookback
    while str(cursor) in manifest["months"]:
        month = manifest["months"][str(cursor)]
        calendar = month["calendar"]
        if (
            not calendar
            or calendar != sorted(set(calendar))
            or any(not day.startswith(str(cursor) + "-") for day in calendar)
        ):
            raise ValueError("月交易日历与分区不符")
        selected = calendar if str(cursor) == period else calendar[-remaining:]
        inputs.insert(0, {"period": str(cursor), "data": month["data"], "calendar": selected})
        days = selected + days
        if str(cursor) != period:
            remaining -= len(selected)
        if remaining == 0:
            break
        cursor -= 1
    return inputs, days


def _calculate(reader, formula, inputs, days, period):
    columns = ", ".join(KEYS + FLAGS + list(formula.fields))
    frames = []
    with duckdb.connect(config={"threads": 2}) as con:
        for part in inputs:
            path = reader.file(part["data"])
            frames.append(
                con.execute(
                    f"SELECT {columns} FROM read_parquet(?) WHERE trade_date >= ?",
                    [str(path), pd.Timestamp(part["calendar"][0])],
                ).df()
            )
    data = evaluate_formula(formula, pd.concat(frames, ignore_index=True), days)
    return data.loc[pd.to_datetime(data.trade_date).dt.strftime("%Y-%m").eq(period)].reset_index(drop=True)


def _statistics(frame, calendar):
    eligible = frame[frame.entry_candidate.eq(True)]
    table = eligible.groupby(["trade_date", "status"], observed=True).size().unstack(fill_value=0)
    table.index = pd.to_datetime(table.index)
    table = table.reindex(pd.to_datetime(calendar), fill_value=0)
    daily = []
    for date, row in table.iterrows():
        counts = {str(k): int(v) for k, v in row.items() if v}
        daily.append(
            dict(
                trade_date=date.strftime("%Y-%m-%d"),
                eligible=sum(counts.values()),
                valid=counts.pop("valid", 0),
                reasons=counts,
            )
        )
    totals = {str(k): int(v) for k, v in table.sum().items() if v}
    return dict(
        days=len(calendar),
        rows=len(frame),
        candidates=len(eligible),
        valid=totals.pop("valid", 0),
        missing_reasons=totals,
        daily=daily,
    )
