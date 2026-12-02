"""One-off iFinD snapshot for the fixed opening audit. Only local receipts are used by the warehouse."""

import argparse
from pathlib import Path
import sys
import time

import requests

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))
from quant_core.bulk_month import fingerprint
from quant_core.config import load_settings
from quant_core.lake import json_new, utc_now
from quant_core.locking import exclusive_file_lock
from quant_core.market_factor_store import write_object
from quant_core.minute_source import KIND
from quant_core.published_experiments import PublicationReader

AUDIT = "ad70f3f66b94ef0fce9bbd5b39b25d6a2dc5e7bdfe6ec88b4573a5b275285c44"
COUNT = "ths_trans_num_stock"
URL = "https://quantapi.51ifind.com/api/v1"


def scope(settings):
    ref = {"path": f"reports/{KIND}/opening_review/audits/{AUDIT}.json", "sha256": AUDIT}
    report = PublicationReader(settings).json(ref)
    grouped = [(g, [r for r in g["candidates"] if not r["reasons"]]) for g in report["days"]]
    groups = [(g, rows) for g, rows in grouped if rows]
    if sum(len({r["stock_code"] for r in rows}) for _, rows in groups) != 133 or len(groups) != 68:
        raise ValueError("different_opening_candidate_scope")
    return ref, groups


def queries(day, codes):
    codes = ",".join(sorted(codes))
    return {
        "high_frequency": dict(
            codes=codes,
            indicators="open,high,low,close,volume,amount",
            starttime=day + " 09:31:00",
            endtime=day + " 15:00:00",
            functionpara=dict(Interval="1", Fill="Original", CPS="no", Timeformat="BeiJingTime"),
        ),
        "history_data": dict(
            reqBody=dict(
                codes=codes,
                indicators="open,high,low,close,volume,amt",
                startdate=day,
                enddate=day,
                functionpara=dict(Interval="D", Fill="Blank"),
            )
        ),
        "basic_data_service": dict(codes=codes, indipara=[dict(indicator=COUNT, indiparams=[day])]),
    }


def pointer(settings, day, endpoint, body):
    return settings.raw / "ifind" / "opening_review" / day / endpoint / (fingerprint(body) + ".json")


def receipt(settings, reader, day, endpoint, body):
    import json

    path = pointer(settings, day, endpoint, body)
    ref = json.loads(path.read_bytes())
    data = reader.json(ref)
    if data["endpoint"] != endpoint or data["query"] != body or data["result"]["errorcode"] != 0:
        raise ValueError("unverified_ifind_response")
    return ref, data["result"]


def access(skill):
    sys.path.insert(0, str(skill.resolve()))
    from scripts._api_client import DATA_API_BASE_URL, SKILL_API_BASE_URL, get_token
    from scripts.get_access_token import get_access_token
    from scripts.get_limit_policy import get_limit_policy

    if (
        DATA_API_BASE_URL != URL
        or SKILL_API_BASE_URL != "https://quantapi.51ifind.com/ds_service_basic/api/v1"
    ):
        raise ValueError("unexpected_ifind_service_address")
    token = get_token("access_token")
    try:
        policy = get_limit_policy(token)
    except RuntimeError as error:
        if not any(x in str(error).lower() for x in ("token", "鉴权", "认证", "-1010", "-1302")):
            raise RuntimeError("ifind_policy_unavailable") from None
        token = get_access_token()
        policy = get_limit_policy(token)
    from scripts.get_remaining_quota import get_remaining_quota

    return token, policy, get_remaining_quota(token)


def collect(settings, skill, pilot):
    reader = PublicationReader(settings)
    _, groups = scope(settings)
    if pilot:
        groups = [(g, rows) for g, rows in groups if g["day"] == "2026-08-11"]
    token, policy, quota = access(skill)
    remaining = quota["tables"]["QuotesDataStat"]
    if remaining["limit"] - remaining["usage"] < 6 * 241 * sum(len(rows) for _, rows in groups):
        raise ValueError("insufficient_ifind_quote_quota")
    delay = max(0.2, 1 / policy["qps_limit"]["default_per_function"])
    saved = reused = 0
    with requests.Session() as http:
        for g, rows in groups:
            day = g["day"]
            for fn, body in queries(day, [r["stock_code"] for r in rows]).items():
                path = pointer(settings, day, fn, body)
                if path.is_file():
                    receipt(settings, reader, day, fn, body)
                    reused += 1
                    continue
                time.sleep(delay)
                try:
                    resp = http.post(
                        URL + "/" + fn,
                        json=body,
                        headers={"access_token": token},
                        allow_redirects=False,
                        timeout=(10, 45),
                    )
                except requests.RequestException:
                    raise RuntimeError(f"ifind_network_error:{day}:{fn}") from None
                if resp.status_code != 200:
                    raise RuntimeError(f"ifind_http_error:{day}:{fn}:{resp.status_code}")
                data = resp.json()
                if data.get("errorcode") != 0:
                    raise RuntimeError(f"ifind_business_error:{day}:{fn}:{data.get('errorcode')}")
                record = dict(endpoint=fn, query=body, observed_at=utc_now(), result=data)
                frozen = write_object(settings, path.parent / "receipts", record)
                json_new(path, frozen)
                saved += 1
    print("sessions", len(groups), "new_responses", saved, "reused", reused)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--skill", type=Path, required=True)
    parser.add_argument("--pilot", action="store_true")
    options = parser.parse_args()
    cfg = load_settings()
    with exclusive_file_lock(cfg.state / "ifind_opening_fetch.lock", timeout=5):
        collect(cfg, options.skill, options.pilot)
