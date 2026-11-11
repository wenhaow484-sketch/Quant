"""Compare frozen financial releases for the pre-specified sample. Offline, read only."""

import argparse
import hashlib
import json
from collections import defaultdict
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path

from quant_core.config import PROJECT_ROOT, load_settings
from quant_core.csmar_indicator_library import IndicatorLibrary, local_stamp
from quant_core.csmar_indicator_pit import Unavailable, compute, decimal_value, dependencies
from quant_core.lake import sha256

FIXED = {
    "002317.SZ": "2020-12-31",
    "601330.SH": "2018-12-31",
    "300697.SZ": "2025-09-30",
    "600519.SH": "2022-12-31",
    "000099.SZ": "2025-06-30",
    "000001.SZ": "2025-09-30",
}
FIELDS = {
    "assets": "total_assets",
    "liabilities": "total_liabilities",
    "revenue": "revenue",
    "profit": "net_profit",
    "ocf": "operating_cashflow",
}
CODES = dict(
    zip(
        FIELDS,
        [
            "ths_total_assets_stock",
            "ths_total_liab_stock",
            "ths_revenue_stock",
            "ths_np_stock",
            "ths_ncf_from_oa_stock",
        ],
        strict=True,
    )
)
IDS = [
    "csmar.FI_T1.F011201A",
    "csmar.FI_T5.F050204C",
    "csmar.FI_T8.F081603B",
    "csmar.FI_T6.F060101B",
]


def save(path, data):
    with path.open("x", encoding="utf-8") as stream:
        json.dump(data, stream, ensure_ascii=False, default=str, indent=2)


def ref(config, key):
    return json.loads((PROJECT_ROOT / "config" / (config + ".json")).read_bytes())[key]


def calculate(spec, period, terms):
    inputs = [
        decimal_value(terms.get((term, str(day)))) for term, day in dependencies(spec, period)
    ]
    if None in inputs:
        return None, "missing_input"
    try:
        return compute(spec, period, inputs), None
    except Unavailable as exc:
        return None, str(exc)


def run(out):
    settings = load_settings()

    def checked(reference):
        path = settings.warehouse / reference["path"]
        if sha256(path) != reference["sha256"]:
            raise ValueError("frozen file digest mismatch")
        return path

    def load(reference):
        return json.loads(checked(reference).read_bytes())

    panda = load(ref("financial_release_v1", "core"))
    cutoff = load(ref("financial_release_v3", "audited_filing_cells"))
    scope = load(ref("financial_balance_scope_release_v1", "scope"))
    originals = load(scope["outputs"]["field_sources"])
    comparison, details, plans = {}, {}, []
    groups = defaultdict(set)
    with IndicatorLibrary(settings) as lib:
        frame = lib.con.execute(
            """SELECT DISTINCT Stkcd FROM FS_Combas WHERE Typrep='A'
            AND Accper='2025-09-30' AND regexp_full_match(Stkcd,'(00|30|60|68)[0-9]{4}')"""
        ).fetchnumpy()["Stkcd"]
        pool = set(frame) - {s[:6] for s in FIXED}
        draw = sorted(
            pool, key=lambda s: (hashlib.sha256(("fin-source-v1|" + s).encode()).digest(), s)
        )[:2]
        cases = FIXED.copy()
        cases.update({s + (".SH" if s.startswith("6") else ".SZ"): "2025-09-30" for s in draw})
        specs = [lib.specs[sid] for sid in IDS]
        issuers = lib.issuers(list(cases))
        paths = [str(checked(p["file"])) for p in panda["partitions"]]
        lib.con.read_parquet(paths).create_view("panda_audit")
        for symbol, target in cases.items():
            period = date.fromisoformat(target)
            q = f"{period.year}q{period.month // 3}"
            issuer = issuers[symbol]
            first, reason, _ = issuer.public[period]
            if reason:
                raise ValueError(reason)
            name = lib.con.execute(
                "SELECT DISTINCT ShortName FROM FS_Combas WHERE Stkcd=? AND Accper=? AND Typrep='A'",
                [symbol[:6], target],
            ).fetchone()[0]
            case = details[symbol] = {
                "period": target,
                "name": name,
                "first": str(first),
                "formula": {},
                "official": [],
                "asof": [],
                "row_issues": [],
                "fi_asof": {},
            }
            official = {
                (r["field"], r["day"], "filing"): r["amount_cny"]
                for r in cutoff["original_cells"]
                if r["symbol"] == symbol and r["quarter"] == q
            }
            official.update(
                {
                    ("total_assets", r["day"], r["role"]): r["amount_cny"]
                    for r in originals
                    if r["security_id"] == symbol and r["period"] == q and symbol in list(FIXED)[:2]
                }
            )
            case["official"] = [[*k, v] for k, v in sorted(official.items())]
            periods = {period} | {d for spec in specs for _, d in dependencies(spec, period)}
            cterms, pterms = {}, {}
            for d in sorted(periods):
                day = str(d)
                if day >= "2021-11-09":
                    groups[day].add(symbol)
                rows = lib.con.execute(
                    "SELECT announced_on,"
                    + ",".join(FIELDS.values())
                    + " FROM panda_audit WHERE stock_code=? AND report_end=? ORDER BY announced_on",
                    [symbol, day],
                ).fetchall()
                if len({r[0] for r in rows}) != len(rows):
                    case["row_issues"].append(["panda_repeated_date", day])
                for idx, (term, field) in enumerate(FIELDS.items(), 1):
                    table, col, _ = lib.policy["terms"][term]
                    native = [r for r in issuer.data[table][d] if r["Typrep"] == "A"]
                    if len(native) != 1:
                        case["row_issues"].append([table, day, len(native)])
                    cv = native[0][col] if len(native) == 1 else None

                    def at(visible):
                        if not visible:
                            return None
                        vals = {r[idx] for r in visible if r[0] == visible[-1][0]}
                        return next(iter(vals)) if len(vals) == 1 else None

                    pv = at(rows)
                    cterms[term, day], pterms[term, day] = cv, pv
                    key = "|".join([symbol, day, term])
                    comparison[key] = {"CSMAR": cv, "PandaData": pv}
                    if d != period:
                        continue
                    focus = [
                        (event, role, amount)
                        for (f, event, role), amount in official.items()
                        if f == field
                    ]
                    for event, role, amount in focus:
                        comparison[key][role + "@" + event] = amount
                    events = {first} | {date.fromisoformat(e) for e, _, _ in focus}
                    for event in sorted(events):
                        for delta in [-1, 0, 1]:
                            t = event + timedelta(days=delta)
                            stamp = local_stamp(str(t) + "T15:01:00+08:00")
                            try:
                                fact = issuer.term(term, period, stamp)
                                cval, status = fact["value"], fact["version_path"]
                            except Unavailable as exc:
                                cval, status = None, str(exc)
                            case["asof"].append(
                                [
                                    term,
                                    str(t),
                                    cval,
                                    status,
                                    at([r for r in rows if r[0].date() < t]),
                                ]
                            )
            for spec in specs:
                sid = spec["id"]
                _, table, col = sid.split(".")
                native = [
                    r[col]
                    for r in issuer.data[table][period]
                    if r["Typrep"] == "A" and r["Source"] == "0"
                ]
                cf, cr = calculate(spec, period, cterms)
                pf, pr = calculate(spec, period, pterms)
                case["formula"][sid] = dict(
                    csmar=cf,
                    panda=pf,
                    c_reason=cr,
                    p_reason=pr,
                    native=native[0] if len(native) == 1 else None,
                    native_rows=len(native),
                )
                for delta in [0, 1]:
                    t = first + timedelta(days=delta)
                    fact = {}
                    try:
                        issuer.feature(spec, local_stamp(str(t) + "T15:01:00+08:00"), fact)
                        status = "ok" if fact.get("period") == target else "earlier_period"
                    except Unavailable as exc:
                        status = str(exc)
                    case["fi_asof"][sid + "@" + str(t)] = status
            if symbol not in FIXED or symbol == "300697.SZ":
                event = "2025-11-20" if symbol == "300697.SZ" else str(first)
                plans.append(
                    {
                        "key": "notice/" + symbol,
                        "endpoint": "report_query",
                        "body": {
                            "codes": symbol,
                            "beginrDate": event,
                            "endrDate": event,
                            "outputpara": "reportDate:Y,thscode:Y,reportTitle:Y",
                        },
                    }
                )
    params = json.loads((out / "params.json").read_bytes())
    for day, symbols in sorted(groups.items()):
        for label in ["合并报表", "合并报表(调整)"] if day in cases.values() else ["合并报表"]:
            items = []
            for code in CODES.values():
                d, c = params[code]
                assert (
                    d["describe"] == "报告期"
                    and c["describe"] == "报表类型"
                    and day.replace("-", "") in d["choice"].values()
                )
                items.append(
                    {"indicator": code, "indiparams": [day.replace("-", ""), c["choice"][label]]}
                )
            plans.append(
                {
                    "key": day + "/" + label,
                    "period": day,
                    "endpoint": "basic_data_service",
                    "fields": {v: k for k, v in CODES.items()},
                    "body": {"codes": ",".join(sorted(symbols)), "indipara": items},
                }
            )
    save(
        out / "local.json",
        {"draw_frame": len(pool), "cases": details, "panda_core": panda["created_at"]},
    )
    save(out / "comparison.json", comparison)
    save(out / "data_plan.json", plans)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    run(parser.parse_args().output)
