"""Cash and whole-share accounting for fixed-horizon auction and intraday orders."""
from __future__ import annotations

from dataclasses import dataclass
import math

from quant_core.research_stats import causal_capacity_limit, realistic_trade_cost
from signals import K


INITIAL = 100_000.0


def positive(value):
    return value is not None and math.isfinite(value) and value > 0


@dataclass
class Position:
    shares: int
    due: int
    entry_day: str
    last_mark: float
    last_session: int


class Account:
    def __init__(self, rule, *, stress=False, audit=False):
        self.rule = rule
        self.participation = 0.005 if stress else 0.01
        self.base_slip = 0.002 if stress else 0.001
        self.audit = audit
        self.cash = self.equity = INITIAL
        self.positions = {}
        self.nav = []
        self.orders = []
        self.corporate_actions = 0

    def costs(self, gross, sell, day, share):
        info = realistic_trade_cost(gross, is_sell=sell, trade_date=day, commission_rate=.0003,
                                    transfer_rate=.00002 if day < "2022-04-29" else .00001,
                                    slippage_rate=self.base_slip + .005*math.sqrt(share))
        return info["total_cost"] - info["slippage"], info["slippage"]

    def trace(self, day, side, sid, reason, **values):
        if self.audit:
            self.orders.append(dict(date=day, side=side, security_id=sid, status=reason, **values))

    def corporate_action(self, bar, sid, pos, day, seq):
        if bar is None or pos.last_session != seq-1 or not positive(bar.pre_close):
            return
        if abs(pos.last_mark - bar.pre_close) < .005:
            return
        # 不向账户虚增送股或税前现金红利。反向变股按较少整数股保守记账。
        before = pos.shares
        if bar.pre_close > pos.last_mark:
            pos.shares = int(math.floor(before * pos.last_mark/bar.pre_close))
        self.corporate_actions += 1
        self.trace(day, "action", sid, "reference_change", shares=pos.shares, previous_shares=before,
                   prior_mark=pos.last_mark, reference=bar.pre_close)

    def sell(self, sid, bar, day):
        pos = self.positions[sid]
        reason = "no_verified_auction"
        if bar is not None and positive(bar.auction_price) and positive(bar.auction_volume_shares):
            px = bar.auction_price
            if not positive(bar.limit_down) or px <= bar.limit_down + .005:
                reason = "lower_limit_or_unknown"
            else:
                capacity = int(math.floor(self.participation * bar.auction_volume_shares))
                shares = pos.shares if pos.shares <= capacity else min(pos.shares, capacity//100*100)
                if shares > 0:
                    gross = shares * px
                    share = shares/bar.auction_volume_shares
                    fee, slip = self.costs(gross, True, day, share)
                    self.cash += gross-fee-slip
                    pos.shares -= shares
                    self.trace(day, "sell", sid, "partial" if pos.shares else "filled", shares=shares,
                               price=px, market_shares=bar.auction_volume_shares, participation=share,
                               fee=fee, slippage=slip, entry_day=pos.entry_day)
                    if pos.shares == 0:
                        del self.positions[sid]
                    return gross, fee+slip
                reason = "capacity_below_lot"
        self.trace(day, "sell", sid, reason, entry_day=pos.entry_day, remaining=pos.shares)
        return 0., 0.

    def buy(self, intent, bar, budget, day, seq):
        sid = intent.sid
        limit = math.floor(intent.reference*self.rule.cap*100+1e-8)/100
        reason = "unavailable"
        if sid in self.positions:
            reason = "already_held"
        elif bar is not None and positive(bar.limit_up) and positive(bar.pre_close) and not bar.is_st:
            auction = self.rule.clock == "auction"
            if auction:
                price, high, volume = bar.auction_price, bar.auction_price, bar.auction_volume_shares
            else:
                price = getattr(bar, "vwap" + self.rule.clock)
                high = getattr(bar, "high" + self.rule.clock)
                volume = getattr(bar, "shares" + self.rule.clock)
            cap = min(limit, bar.limit_up)
            if auction and abs(bar.pre_close-intent.reference) >= .005:
                reason = "reference_changed"
            elif not all(positive(v) for v in (price, high, volume)):
                reason = "no_verified_trade"
            elif high >= cap-.005:
                reason = "limit_not_crossed"
            else:
                prior_cap = causal_capacity_limit(intent.amount, intent.auction if auction else None,
                                                  daily_cap_rate=.001, auction_cap_rate=self.participation)
                # 委托数量仅依赖盘前/信号时预算和可承受限价。实际分钟量或竞价量只裁减成交。
                cash_budget = max(0., min(prior_cap,budget)-5.) / 1.004
                ordered = math.floor(cash_budget / limit / 100)*100
                shares = min(ordered, math.floor(volume*self.participation/100)*100)
                if shares > 0:
                    gross = shares*price
                    share = shares/volume
                    fee, slip = self.costs(gross, False, day, share)
                    if price+slip/shares > cap+1e-8:
                        reason = "impact_exceeds_limit"
                    elif gross+fee+slip <= self.cash+1e-7:
                        self.cash -= gross+fee+slip
                        self.positions[sid] = Position(shares, seq+self.rule.horizon, day, price, seq)
                        self.trace(day, "buy", sid, "partial" if ordered>shares else "filled",
                                   shares=shares, ordered=ordered, price=price, limit=cap, budget=budget,
                                   market_shares=volume, participation=share, fee=fee, slippage=slip)
                        return gross, fee+slip
                    else:
                        reason = "insufficient_cash"
                else:
                    reason = "capacity_or_budget_below_lot"
        self.trace(day, "buy", sid, reason, limit=limit, budget=budget)
        return 0., 0.

    def step(self, day, seq, bars, intents, terminal=False):
        old_cash, equity_before = self.cash, self.equity
        opening_positions = set(self.positions)
        old_positions = len(opening_positions)
        sold_count = bought_count = blocked_sells = 0
        gross_total = costs = 0.
        for sid, pos in list(self.positions.items()):
            bar = bars.get(sid)
            self.corporate_action(bar, sid, pos, day, seq)
            if pos.due <= seq:
                gross, cost = self.sell(sid, bar, day)
                gross_total += gross
                costs += cost
                sold_count += int(gross > 0)
                blocked_sells += int(sid in self.positions)
        is_auction = self.rule.clock == "auction"
        cohorts = self.rule.horizon + 1 if is_auction else 1
        cash_known = old_cash if is_auction else self.cash
        slots = max(0, K*cohorts - (old_positions if is_auction else len(self.positions)))
        budget = min(equity_before/(K*cohorts), cash_known/K)
        if budget < 0:
            raise ValueError("负现金或净资产")
        held_before_buys = set(self.positions)
        for idx, intent in enumerate(intents):
            # 每个候选有独立固定预算，同一轮未成交不把它的预算给下一只。
            if is_auction and intent.sid in opening_positions:
                self.trace(day, "buy", intent.sid, "held_before_auction", budget=budget)
                continue
            if idx >= slots:
                self.trace(day, "buy", intent.sid, "no_free_slot", budget=budget)
                continue
            gross, cost = self.buy(intent, bars.get(intent.sid), budget, day, seq)
            gross_total += gross
            costs += cost
            bought_count += int(gross > 0)
        stale = value = 0.
        for sid, pos in self.positions.items():
            b = bars.get(sid)
            if (b is not None and positive(b.close) and b.mark_ok):
                pos.last_mark, pos.last_session = b.close, seq
            mark = pos.shares*pos.last_mark
            value += mark
            if pos.last_session < seq:
                stale += mark
        # 结段仍无法卖出的股票，最终保守净值将整笔持仓置零。持仓与失败尝试保留在账本。
        self.equity = self.cash + (0. if terminal else value)
        if self.cash < -1e-7 or bought_count != len(set(self.positions)-held_before_buys):
            raise ValueError("现金或持仓对账不符")
        self.nav.append(dict(date=day, equity=self.equity, cash=self.cash, marked_equity=self.cash+value,
                             positions=len(self.positions), stale=stale, planned=len(intents),
                             bought=bought_count, sold=sold_count, remaining_on_exit=blocked_sells,
                             gross=gross_total, costs=costs, terminal_inventory=value if terminal else 0.))
