"""Offline roll-up of one completed run. Contains no issuer amounts."""

import argparse
import json
from collections import Counter
from decimal import Decimal
from pathlib import Path

from local_sample import FIELDS


def summarize(directory):
    def read(name):
        return json.loads((directory / name).read_bytes())

    cases = read("local.json")["cases"]
    current = read("comparison.json")
    ifind = read("data.json")
    totals = {"all": Counter(), "within_5y": Counter()}
    for symbol, case in cases.items():
        day = case["period"]
        # The run distinguishes an out-of-window issuer from an in-window failed query.
        eligible = day >= "2021-11-09"
        series = ifind.get(day + "/合并报表", {}).get("cells", {})
        counts = Counter()
        for name in FIELDS:
            key = "|".join((symbol, day, name))
            observed = current[key]
            cell = series.get(key, {})
            counts["field_keys"] += 1
            for src in ("CSMAR", "PandaData"):
                counts["field_" + src] += observed[src] is not None
            counts["field_iFinD"] += bool(cell.get("nonnull"))
            counts["field_all_present"] += all(
                v is not None for v in (observed["CSMAR"], observed["PandaData"])
            ) and bool(cell.get("nonnull"))
            counts["field_equal"] += all(
                cell.get("match", {}).get(k, False) for k in ("CSMAR", "PandaData")
            ) and abs(
                Decimal(str(observed["CSMAR"])) - Decimal(str(observed["PandaData"]))
            ) <= Decimal(
                "0.011"
            )
        for sid, local in case["formula"].items():
            probe = ifind["formula_checks"][symbol + "|" + sid]
            counts["formula_keys"] += 1
            for src in ("panda", "csmar", "native"):
                counts["formula_" + src] += local[src] is not None
            counts["formula_iFinD"] += probe["available"]
            present = probe["available"] and all(local[k] is not None for k in ("csmar", "panda"))
            counts["formula_all_present"] += present
            counts["formula_equal"] += (
                present
                and all(probe["match"][k] for k in ("csmar", "panda"))
                and abs(Decimal(local["csmar"]) - Decimal(local["panda"])) <= Decimal("0.00000051")
            )
            counts["formula_csmar_internal_equal"] += (
                local["csmar"] is not None
                and local["native"] is not None
                and abs(Decimal(local["csmar"]) - Decimal(local["native"])) <= Decimal("0.00000051")
            )
        totals["all"].update(counts)
        if eligible:
            totals["within_5y"].update(counts)
        print(symbol, json.dumps(counts, sort_keys=True))
    for group, counts in totals.items():
        print(group, json.dumps(counts, sort_keys=True))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    summarize(parser.parse_args().directory)
