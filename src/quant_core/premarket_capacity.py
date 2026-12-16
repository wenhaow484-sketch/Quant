"""Q-049. Fixed historical opening conditions for one lot, never signals, fills or returns."""

import hashlib
import json
import re
from collections import Counter
from decimal import Decimal
from pathlib import Path

from . import premarket_capacity_sources as source
from . import premarket_observations as obs
from . import premarket_ranks as rank
from .infra.hashing import sha256
from .infra.locking import exclusive_file_lock
from .infra.publication import PublicationReader, write_object
from .premarket_execution_types import cents

KIND = "premarket_capacity_v1"
BLOCKERS = [
    "development_only",
    "study_not_admitted",
    "no_preopen_status_or_limits",
    "no_verified_actions",
    "no_dated_fees",
    "no_fill_or_account_evidence",
    "no_untouched_sample",
]


def _protocol():
    design = rank.policy()["design"]
    scenarios = {}
    for name, prefix in (("base", ""), ("stress", "stress_")):
        scenarios[name] = dict(
            participation_bp=int(Decimal(str(design[prefix + "capacity_share"])) * 10000),
            slippage_bp=design[prefix + "slippage_bp_per_side"],
        )
    source.require(
        design["primary_ranks"] == [1, 2, 3]
        and design["fallback_ranks"] == [4, 5, 6]
        and design["round_lot"] == obs.LOT == 100
        and obs.PREMIUM_BPS == 100,
        "design",
    )
    return dict(
        through=source.THROUGH,
        pending=source.PENDING,
        shares=design["round_lot"],
        scenarios=scenarios,
        limit=design["buy_limit"],
        crossing="opening_strictly_below_limit",
        slippage="one_lot_rounded_half_up_to_cent",
        amount="reported_and_derived_separate",
        outcome="retrospective_base_auction_only",
        groups=["primary", "reserve"],
        substitutions=0,
        methods=list(rank.METHODS),
        ranking_replay="every_row_every_column",
    )


def scenario(evidence, shares, participation_bp, slippage_bp):
    """A missing or ambiguous band never turns the prior-close line into an executable limit."""
    checks = evidence["checks"]
    receipt_ok = evidence["by_panel_seal"] and checks["verified_volume"]
    volume = int(evidence["volume_shares"]) if receipt_ok else None
    capacity = volume * participation_bp // (10000 * shares) if volume is not None else None
    price = obs._price(evidence["auction_price"]) if receipt_ok and checks["auction_open_agrees"] else None
    line = obs._price(evidence["comparison_line"])
    low, high = obs._price(evidence["lower"]), obs._price(evidence["upper"])
    band = checks["explicit_limits"] and low is not None and high is not None
    limit = min(high, line) if band else None
    slip = cents(price * shares * slippage_bp / 10000) if price is not None else None

    def within(px):
        return bool(price and px and (px - price) * shares >= slip)

    conditions = dict(
        evidence_by_freeze=evidence["by_panel_seal"],
        active_non_st=checks["active_non_st"],
        explicit_limits=band,
        reference_matches=checks["reference_matches"],
        identity=checks["auction_identity"],
        verified_volume=receipt_ok,
        price_amount_agree=price is not None,
        valid_band_price=bool(price and band and low <= price < high and low <= limit),
        strict_cross=bool(price and limit and price < limit),
        slippage_within_limit=within(limit),
        one_lot_capacity=capacity is not None and capacity >= 1,
    )
    failed = [key for key, ok in conditions.items() if not ok]
    return dict(
        capacity_lots=capacity,
        comparison_limit=obs._price_text(limit),
        slippage_cny=obs._price_text(slip),
        prior_line_only_cross=bool(price and price < line),
        prior_line_only_with_slippage=within(line),
        checks=conditions,
        missing_or_failed=failed,
        quote_conditions_only=not failed,
        with_reported_amount=not failed and evidence["independent_amount"],
        admitted=False,
    )


def _evaluate(row, protocol):
    for slot in row["top"]:
        slot["blockers"] = [*BLOCKERS, *("late_or_missing_" + k for k, v in slot["timing"].items() if not v)]
        if row["phase"] == "pending":
            source.require("evidence" not in slot, "future_quote")
            slot["blockers"].append("opening_pending_at_freeze")
            slot["scenarios"] = None
            continue
        evidence = slot["evidence"]
        slot["scenarios"] = {
            name: scenario(evidence, protocol["shares"], **terms)
            for name, terms in protocol["scenarios"].items()
        }


def _group(rows, protocol, method=None, group=None):
    slots = [
        s
        for day in rows
        for s in day["top"]
        if method is None or (s["method"] == method and s["group"] == group)
    ]
    elapsed = [s for s in slots if s["scenarios"] is not None]
    evidence = [s["evidence"] for s in elapsed]
    result = {}
    for name in protocol["scenarios"]:
        values = [s["scenarios"][name] for s in elapsed]
        result[name] = dict(
            capacity=sum(v["checks"]["one_lot_capacity"] for v in values),
            prior_line_only_cross=sum(v["prior_line_only_cross"] for v in values),
            prior_line_only_with_slippage=sum(v["prior_line_only_with_slippage"] for v in values),
            quote_conditions_only=sum(v["quote_conditions_only"] for v in values),
            with_reported_amount=sum(v["with_reported_amount"] for v in values),
            failures=dict(Counter(k for v in values for k in v["missing_or_failed"])),
        )
    return dict(
        slots=len(slots),
        elapsed=len(elapsed),
        pending=len(slots) - len(elapsed),
        timely_elapsed=sum(s["timely"] for s in elapsed),
        prior_window_receipts_elapsed=sum(s["timing"]["window_receipts"] for s in elapsed),
        prior_window_and_audit_elapsed=sum(
            all(s["timing"][k] for k in ("window_receipts", "window_release", "window_audit"))
            for s in elapsed
        ),
        reported_amount=sum(e["independent_amount"] and e["by_panel_seal"] for e in evidence),
        derived_amount=sum(
            e["amount_basis"] == "shares_times_unadjusted_open"
            and e["checks"]["auction_open_agrees"]
            and e["by_panel_seal"]
            for e in evidence
        ),
        auction_statuses=dict(Counter(e["auction_status"] or "missing" for e in evidence)),
        verified_volume=sum(e["checks"]["verified_volume"] and e["by_panel_seal"] for e in evidence),
        explicit_limits=sum(e["checks"]["explicit_limits"] for e in evidence),
        active_non_st=sum(e["checks"]["active_non_st"] for e in evidence),
        same_session_receipt=sum(e["same_session_receipt"] for e in evidence),
        timely_status_timestamps=sum(e["timely_status_timestamps"] for e in evidence),
        verified_preopen=0,
        admitted=0,
        **result,
    )


def _summary(rows, protocol):
    return dict(
        dates=len(rows),
        elapsed=sum(r["phase"] == "elapsed" for r in rows),
        pending=[r["target"] for r in rows if r["phase"] == "pending"],
        rows=sum(r["rows"] for r in rows),
        historical_candidates=sum(r["historical_candidates"] for r in rows),
        prior_receipts_timely=sum(r["prior_receipts_timely"] for r in rows),
        prior_window_and_audit=[
            r["target"]
            for r in rows
            if r["prior_receipts_timely"] and all(r["timing"][k] for k in ("window_release", "window_audit"))
        ],
        late_panels=[r["target"] for r in rows if not r["timing"]["panel_seal"]],
        slots=sum(len(r["top"]) for r in rows),
        all_slots=_group(rows, protocol),
        groups={
            method: {group: _group(rows, protocol, method, group) for group in protocol["groups"]}
            for method in protocol["methods"]
        },
        orders=0,
        admitted=False,
        usable_signals=0,
        blockers=BLOCKERS,
        **source.study.FLAGS,
    )


def _programs():
    modules = (source, obs, obs.archive, source.opening_auction, source.data_api)
    root = Path(__file__).resolve().parents[2]
    paths = [Path(__file__), root / "scripts" / "premarket_capacity.py"]
    for module in modules:
        if not module.__file__:
            raise ValueError("capacity_missing_program")
        paths.append(Path(module.__file__))
    return {p.resolve().relative_to(root).as_posix(): sha256(p) for p in paths}


def audit(settings):
    programs, protocol = _programs(), _protocol()
    inputs = obs.archive.OriginalInputs(settings)
    rows, lineage, close, audit_doc = source.frozen(inputs)
    source.attach(inputs, rows, close, audit_doc, lineage["finished_at"])
    for row in rows:
        _evaluate(row, protocol)
    inputs.reader.confirm_unchanged()
    source.require(programs == _programs(), "implementation_changed")
    return dict(
        kind=KIND,
        programs=programs,
        protocol=protocol,
        lineage=lineage,
        auction_set=source.AUCTIONS,
        days=rows,
        summary=_summary(rows, protocol),
    )


def _brief(report):
    # Use the exact write_object encoding so read-only plans can be compared with published bytes.
    body = json.dumps(report, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return dict(
        kind=KIND,
        receipt_sha256=hashlib.sha256(body.encode("utf8")).hexdigest(),
        summary=report["summary"],
        written=False,
    )


def plan(settings):
    return _brief(audit(settings))


def run(settings, *, write=False):
    source.require(write is True, "explicit_write_required")
    with exclusive_file_lock(settings.state / (KIND + ".lock")):
        report = audit(settings)
        brief = _brief(report)
        ref = write_object(settings, settings.reports / KIND / "releases", report)
        source.require(
            ref["sha256"] == brief["receipt_sha256"] and PublicationReader(settings).json(ref) == report,
            "readback",
        )
    return brief | dict(written=True, release=ref)


def verify(settings, receipt_sha256):
    source.require(
        isinstance(receipt_sha256, str) and re.fullmatch("[0-9a-f]{64}", receipt_sha256),
        "external_receipt_sha256",
    )
    ref = dict(path=f"reports/{KIND}/releases/{receipt_sha256}.json", sha256=receipt_sha256)
    reader = PublicationReader(settings)
    report = reader.json(ref)
    replay = _brief(audit(settings))
    source.require(replay["receipt_sha256"] == receipt_sha256 and report["kind"] == KIND, "replay_mismatch")
    reader.confirm_unchanged()
    return replay | dict(verified=True, release=ref)
