"""Separate display, historical ordinary and actual-trade prices. Amounts are never redistributed."""

from collections import Counter

import pandas as pd

from . import minute_intraday as compare, minute_resolution as resolution
from .minute_matched_replay import MATCH
from .minute_source import PRICE

TOTALS = {"matched": 1093, "existing": 133, "disputed": 24, "close_quarantined": 106}
AMOUNTS = {"exact", "cumulative_nearest_yuan", "cumulative_truncated_yuan"}
METRICS = (
    "leading_display_differences",
    "traded_price_differences",
    "later_display_differences",
    "activity_differences",
    "volume_differences",
    "amount_differences",
)
TABLES = ("coverage", "differences", "plain")


def _decision(item, row, refs):
    status = row["status"]
    if (
        refs["existing"] is not item["previous_review"]
        or row["prior_review"] is not refs["existing"]
        or row["exact_clock"] is not True
        or row["matched_same_labels"] is not (status == MATCH)
        or row["security_id"] != item["security_id"]
    ):
        raise ValueError("inconsistent_matched_identity_or_status")
    if refs["existing"]:
        return "existing", "previously_published"
    if status == MATCH:
        if (
            item["level"] not in {resolution.EXACT, resolution.FLOOR}
            or not item["daily_evidence"]
            or item["category"] != "leading_empty_quotes"
            or item["two_daily_sources_equal"] is not True
            or refs["original_status"] != "daily_price_difference"
            or refs["leading_empty_minutes"] <= 0
            or row["comparable"] is not True
            or row["amount_basis"] not in AMOUNTS
            or any(row[k] for k in METRICS[1:-1])
            or row["ifind_observed_day"]["price_differences"]
            or row["ifind_observed_day"]["amount_basis"] == "different"
            or row["active_price_volume_matches"] != row["active_time_labels"]
            or row["possible_missing_panda_times"]
        ):
            raise ValueError("unsafe_matched_ordinary")
        return "matched", ""
    if status not in {"disputed", "close_quarantined"}:
        raise ValueError("unexpected_matched_status")
    reasons = [k for k in METRICS[1:-1] if row[k]]
    if row["amount_basis"] == "different":
        reasons.append("minute_amount_rule")
    if row["ifind_observed_day"]["amount_basis"] == "different":
        reasons.append("daily_amount_rule")
    if row["ifind_observed_day"]["price_differences"]:
        reasons.append("ifind_traded_ohlc")
    if not row["comparable"]:
        reasons.append("not_comparable")
    if row["close_review"]:
        reasons.append(row["close_review"]["evidence"])
    return status, ",".join(reasons or [status])


def _first(item, row, refs, frame):
    if frame is None or not compare.valid_clock(frame, compare.session(item["day"]), item["stock_code"]):
        raise ValueError("missing_matched_minutes")
    active = frame.volume.gt(0)
    leading = refs["leading_empty_minutes"]
    if (
        not active.any()
        or int(active.argmax()) != leading
        or int(active.sum()) != row["active_time_labels"]
        or not frame.num_trades.gt(0).equals(active)
        or not frame.amount.gt(0).equals(active)
        or frame.volume.sum() != item["raw_shares"]
        or frame.num_trades.sum() != item["plain_trades"]
        or sum(map(compare._cents, frame.amount)) != compare._cents(item["raw_amount_cny"])
    ):
        raise ValueError("wrong_matched_activity")
    return frame.datetime.iloc[leading]


def _coverage(item, row, refs, frame):
    decision, reason = _decision(item, row, refs)
    matched = decision == "matched"
    if matched != (frame is not None):
        raise ValueError("unexpected_matched_bars")
    day = row["ifind_observed_day"]
    return dict(
        trade_date=item["day"],
        stock_code=item["stock_code"],
        security_id=item["security_id"],
        decision=decision,
        rejection_reasons=reason,
        matched=matched,
        prior_review=item["previous_review"],
        source_level=item["level"],
        source_category=item["category"],
        comparison_status=row["status"],
        source_match=row["matched_same_labels"],
        comparable=row["comparable"],
        minute_rows=240 if matched else 0,
        first_traded_at=_first(item, row, refs, frame) if matched else None,
        active_minutes=row["active_time_labels"],
        different_minutes=len(row["differences"]),
        amount_basis=row["amount_basis"],
        raw_shares=item["raw_shares"],
        raw_amount_cny=item["raw_amount_cny"],
        daily_minus_raw_cents=item["daily_minus_raw_cents"],
        raw_num_trades=item["plain_trades"],
        ifind_daily_trades=item["ifind_daily_trades"],
        ifind_differing_prices=",".join(day["price_differences"]),
        ifind_daily_minus_minutes_cents=day["daily_minus_amount_cents"],
        ifind_amount_basis=day["amount_basis"],
        research_ready=False,
        replaces_minutes=False,
        **{k: row[k] for k in METRICS},
        **refs,
    )


def _differences(cov, row):
    for d in row["differences"]:
        yield dict(
            trade_date=cov["trade_date"],
            stock_code=cov["stock_code"],
            security_id=cov["security_id"],
            bar_time=d["time"] + ":00",
            decision=cov["decision"],
            price_fields=",".join(d["price_fields"]),
            leading_empty=d["leading_empty"],
            activity_difference=d["activity_difference"],
            ifind_minus_panda_shares=d["ifind_minus_panda_shares"],
            ifind_minus_panda_cents=d["ifind_minus_panda_cents"],
            cumulative_gap_cents=d["cumulative_gap_cents"],
            panda_num_trades=int(d["panda"]["num_trades"]),
            **{tag + "_" + k: d[tag][k] for tag in ("panda", "ifind") for k in compare.FIELDS},
            research_ready=False,
        )


def _append(db, name, frame, *, create):
    db.register("incoming", frame)
    types = dict(
        trade_date="DATE",
        bar_time="TIMESTAMP",
        first_traded_at="TIMESTAMP",
        datetime="TIMESTAMP",
        num_trades="BIGINT",
        panda_num_trades="BIGINT",
        leading_empty_minutes="BIGINT",
    )
    for tag in ("", "panda_", "ifind_"):
        types.update({tag + k: "DOUBLE" for k in compare.FIELDS})
    select = ",".join(f'"{k}"::{types[k]} as "{k}"' if k in types else f'"{k}"' for k in frame.columns)
    statement = f"create temp table {name} as" if create else f"insert into {name}"
    try:
        db.execute(f"{statement} select {select} from incoming")
    finally:
        db.unregister("incoming")


def stage(db, rows, version):
    records, frames, differences = [], [], []
    created = set()

    def flush():
        if frames:
            _append(db, "original", pd.concat(frames, ignore_index=True), create="original" not in created)
            created.add("original")
            frames.clear()
        if differences:
            _append(db, "delta", pd.DataFrame(differences), create="delta" not in created)
            created.add("delta")
            differences.clear()

    for item, row, refs, frame in rows:
        cov = _coverage(item, row, refs, frame)
        records.append(cov)
        differences.extend(_differences(cov, row))
        if frame is not None:
            frames.append(frame[["symbol", "datetime", *PRICE, "volume", "amount", "num_trades"]])
        if len(differences) >= 8000 or len(frames) >= 100:
            flush()
    flush()
    counts = Counter(c["decision"] for c in records)
    if dict(counts) != TOTALS or len({(c["trade_date"], c["stock_code"]) for c in records}) != len(records):
        raise ValueError("wrong_matched_totals")
    _append(db, "records", pd.DataFrame(records), create=True)
    db.execute("create temp table binding as select ? as version", [version])
    db.execute("create temp view coverage as select * from records cross join binding")
    db.execute("create temp view differences as select * from delta cross join binding")
    prices = ",".join(
        f'b.{k} as display_{k}, case when b.datetime >= c.first_traded_at then b.{k} end as "{k}",'
        f"case when b.volume > 0 then b.{k} end as traded_{k}"
        for k in PRICE
    )
    db.execute(f"""create temp view plain as select
             c.trade_date,c.stock_code,c.security_id,b.datetime as bar_time,'1m' as frequency,'plain' as adjustment,
             c.version,{prices}, b.volume as volume_shares,b.amount as amount_cny,b.num_trades,
             b.volume>0 as has_trade,b.datetime<c.first_traded_at as leading_empty,
             'PandaData' as quote_source,'PandaData' as num_trades_source,
             c.amount_basis,c.panda_receipt_sha256,c.ifind_receipt_sha256,c.panda_observed_at,c.ifind_observed_at,
             c.research_ready,c.replaces_minutes from original b join coverage c
               on b.symbol=c.stock_code and b.datetime::date=c.trade_date where c.matched""")
    total, active, leading, groups, bad = (
        db.execute("""select count(*),countif(has_trade),countif(leading_empty),
        count(distinct (trade_date,security_id,bar_time)),
        countif((leading_empty=(open is null) and has_trade=(traded_open is not null) and
                (has_trade or (num_trades=0 and amount_cny=0 and volume_shares=0))) is not true) from plain""").fetchone()
    )
    if (
        bad
        or total != groups
        or total != counts["matched"] * 240
        or leading != sum(c["leading_empty_minutes"] for c in records if c["matched"])
        or active != sum(c["active_minutes"] for c in records if c["matched"])
    ):
        raise ValueError("wrong_matched_output")
    latest = max(c["trade_date"] for c in records)
    return dict(
        decisions=dict(counts),
        rows=total,
        active=active,
        leading_empty=leading,
        later_empty=total - leading - active,
        securities=len({c["security_id"] for c in records if c["matched"]}),
        days=len({c["trade_date"] for c in records if c["matched"]}),
        different_minutes=sum(c["different_minutes"] for c in records),
        amount_basis=dict(Counter(c["amount_basis"] for c in records if c["matched"])),
        prior_matching=sum(c["existing"] and c["source_match"] for c in records),
        overlap=sum(c["existing"] and c["matched"] for c in records),
        last_day=[
            {k: c[k] for k in ("trade_date", "stock_code", "decision", "rejection_reasons", *METRICS)}
            for c in records
            if c["trade_date"] == latest
        ],
    )
