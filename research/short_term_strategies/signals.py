"""Signal clocks, ex-ante orders and matched peer selection."""
from __future__ import annotations

from dataclasses import dataclass

import duckdb
import numpy as np
import pandas as pd

from quant_core.research_stats import validate_economic_formula
from quant_core.universe_rules import UniverseFilterConfig, eligible_universe


@dataclass(frozen=True)
class Rule:
    key: str
    clock: str
    label: str
    cap: float

    @property
    def horizon(self):
        return 3 if self.clock == "auction" else 1


RULES = (
    Rule("washout", "auction", "放量阴线反弹", 1.03), Rule("pullback", "auction", "上涨后缩量回调", 1.03),
    Rule("breakout", "auction", "放量突破", 1.03), Rule("discount", "auction", "预挂折价买单", 0.985),
    Rule("gap_recovery", "0937", "低开后修复", 1.01), Rule("gap_strength", "0937", "高开后继续走强", 1.01),
    Rule("late_recovery", "1447", "午后跌幅修复", 1.01), Rule("late_strength", "1447", "尾盘接近涨停", 1.01),
)
SEEDS = (31907, 55249, 88169)
ARMS = ("strategy", *[f"peer_{s}" for s in SEEDS])
K = 3
UNIVERSE = UniverseFilterConfig(min_listed_sessions=60, min_avg_amount_20d_cny=50_000_000)


def validate_formulas():
    for expression in ("close/open-1", "rolling_mean(close/open-1,20)",
                       "lag(close_post,3)/lag(close_post,20)-1", "close_post/lag(close_post,3)-1",
                       "close_post/lag(rolling_max(close_post,20),1)-1",
                       "amount_cny/lag(rolling_mean(amount_cny,20),1)",
                       "rolling_mean(amount_cny,3)/lag(rolling_mean(amount_cny,20),3)"):
        validate_economic_formula(expression)


def features(raw, first_session, first_quote):
    """Rolling windows end at the completed session. Only this frame's previous day is used intraday."""
    with duckdb.connect(config={"threads": 2}) as db:
        db.register("raw_bars", raw)
        f = db.execute("""
            WITH inputs AS (
                SELECT *, CASE WHEN units_verified AND NOT identity_warning AND NOT is_suspended
                                   AND trade_status_native='0' AND close>0 AND open>0 AND amount_cny>0
                              THEN amount_cny END AS good_amount,
                       CASE WHEN units_verified AND NOT identity_warning AND NOT is_suspended
                                   AND trade_status_native='0' AND close>0 AND open>0
                              THEN close/open-1 END AS intraday
                FROM raw_bars
            )
            SELECT *, avg(good_amount) OVER now20 AS avg_amount_20d_cny,
                avg(CASE WHEN good_amount>0 THEN auction_amount_cny END) OVER now20 AS avg_auction,
                count(CASE WHEN good_amount>0 THEN auction_amount_cny END) OVER now20 AS auction_n,
                count(good_amount) OVER now20 AS now_n, session-lag(session,19) OVER ordered AS now_span,
                avg(good_amount) OVER prev20 AS prior_amount, count(good_amount) OVER prev20 AS prior_n,
                session-lag(session,20) OVER ordered AS prior_span,
                lag(close_post,20) OVER ordered AS close20, lag(close_post,3) OVER ordered AS close3,
                lag(post_chain,20) OVER ordered AS chain20,
                max(close_post) OVER prev20 AS prior_max, avg(intraday) OVER now20 AS mean_intraday,
                count(CASE WHEN good_amount>0 AND close_post>0 THEN 1 END) OVER prev20 AS post_n,
                avg(good_amount) OVER now3 AS amount3, avg(good_amount) OVER before3 AS base3,
                count(good_amount) OVER before3 AS base3_n, session-lag(session,22) OVER ordered AS base3_span
            FROM inputs
            WINDOW ordered AS (PARTITION BY security_id ORDER BY session),
                   now20 AS (ordered ROWS BETWEEN 19 PRECEDING AND CURRENT ROW),
                   prev20 AS (ordered ROWS BETWEEN 20 PRECEDING AND 1 PRECEDING),
                   now3 AS (ordered ROWS BETWEEN 2 PRECEDING AND CURRENT ROW),
                   before3 AS (ordered ROWS BETWEEN 22 PRECEDING AND 3 PRECEDING)
        """).df()
    f = f.loc[f.session.ge(first_session)].copy()
    f["listed_sessions"] = f.session - f.security_id.map(first_quote) + 1
    f["eligible"] = (eligible_universe(f, UNIVERSE) & f.now_n.eq(20) & f.now_span.eq(19)
                     & f.auction_n.eq(20) & f.avg_auction.ge(500_000) & np.isfinite(f["size"]))
    prior_ok = f.prior_n.eq(20) & f.prior_span.eq(20)
    post_ok = prior_ok & f.post_n.eq(20) & f.post_chain.eq(f.chain20) & f.close_post.gt(0)
    heavy = f.amount_cny.ge(1.5 * f.prior_amount) & prior_ok
    f["washout"] = (-f.intraday).where(heavy & f.intraday.le(-0.02))
    pull = 1 - f.close_post / f.close3
    f["pullback"] = pull.where(post_ok & f.base3_span.eq(22) & f.base3_n.eq(20) & f.close3.gt(1.05*f.close20)
                               & pull.gt(0) & f.amount3.lt(f.base3))
    breakout = f.close_post / f.prior_max - 1
    f["breakout"] = breakout.where(post_ok & heavy & breakout.gt(0))
    f["discount"] = f.mean_intraday
    return f.sort_values(["session", "security_id"])


@dataclass(frozen=True)
class Intent:
    sid: str
    reference: float
    amount: float
    auction: float


def mixed_hash(ids, session, seed):
    # Stable SplitMix64 permutation of security hashes, date and a pre-set seed.
    data = pd.util.hash_pandas_object(ids, index=False).to_numpy(dtype="uint64")
    x = data + np.uint64(session * 1_000_003 + seed)
    x = (x ^ (x >> 30)) * np.uint64(0xbf58476d1ce4e5b9)
    x = (x ^ (x >> 27)) * np.uint64(0x94d049bb133111eb)
    return x ^ (x >> 31)


def order_groups(pool, rules, session):
    plans = {}
    bins = pool.bucket.to_numpy()
    random_order = []
    for seed in SEEDS:
        order = np.argsort(mixed_hash(pool.index, session, seed))
        random_order.append({b: order[bins[order] == b][:K*3] for b in np.unique(bins)})
    ties = mixed_hash(pool.index, session, 10501)
    refs = pool.reference.to_numpy()
    amounts = pool.avg_amount_20d_cny.to_numpy()
    auctions = pool.avg_auction.to_numpy()
    ids = pool.index.to_numpy()
    for rule in rules:
        score = pool[rule.key].to_numpy(dtype=float)
        valid = np.flatnonzero(np.isfinite(score))
        chosen = valid[np.lexsort((ties[valid], -score[valid]))[:K]]
        picks = [chosen]
        for ordered in random_order:
            used = set(chosen)
            matched = []
            for target in chosen:
                peer = next((i for i in ordered[bins[target]] if i not in used), None)
                if peer is None:
                    raise ValueError("同市值、流动性档没有足够独立对照")
                matched.append(peer)
                used.add(peer)
            picks.append(matched)
        plans[rule.key] = {arm: [Intent(str(ids[i]), refs[i], amounts[i], auctions[i]) for i in indices]
                           for arm, indices in zip(ARMS, picks)}
    return plans


def daily_plans(previous, today, session, minutes):
    prev = previous.loc[previous.eligible, [
        "size", "avg_amount_20d_cny", "avg_auction", "close", "washout", "pullback", "breakout", "discount",
    ]].copy()
    size = np.minimum(4, np.ceil(prev["size"].rank(pct=True)*5).astype(int)-1)
    liquid = np.minimum(2, np.ceil(prev.avg_amount_20d_cny.rank(pct=True)*3).astype(int)-1)
    prev["bucket"] = size*3 + liquid
    prev["reference"] = prev.close
    plans = order_groups(prev, RULES[:4], session)
    if not minutes:
        return plans
    # Today's closing status, amount, high or low must never enter the signal.
    known = today[["is_st", "identity_warning", "pre_close", "px0931", "px0935", "px1400", "px1445"]]
    pre = prev[["avg_amount_20d_cny", "avg_auction", "bucket"]].join(known, how="inner")
    pre = pre.loc[pre.is_st.eq(False) & pre.identity_warning.eq(False) & pre.pre_close.gt(0)].copy()
    early = pre.loc[pre.px0931.gt(0) & pre.px0935.gt(0)].copy()
    gap = early.px0931 / early.pre_close - 1
    after = early.px0935 / early.pre_close - 1
    recovered = after - gap
    early["gap_recovery"] = recovered.where(gap.between(-.0700000001, -.0199999999)
                                             & after.ge(gap/2) & after.lt(0))
    early["gap_strength"] = (early.px0935/early.px0931-1).where(
        gap.between(.0099999999, .0400000001) & after.gt(gap) & after.le(.0750000001))
    early["reference"] = early.px0935
    plans.update(order_groups(early, RULES[4:6], session))
    late = pre.loc[pre.px1400.gt(0) & pre.px1445.gt(0)].copy()
    at_two = late.px1400/late.pre_close-1
    at_signal = late.px1445/late.pre_close-1
    rebound = late.px1445/late.px1400-1
    late["late_recovery"] = rebound.where(at_two.le(-.0199999999) & rebound.gt(0) & at_signal.lt(0))
    late["late_strength"] = at_signal.where(at_signal.between(.0499999999, .0950000001) & rebound.ge(0))
    late["reference"] = late.px1445
    plans.update(order_groups(late, RULES[6:], session))
    return plans
