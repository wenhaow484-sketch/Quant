"""仅在本地查找独立后复权窗口。不会打开带写入、请求或补采逻辑的 ReceiptSource。"""

from __future__ import annotations

from collections import Counter

import numpy as np
import pandas as pd

from .forward_inputs import observations, validate_receipt_request
from .infra.database import catalog_connection
from .post_open_core import consistent_same_bar_adjustment
from .reference_quality import check_keys

METHOD = "get_stock_daily_post"
KEY = ["stock_code", "trade_date"]
ZONE = "Asia/Shanghai"


def _records(settings):
    path = settings.state / "forward_receipts_v1.duckdb"
    if not path.is_file():
        return []
    with catalog_connection(path, read_only=True) as con:
        return (
            con.execute(
                """SELECT batch_id, request_key, fetched_at, manifest_path, manifest_sha256
               FROM raw_batches WHERE method=? ORDER BY fetched_at::timestamptz, batch_id""",
                [METHOD],
            )
            .df()
            .to_dict("records")
        )


def local_windows(settings, reader, *, boundary, last_exit, through, excluded, minimum_horizon):
    """选取覆盖月末之后首个入场日的已有批次，排除正式行情本身和截止日之后才获取的记录。"""
    until = min(pd.Timestamp(through, tz=ZONE) + pd.Timedelta(days=1), pd.Timestamp.now(tz=ZONE))
    for record in _records(settings):
        fetched = pd.Timestamp(record["fetched_at"])
        if pd.isna(fetched) or fetched.tzinfo is None:
            raise ValueError("后复权回执缺少带时区的实际取回时刻")
        if record["batch_id"] in excluded or fetched >= until:
            continue
        ref = dict(path=record["manifest_path"], sha256=record["manifest_sha256"])
        meta = reader.json(ref)
        if meta["method"] != METHOD or any(
            meta[k] != record[k] for k in ("batch_id", "request_key", "fetched_at")
        ):
            raise ValueError("后复权回执与目录登记不符")
        params = meta["params"]
        first, last = (pd.Timestamp(params[k]) for k in ("start_date", "end_date"))
        if first > boundary or last < boundary or (last - first).days < minimum_horizon:
            continue
        validate_receipt_request(METHOD, params)
        columns = params["fields"][2:]
        ((_, frame),) = observations(reader, [record], [(METHOD, params)], {METHOD: columns})
        if not frame.empty:
            frame = frame.loc[frame.trade_date.le(last_exit)]
        yield (
            frame,
            dict(
                batch_id=meta["batch_id"],
                receipt=ref,
                received_at=meta["fetched_at"],
                first=str(first.date()),
                last=str(last.date()),
                columns=columns,
            ),
        )


def _paired_prices(market, witness, fields):
    """复用当日复权乘数的舍入界限；与独立日线间的开收盘价仍按项目 1e-9 相对误差核对。"""
    plain = market[fields].to_numpy(float)
    observed = witness[fields].to_numpy(float)
    expected = market[["open_post", "close_post"]].to_numpy(float)
    ok = np.isfinite(plain).all(axis=1) & (plain > 0).all(axis=1)
    ok &= np.isfinite(observed).all(axis=1) & (observed > 0).all(axis=1)
    ok &= np.isfinite(expected).all(axis=1) & (expected > 0).all(axis=1)
    ok &= np.isclose(witness[["open", "close"]].to_numpy(float), expected, rtol=1e-9, atol=0).all(axis=1)
    if ok.any():
        ok[ok] = consistent_same_bar_adjustment(observed[ok], plain[ok])
    return ok


def verify_windows(daily, codes, days, horizons, windows):
    """同一批从入场至退出每天均须有独立对照。任一批在窗口内矛盾均隔离，不择优消除冲突。"""
    market = daily.set_index(KEY, verify_integrity=True)
    shape = (len(codes), len(days))
    accepted = {h: np.full(shape, -1, dtype=np.int32) for h in horizons}
    conflicts = np.zeros(shape, dtype=bool)
    sources = []
    grouped = Counter()
    for quotes, receipt in windows:
        check_keys(quotes, KEY)
        if not quotes.stock_code.isin(codes).all() or not quotes.trade_date.isin(days).all():
            quotes = quotes.loc[quotes.stock_code.isin(codes) & quotes.trade_date.isin(days)]
        if quotes.empty:
            continue
        keys = pd.MultiIndex.from_frame(quotes[KEY])
        market_slice = market.reindex(keys)
        good = _paired_prices(market_slice, quotes, receipt["columns"])
        observed = market_slice.security_id.notna().to_numpy()
        row = codes.get_indexer(quotes.stock_code)
        col = days.get_indexer(quotes.trade_date)
        bad = ~good & observed
        conflicts[row[bad], col[bad]] = True
        # 缺失一日就中断该批证据。多个只覆盖部分区间的请求不得拼成一个完整窗口。
        pick, subset = np.unique(row, return_inverse=True)
        mask = np.zeros((len(pick), len(days)), dtype=bool)
        mask[subset, col] = good & observed
        sums = np.pad(mask.cumsum(axis=1, dtype=np.int32), ((0, 0), (1, 0)))
        for h in horizons:
            length = h + 1
            full = sums[:, length:] - sums[:, :-length] == length
            rr, cc = np.nonzero(full)
            rr = pick[rr]
            fresh = accepted[h][rr, cc] < 0
            accepted[h][rr[fresh], cc[fresh]] = len(sources)
        sources.append(
            receipt
            | dict(compared=int(observed.sum()), mismatches=int(bad.sum()), outside=int((~observed).sum()))
        )
        grouped[(receipt["first"], receipt["last"])] += 1
    summary = dict(
        windows=[dict(first=k[0], last=k[1], batches=n) for k, n in sorted(grouped.items())],
        independent_batches=len(sources),
        conflict_keys=int(conflicts.sum()),
        compared_observations=sum(item["compared"] for item in sources),
        outside_roster=sum(item["outside"] for item in sources),
    )
    return accepted, conflicts, sources, summary
