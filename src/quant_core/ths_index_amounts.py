"""Supplement missing historical quote amounts from the licensed iFinD date series."""

import math
from collections import defaultdict
from datetime import datetime, timezone
from itertools import groupby

import duckdb

from . import ths_index_job as job, ths_index_members as members, ths_index_store as store
from .locking import exclusive_file_lock
from .ths_index_provider import ThsIndexProvider, _codes


KIND = "quote_amounts"
INDICATOR = "ths_trans_amt_index"
COLUMNS = {
    "trade_date": "VARCHAR", "index_code": "VARCHAR", "amount": "DOUBLE", "status": "VARCHAR",
    "receipt_id": "VARCHAR", "observed_at": "VARCHAR",
}


def _pending(settings, days, codes, retry_gaps):
    first, last = days[0], days[-1]
    sql = "select index_code,trade_date,volume from quotes where amount is null and close is not null"
    if codes:
        sql += " and index_code in (select unnest(?))"
    rows = store._quote_query(settings, first, last, sql, [list(codes)] if codes else [])
    pending = {(r["index_code"], r["trade_date"]): r["volume"] for r in rows}
    candidates = len(pending)
    if pending and not retry_gaps:
        paths = store.paths_for(settings, store._refs(settings, KIND, first, last))
        if paths:
            with duckdb.connect() as db:
                previous = db.execute("select index_code,trade_date from read_parquet(?) "
                                      "where trade_date between ? and ?", [paths, first, last]).fetchall()
            for pair in previous:
                pending.pop(pair, None)
    return pending, candidates - len(pending)


def _batches(days, pending):
    # Each rectangle contains only genuinely missing cells. Splitting at a hole
    # avoids requesting an already accepted day's amount a second time.
    by_code, by_span = defaultdict(set), defaultdict(list)
    for code, day in pending:
        by_code[code].add(day)
    for code, wanted in sorted(by_code.items()):
        for span in job._spans(days, wanted):
            by_span[tuple(span)].append(code)
    for span, codes in sorted(by_span.items(), reverse=True):
        for begin in range(0, len(codes), 128):
            yield span, codes[begin:begin + 128]


def _within_budget(span, batch, remaining):
    full_codes, extra_days = divmod(remaining, len(span))
    count = min(full_codes, len(batch))
    if count:
        yield span, batch[:count]
    if count < len(batch) and extra_days:
        yield span[-extra_days:], batch[count:count + 1]


def _parse(payload, wanted, receipt, observed_at):
    if payload.get("errorcode") not in (0, -4001) or not isinstance(payload.get("tables"), list):
        raise ValueError("unsuccessful iFinD amount response")
    values = {}
    for table in payload["tables"]:
        times, amounts = table["time"], table["table"].get(INDICATOR)
        if not isinstance(times, list) or not isinstance(amounts, list) or len(times) != len(amounts):
            raise ValueError("incomplete iFinD amount columns")
        for day, amount in zip(times, amounts, strict=True):
            pair = (table["thscode"], day)
            if pair not in wanted or pair in values:
                raise ValueError("unsolicited or duplicate iFinD amount")
            if amount is not None and (type(amount) not in (int, float) or not math.isfinite(amount)):
                raise ValueError("invalid iFinD amount type")
            values[pair] = amount
    result = []
    for pair, volume in sorted(wanted.items()):
        amount = values.get(pair)
        status = "verified"
        if amount is None:
            status = "source_gap"
        elif amount < 0 or (amount == 0 and volume != 0) or (amount > 0 and volume == 0):
            status = "inconsistent_amount"
        result.append({"index_code": pair[0], "trade_date": pair[1], "status": status,
                       "amount": amount if status == "verified" else None,
                       "receipt_id": receipt, "observed_at": observed_at})
    return result


def _collect(settings, provider, codes, days, pending, reserve):
    params = {
        "codes": ",".join(codes), "startdate": days[0], "enddate": days[-1],
        "indipara": [{"indicator": INDICATOR, "indiparams": []}],
        "functionpara": {"Interval": "D", "Days": "Tradedays", "Fill": "Blank"},
    }
    wanted = {(c, d): pending[c, d] for c in codes for d in days}
    payload = members._call(settings, provider, len(wanted), "date_sequence", params, reserve)
    stamp = datetime.now(timezone.utc).isoformat()
    receipt = store.save_raw(settings, KIND, params, payload, days[-1])
    rows = _parse(payload, wanted, receipt, stamp)
    store.save_partition(settings, KIND, receipt, receipt, rows, COLUMNS)
    return len(rows), sum(r["status"] == "verified" for r in rows), payload.get("dataVol")


def run(settings, provider, start, end, *, max_cells=10000, queued_reserve=0, codes=(), retry_gaps=False,
        max_calls=None):
    if max_cells < 1 or queued_reserve < 0 or (max_calls is not None and max_calls < 1):
        raise ValueError("invalid iFinD amount budget")
    if job._iso(start) < job.MIN_DATE or job._iso(end) > job.latest_closed_day(settings) or start > end:
        raise ValueError("index amount range must be closed sessions from 2013")
    codes = _codes(codes) if codes else ()
    dates = job.trading_days(settings, start, end)
    # This optional historical supplement runs after the close update. Keep a
    # full daily reserve even when manually repairing the latest closed day.
    reserve = queued_reserve + members.daily_basic_reserve(settings)
    summary = dict(calls=0, requested=0, verified=0, gaps=0, billed=0, unknown_billing_calls=0)
    for month, group in groupby(reversed(dates), key=lambda d: d[:7]):
        days = sorted(group)
        with exclusive_file_lock(settings.state / store.KIND / "locks" / f"amount_{month}.lock", timeout=180):
            pending, known_gaps = _pending(settings, days, codes, retry_gaps)
            summary["gaps"] += known_gaps
            for span, batch in _batches(days, pending):
                remaining = max_cells - summary["requested"]
                for take_days, take_codes in _within_budget(span, batch, remaining):
                    if max_calls is not None and summary["calls"] >= max_calls:
                        return summary | {"status": "batch_limit", "next_month": month}
                    try:
                        count, good, billed = _collect(settings, provider, take_codes, take_days, pending, reserve)
                    except ValueError as exc:
                        if str(exc).startswith("quota_reserve:"):
                            return summary | {"status": "quota_reserve", "quota": str(exc), "next_month": month}
                        raise
                    summary["calls"] += 1
                    summary["requested"] += count
                    summary["verified"] += good
                    summary["gaps"] += count - good
                    if billed is None:
                        summary["unknown_billing_calls"] += 1
                    else:
                        summary["billed"] += int(billed)
                if remaining < len(batch) * len(span):
                    return summary | {"status": "batch_limit", "next_month": month}
    return summary | {"status": "source_gaps" if summary["gaps"] else "processed"}


def add_commands(subparsers):
    cmd = subparsers.add_parser("amounts", help="仅给已发布行情中缺成交额的指数日补同源金额")
    cmd.add_argument("--start", required=True)
    cmd.add_argument("--end", required=True)
    cmd.add_argument("--codes", nargs="+", default=[])
    cmd.add_argument("--max-cells", type=int, default=10000)
    cmd.add_argument("--queued-reserve", type=int, default=0)
    cmd.add_argument("--retry-gaps", action="store_true")
    cmd.add_argument("--write", action="store_true", required=True)


def run_command(args, settings):
    if not args.write:
        raise ValueError("amount collection requires --write")
    with ThsIndexProvider() as provider:
        return run(settings, provider, args.start, args.end, codes=args.codes, max_cells=args.max_cells,
                   queued_reserve=args.queued_reserve, retry_gaps=args.retry_gaps)
