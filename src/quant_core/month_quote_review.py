"""Replay the published delisting conflict review against its original monthly inputs."""

import json

import duckdb
import pandas as pd

from .bulk_month import read_reference, task_quality
from .config import PROJECT_ROOT
from .cross_storage import read_core_reference
from .month_lifecycle import quarantined_delisting_keys, validate_addendum
from .published_experiments import PublicationReader


def raw_frame(reader, ref, method):
    meta = reader.json(ref)
    if meta["method"] != method:
        raise ValueError("unexpected_conflict_source_method")
    record = dict(
        batch_id=meta["batch_id"],
        request_key=meta["request_key"],
        manifest_path=ref["path"],
        manifest_sha256=ref["sha256"],
    )
    return read_reference(reader.settings, {"record": record})[0], meta


def dated(frame):
    return frame.assign(date=pd.to_datetime(frame.date.astype(str), format="mixed").dt.strftime("%Y-%m-%d"))


def manifest_ref(source):
    return dict(path=source["record"]["manifest_path"], sha256=source["record"]["manifest_sha256"])


def rebuild_rows(prices, statuses, listings, pool, facts):
    joined = dated(prices).merge(dated(statuses), on=["symbol", "date"], how="left", validate="one_to_one")
    flags = joined.trade_status.astype(str)
    different = (flags.eq("1") & joined.is_suspended.eq(False)) | (
        flags.eq("0") & joined.is_suspended.eq(True)
    )
    conflicts = joined.loc[different].sort_values(["date", "symbol"])
    if conflicts.empty or not quarantined_delisting_keys(conflicts, pool, facts).all():
        raise ValueError("conflicts_outside_verified_delisting_quarantine")
    listing = dated(listings)
    dates = set(listing.date)
    traded = set(zip(listing.symbol, listing.date))
    rows = []
    for r in conflicts.itertuples():
        if r.date not in dates or (r.symbol, r.date) in traded:
            raise ValueError("delisted_conflict_not_confirmed_by_daily_list")
        rows.append(
            dict(
                stock_code=r.symbol,
                trade_date=r.date,
                trade_status=str(r.trade_status),
                is_suspended=bool(r.is_suspended),
                volume=float(r.volume),
                amount=float(r.amount),
                close=float(r.close),
                in_frozen_pool=False,
                on_trade_list=False,
                decision="quarantine_post_delisting_placeholder",
            )
        )
    return rows


def verify_release(settings, release, history_plan):
    reader = PublicationReader(settings)
    review = reader.json(release["review"])
    plan = reader.json(review["price_plan"])
    addendum = validate_addendum(settings, plan, release["addendum"])
    notice = review["exchange_notice"]
    if (
        review["kind"] != "early_quote_conflict_review_v1"
        or review["history_plan"] != history_plan["fingerprint"]
        or review["period"] != plan["period"]
        or review["period"] != release["period"]
        or addendum["conflict_review"] != release["review"]
        or addendum["exchange_original"] != notice["archived"]
    ):
        raise ValueError("conflict_release_version_mismatch")
    facts = addendum["facts_used"]
    if len(facts) != 1:
        raise ValueError("expected_one_reviewed_exchange_notice")
    fact = facts[0]
    if (
        fact["kind"] != "delisted"
        or fact["source_verified"] is not True
        or fact["source_url"] != notice["url"]
        or fact["date"] != notice["delisting_date"]
    ):
        raise ValueError("exchange_notice_fact_mismatch")
    # 原交易所公告分别列明证券代码、退市整理期届满日和摘牌日。
    document = reader.file(notice["archived"]).read_text(encoding="utf-8")
    code = fact["stock_code"].split(".")[0]
    last, effective = (pd.Timestamp(notice[k]) for k in ("last_trading_day", "delisting_date"))
    phrases = [
        notice["title"],
        code,
        f"{last.year}年{last.month}月{last.day}日届满",
        f"{effective.year}年{effective.month}月{effective.day}日对其予以摘牌",
    ]
    if any(phrase not in document for phrase in phrases):
        raise ValueError("exchange_announcement_text_mismatch")
    pool_ref = dict(path=plan["source"]["pool_path"], sha256=plan["source"]["pool_sha256"])
    if review["frozen_pool"] != pool_ref:
        raise ValueError("conflict_pool_version_mismatch")
    with duckdb.connect() as con:
        pool = con.execute(
            "SELECT * FROM read_parquet(?, hive_partitioning=false)", [str(reader.file(pool_ref))]
        ).fetchdf()
    prices, meta = raw_frame(reader, review["raw_price"], "get_stock_daily")
    failure = review["original_failure"]
    task = next(t for t in plan["tasks"] if t["task_id"] == failure["task_id"])
    if (
        meta["batch_id"] != failure["raw_batch"]
        or meta["provider"]["bulk_task_id"] != task["task_id"]
        or meta["params"] != task["params"]
        or not task_quality(task, pool, prices)["pass"]
    ):
        raise ValueError("failed_raw_identity_or_quality_mismatch")
    state = next(ref for ref in plan["reuse"] if ref["method"] == "get_suspended_list")
    if manifest_ref(state) != review["raw_suspension"]:
        raise ValueError("conflict_suspension_version_mismatch")
    statuses, _ = raw_frame(reader, review["raw_suspension"], "get_suspended_list")
    target_dates = {r["trade_date"].replace("-", "") for r in review["rows"]}
    source = plan["source"].get("original_source", plan["source"])
    lists = [
        x
        for x in source["discovery_references"]
        if x["method"] == "get_trade_list"
        and x["params"]["exchange"] == fact["stock_code"].split(".")[1]
        and target_dates.intersection(x["params"]["date"])
    ]
    if not lists or list(map(manifest_ref, lists)) != review["raw_trade_lists"]:
        raise ValueError("conflict_trading_list_sources_mismatch")
    listings = pd.concat([read_reference(settings, ref)[0] for ref in lists], ignore_index=True)
    rows = rebuild_rows(prices, statuses, listings, pool, facts)
    expected_error = [{"check": "quote_suspension_conflict", "count": len(rows), "severity": "ERROR"}]
    if (
        rows != review["rows"]
        or failure["state"] != "FAILED"
        or failure["quality"]["pass"]
        or failure["quality"]["rows"] != len(prices)
        or failure["quality"]["findings"] != expected_error
    ):
        raise ValueError("conflict_replay_does_not_match_original")
    progress = reader.json(release["progress"])
    item = progress["months"][review["period"]]
    if progress["plan_fingerprint"] != review["history_plan"] or item["price_plan"] != review["price_plan"]:
        raise ValueError("conflict_core_selection_mismatch")
    tables, quality = read_core_reference(settings, item["core_reference"])
    if quality["lifecycle_addendum"] != release["addendum"]:
        raise ValueError("core_missing_conflict_addendum")
    profile = next(t for t in quality["task_profiles"] if t["task_id"] == task["task_id"])
    expected_warning = [
        {"check": "official_post_delisting_placeholder_quarantined", "count": len(rows), "severity": "WARN"}
    ]
    if (
        profile["status"] != "COMPLETED"
        or profile["attempts"] != failure["attempts"]
        or profile["raw_batch_id"] != meta["batch_id"]
        or profile["quality"]["findings"] != expected_warning
        or profile["quality"]["lifecycle_evidence"] != release["addendum"]
    ):
        raise ValueError("published_task_did_not_reuse_original_raw")

    def retained_dates(table):
        return sorted(
            table.loc[table.stock_code.eq(fact["stock_code"]), "trade_date"].dt.strftime("%Y-%m-%d")
        )

    retained = retained_dates(pool)
    if retained != review["retained_pool_dates"] or any(
        retained_dates(t) != retained for t in tables.values()
    ):
        raise ValueError("reviewed_identity_days_changed_in_core")
    return dict(
        period=review["period"],
        rows=rows,
        retained_pool_dates=retained,
        original_batch=meta["batch_id"],
        raw_rows=len(prices),
        publication=item["core_reference"]["publication_id"],
    )


def verify_registered_review(settings):
    cfg = PROJECT_ROOT / "config"
    release = json.loads((cfg / "early_201907_review_v1.json").read_bytes())
    history = json.loads((cfg / "early_history_release_v1.json").read_bytes())
    return verify_release(settings, release, PublicationReader(settings).json(history["plan"]))
