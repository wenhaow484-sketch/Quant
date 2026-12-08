"""One set of orders, with three alternative ways to establish simulated liquidity."""
from __future__ import annotations

from dataclasses import dataclass
from functools import lru_cache
import hashlib
import math

import numpy as np

from common import cushion
from quant_core.research_stats import realistic_trade_cost


NAMES = dict(quiet="冷门四只", quiet_trend="企稳的冷门股", small_profit="盈利小市值",
             small_stable="小盘低波动", value="便宜且盈利", momentum="半年趋势")
WEEKLY = {"quiet", "quiet_trend"}
ARMS = (0, 17, 43, 83)


@lru_cache(maxsize=25_000)
def stable_order(sid, seed):
    return int.from_bytes(hashlib.blake2b(f"{seed}/{sid}".encode(), digest_size=8).digest(), "big")


def score_and_controls(frame, rule):
    x = frame.loc[frame.eligible].set_index("security_id").sort_index()
    if rule == "quiet_trend":
        breadth = x.r120.dropna()
        if breadth.empty or breadth.gt(0).mean() < .5:
            empty = x.r20.iloc[:0]
            return empty, empty.index
        x = x.loc[x.r20.gt(0)]
    if rule in WEEKLY:
        score = -x.avg_amount_20d_cny
        controls = score.nlargest(max(1, math.ceil(.10 * len(score)))).index
    elif rule == "small_profit":
        x = x.loc[x.ep.gt(0) & x.bp.gt(0) & x.ep.div(x.bp).ge(.05)].dropna(subset="size")
        score = -x["size"]
        controls = score.nlargest(max(1, math.ceil(.20 * len(score)))).index
    elif rule == "small_stable":
        x = x.loc[x["size"].le(x["size"].quantile(.20))]
        score = -x.vol60.dropna()
        controls = score.index
    elif rule == "value":
        x = x.loc[x["size"].gt(x["size"].quantile(.30)) & x.avg_amount_20d_cny.ge(10e6)
                  & x.ep.gt(0) & x.bp.gt(0)]
        score = (x.ep.rank(pct=True) + x.ep.div(x.bp).rank(pct=True)) / 2
        controls = score.index
    elif rule == "momentum":
        x = x.loc[x.avg_amount_20d_cny.ge(20e6)]
        score = (x.r120 - x.r20).dropna()
        controls = score.index
    else:
        raise ValueError(rule)
    return score, controls


def ranked(frame, rule):
    score, controls = score_and_controls(frame, rule)
    n = 50 if rule in WEEKLY else 24
    actual = tuple(score.sort_values(ascending=False, kind="stable").head(n).index)
    return {0: actual, **{seed: tuple(sorted(controls, key=lambda sid: stable_order(sid, seed))[:n])
                          for seed in ARMS[1:]}}


def volume_at_cross(low, high, shares, amount, threshold, buy):
    """Minimum shares strictly through the buffered limit, using daily extrema and notional."""
    v = shares
    good = ((low > 0) & (high >= low) & (v > 0) & (amount >= low * v - .005 * v - 1)
            & (amount <= high * v + .005 * v + 1))
    if buy:
        all_cross, some = high < threshold, low < threshold
        surplus, span = threshold * v - amount - 1, threshold - low
    else:
        all_cross, some = low > threshold, high > threshold
        surplus, span = amount - 1 - threshold * v, high - threshold
    lower = np.divide(surplus, span, out=np.zeros_like(v, dtype=float), where=some & ~all_cross)
    return np.where(good, np.where(all_cross, v, np.clip(lower, 0, v)), 0)


def venue(frame, minute):
    f = frame.copy()
    up = np.minimum(np.floor(f.pre_close * 101 + 1e-8) / 100, f.limit_up)
    down = np.maximum(np.ceil(f.pre_close * 99 - 1e-8) / 100, f.limit_down)
    av = f.auction_volume_shares.to_numpy(float)
    aa = f.auction_amount_cny.to_numpy(float)
    shares = f.volume_shares.to_numpy(float)
    amount = f.amount_cny.to_numpy(float)
    seen = (av > 0) & np.isfinite(aa) & (aa > 0)
    unknown_amount = (av > 0) & ~seen
    valid = ~unknown_amount & (~seen | ((av <= shares) & (aa <= amount + 1)))
    v = np.where(valid, shares - np.where(seen, av, 0), 0.)
    a = amount - np.where(seen, aa, 0)
    for stress, rate, tag in ((False, .01, "base"), (True, .005, "stress")):
        for buy, side, boundary in ((True, "buy", up / (1 + cushion(stress)) - .005),
                                    (False, "sell", down / (1 - cushion(stress)) + .005)):
            cross = volume_at_cross(f.low.to_numpy(float), f.high.to_numpy(float), v, a,
                                    boundary.to_numpy(float), buy)
            f["day_" + side + "_" + tag] = (np.floor(cross * rate / 100) * 100).astype("int64")
    if minute is not None:
        f = f.merge(minute, on="security_id", how="left", validate="one_to_one")
    minute_cols = [x + "_" + y for x in ("buy", "sell") for y in ("base", "stress")]
    for col in minute_cols:
        if col not in f:
            f[col] = 0
        else:
            f[col] = f[col].fillna(0).astype("int64")
    cols = ["security_id", "mark_ok", "is_st", "close", "pre_close", "limit_up", "limit_down",
            "auction_price", "auction_volume_shares", *("day_" + c for c in minute_cols), *minute_cols]
    return {r.security_id: r for r in f[cols].itertuples(index=False, name="Bar")}


def positive(x):
    return math.isfinite(x) and x > 0


def lot(x):
    return max(0, int(x // 100) * 100)


@dataclass
class Position:
    qty: int
    mark: float
    marked_on: int
    last_buy: int
    exiting: bool = False


@dataclass(frozen=True)
class Intent:
    sid: str
    buy: bool
    qty: int
    ref: float
    limit: float


def fee(gross, day, sell, shares, sid):
    transfer = .00002 if day < "2022-04-29" else .00001
    cost = realistic_trade_cost(gross, is_sell=sell, trade_date=day, commission_rate=.0003,
                                transfer_rate=transfer, slippage_rate=0)["total_cost"]
    if day < "2015-08-01":
        # Historical Shanghai fee on face value; use the higher fee for uncertain early details.
        cost += max(0., shares * .0006 - gross * transfer) if sid.startswith("6") else 0.
    return cost


class Account:
    def __init__(self, phase, rule, mode, principal, arm=0, stress=False):
        self.phase, self.rule, self.mode, self.principal = phase, rule, mode, principal
        self.arm, self.stress = arm, stress
        self.slots = 4 if rule in WEEKLY else 8
        self.tag = "stress" if stress else "base"
        self.rate = .005 if stress else .01
        self.cash = self.equity = float(principal)
        self.hold = {}
        self.nav, self.orders = [], []
        self.label = f"{phase}/{mode}/{rule}/{principal}/{self.tag}/{arm}"
        self.actions = 0
        self.omitted = 0.
        self.audit = arm == 0

    def plan(self, previous, watch, refresh, drain):
        cash = self.cash
        slots = self.slots - len(self.hold)
        target = self.equity / self.slots
        intents = []
        for sid, p in self.hold.items():
            if drain or (refresh and sid not in watch):
                p.exiting = True
            if not p.exiting or sid not in previous:
                continue
            b = previous[sid]
            if not (positive(b.close) and positive(b.avg_amount_20d_cny)):
                continue
            limit = math.ceil(b.close * 99 - 1e-8) / 100
            cap = b.avg_amount_20d_cny * (.0005 if self.stress else .001)
            raw_qty = int(cap / b.close)
            qty = p.qty if p.qty <= raw_qty else lot(raw_qty)
            if qty > 0:
                intents.append(Intent(sid, False, qty, b.close, limit))
        if drain:
            return intents
        for sid in watch:
            p = self.hold.get(sid)
            if (p is None and slots == 0) or (p is not None and p.exiting):
                continue
            b = previous.get(sid)
            if b is None or not b.eligible or not positive(b.avg_amount_20d_cny) or not positive(b.close):
                continue
            cap = b.avg_amount_20d_cny * (.0005 if self.stress else .001)
            limit = math.floor(b.close * 101 + 1e-8) / 100
            cost_budget = min(cash, target - (p.qty * p.mark if p else 0))
            qty = lot(min(cap, (cost_budget - 5.) / 1.001) / limit)
            if not qty:
                continue
            cash -= qty * limit * 1.001 + 5.
            intents.append(Intent(sid, True, qty, b.close, limit))
            slots -= int(p is None)
        return intents

    def match(self, order, bar):
        if bar is None or not bar.mark_ok or (order.buy and bar.is_st):
            return 0, 0, 0., "unavailable"
        if not positive(bar.pre_close) or abs(order.ref - bar.pre_close) >= .005:
            return 0, 0, 0., "reference_changed"
        native = bar.limit_up if order.buy else bar.limit_down
        if not positive(native):
            return 0, 0, 0., "unknown_limit"
        cap = min(order.limit, native) if order.buy else max(order.limit, native)
        px, av = bar.auction_price, bar.auction_volume_shares
        aq = 0
        price = 0.
        if positive(px) and positive(av):
            aq = min(order.qty, lot(av * self.rate))
            impact = (.002 if self.stress else .001) + .005 * math.sqrt(aq / av)
            price = px * (1 + impact if order.buy else 1 - impact)
            opposite = (px < native - .005 and price <= cap) if order.buy else (px > native + .005 and price >= cap)
            if not opposite:
                aq = 0
        day_cap = 0
        if self.mode != "auction":
            column = ("buy_" if order.buy else "sell_") + self.tag
            day_cap = getattr(bar, ("day_" if self.mode == "day" else "") + column)
        dq = min(order.qty - aq, day_cap)
        return aq, dq, aq * price + dq * cap, "matched" if aq + dq else "price_or_capacity"

    def step(self, day, seq, previous, bars, watch, refresh, drain, terminal):
        intents = self.plan(previous, watch, refresh, drain)
        start = self.cash
        buys = sells = fees = 0.
        auction_shares = continuous_shares = 0
        for sid, p in self.hold.items():
            bar = bars.get(sid)
            if bar is None or p.marked_on != seq - 1 or not positive(bar.pre_close) or abs(p.mark - bar.pre_close) < .005:
                continue
            self.actions += 1
            if bar.pre_close > p.mark:
                p.qty = math.floor(p.qty * p.mark / bar.pre_close)
            else:
                self.omitted += p.qty * (p.mark - bar.pre_close)
        self.hold = {sid: p for sid, p in self.hold.items() if p.qty > 0}
        for order in intents:
            aq, dq, gross, status = self.match(order, bars.get(order.sid))
            qty = aq + dq
            cost = 0.
            if qty:
                p = self.hold.get(order.sid)
                cost = fee(gross, day, not order.buy, qty, order.sid)
                if order.buy:
                    if self.cash + 1e-7 < gross + cost:
                        raise ValueError("未预留足够现金")
                    self.cash -= gross + cost
                    buys += gross
                    if p is None:
                        self.hold[order.sid] = Position(qty, gross / qty, seq, seq)
                    else:
                        p.qty += qty
                        p.last_buy = seq
                else:
                    if p is None or p.last_buy >= seq or p.qty < qty:
                        raise ValueError("数量或 T+1 对账失败")
                    self.cash += gross - cost
                    sells += gross
                    p.qty -= qty
                    if p.qty == 0:
                        del self.hold[order.sid]
                fees += cost
                auction_shares += aq
                continuous_shares += dq
            if self.audit:
                self.orders.append((self.label, day, order.sid, "buy" if order.buy else "sell", order.qty,
                                    order.ref, order.limit, aq, dq, gross, cost, status))
        value = stale = 0.
        for sid, p in self.hold.items():
            bar = bars.get(sid)
            if bar is not None and bar.mark_ok and positive(bar.close):
                p.mark, p.marked_on = bar.close, seq
            value += p.qty * p.mark
            if p.marked_on != seq:
                stale += p.qty * p.mark
        if (self.cash < -1e-7 or len(self.hold) > self.slots
                or abs((start + sells - buys - fees) - self.cash) > .0001):
            raise ValueError("现金、仓位或费用对账失败")
        self.equity = self.cash + value
        realized = self.cash if terminal else self.equity
        self.nav.append((self.label, day, realized, self.equity, self.cash, len(self.hold), stale, buys, sells,
                         fees, auction_shares, continuous_shares, self.actions, self.omitted))


NAV = ("account", "date", "equity", "marked_equity", "cash", "positions", "stale_value", "buys", "sells",
       "fees", "auction_shares", "continuous_shares", "action_count", "positive_entitlement_proxy_cny")
ORDERS = ("account", "date", "security_id", "side", "ordered", "reference", "limit", "auction_shares",
          "continuous_shares", "gross", "fee", "status")
