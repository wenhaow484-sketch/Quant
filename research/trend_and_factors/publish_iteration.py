"""Make the audited split-portfolio comparison available in the read-only workbench."""

import argparse
from datetime import date, timedelta
from pathlib import Path

from sources import read_json, sha256
from iteration import RULES
from iteration_review import CAPITALS, account
from publish_view import write_snapshot
from quant_core.stock_trend_snapshot import iteration_snapshot_path, moving_average_snapshot_path


def publish(folder, *, moving_averages=False):
    names = RULES
    parents = {}
    if moving_averages:
        from moving_averages import NAMES, PARENT

        names, parents = NAMES, PARENT
    receipt = read_json(folder / "receipt.json")
    audit = read_json(folder / "audit_receipt.json")
    if audit["receipt_sha256"] != sha256(folder / "receipt.json"):
        raise ValueError("无对应的资金审核")
    for name, expected in (receipt["outputs"] | audit["results"]).items():
        if sha256(folder / name) != expected:
            raise ValueError("研究结果校验不符 " + name)
    result = read_json(folder / "outcome.json")
    if receipt["version"] != result["version"] or audit["version"] != result["version"]:
        raise ValueError("研究版本不同")
    rows = []
    for cap in CAPITALS:
        for rule, label in names.items():
            recent_key = account("recent", rule, cap)
            recent = result["accounts"][recent_key]
            long = result["accounts"][account("long", rule, cap)]
            stress = result["accounts"][account("recent", rule, cap, "stress")]
            check = result["checks"].get(rule, {}).get("capital", {}).get(str(cap), {})
            rows.append(
                {
                    "capital": cap,
                    "rule": label,
                    "cagr": long["cagr"],
                    "dd": long["dd"],
                    "recent": recent["total"],
                    "recent_dd": recent["dd"],
                    "stress": stress["total"],
                    "sharpe": long["sharpe"],
                    "calmar": long["calmar"],
                    "fills": result["capacity"][recent_key],
                    "wins": check.get("rolling_wins"),
                    "q": result["tests"].get(f"{rule}/{cap}", {}).get("q"),
                    **(
                        {
                            "parent": names[parents[rule]] if rule in parents else "已有对照",
                            "long_cash": long["cash_share"],
                            "recent_cash": recent["cash_share"],
                        }
                        if moving_averages
                        else {}
                    ),
                }
            )
    payload = {
        "format": 1,
        "version": result["version"],
        "outcome_sha": audit["results"]["outcome.json"],
        "windows": receipt["windows"],
        "trials": result["family_n"],
        "rows": rows,
        "confirmed": [names[k] for k, c in result["checks"].items() if c["confirmed"]],
    }
    next_date = (date.fromisoformat(receipt["windows"]["recent"]["last"]) + timedelta(days=1)).isoformat()
    extra = folder / f"check_{next_date}.json"
    if not moving_averages and extra.is_file():
        test = read_json(extra)
        orders = folder / f"orders_before_{next_date}.json"
        if (
            test["date"] != next_date
            or test["prior_orders_sha"] != sha256(orders)
            or test["inputs_sha"] != sha256(folder / f"inputs_for_{next_date}.json")
            or read_json(orders)["version"] != receipt["version"]
        ):
            raise ValueError("新增日记录未与研究版本对齐")
        payload["extra_day"] = {"date": next_date, "sha": sha256(extra), "accounts": test["accounts"]}
    write_snapshot(moving_average_snapshot_path() if moving_averages else iteration_snapshot_path(), payload, folders=(folder,))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("folder", type=Path)
    parser.add_argument("--write", action="store_true", required=True)
    parser.add_argument("--moving-averages", action="store_true")
    args = parser.parse_args()
    publish(args.folder, moving_averages=args.moving_averages)
