"""昨日龙虎榜放量涨停、今日平开竞价放量的历史事件研究。"""

from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory

import duckdb
import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))
from quant_core import data_api, opening_auction
from quant_core.config import PROJECT_ROOT, load_settings
from quant_core.market_factor_store import current_market
from quant_core.published_experiments import PublicationReader
from quant_core.research_stats import newey_west_tstat, validate_economic_formula
from quant_core.universe_rules import UniverseFilterConfig, eligible_universe


START = "2025-01-02"
END = "2026-10-29"
KEY = ["trade_date", "stock_code"]
MARKET_COLUMNS = [
    *KEY, "security_id", "entry_candidate", "is_st", "is_suspended",
    "identity_warning", "units_verified", "trade_status_native", "open", "close",
    "low", "volume_shares", "amount_cny", "open_post", "post_chain",
]
AUCTION_COLUMNS = [
    *KEY, "security_id", "auction_price", "auction_volume_shares", "status", "provider_available_at",
]
VOLUME_FORMULA = "volume_shares / lag(rolling_mean(volume_shares, 20), 1)"
OUTPUTS = PROJECT_ROOT / "outputs" / "auction_reversal"
MINUTE_LABELS = pd.Index([
    *pd.date_range("2000-01-01 09:31", periods=120, freq="min").strftime("%H:%M"),
    *pd.date_range("2000-01-01 13:01", periods=120, freq="min").strftime("%H:%M"),
])


def month_frame(reader, month, auction, day_number):
    daily = data_api.read_pinned_parquet(reader.file(month["inputs"]), columns=MARKET_COLUMNS)
    base = month["source"]["base_core"]
    files = [part for part in reader.json(base["manifest"])["files"] if part["table"] == "daily_prices"]
    limits = pd.concat([
        data_api.read_pinned_parquet(reader.file({
            "path": (Path(base["root"]) / part["path"]).as_posix(), "sha256": part["sha256"],
        }), columns=[*KEY, "pre_close", "limit_up", "limit_down"]) for part in files
    ], ignore_index=True)
    daily = daily.merge(limits, on=KEY, how="left", validate="one_to_one")
    daily = daily.loc[~daily.stock_code.str.startswith(("30", "688"))].copy()
    parts = []
    for day in month["calendar"]:
        manifest = reader.json(auction[day]["ref"])
        frame = data_api.read_pinned_parquet(reader.file(manifest["data"]), columns=AUCTION_COLUMNS)
        if (manifest["trade_date"] != day or len(frame) != manifest["expected"]
                or not pd.to_datetime(frame.trade_date).eq(pd.Timestamp(day)).all()):
            raise ValueError(f"竞价分区与交易日或名单不符 {day}")
        # 正式底表与 data_api.read_auction(verified_only=True) 的核准状态相同。
        frame = frame.loc[frame.status.isin(("traded", "no_trade"))].copy()
        if not frame.loc[frame.status.eq("no_trade"), "auction_volume_shares"].eq(0).all():
            raise ValueError(f"明确零成交与股数不符 {day}")
        cutoff = pd.Timestamp(day + " 09:26", tz="Asia/Shanghai")
        frame["auction_clock_ok"] = pd.to_datetime(frame.provider_available_at, utc=True).le(cutoff)
        frame["auction_price"] = frame.auction_price.where(frame.status.eq("traded"))
        parts.append(frame.drop(columns=["status", "provider_available_at"]))
    daily = daily.merge(pd.concat(parts, ignore_index=True), on=[*KEY, "security_id"],
                        how="left", validate="one_to_one")
    daily["trade_date"] = pd.to_datetime(daily.trade_date).dt.strftime("%Y-%m-%d")
    daily["session"] = daily.trade_date.map(day_number).astype(int)
    if daily.duplicated(["session", "security_id"]).any():
        raise ValueError("同一身份同日出现多条日线")
    return daily


def event_candidates(db, start, end):
    # 先构造决策时可用的条件。次日退出与当天连续竞价的报价在后面单独连接。
    db.execute("""
        CREATE TEMP TABLE history AS
        WITH checked AS (
            SELECT *, (NOT identity_warning AND units_verified AND NOT is_suspended
                       AND trade_status_native = '0') AS regular,
                   lag(close) OVER series AS previous_close
            FROM daily WINDOW series AS (PARTITION BY security_id ORDER BY session)
        )
        SELECT *, session - min(CASE WHEN regular AND close > 0 THEN session END)
                      OVER series + 1 AS listed_sessions,
               session - lag(session, 20) OVER series = 20 AS consecutive,
               count(CASE WHEN regular AND volume_shares > 0 THEN 1 END) OVER past AS volume_days,
               avg(CASE WHEN regular THEN volume_shares END) OVER past AS base_volume,
               count(CASE WHEN regular AND amount_cny > 0 THEN 1 END) OVER past AS amount_days,
               avg(CASE WHEN regular THEN amount_cny END) OVER past AS avg_amount_20d_cny,
               count(CASE WHEN regular THEN auction_volume_shares END) OVER past AS auction_days,
               avg(CASE WHEN regular THEN auction_volume_shares END) OVER past AS base_auction,
               max(CASE WHEN previous_close IS NULL OR pre_close IS NULL OR
                             abs(pre_close - previous_close) > 0.005 THEN 1 ELSE 0 END)
                   OVER (PARTITION BY security_id ORDER BY session ROWS BETWEEN 19 PRECEDING
                         AND CURRENT ROW) AS reference_changed
        FROM checked
        WINDOW series AS (PARTITION BY security_id ORDER BY session),
               past AS (PARTITION BY security_id ORDER BY session ROWS BETWEEN 20 PRECEDING AND 1 PRECEDING)
    """)
    frame = db.execute("""
        SELECT p.security_id, p.stock_code, p.trade_date AS setup_day, d.trade_date, d.stock_code AS entry_code,
               p.entry_candidate, p.is_st, p.is_suspended, p.identity_warning, p.units_verified,
               p.trade_status_native, p.listed_sessions, p.avg_amount_20d_cny,
               p.volume_shares / p.base_volume AS daily_volume_ratio, p.volume_shares AS setup_volume,
               p.limit_up AS setup_limit,
               d.auction_price, d.auction_volume_shares, d.auction_volume_shares / d.base_auction AS auction_ratio,
               d.auction_clock_ok, d.pre_close AS reference_price
        FROM history p
        JOIN history d ON d.security_id = p.security_id AND d.session = p.session + 1
        WHERE d.trade_date BETWEEN ? AND ?
          AND p.pre_close > 0 AND p.limit_up > p.pre_close AND p.low > 0
          AND round(p.close * 100) = round(p.limit_up * 100)
          AND round(p.low * 100) < round(p.limit_up * 100)
          AND p.consecutive AND p.volume_days = 20 AND p.amount_days = 20
          AND p.reference_changed = 0 AND abs(d.pre_close - p.close) < 0.005
          AND p.volume_shares >= 1.5 * p.base_volume
          AND NOT d.is_st AND NOT d.identity_warning AND d.pre_close > 0
          AND d.auction_volume_shares > 0 AND d.auction_price > 0
          AND round(d.auction_price * 100) * 100 BETWEEN
              round(d.pre_close * 100) * 99 AND round(d.pre_close * 100) * 101
          AND d.consecutive AND d.auction_days = 20 AND d.base_auction > 0
        ORDER BY d.trade_date, p.security_id
    """, [start, end]).df()
    rule = UniverseFilterConfig(min_listed_sessions=60, min_avg_amount_20d_cny=20_000_000)
    return frame.loc[eligible_universe(frame, rule)].copy()


def yesterday_list(settings, candidates, sources):
    groups = []
    coverage_gaps = []
    for day, subset in candidates.groupby("setup_day", sort=True):
        result = data_api.read_lhb(settings, day=day)
        coverage = result["coverage"]
        receipts = coverage.loc[coverage.method.eq("get_lhb_list")] if not coverage.empty else coverage
        if len(receipts) != 1 or receipts.iloc[0].state != "received":
            coverage_gaps.append(day)
            continue
        events = result["events"]
        if len(events) != int(receipts.iloc[0].target_rows):
            raise ValueError(f"榜单行数与回执不符 {day}")
        sources["lhb"][day] = sorted({str(receipts.iloc[0].raw_receipt_sha256),
                                       *events.raw_receipt_sha256.dropna().astype(str)})
        events = events.loc[events.quality.eq("ok") & events.security_id.notna()].copy()
        cutoff = pd.Timestamp(subset.trade_date.iloc[0] + " 09:26", tz="Asia/Shanghai")
        events["lhb_clock_ok"] = pd.to_datetime(events.available_at, utc=True).le(cutoff)
        flags = events.groupby(["security_id", "stock_code"], as_index=False).lhb_clock_ok.any()
        groups.append(subset.merge(flags, on=["security_id", "stock_code"], validate="one_to_one"))
    hot = pd.concat(groups, ignore_index=True) if groups else candidates.iloc[:0].assign(lhb_clock_ok=False)
    return hot, coverage_gaps


def attach_quotes(db, hot):
    keys = hot[["security_id", "trade_date"]]
    db.register("event_keys", keys)
    quotes = db.execute("""
        SELECT k.*, d.open AS daily_open, d.open_post AS entry_open_post, d.close AS day_close,
               d.post_chain, x.open_post AS exit_open_post, x.post_chain AS exit_chain,
               x.auction_price AS exit_auction, x.open AS exit_daily_open, x.limit_down AS exit_limit_down,
               x.trade_date AS exit_day
        FROM event_keys k JOIN daily d USING (security_id, trade_date)
        LEFT JOIN daily x ON x.security_id = k.security_id AND x.session = d.session + 1
    """).df()
    return hot.merge(quotes, on=["security_id", "trade_date"], validate="one_to_one")


def security_minutes(settings, day, code, security_id, sources):
    bars = data_api.read_minute(settings, day_from=day, day_to=day, symbol=code)
    if bars.empty:
        return bars
    day_ref = bars.attrs["release_sha256_by_day"][day]
    if sources["minutes"].setdefault(day, day_ref) != day_ref:
        raise ValueError("同日分钟分区在分析中切换")
    stamps = pd.to_datetime(bars.bar_time)
    if (not bars.security_id.eq(security_id).all() or stamps.duplicated().any()
            or not stamps.dt.normalize().eq(pd.Timestamp(day)).all()):
        raise ValueError("分钟线身份或时间键错误")
    return bars.set_index(stamps.dt.strftime("%H:%M")).sort_index()


def resealed_on_minutes(bars, upper):
    """只认有成交的三根先后收在涨停、涨停下方、涨停的分钟，单根高低价不能还原次序。"""
    if not bars.index.equals(MINUTE_LABELS) or bars.volume_shares.isna().any():
        return None
    quotes = bars.loc[bars.volume_shares.gt(0), "close"]
    if quotes.empty or not quotes.gt(0).all():
        return None
    cents = np.rint(quotes.to_numpy(dtype=float) * 100).astype(int)
    ceiling = round(upper * 100)
    if cents[-1] != ceiling or (cents > ceiling).any():
        return None
    touches = np.flatnonzero(cents == ceiling)
    return bool((cents[touches[0]:touches[-1]] < ceiling).any())


def minute_values(settings, row, sources):
    bars = security_minutes(settings, row.trade_date, row.entry_code, row.security_id, sources)
    values = dict.fromkeys(("vwap_0932", "low_0932", "high_0932", "close_0933", "vwap_0934"), np.nan)
    if bars.empty:
        return values
    for stamp in ("09:32", "09:33", "09:34"):
        if stamp not in bars.index:
            continue
        bar = bars.loc[stamp]
        if not (bar.volume_shares > 0 and bar.amount_cny > 0 and bar.low > 0):
            continue
        vwap = bar.amount_cny / bar.volume_shares
        if not bar.low - 0.005 <= vwap <= bar.high + 0.005:
            continue
        if stamp == "09:32":
            values.update(vwap_0932=vwap, low_0932=bar.low, high_0932=bar.high)
        elif stamp == "09:33":
            values["close_0933"] = bar.close
        else:
            values["vwap_0934"] = vwap
    return values


def outcomes(frame):
    # 次日集合竞价只作可观察的退出报价。两端复权开盘和跨月接缝限于收益标签。
    comparable = (
        frame.post_chain.eq(frame.exit_chain) & frame.post_chain.notna()
        & frame.auction_price.sub(frame.daily_open).abs().lt(0.005)
        & frame.exit_auction.sub(frame.exit_daily_open).abs().lt(0.005)
        & frame.exit_auction.gt(0) & frame.entry_open_post.gt(0) & frame.exit_open_post.gt(0)
    )
    adjusted_exit = (frame.auction_price * frame.exit_open_post / frame.entry_open_post).where(comparable)
    frame["quote_return"] = adjusted_exit / frame.vwap_0932 - 1
    frame["later_quote_return"] = adjusted_exit / frame.vwap_0934 - 1
    frame["confirmation"] = (frame.close_0933.gt(frame.auction_price) &
                             frame.close_0933.gt(frame.reference_price)).astype("boolean").where(frame.close_0933.notna())
    frame["auction_double"] = frame.auction_ratio.ge(2)
    frame["exit_at_lower_limit"] = frame.exit_auction.sub(frame.exit_limit_down).abs().lt(0.005)
    frame["vwap_vs_auction"] = frame.vwap_0932 / frame.auction_price - 1
    frame["close_vs_auction"] = frame.day_close.where(frame.day_close.gt(0)) / frame.auction_price - 1
    return frame


def describe(frame, measure="quote_return"):
    observed = frame[measure].dropna()
    return {
        "signals": len(frame), "signal_days": int(frame.trade_date.nunique()),
        "priced": len(observed), "mean": observed.mean(), "median": observed.median(),
        "positive_fraction": observed.gt(0).mean(), "p10": observed.quantile(0.1),
        "p90": observed.quantile(0.9), "exit_at_lower_limit": int(frame.exit_at_lower_limit.sum()),
        "mean_vwap_vs_auction": frame.vwap_vs_auction.mean(),
        "close_above_auction_fraction": frame.close_vs_auction.dropna().gt(0).mean(),
    }


def summarize(events):
    result = {}
    for key, group in [("all", events), *events.groupby(events.trade_date.str[:4])]:
        signal = group.loc[group.auction_double]
        control = group.loc[~group.auction_double]
        daily = group.pivot_table(index="trade_date", columns="auction_double", values="quote_return", aggfunc="mean")
        pairs = daily.reindex(columns=[False, True]).dropna()
        diff = pairs[True] - pairs[False]
        nw = newey_west_tstat(diff, lag=5)
        result[key] = {
            "double": describe(signal), "below_double": describe(control),
            "max_candidates_in_one_session": int(group.groupby("trade_date").size().max()) if len(group) else 0,
            "both_groups_days": len(diff), "same_day_difference": diff.mean(), "paired_day_nw_t": nw.t_stat,
            "confirmed_at_0933": describe(signal.loc[signal.confirmation.eq(True)], "later_quote_return"),
            "not_confirmed_at_0933": describe(signal.loc[signal.confirmation.eq(False)], "later_quote_return"),
            "prior_reseal": describe(signal.loc[signal.prior_reseal.eq(True)]),
            "no_visible_prior_reseal": describe(signal.loc[signal.prior_reseal.eq(False)]),
            "prior_reseal_unknown": int(signal.prior_reseal.isna().sum()),
        }
    return result


def json_text(value):
    def clean(item):
        if isinstance(item, dict):
            return {k: clean(v) for k, v in item.items()}
        if isinstance(item, (float, np.floating)) and not np.isfinite(item):
            return None
        return item
    return json.dumps(clean(value), indent=2, ensure_ascii=False, allow_nan=False)


def run(start, end, write=False):
    # 同一量纲校验分别用于全天股数和竞价股数，分母仅用此前完整的二十场。
    if validate_economic_formula(VOLUME_FORMULA).lookback != 20:
        raise ValueError("成交量倍数的实际回看期须为 20 场")
    settings = load_settings()
    reader = PublicationReader(settings)
    ref, market = current_market(settings)
    calendar = [day for month in sorted(market["months"]) for day in market["months"][month]["calendar"]]
    day_number = {day: idx for idx, day in enumerate(calendar)}
    if start not in day_number or end not in day_number or start > end or day_number[end] + 1 >= len(calendar):
        raise ValueError("须提供已发布的交易日，并为末个信号预留一个退出交易日")
    first = calendar[max(day_number[start] - 80, 0)][:7]
    last = calendar[day_number[end] + 1][:7]
    auction = opening_auction.releases(settings)
    sources = {"market": ref, "auction": {}, "lhb": {}, "minutes": {}}
    with duckdb.connect(config={"threads": 2}) as db:
        for month in sorted(m for m in market["months"] if first <= m <= last):
            item = market["months"][month]
            stage = month_frame(reader, item, auction, day_number)
            sources["auction"].update({d: auction[d]["ref"]["sha256"] for d in item["calendar"]})
            db.register("stage_month", stage)
            if month == first:
                db.execute("CREATE TEMP TABLE daily AS SELECT * FROM stage_month")
            else:
                db.execute("INSERT INTO daily BY NAME SELECT * FROM stage_month")
            db.unregister("stage_month")
        candidates = event_candidates(db, start, end)
        print(f"竞价量分组前、查昨日榜单前共有 {len(candidates)} 项。", file=sys.stderr, flush=True)
        hot, gaps = yesterday_list(settings, candidates, sources)
        events = attach_quotes(db, hot)
    print(f"核对 {len(events)} 个事件的连续竞价分钟报价。", file=sys.stderr, flush=True)
    names = ["vwap_0932", "low_0932", "high_0932", "close_0933", "vwap_0934"]
    minutes = pd.DataFrame([minute_values(settings, row, sources) for row in events.itertuples()],
                           columns=names, index=events.index)
    print("逐事件核对上一交易日的开板回封。", file=sys.stderr, flush=True)
    events["prior_reseal"] = pd.array([
        resealed_on_minutes(security_minutes(settings, row.setup_day, row.stock_code, row.security_id, sources),
                            row.setup_limit)
        for row in events.itertuples()
    ], dtype="boolean")
    events = outcomes(events.join(minutes)).sort_values(["trade_date", "security_id"])
    summary = {
        "start": start, "end": end, "market_sessions": day_number[end] - day_number[start] + 1,
        "pre_lhb_candidates": len(candidates), "lhb_coverage_gaps_among_setup_days": gaps,
        "lhb_clock_verified": int(events.lhb_clock_ok.sum()), "auction_clock_verified": int(events.auction_clock_ok.sum()),
        "both_clocks_verified": int((events.lhb_clock_ok & events.auction_clock_ok).sum()),
        "groups": summarize(events),
    }
    if write:
        # 整批成功后才出现结果目录。相同程序、来源及参数的重跑使用同一目录。
        sources["program_sha256"] = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
        digest = hashlib.sha256(json_text([start, end, sources]).encode()).hexdigest()[:12]
        dest = OUTPUTS / f"{start}_{end}_{digest}"
        OUTPUTS.mkdir(parents=True, exist_ok=True)
        with TemporaryDirectory(dir=OUTPUTS) as tmp:
            staging = Path(tmp) / "results"
            staging.mkdir()
            for name, contents in (("summary", summary), ("inputs", sources)):
                (staging / f"{name}.json").write_text(json_text(contents), encoding="utf-8")
            events.to_csv(staging / "events.csv", index=False, encoding="utf-8-sig")
            if dest.exists():
                if any(f.read_bytes() != (dest / f.name).read_bytes() for f in staging.iterdir()):
                    raise ValueError("同一版本重跑结果不一致")
            else:
                staging.rename(dest)
        print(dest, file=sys.stderr)
    return summary


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--start", default=START)
    parser.add_argument("--end", default=END)
    parser.add_argument("--write", action="store_true", help="保存此次配置、来源和逐事件结果")
    args = parser.parse_args()
    print(json_text(run(args.start, args.end, args.write)))
