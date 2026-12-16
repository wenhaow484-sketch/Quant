"""为已冻结的 2026-10 历史标签限定见证范围。任何入口都不得从最新指针重选旧版。"""

from __future__ import annotations

from dataclasses import replace
from itertools import batched

import pandas as pd

from . import data_api, mature_label_bridge as baseline
from .forward_inputs import observations, validate_receipt_request
from .infra.config import within_root
from .infra.hashing import fingerprint
from .infra.publication import PublicationReader
from .lake import Lake, request_key
from .mature_label_bridge_evidence import METHOD
from .reference_quality import check_keys

KIND = "label_witness_v1"
BASE_VERSION = "d3c6746d9d98d0c0d5fde68ac4ef214656c82cfadb4de8507b014d9ca071b5f0"
BASE = dict(
    path=f"mart/mature_label_bridge_v1/{BASE_VERSION}/manifest.json",
    sha256="8352316ca0ec2eaf285f6cc39bc6368dd167fe3d96cbc188598afb6230dbe2f1",
)
TARGET = "unverified_open_post_bridge"
FIRST, LAST = "20261009", "20261127"
FIELDS = ["open", "high", "low", "close"]
BATCH_SIZE = 400
MAX_BATCHES = 14
LIMITS = {"authentication": 16, "business": 16}
CAP = 8 * 1024**2


def isolated(settings):
    # 独立 Raw 与请求目录。既有回放只扫描 forward_receipts_v1，不会见到本轮迟到数据。
    return replace(
        settings,
        raw=within_root(settings.raw, KIND),
        catalog=within_root(settings.state, KIND + ".duckdb"),
    )


def requests_for(codes):
    symbols = sorted(set(codes))
    if not symbols or len(symbols) > 5219:
        raise ValueError("请求代码超出冻结的证据范围")
    requests = {}
    for batch in batched(symbols, BATCH_SIZE):
        params = dict(
            symbol=list(batch),
            start_date=FIRST,
            end_date=LAST,
            fields=["symbol", "date", *FIELDS],
            indicator="",
            st=True,
        )
        validate_receipt_request(METHOD, params)
        requests[request_key(METHOD, params)] = params
    return requests


def scope(settings):
    reader = PublicationReader(settings)
    saved = reader.json(BASE)
    audit = saved["audit"]
    if (
        saved["kind"] != baseline.KIND
        or saved["evaluation_only"] is not True
        or saved["research_ready"] is not False
        or audit["version"] != BASE_VERSION
        or fingerprint({k: audit[k] for k in ("kind", "through", "month", "inputs")}) != BASE_VERSION
        or audit["month"] != "2026-10"
        or audit["through"] != "2026-12-15"
    ):
        raise ValueError("历史评价版本或用途不符")
    frame = data_api.read_pinned_parquet(reader.file(saved["data"]))
    check_keys(frame, ["stock_code", "trade_date"])
    check_keys(frame, ["security_id", "trade_date"])
    missing = {}
    symbols = set()
    for h in baseline.HORIZONS:
        status = frame[f"label_open_post_status_{h}"]
        wanted = status.eq(TARGET)
        if (
            frame.loc[wanted, f"label_open_post_{h}"].notna().any()
            or not frame.loc[wanted, "label_open_post_entry_date"].ge(pd.Timestamp(FIRST)).all()
            or not frame.loc[wanted, f"label_open_post_exit_date_{h}"].le(pd.Timestamp(LAST)).all()
        ):
            raise ValueError("补证目标包含已知收益或超出准许日期")
        missing[str(h)] = int(wanted.sum())
        symbols.update(frame.loc[wanted, "stock_code"])
    if len(frame) != 88795 or missing != {"5": 772, "10": 6753, "20": 43596} or len(symbols) != 5219:
        raise ValueError("缺证分母发生变化")
    requests = requests_for(symbols)
    plan = dict(
        kind=KIND,
        baseline=BASE,
        method=METHOD,
        requests=requests,
        missing=missing,
        limits=LIMITS,
        response_cap=CAP,
    )
    return saved, frame, plan | {"id": fingerprint(plan)}


def read_window(reader, record, key, params, plan_id, published_at):
    """按固定键检验目录、Raw、请求和真实接收时刻。单证券缺行留给逐窗口隔离。"""
    ref = dict(path=record["manifest_path"], sha256=record["manifest_sha256"])
    meta = reader.json(ref)
    received = pd.Timestamp(meta["fetched_at"])
    if (
        record["method"] != METHOD
        or record["request_key"] != key
        or record["fetched_at"] != meta["fetched_at"]
        or meta["provider"].get("witness_plan") != plan_id
        or pd.isna(received)
        or received.tzinfo is None
        or received <= pd.Timestamp(published_at)
        or received > pd.Timestamp.now(tz="UTC")
        or request_key(METHOD, params) != key
    ):
        raise ValueError("补证回执与计划或实际时间不符")
    ((_, frame),) = observations(reader, [record], [(METHOD, params)], {METHOD: FIELDS})
    return frame, dict(
        receipt=ref,
        batch_id=record["batch_id"],
        received_at=record["fetched_at"],
        first=FIRST,
        last=LAST,
        columns=FIELDS,
        request_key=key,
        requested=len(params["symbol"]),
        transfer_id=meta["provider"]["witness_transfer"],
    )


def cached_windows(settings, plan, published_at):
    reader = PublicationReader(settings)
    lake = Lake(isolated(settings))
    found = {}
    for key, params in plan["requests"].items():
        record = lake.cached(METHOD, params)
        if record is not None:
            found[key] = read_window(reader, record, key, params, plan["id"], published_at)
    return found


def plan_witness(settings):
    from .label_witness_fetch import attempts, pending_summary

    saved, _, plan = scope(settings)
    found = cached_windows(settings, plan, saved["published_at"])
    return pending_summary(plan, found, attempts(settings, plan))
