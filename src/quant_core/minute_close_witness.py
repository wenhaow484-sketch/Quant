"""Offline 15:00 evidence ledger. Comparisons are field-level diagnostics, never replacement bars."""

from collections import Counter
from decimal import Decimal
from pathlib import Path

from . import minute_close_witness_sources as sources
from .infra.hashing import fingerprint, sha256
from .infra.locking import exclusive_file_lock
from .infra.publication import PublicationReader, write_object
from .minute_source import KIND

CONTRACT = "minute-close-witness-v1"
POLICY = dict(
    label="15:00",
    timezone="Asia/Shanghai",
    adjustment="unadjusted",
    amount_tolerance_cents=0,
    comparison_units=dict(volume="shares", price="CNY/share", amount="CNY", difference="fen"),
    unit_basis="Q029_contract_and_observed_daily_reconciliation",
    external_amount="iFinD.high_frequency.amount",
    external_count=None,
    post_count="pandadata.get_stock_min_post.num_trades",
    post_prices_or_shares_used=False,
    matched_values_are_observations_only=True,
    impute_missing_fields=False,
)
EXCLUSIONS = dict(
    research_ready=False,
    replaces_minutes=False,
    full_day_admitted=False,
    creates_synthetic_bar=False,
    original_status_unchanged=True,
)


def _units(value, scale=1):
    if type(value) not in (int, float):
        return None
    v = Decimal(str(value)) * scale
    if not v.is_finite() or not 0 <= v < 10**24 or v != v.to_integral_value():
        return None
    return int(v)


def _gap(target, base):
    return target - base if target is not None and base is not None else None


def _sum(rows, key, scale=1):
    values = [_units(row.get(key), scale) for row in rows]
    return sum(values) if all(v is not None for v in values) else None


def compare_fields(external, plain, post, frozen, history, totals, daily_count, *, eligible):
    """Keep direct observations separate. Missing/discordant fields have no matched value."""
    p, q, a = plain, external, post
    empty = all(_units(p.get(k)) == 0 for k in ("volume", "amount", "num_trades"))
    gaps = []
    for source in (frozen, history):
        gaps.append(
            dict(
                shares=_gap(_units(source.get("volume")), totals["shares"]),
                amount_cents=_gap(_units(source.get("amt"), 100), totals["cents"]),
            )
        )
    price = _units(q.get("close"), 100)
    shares = _units(q.get("volume"))
    amount = _units(q.get("amount"), 100)
    post_count = _units(a.get("num_trades"))
    post_cents = _units(a.get("amount"), 100)
    count = _units(daily_count)
    diff = _gap(count, totals["plain_count"])
    valid = bool(eligible and empty)
    prices_ok = bool(
        valid and price and price == _units(frozen.get("close"), 100) == _units(history.get("close"), 100)
    )
    shares_ok = bool(valid and shares and shares == gaps[0]["shares"] == gaps[1]["shares"])
    # This is an arithmetic check on a directly reported amount. Never synthesize an amount.
    arithmetic = bool(price and shares and amount and price * shares == amount)
    amount_ok = bool(
        prices_ok
        and shares_ok
        and arithmetic
        and amount == post_cents == gaps[0]["amount_cents"] == gaps[1]["amount_cents"]
    )
    count_ok = bool(valid and post_count and post_count == diff and totals["post_count"] == count)
    checks = dict(
        terminal_context=valid,
        closing_price=prices_ok,
        shares=shares_ok,
        direct_amount_times_check=arithmetic,
        amount_exact=amount_ok,
        post_count_crosscheck=count_ok,
    )
    return dict(
        checks=checks,
        failed=[k for k, v in checks.items() if not v],
        frozen_minus_plain=gaps[0],
        ifind_daily_minus_plain=gaps[1],
        ifind_day_minus_plain_count=diff,
        ifind_day_minus_post_count=_gap(count, totals["post_count"]),
        post_minus_external_cents=_gap(post_cents, amount),
        frozen_gap_minus_external_cents=_gap(gaps[0]["amount_cents"], amount),
        ifind_gap_minus_external_cents=_gap(gaps[1]["amount_cents"], amount),
        matched_external_close_cents=price if prices_ok else None,
        matched_external_shares=shares if shares_ok else None,
        matched_external_amount_cents=amount if amount_ok else None,
        corroborated_post_count=post_count if count_ok else None,
        ifind_minute_count=None,
        ordinary_replacement_count=None,
    )


def measure(item):
    row = item["comparison"]
    labels = item["labels"]
    time = item["day"] + " 15:00"
    plain, post, external = (item[k] for k in ("plain", "post", "external"))
    sources.require(
        len(labels) == len(plain) == len(post) == len(external) == 240 and labels[-1] == time, "terminal_time"
    )
    changes = item["post_changes"]
    lunch = row["close_review"]["offsetting_lunch_differences"]
    totals = dict(
        shares=_sum(plain, "volume"),
        cents=_sum(plain, "amount", 100),
        plain_count=_sum(plain, "num_trades"),
        post_count=_sum(post, "num_trades"),
    )
    comparable = (
        row["comparable"] is True
        and row["exact_clock"] is True
        and row["possible_missing_panda_times"] == [time]
        and row["close_review"]["missing_times"] == [time]
        and (set(changes) == {239} or (lunch and set(changes) == {119, 120, 239}))
    )
    fields = compare_fields(
        external[-1],
        plain[-1],
        post[-1],
        item["frozen"],
        item["history"],
        totals,
        item["daily_count"],
        eligible=comparable,
    )
    other = [
        {
            k: d[k]
            for k in (
                "time",
                "price_fields",
                "activity_difference",
                "ifind_minus_panda_shares",
                "ifind_minus_panda_cents",
                "cumulative_gap_cents",
            )
        }
        for d in row["differences"]
        if d["time"] != time
    ]
    sources.require(len(other) == row["close_review"]["other_different_minutes"], "difference_count")
    minutes = [v["time"] for v in other]
    sources.require(minutes == sorted(set(minutes)) and set(minutes) <= set(labels[:-1]), "difference_clock")
    # Both sides of an offset stay visible, including native post counts and reported external amounts.
    activity = [dict(change=v, external=external[i], plain=plain[i]) for i, v in changes.items() if i != 239]
    return dict(
        day=item["day"],
        stock_code=item["stock_code"],
        security_id=item["security_id"],
        label=time,
        status="isolated",
        **EXCLUSIONS,
        plain_source=item["plain_source"],
        post_source=item["post_source"],
        ifind_reported=external[-1],
        plain_reported=plain[-1],
        post_native_activity=post[-1],
        frozen_daily=item["frozen"],
        ifind_daily=item["history"],
        ifind_daily_count=item["daily_count"],
        totals=totals,
        comparison=fields,
        opening=row["opening"],
        ifind_minutes_vs_daily=row["ifind_observed_day"],
        prior_close_status=row["close_review"]["evidence"],
        other_differences=other,
        offsetting_lunch_differences=lunch,
        other_post_changes=activity,
    )


def summarize(rows):
    comparisons = [r["comparison"] for r in rows]
    checks = Counter(k for f in comparisons for k, v in f["checks"].items() if v)
    gaps = [f["frozen_gap_minus_external_cents"] for f in comparisons]
    known = [g for g in gaps if g is not None]
    differences = [d for r in rows for d in r["other_differences"]]
    return dict(
        security_days=len(rows),
        by_day=dict(Counter(r["day"] for r in rows)),
        matched=dict(checks),
        unmatched_amount=sum(not f["checks"]["amount_exact"] for f in comparisons),
        gap_minus_reported_cents=dict(
            minimum=min(known, default=None),
            maximum=max(known, default=None),
            zero=known.count(0),
            negative=sum(g < 0 for g in known),
            positive=sum(g > 0 for g in known),
            unknown=len(gaps) - len(known),
        ),
        lunch_cases=sum(r["offsetting_lunch_differences"] for r in rows),
        opening_states=dict(Counter(r["opening"]["state"] for r in rows)),
        other_minutes=len(differences),
        other_price_minutes=sum(bool(x["price_fields"]) for x in differences),
        other_share_minutes=sum(bool(x["ifind_minus_panda_shares"]) for x in differences),
        other_amount_minutes=sum(bool(x["ifind_minus_panda_cents"]) for x in differences),
        ifind_intraday_daily_price_conflicts=sum(
            bool(r["ifind_minutes_vs_daily"]["price_differences"]) for r in rows
        ),
        ifind_intraday_daily_amount_conflicts=sum(
            bool(r["ifind_minutes_vs_daily"]["daily_minus_amount_cents"]) for r in rows
        ),
        isolated=len(rows),
        full_sessions_admitted=0,
        ordinary_bars_added=0,
    )


def audit(settings):
    data = sources.replay(settings, measure)
    summary = summarize(data["rows"])
    verified = data["verification"]["summary"]["new"]
    sources.require(
        summary["by_day"] == sources.SCOPE
        and summary["security_days"] == verified["close_quarantined"]
        and summary["lunch_cases"] == verified["offsetting_lunch_differences"]
        and summary["other_minutes"] + summary["security_days"] == verified["different_minutes"],
        "pilot_counts",
    )
    rules = {Path(p).name: sha256(p) for p in (__file__, sources.__file__, sources.minute_opening.__file__)}
    return dict(contract=CONTRACT, policy=POLICY, rules=rules, summary=summary, **EXCLUSIONS, **data)


def run(settings, *, write=False):
    if type(write) is not bool:
        raise ValueError("close_witness_write_flag")
    report = audit(settings)
    result = dict(
        contract=CONTRACT,
        report_id=fingerprint(report),
        summary=report["summary"],
        source_receipt=sources.RECEIPT,
        written=False,
        **EXCLUSIONS,
    )
    if write:
        root = settings.reports / KIND / "close_witness_v1" / "releases"
        with exclusive_file_lock(settings.state / (CONTRACT + ".lock")):
            ref = write_object(settings, root, report)
            if PublicationReader(settings).json(ref) != report:
                raise ValueError("close_witness_readback")
        result.update(written=True, release=ref)
    return result
