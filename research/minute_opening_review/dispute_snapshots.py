"""Fetch bounded official iFinD snapshots only for the unresolved bars inside the account's window."""

import argparse
import json
from pathlib import Path
import time

import pandas as pd
import requests

from ifind_data import URL, access
from quant_core.bulk_month import fingerprint
from quant_core.config import load_settings
from quant_core.lake import json_new, utc_now
from quant_core.market_factor_store import write_object
from quant_core.published_experiments import PublicationReader


# The older four cases predate this account's three-month snapshot entitlement.
WINDOWS = (
    ("2026-11-27", "300462.SZ,688189.SH", "09:29:50", "09:36:10"),
    ("2026-11-27", "688189.SH", "09:29:50", "15:01:00"),
    ("2026-11-04", "688622.SH", "10:50:48", "10:54:06"),
    ("2026-11-04", "688622.SH", "11:27:48", "11:31:06"),
    ("2026-10-29", "600365.SH", "10:40:48", "10:44:06"),
    ("2026-10-29", "600365.SH", "13:15:48", "13:19:06"),
)
INDICATORS = "open,high,low,latest,volume,amount"


def query(window):
    day, codes, start, end = window
    return dict(codes=codes, indicators=INDICATORS, starttime=f"{day} {start}", endtime=f"{day} {end}")


def pointer(settings, window):
    return settings.raw / "ifind" / "opening_disputes" / window[0] / (fingerprint(query(window)) + ".json")


def load(settings, reader, window):
    ref = json.loads(pointer(settings, window).read_bytes())
    saved = reader.json(ref)
    if saved["endpoint"] != "snap_shot" or saved["query"] != query(window):
        raise ValueError("snapshot_receipt_wrong_request")
    return ref, saved["result"]


def collect(settings, skill, pilot):
    reader = PublicationReader(settings)
    token, policy, quota = access(skill)
    limits = {r["data_type"]: r["range"] for r in policy["data_range_limit"]["rules"]}
    if limits.get("intradaySnapshot") != "last_3_months":
        raise ValueError("check_changed_snapshot_entitlement")
    available = quota["tables"]["QuotesDataStat"]
    if available["limit"] - available["usage"] < 70000:
        raise ValueError("insufficient_remaining_snapshot_quota")
    earliest = pd.Timestamp.now(tz="Asia/Shanghai").date() - pd.DateOffset(months=3)
    with requests.Session() as http:
        for window in WINDOWS[:1] if pilot else WINDOWS:
            path = pointer(settings, window)
            if path.exists():
                _, result = load(settings, reader, window)
            else:
                if pd.Timestamp(window[0]) < earliest:
                    raise ValueError("snapshot_outside_account_window")
                body = query(window)
                response = http.post(
                    URL + "/snap_shot",
                    json=body,
                    headers={"access_token": token},
                    allow_redirects=False,
                    timeout=(10, 50),
                )
                response.raise_for_status()
                result = response.json()
                if result.get("errorcode") != 0:
                    raise ValueError(
                        "snapshot_api_error:"
                        + str(result.get("errorcode"))
                        + ":"
                        + str(result.get("errmsg", ""))[:160]
                    )
                if {t["thscode"] for t in result.get("tables") or []} != set(window[1].split(",")):
                    raise ValueError("missing_snapshot_symbols")
                for table in result["tables"]:
                    if not table["time"] or set(table["table"]) != set(INDICATORS.split(",")):
                        raise ValueError("missing_snapshot_indicators")
                ref = write_object(
                    settings,
                    path.parent / "receipts",
                    dict(endpoint="snap_shot", query=body, received=utc_now(), result=result),
                )
                json_new(path, ref)
                time.sleep(max(0.2, 1 / policy["qps_limit"]["default_per_function"]))
            for table in result["tables"]:
                print(
                    window[0],
                    table["thscode"],
                    table["time"][0],
                    table["time"][-1],
                    len(table["time"]),
                    flush=True,
                )


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--skill", type=Path, required=True)
    p.add_argument("--pilot", action="store_true")
    args = p.parse_args()
    collect(load_settings(), args.skill, args.pilot)
