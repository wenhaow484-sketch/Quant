"""One-off research probe. Run in separate phases in a fresh private output directory."""

import argparse
import json
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit

import requests

SEARCH = [
    ["资产总计", "负债合计", "营业收入"],
    ["净利润", "经营活动产生的现金流量净额"],
    ["资产负债率", "总资产净利润率TTM", "营业收入同比增长率"],
    ["经营现金流与净利润比率"],
]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "phase", choices=["search", "params", "data", "asset_boundary", "asset_window"]
    )
    parser.add_argument("output", type=Path)
    parser.add_argument("--skill", type=Path, required=True)
    parser.add_argument("--plan", type=Path)
    args = parser.parse_args()
    sys.path.insert(0, str(args.skill.resolve()))
    from scripts.get_limit_policy import get_limit_policy
    from scripts.get_remaining_quota import get_remaining_quota
    from scripts.get_indicators import get_indicators
    from scripts.get_financial_pit import get_financial_pit
    from scripts.get_indicator_params import get_indicator_params

    result_path = args.output / (args.phase + ".json")
    if result_path.exists():
        raise FileExistsError(result_path)
    ledger = args.output / "calls.jsonl"
    send = requests.Session.send

    def guarded(session, req, **kwargs):
        url = urlsplit(req.url)
        if (url.scheme, url.netloc) != ("https", "quantapi.51ifind.com"):
            raise ValueError("unexpected host")
        count = len(ledger.read_text().splitlines()) if ledger.exists() else 0
        if count >= 60:
            raise ValueError("study request budget reached")
        entry = {
            "utc": datetime.now(timezone.utc).isoformat(),
            "path": url.path,
            "query": url.query,
            "body": json.loads(req.body) if req.body else None,
        }
        with ledger.open("a", encoding="ascii") as stream:
            stream.write(json.dumps(entry) + "\n")
        time.sleep(0.25)
        kwargs["allow_redirects"] = False
        return send(session, req, **kwargs)

    requests.Session.send = guarded
    results = {}
    inputs = {}

    def run(key, function, *params):
        try:
            results[key] = function(*params)
        except RuntimeError as exc:
            # Vendor errors may include remote free text. Store only known diagnostics.
            detail = str(exc)
            accepted = (
                "未获取到有效指标参数定义",
                "指标参数查询失败",
                "接口连接失败或请求超时",
                "接口返回错误码",
                "鉴权或权限校验失败",
                "未获取到有效指标参数列表",
            )
            results[key] = {"error": next((s for s in accepted if s in detail), type(exc).__name__)}

    def data(request):
        if request["endpoint"] not in ("basic_data_service", "date_sequence", "report_query"):
            raise ValueError("endpoint outside the read-only study")
        response = requests.post(
            "https://quantapi.51ifind.com/api/v1/" + request["endpoint"],
            json=request["body"],
            timeout=30,
            headers={"access_token": os.environ["ifind_api_access_token"]},
        )
        response.raise_for_status()
        payload = response.json()
        # Keep only matches, coverage and response diagnostics, never the numeric feed.
        return classify_response(request, payload, args.output, inputs)

    if args.phase == "search":
        run("policy", get_limit_policy)
        if results["policy"].get("user_type") != "free":
            raise RuntimeError("free policy not confirmed")
        run("quota_before", get_remaining_quota)
        for group in SEARCH:
            run("|".join(group), get_indicators, group)
    elif args.phase == "params":
        for code in json.loads(args.plan.read_bytes()):
            run(code, get_indicator_params, code, "基础函数")
            run(code + "/pit", get_financial_pit, code)
            mapping = results[code + "/pit"]
            if isinstance(mapping, dict) and mapping.get("exist"):
                pit = mapping["indicator_pit_en_name"]
                for mode in ["基础函数", "日期序列"]:
                    run(pit + "/" + mode, get_indicator_params, pit, mode)
    elif args.phase in ("asset_boundary", "asset_window"):
        probes = [("2025-10-20", "2025-10-22", "Blank"), ("2025-11-19", "2025-11-21", "Blank")]
        if args.phase == "asset_window":
            probes = [("2025-10-16", "2025-11-28", fill) for fill in ("Blank", "Previous")]
        for start, end, fill in probes:
            run(
                start + "/" + fill,
                data,
                {
                    "endpoint": "date_sequence",
                    "body": {
                        "codes": "300697.SZ",
                        "startdate": start,
                        "enddate": end,
                        "functionpara": {"Fill": fill, "Days": "Alldays", "Interval": "D"},
                        "indipara": [
                            {
                                "indicator": "ths_total_assets_pit_stock",
                                "indiparams": ["20250930", "1"],
                            }
                        ],
                    },
                },
            )
        run("quota_after", get_remaining_quota)
    else:
        for request in json.loads(args.plan.read_bytes()):
            run(request["key"], data, request)
        results["formula_checks"] = formula_checks(args.output, inputs)
        run("quota_after", get_remaining_quota)
    with result_path.open("x", encoding="utf-8") as stream:
        json.dump(results, stream, ensure_ascii=False, indent=2)


def formula_checks(output, inputs):
    from datetime import date
    from quant_core.config import PROJECT_ROOT
    from quant_core.csmar_indicator_pit import decimal_value
    from local_sample import calculate, IDS

    policy = json.loads((PROJECT_ROOT / "config/csmar_indicator_candidates_v1.json").read_bytes())
    cases = json.loads((output / "local.json").read_bytes())["cases"]
    checks = {}
    for symbol, case in cases.items():
        terms = {
            (term, day): value for (stock, day, term), value in inputs.items() if stock == symbol
        }
        for spec in policy["candidates"]:
            if spec["id"] not in IDS:
                continue
            value, reason = calculate(spec, date.fromisoformat(case["period"]), terms)
            local = case["formula"][spec["id"]]
            checks[symbol + "|" + spec["id"]] = dict(
                reason=reason,
                available=value is not None,
                match={
                    k: abs(value - decimal_value(local[k])) <= decimal_value(policy["tolerance"])
                    for k in ("csmar", "panda", "native")
                    if value is not None and local[k] is not None
                },
            )
    return checks


def classify_response(request, payload, output, inputs):
    from decimal import Decimal

    result = {"errorcode": payload.get("errorcode"), "dataVol": payload.get("dataVol")}
    if result["errorcode"] != 0:
        return result
    tables = payload.get("tables", [])
    if request["endpoint"] == "report_query":
        # Public filing identifiers and titles, only.
        result["announcements"] = [
            {
                "table": {
                    key: row["table"][key]
                    for key in ("reportDate", "thscode", "reportTitle")
                    if key in row["table"]
                }
            }
            for row in tables
        ]
        return result
    references = json.loads((output / "comparison.json").read_bytes())
    if request["endpoint"] == "date_sequence":
        ref = references["300697.SZ|2025-09-30|assets"]
        states = {}
        for row in tables:
            if row["thscode"] != "300697.SZ":
                raise ValueError("unexpected issuer")
            for day, val in zip(
                row["time"], row["table"]["ths_total_assets_pit_stock"], strict=True
            ):
                if (
                    day in states
                    or not request["body"]["startdate"] <= day <= request["body"]["enddate"]
                ):
                    raise ValueError("unexpected or repeated date")
                states[day] = (
                    None
                    if val is None
                    else [
                        key
                        for key, x in ref.items()
                        if key.startswith("filing@")
                        and abs(Decimal(str(val)) - Decimal(x)) <= Decimal("0.011")
                    ]
                )
        result["filing_matches"] = states
        return result
    cells = {}
    for row in tables:
        security = row["thscode"]
        for code, values in row["table"].items():
            key = "|".join([security, request["period"], request["fields"][code]])
            ref = references.get(key, {})
            cell = {"nonnull": False}
            if len(values) == 1 and values[0] is not None:
                val = Decimal(str(values[0]))
                if request["key"].endswith("/合并报表"):
                    inputs[security, request["period"], request["fields"][code]] = val
                cell = {
                    "nonnull": True,
                    "match": {
                        name: abs(val - Decimal(str(x))) <= Decimal("0.011")
                        for name, x in ref.items()
                        if x is not None
                    },
                }
            if key in cells:
                raise ValueError("duplicate response cell")
            cells[key] = cell
    result["cells"] = cells
    return result


if __name__ == "__main__":
    main()
