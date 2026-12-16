"""Fixed-cohort, after-the-fact quote evidence. No order creation, fills, or return estimates."""

from collections import Counter
from datetime import datetime, timedelta
from decimal import ROUND_FLOOR, Decimal, InvalidOperation
from pathlib import Path

import pandas as pd

from . import closing_update, data_api, opening_auction, premarket_clock
from . import premarket_observations_archive as archive
from .infra.hashing import fingerprint, sha256
from .infra.locking import exclusive_file_lock
from .infra.publication import PublicationReader, write_object
from .request_control import BILLING_TIMEZONE

KIND = "premarket_observations_v1"
PREMIUM_BPS, IMPACT_BPS, PARTICIPATION_BPS, LOT = 100, 10, 100, 100
PROTOCOL = dict(
    primary=[1, 5],
    reserve=[6, 10],
    replacement=False,
    cutoff="09:15:00+08:00",
    quote_only=True,
    reference="previous_unadjusted_close",
    premium_bps=PREMIUM_BPS,
    tick_rounding="floor_cent",
    strict_cross=True,
    impact_bps=IMPACT_BPS,
    participation_bps=PARTICIPATION_BPS,
    shares=LOT,
    derived_amount_is_independent=False,
    auction_source="published_base_only",
)
BLOCKERS = [
    "no_verified_preopen_security_state",
    "no_verified_preopen_price_limits",
    "corporate_actions_unverified",
    "fees_unverified",
    "fills_unverified",
]
CENT = Decimal("0.01")


def _number(value):
    try:
        n = Decimal(str(value))
    except InvalidOperation:
        return None
    return n if n.is_finite() and 0 < n < 10**22 else None


def _price(value):
    n = _number(value)
    return n if n and n.quantize(CENT) == n else None


def _stamp(value):
    return premarket_clock.local(value).isoformat() if value is not None else None


def _price_text(v):
    return str(v) if v is not None else None


def evidence(candidate, day, bar, auction, verified_receipt):
    """Only evaluates an existing slot. The previous close fixes the line before opening."""
    prior = _price(candidate["previous_close"])
    if prior is None:
        raise ValueError("observation_invalid_previous_close")
    line = (prior * (1 + Decimal(PREMIUM_BPS) / 10000)).quantize(CENT, rounding=ROUND_FLOOR)
    opening, low, high, reference = (
        _price(bar.get(k)) for k in ("open", "limit_down", "limit_up", "pre_close")
    )
    limits = bool(low and high and high > low and reference and low < reference < high)
    status = bool(
        bar.get("trade_status_native") == "0"
        and bar.get("is_st") is False
        and bar.get("is_suspended") is False
        and bar.get("identity_warning") is False
        and bar.get("in_trade_list") is True
        and bar.get("units_verified") is True
    )
    times = {k: _stamp(bar.get(k)) for k in archive.TIMES}
    cutoff = premarket_clock.cutoff(day)
    status = status and all(times[k] for k in archive.STATUS_TIMES)
    limits = limits and times["plain_received_at"] is not None
    time_ok = all(
        times[k]
        and premarket_clock.local(times[k]).date() == cutoff.date()
        and premarket_clock.local(times[k]) < cutoff
        for k in archive.STATUS_TIMES
    )
    px = _price(auction.get("auction_price"))
    shares = _number(auction.get("auction_volume_shares"))
    amt = _number(auction.get("auction_amount_cny"))
    receipt_time = _stamp(auction.get("received_at"))
    raw_ok = bool(
        verified_receipt
        and auction.get("source") == "iFinD"
        and receipt_time
        and premarket_clock.local(receipt_time) >= cutoff + timedelta(minutes=10)
    )
    traded = auction.get("status") == "traded"
    identity = auction.get("security_id") == candidate["security_id"]
    quantity = bool(raw_ok and traded and identity and shares and shares == shares.to_integral_value())
    basis = auction.get("amount_basis")
    independent = (
        basis == "provider_reported" and auction.get("price_basis") == "daily_open_checked_with_ifind"
    )
    derived = (
        basis == "shares_times_unadjusted_open"
        and auction.get("price_basis") == "auction_shares_times_unadjusted_open"
    )
    px_ok = bool(
        quantity
        and px
        and px == opening
        and amt
        and ((independent and abs(px * shares - amt) < 1) or (derived and px * shares == amt))
    )
    checks = dict(
        active_non_st=status,
        explicit_limits=limits,
        reference_matches=reference == prior,
        auction_identity=identity,
        verified_volume=quantity,
        auction_open_agrees=px_ok,
        within_exchange_limits=bool(limits and opening and low <= opening < high and low <= line <= high),
        strict_cross=bool(px_ok and opening < line),
        impact_within_line=bool(px_ok and opening * (10000 + IMPACT_BPS) <= line * 10000),
        one_lot_capacity=bool(quantity and shares * PARTICIPATION_BPS >= 10000 * LOT),
    )
    failures = [k for k, v in checks.items() if not v]
    return dict(
        comparison_line=str(line),
        opening=_price_text(opening),
        reference=_price_text(reference),
        lower=_price_text(low),
        upper=_price_text(high),
        status_times=times,
        timely_status_timestamps=time_ok,
        preopen_verified=False,
        security_state={
            k: bar.get(k)
            for k in (
                "is_st",
                "is_suspended",
                "trade_status_native",
                "identity_warning",
                "in_trade_list",
                "units_verified",
            )
        },
        auction_status=auction.get("status"),
        auction_price=_price_text(px),
        volume_shares=auction.get("auction_volume_shares"),
        amount_cny=_price_text(auction.get("auction_amount_cny")),
        amount_basis=basis,
        price_basis=auction.get("price_basis"),
        source_channel=auction.get("source_channel"),
        received_at=receipt_time,
        receipt=auction.get("raw_sha256"),
        checked_receipt=raw_ok,
        independent_amount=bool(independent and px_ok),
        checks=checks,
        missing_or_failed=failures,
        quote_conditions_only=not failures,
        admitted=False,
    )


def _record(rows, code):
    if code not in rows.index:
        return {}
    return {k: (None if pd.isna(v) else v) for k, v in rows.loc[code].to_dict().items()}


def _compare(inputs, day, original, current):
    if original == current:
        return False
    a = inputs.quotes(day, original)
    b = inputs.quotes(day, current)
    if not a[archive.FIELDS].equals(b[archive.FIELDS]):
        raise ValueError("observation_material_revision_" + day)
    return True


def _read_day(inputs, obs, close, entry):
    target = obs["target"]
    daily = close["days"].get(target)
    reader = inputs.reader
    bars = auctions = pd.DataFrame()
    raw = {}
    sources = dict(day=daily["data"] if daily else None, auction=entry["ref"] if entry else None)
    if daily:
        source = reader.json(daily["source"])
        bars = inputs.quotes(target, daily["data"]).set_index("stock_code")
        if (
            source["trade_date"] != target
            or source["calendar"] != obs["calendar"]
            or len(bars) != daily["summary"]["securities"]
        ):
            raise ValueError("observation_day_source")
        sources["daily_source"] = daily["source"]
    if entry:
        manifest = reader.json(entry["ref"])
        base = manifest["daily_source"]
        if (
            manifest["kind"] != opening_auction.KIND
            or manifest["trade_date"] != target
            or manifest["version"] != entry["version"]
            or manifest["expected"] != entry["expected"]
            or base["kind"] != "closing"
            or base["calendar"] != obs["calendar"]
            or reader.json(base["source"])["trade_date"] != target
        ):
            raise ValueError("observation_auction_source")
        reader.file(base["identity"])
        if daily:
            sources["auction_day_revised"] = _compare(inputs, target, base["daily"], daily["data"])
        auctions = data_api.read_pinned_parquet(reader.file(manifest["data"]))
        if (
            not auctions.version.eq(entry["version"]).fillna(False).all()
            or len(auctions) != entry["expected"]
        ):
            raise ValueError("observation_auction_version")
        auctions = archive._one_day(auctions, target).set_index("stock_code")
        raw = {r["sha256"]: r for r in manifest["raw"]}
        sources.update(auction_data=manifest["data"], auction_original_day=base["daily"])
    obs["sources"] = sources
    for slot in obs["top"]:
        code = slot["stock_code"]
        auction = _record(auctions, code)
        receipt = raw.get(auction.get("raw_sha256"))
        if receipt:
            reader.file(receipt)
        slot["evidence"] = evidence(slot, target, _record(bars, code), auction, bool(receipt))


def phase(obs, now):
    if not obs["timely"]:
        return "late"
    if premarket_clock.local(now) < premarket_clock.cutoff(obs["target"]) + timedelta(minutes=10):
        return "pending"
    return "elapsed"


def _counts(rows, group):
    slots = [s for day in rows if day["phase"] == "elapsed" for s in day["top"] if s["group"] == group]
    records = [s["evidence"] for s in slots]
    return dict(
        slots=len(slots),
        conditions=sum(v["quote_conditions_only"] for v in records),
        reported_amount=sum(v["independent_amount"] for v in records),
        derived_amount=sum(v["amount_basis"] == "shares_times_unadjusted_open" for v in records),
        conditions_with_reported_amount=sum(
            v["quote_conditions_only"] and v["independent_amount"] for v in records
        ),
        timely_status_timestamps=sum(v["timely_status_timestamps"] for v in records),
        verified_preopen=0,
        admitted=0,
        observed=dict(Counter(k for v in records for k, ok in v["checks"].items() if ok)),
        failures=dict(Counter(k for v in records for k in v["missing_or_failed"])),
    )


def audit(settings):
    """Read-only. A pending opening is retained without touching its target quotes."""
    now = datetime.now(BILLING_TIMEZONE)
    inputs = archive.OriginalInputs(settings)
    rows = inputs.cohort(now)
    for row in rows:
        row["phase"] = phase(row, now)
        for slot in row["top"]:
            slot["group"] = "primary" if slot["rank"] <= 5 else "reserve"
    close = closing_update.latest(settings)
    if not close:
        raise ValueError("observation_missing_closing_release")
    inputs.reader.json(close["release"])
    elapsed = [row["target"] for row in rows if row["phase"] == "elapsed"]

    def releases():
        if not elapsed:
            return {}
        entries = opening_auction.releases(settings, min(elapsed), max(elapsed))
        return {d: entries.get(d) for d in elapsed}

    entries = releases()
    for row in rows:
        day = row["day"]
        latest = close["days"][day]
        row["daily_version_changed"] = _compare(inputs, day, row["original_quotes"], latest["data"])
        row["comparison_quotes"] = latest["data"]
        if row["phase"] == "elapsed":
            _read_day(inputs, row, close, entries[row["target"]])
    inputs.reader.confirm_unchanged()
    if entries != releases() or closing_update.latest(settings)["release"] != close["release"]:
        raise ValueError("observation_inputs_changed")
    summary = dict(
        signals=len(rows),
        rows=sum(r["rows"] for r in rows),
        ranked=sum(r["ranked"] for r in rows),
        timely=sum(r["timely"] for r in rows),
        phases=dict(Counter(r["phase"] for r in rows)),
        prior_revisions=sum(r["daily_version_changed"] for r in rows),
        auction_revisions=sum(r.get("sources", {}).get("auction_day_revised", False) for r in rows),
        groups={g: _counts(rows, g) for g in ("primary", "reserve")},
        admitted=False,
        reasons=list(BLOCKERS),
    )
    code = {
        p.name: sha256(p)
        for p in (
            Path(__file__),
            Path(archive.__file__),
            Path(archive.selection.__file__),
            Path(premarket_clock.__file__),
            Path(closing_update.__file__),
        )
    }
    return dict(
        kind=KIND,
        checked_on=now.date().isoformat(),
        archive=archive.ARCHIVE,
        daily=close["release"],
        protocol=dict(PROTOCOL),
        code=code,
        compared_fields=archive.FIELDS,
        days=rows,
        summary=summary,
    )


def run(settings, *, write=False):
    if type(write) is not bool:
        raise ValueError("observation_write_flag")
    report = audit(settings)
    result = dict(kind=KIND, summary=report["summary"], report_id=fingerprint(report), written=False)
    if write:
        with exclusive_file_lock(settings.state / (KIND + ".lock")):
            ref = write_object(settings, settings.reports / KIND / "releases", report)
            if PublicationReader(settings).json(ref) != report:
                raise ValueError("observation_readback")
        result.update(written=True, release=ref)
    return result
