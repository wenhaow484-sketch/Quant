"""以已发布盘后数据接续整月研究表，收益到期后才发布，保留每次修订。"""
from datetime import date
import json
from pathlib import Path

import numpy as np
import pandas as pd

from . import closing_update
from .datasets.daily import read_closing_range
from .infra.parquet import read_pinned_parquet
from .infra.hashing import fingerprint
from .forward_inputs import ReceiptSource
from .forward_shadow_market import MarketReceipts, OHLC
from .infra.hashing import sha256
from .locking import exclusive_file_lock
from .infra.parquet import save_partition
from .infra.publication import update_pointer, write_object
from .post_open_core import consistent_same_bar_adjustment
from .infra.publication import PublicationReader

KIND = "closing_monthly_v1"
HORIZONS = (5, 10, 20)


def latest(settings):
    pointer = settings.reports / KIND / "current.json"
    if not pointer.exists():
        return {}
    manifest = PublicationReader(settings).json(json.loads(pointer.read_bytes()))
    if manifest["kind"] != KIND:
        raise ValueError("closing_monthly_version_mismatch")
    return manifest["months"]


def month_windows(task, remaining_sessions=()):
    """Only close complete exchange months, even when the last day is a holiday."""
    days = task["dates"]
    for period in sorted({d[:7] for d in days}):
        first = date.fromisoformat(period + "-01")
        if first.isoformat() < task["tracking_from"]:
            continue
        month_days = [d for d in days if d.startswith(period)]
        if any(day.startswith(period) for day in remaining_sessions):
            continue
        end = days.index(month_days[-1]) + 1
        yield period, month_days, days[days.index(month_days[0]):end + 1 + max(HORIZONS)]


def add_labels(frame, sessions, month, witness):
    """T 收盘信号，T+1 开盘至 T+1+h 开盘。按全市场交易日对齐，禁止跳过个股缺失日。"""
    dates = pd.DatetimeIndex(sessions)
    keys = pd.MultiIndex.from_frame(frame[["stock_code", "trade_date"]])
    post = witness.reindex(keys)[OHLC].to_numpy(float)
    plain = frame[OHLC].to_numpy(float)
    ok = (np.isfinite(post).all(axis=1) & (post > 0).all(axis=1)
          & np.isfinite(plain).all(axis=1) & (plain > 0).all(axis=1))
    if ok.any():
        ok[ok] = consistent_same_bar_adjustment(post[ok], plain[ok])
    ok &= np.isclose(post[:, 0], frame.open_post, rtol=1e-9, atol=0)
    ok &= np.isclose(post[:, 3], frame.close_post, rtol=1e-9, atol=0)
    valid = ok & frame.identity_warning.eq(False) & frame.is_suspended.eq(False) & frame.volume_shares.gt(0)
    opens = pd.Series(np.where(valid, post[:, 0], np.nan), index=keys)
    output = frame.loc[frame.trade_date.dt.strftime("%Y-%m").eq(month)].copy()
    idx = dates.get_indexer(output.trade_date)
    if (idx < 0).any():
        raise ValueError("monthly_off_calendar")

    def lookup(offset):
        target = dates.take(np.where(idx + offset < len(dates), idx + offset, -1), fill_value=pd.NaT)
        key = pd.MultiIndex.from_arrays([output.stock_code, target])
        return target, opens.reindex(key).to_numpy()

    entry, buy = lookup(1)
    output["entry_date"] = entry
    for horizon in HORIZONS:
        end, sell = lookup(horizon + 1)
        output[f"exit_date_{horizon}d"] = end
        output[f"return_{horizon}d"] = np.where(output.identity_warning.eq(False), sell / buy - 1, np.nan)
    return output, int((~ok).sum())


def _build(settings, period, window, release, inputs):
    reader = PublicationReader(settings)
    frame = read_closing_range(settings, day_from=window[0], day_to=window[-1])
    if frame.attrs["release_sha256"] != release["release"]["sha256"]:
        raise ValueError("closing_release_changed")
    frame["trade_date"] = pd.to_datetime(frame.trade_date)
    if (frame.duplicated(["trade_date", "stock_code"]).any()
            or set(frame.trade_date.dt.strftime("%Y-%m-%d")) != set(window)):
        raise ValueError("monthly_roster_invalid")
    anchor = read_pinned_parquet(reader.file(inputs["identity"]),
                                          columns=["stock_code", "security_id", "trade_date", "identity_warning"])
    prior = anchor.loc[anchor.trade_date.eq(anchor.trade_date.max())].set_index("stock_code", verify_integrity=True)
    frame["security_id"] = frame.stock_code.map(prior.security_id).fillna(frame.stock_code)
    frame["identity_warning"] |= frame.stock_code.map(prior.identity_warning).eq(True)
    frame["identity_warning"] |= frame.duplicated(["trade_date", "security_id"], keep=False)
    # Each stock's full label window is re-observed on one adjustment scale.
    with ReceiptSource(settings) as source:
        reader_prices = MarketReceipts(source, reader, {})
        witness = reader_prices.prices("get_stock_daily_post", OHLC, pd.Timestamp(window[0]),
                                       pd.Timestamp(window[-1]), sorted(frame.stock_code.unique()))
    output, differences = add_labels(frame, window, period, witness)
    if not output.finance_checked.eq(True).all():
        raise ValueError("finance_not_confirmed")
    refs = reader_prices.references
    version = fingerprint([inputs, refs])
    rel = save_partition(settings, output.reset_index(drop=True), settings.mart / KIND / period / (version + ".parquet"))
    check = read_pinned_parquet(reader.file(rel))
    if len(output) != len(check) or check.duplicated(["trade_date", "stock_code"]).any():
        raise ValueError("month_readback_failed")
    labels = {}
    for h in HORIZONS:
        matured = check[f"exit_date_{h}d"].notna()
        valid = check[f"return_{h}d"].notna()
        if (valid & ~matured).any():
            raise ValueError("immature_monthly_label")
        labels[str(h)] = dict(valid=int(valid.sum()), awaiting=int((~matured).sum()),
                              unavailable=int((matured & ~valid).sum()))
    return dict(data=rel, inputs=inputs, witness=refs, rows=len(output), through=window[-1],
                price_mismatches=differences, labels=labels, research_ready=False)


def publish(settings, task, verified_days):
    folder = settings.reports / KIND
    with exclusive_file_lock(folder / "publish.lock"):
        current = latest(settings)
        release = closing_update.latest(settings)
        reader = PublicationReader(settings)
        historical = reader.json(release["baseline"])["months"]
        anchor = historical[max(historical)]["inputs"]
        pending = {}
        year = task["through"][:4]
        calendar, _ = closing_update._calendar(settings, task["calendars"][year], int(year), False)
        remaining = [d.date().isoformat() for d in calendar if d.date().isoformat() > task["through"]]
        for period, days, window in month_windows(task, remaining):
            missing = sorted(set(window) - verified_days)
            if missing:
                pending[period] = missing
                continue
            inputs = dict(days={d: release["days"][d]["data"] for d in window}, identity=anchor,
                          producer=sha256(Path(__file__)), calendars={d[:4]: task["calendars"][d[:4]] for d in window})
            if current.get(period, {}).get("inputs") == inputs:
                reader.file(current[period]["data"])
                continue
            current[period] = _build(settings, period, window, release, inputs)
            ref = write_object(settings, folder / "releases", dict(kind=KIND, months=current))
            update_pointer(folder / "current.json", ref)
        return dict(published=sorted(current), pending=pending)
