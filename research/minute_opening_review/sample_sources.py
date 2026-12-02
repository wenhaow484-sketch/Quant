"""Freeze a stratified stock-day sample before querying the two vendors."""

import argparse
from collections import defaultdict
import json
from pathlib import Path
import time

import duckdb
import requests

from ifind_data import URL, access, queries, scope
from quant_core.bulk_month import fingerprint
from quant_core.config import load_settings
from quant_core.lake import json_new, utc_now
from quant_core.locking import exclusive_file_lock
from quant_core.market_factor_store import write_object
from quant_core.minute_source import KIND
from quant_core.published_experiments import PublicationReader


SEED = "ordinary-minute-20261129-fixed-sample-v1"
PER_EXCHANGE = 2
ENDPOINTS = ("high_frequency", "basic_data_service")


def folder(settings):
    return settings.reports / KIND / "ifind_random_sample" / "v1"


def sample_plan(settings):
    root = folder(settings)
    reader = PublicationReader(settings)
    if (root / "plan.json").exists():
        ref = json.loads((root / "plan.json").read_bytes())
        return ref, reader.json(ref)
    audit_ref, previous_groups = scope(settings)
    frozen = reader.json(audit_ref)
    excluded = {g["day"]: [r["stock_code"] for r in rows] for g, rows in previous_groups}
    prior_path = settings.reports / KIND / "opening_review" / "ifind" / "current.json"
    prior_comparison = reader.json(json.loads(prior_path.read_bytes()))["comparison"]
    strata, manifests = [], {}
    with duckdb.connect() as db:
        for day_record in sorted(frozen["days"], key=lambda g: g["day"]):
            day = day_record["day"]
            ref = day_record["parent"]
            m = reader.json(ref)
            if m["trade_date"] != day:
                raise ValueError("wrong_panda_date_in_sampling_frame")
            manifests[day] = ref
            coverage = str(reader.file(m["files"]["coverage"]))
            result = db.execute(
                """
                with pool as (select trade_date,stock_code,right(stock_code,2) as exchange
                     from read_parquet(?) where adjustment='plain' and not is_suspended and not identity_warning
                     and n=240 and n_times=240 and session_ok and sum_vol>0
                     and not stock_code=any(?::varchar[])),
                draws as (select *, count(*) over(partition by exchange) as population,
                     row_number() over(partition by exchange order by
                         sha256(concat(?, '/', cast(trade_date as varchar), '/', stock_code)), stock_code) as draw
                     from pool)
                select exchange,population,stock_code from draws where draw<=? order by exchange,draw
            """,
                [coverage, excluded.get(day, []), SEED, PER_EXCHANGE],
            ).fetchall()
            by_exchange = defaultdict(list)
            for exchange, n, code in result:
                by_exchange[exchange].append((n, code))
            if set(by_exchange) != {"SH", "SZ"}:
                raise ValueError("unexpected_exchanges_in_sampling_frame")
            for exchange, members in by_exchange.items():
                codes = [code for _, code in members]
                if len(set(codes)) != PER_EXCHANGE or set(codes) & set(excluded.get(day, [])):
                    raise ValueError("incorrect_sample_membership")
                strata.append(dict(day=day, exchange=exchange, population=members[0][0], codes=codes))
    plan = dict(
        seed=SEED,
        per_exchange=PER_EXCHANGE,
        source_audit=audit_ref,
        prior_comparison=prior_comparison,
        manifests=manifests,
        strata=strata,
        previous_stock_days=sum(map(len, excluded.values())),
        indicators=["open", "high", "low", "close", "volume", "amount"],
        design="two stock-days per date and exchange; original non-suspended complete sessions with volume; previous 133 excluded",
        price_tolerance_cny=1e-6,
        material_minute_amount_cny=1,
    )
    ref = write_object(settings, root / "plans", plan)
    json_new(root / "plan.json", ref)
    return ref, plan


def batches(plan):
    days = defaultdict(list)
    for g in plan["strata"]:
        days[g["day"]].extend(g["codes"])
    return {day: sorted(codes) for day, codes in days.items()}


def receipt_path(settings, day, fn, body):
    return settings.raw / "ifind" / "minute_random_sample" / day / fn / (fingerprint(body) + ".json")


def read_receipt(reader, path, fn, body):
    ref = json.loads(path.read_bytes())
    record = reader.json(ref)
    if record["endpoint"] != fn or record["query"] != body or record["result"].get("errorcode") != 0:
        raise ValueError("invalid_frozen_ifind_sample_receipt")
    return ref, record["result"]


def fetch(http, token, endpoint, body):
    for attempt in range(2):
        try:
            response = http.post(
                URL + "/" + endpoint,
                json=body,
                headers={"access_token": token},
                timeout=(10, 45),
                allow_redirects=False,
            )
        except (requests.Timeout, requests.ConnectionError):
            if not attempt:
                time.sleep(1)
                continue
            raise RuntimeError("ifind_sample_network_failure") from None
        if response.status_code != 200:
            raise RuntimeError(f"ifind_sample_http_failure_{response.status_code}")
        result = response.json()
        if result.get("errorcode") != 0:
            raise RuntimeError(f"ifind_sample_api_failure_{result.get('errorcode')}")
        return result


def opening_query(day, codes):
    return queries(day, codes)["high_frequency"] | {
        "starttime": day + " 09:25:00",
        "endtime": day + " 09:31:00",
    }


def collect(settings, plan, skill, *, opening=False, pilot=False, previous=False):
    reader = PublicationReader(settings)
    by_day = batches(plan)
    if previous:
        if not opening:
            raise ValueError("the_previous_cohort_already_has_full_session_receipts")
        by_day = {
            g["day"]: sorted(r["stock_code"] for r in g["records"])
            for g in reader.json(plan["prior_comparison"])["days"]
        }
    if pilot:
        dates = list(by_day)
        by_day = {d: by_day[d] for d in (dates[0], dates[len(dates) // 2], dates[-1])}
    pending = []
    for day, codes in by_day.items():
        selected = {"high_frequency": opening_query(day, codes)} if opening else queries(day, codes)
        for fn, body in selected.items():
            if fn not in ENDPOINTS:
                continue
            path = receipt_path(settings, day, fn, body)
            if path.exists():
                read_receipt(reader, path, fn, body)
            else:
                pending.append((day, fn, body, path, len(codes)))
    if not pending:
        print("all sample receipts cached", flush=True)
        return
    token, policy, quota = access(skill)
    limits = {r["data_type"]: r for r in policy["data_volume_limit"]["rules"]}
    per_request = {
        k: r["max_per_request"] for r in policy["request_data_limit"]["rules"] for k in r["data_types"]
    }
    slots = 7 if opening else 240
    quotes_needed = sum(n * 6 * slots for _, fn, _, _, n in pending if fn == "high_frequency")
    counts_needed = sum(n for _, fn, _, _, n in pending if fn == "basic_data_service")
    # Provider returns a shared quote-usage figure. All of it is a conservative upper bound on HF usage.
    quote = quota["tables"]["QuotesDataStat"]
    if quotes_needed > min(quote["limit"], limits["highFrequency"]["max"]) - quote["usage"]:
        raise ValueError("insufficient_ifind_minute_quota_for_frozen_sample")
    basic = quota["tables"].get("BasicDataStat")
    if basic and counts_needed > min(basic["limit"], limits["basicData"]["max"]) - basic["usage"]:
        raise ValueError("insufficient_ifind_daily_count_quota")
    delay = max(
        0.2, 1 / policy["qps_limit"]["default_per_function"], 1 / policy["qps_limit"]["account_total"]
    )
    with requests.Session() as http:
        for i, (day, fn, body, path, n) in enumerate(pending, 1):
            if (
                n * (6 * slots if fn == "high_frequency" else 1)
                > per_request["highFrequency" if fn == "high_frequency" else "basicData"]
            ):
                raise ValueError("sample_request_exceeds_provider_limit")
            result = fetch(http, token, fn, body)
            codes = set(by_day[day])
            tables = result.get("tables") or []
            returned = [t["thscode"] for t in tables]
            if len(returned) != len(set(returned)) or set(returned) - codes:
                raise ValueError("ifind_sample_unexpected_or_duplicate_security")
            ref = write_object(
                settings,
                path.parent / "receipts",
                dict(endpoint=fn, query=body, observed_at=utc_now(), result=result),
            )
            json_new(path, ref)
            if i == 1 or i % 30 == 0 or i == len(pending):
                print("response", i, "of", len(pending), day, fn, "returned", len(returned), flush=True)
            time.sleep(delay)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--fetch", action="store_true")
    parser.add_argument("--skill", type=Path)
    parser.add_argument(
        "--opening", action="store_true", help="Query the opening labels overlapping the same stock-days."
    )
    parser.add_argument(
        "--pilot", action="store_true", help="First, middle and last day of the frozen sample."
    )
    parser.add_argument(
        "--previous", action="store_true", help="Check the opening labels for the existing comparison group."
    )
    args = parser.parse_args()
    settings = load_settings()
    lock = "ifind_minute_random_opening.lock" if args.opening else "ifind_minute_random_sample.lock"
    with exclusive_file_lock(settings.state / lock, timeout=10):
        ref, plan = sample_plan(settings)
        print(
            "planned",
            len(plan["manifests"]),
            sum(g["population"] for g in plan["strata"]),
            sum(len(g["codes"]) for g in plan["strata"]),
            ref["sha256"],
            flush=True,
        )
        if args.fetch:
            collect(
                settings, plan, args.skill, opening=args.opening, pilot=args.pilot, previous=args.previous
            )
