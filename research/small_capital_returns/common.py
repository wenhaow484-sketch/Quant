"""Source pins and price conventions for the small-capital portfolio experiment."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import sys

import numpy as np

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
sys.path.insert(0, str(ROOT / "src"))
from quant_core import data_api
from quant_core.config import load_settings
from quant_core.lake import json_new, parquet_new, sha256
from quant_core.published_experiments import PublicationReader

CACHE = ROOT / ".tmp" / "small_capital_returns"
PRIOR_CACHE = ROOT / ".tmp" / "short_term_study_inputs"
PRIOR = "aa526247cf632cb2180434ad4e6b43eb4354d0d3ed61767d853df7d44ade000b"
STUDY = ROOT / "outputs" / "small_capital_returns"
FIRST, RECENT, LAST = "2021-02-02", "2024-10-08", "2026-12-02"
FLAGS = ["entry_candidate", "is_st", "is_suspended", "identity_warning", "units_verified", "trade_status_native"]
KEY = ["security_id", "trade_date"]


def fingerprint(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=True).encode()).hexdigest()


def read_json(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def old_inputs():
    file = PRIOR_CACHE / (PRIOR + ".json")
    if not file.exists():
        file = ROOT / "outputs" / "short_term_strategies" / "7d5ddf2a9c192cfc" / "inputs.json"
    doc = read_json(file)
    if fingerprint(doc) != PRIOR:
        raise ValueError("历史输入清单指纹不符")
    return doc


def read_frame(root, ref, columns=None):
    file = root / ref["file"]
    if sha256(file) != ref["sha256"]:
        raise ValueError("研究分区哈希不一致 " + file.name)
    return data_api.read_pinned_parquet(file, columns=columns)


def write_frame(root, name, frame):
    file = root / name
    meta = parquet_new(frame, file)
    return {"file": name, "sha256": meta["sha256"], "rows": len(frame)}


def prior_month(prior, month):
    info = prior["months"][month]
    receipt = read_json(PRIOR_CACHE / info["receipt"])
    if (receipt["sha256"] != info["sha256"] or
            fingerprint([prior["code"], receipt["sources"]]) not in info["file"]):
        raise ValueError("原行情与竞价、分钟清单未能相互核对 " + month)
    return receipt["sources"]


def limits(reference, up, down):
    buy = np.minimum(np.floor(reference * 101 + 1e-8) / 100, up)
    sell = np.maximum(np.ceil(reference * 99 - 1e-8) / 100, down)
    return buy, sell


def cushion(stress):
    rate = .005 if stress else .01
    return (.002 if stress else .001) + .005 * np.sqrt(rate)
