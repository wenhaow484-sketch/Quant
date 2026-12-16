"""盘前冻结意图、竞价报价模拟及连续账户。纯内存，无券商接口。

调用方核验相邻交易日、排名与实际封存时间，保存每次尝试及本模块返回的不可变结果。
historical 是历史回放，prospective 要求外部事前登记和逐项证据引用。两者都无法观测排队。
同一代码每日最多一笔意图，卖单失败的剩余股数跨日保留，由次日显式意图提供新限价。
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field, replace
from datetime import date, datetime, time
from decimal import Decimal

from .infra.hashing import fingerprint
from .premarket_execution_types import (
    CHINA,
    ZERO,
    Account,
    Auction,
    Intent,
    Position,
    State,
    Terms,
    as_day,
    as_time,
    cents,
    digest,
    money,
)
from .stock_pools import MAIN, allowed

__all__ = [
    "Account",
    "Auction",
    "Intent",
    "Position",
    "State",
    "Terms",
    "Order",
    "Plan",
    "Fill",
    "Settlement",
    "freeze",
    "settle",
]


@dataclass(frozen=True)
class Order:
    intent: Intent
    shares: int
    reserved: Decimal
    reason: str | None = None


@dataclass(frozen=True)
class Plan:
    account: Account
    day: date
    sealed_at: datetime
    terms: Terms
    orders: tuple[Order, ...]
    states: tuple[tuple[str, State | None], ...]
    registration: str | None
    reason: str | None
    sha256: str = ""


@dataclass(frozen=True)
class Costs:
    commission: Decimal = ZERO
    stamp: Decimal = ZERO
    transfer: Decimal = ZERO
    slippage: Decimal = ZERO

    @property
    def total(self):
        return self.commission + self.stamp + self.transfer + self.slippage


@dataclass(frozen=True)
class Fill:
    order: Order
    reason: str | None
    shares: int = 0
    price: Decimal | None = None
    gross: Decimal = ZERO
    costs: Costs = Costs()

    @property
    def status(self):
        if not self.shares:
            return "rejected"
        return "partial" if self.shares < self.order.shares else "filled"

    @property
    def cash_delta(self):
        return (self.gross if self.order.intent.side == "sell" else -self.gross) - self.costs.total


@dataclass(frozen=True)
class Settlement:
    plan: Plan
    account: Account
    fills: tuple[Fill, ...]
    mark_issues: tuple[tuple[str, str], ...]
    simulated: bool = field(default=True, init=False)
    actual_fills_verified: bool = field(default=False, init=False)
    research_ready: bool = field(default=False, init=False)


def _costs(terms, gross, sell):
    # 每个日委托只计一次最低佣金，各分项按分四舍五入。滑点单列，避免二次扣费。
    return Costs(
        cents(max(terms.minimum, gross * terms.commission)),
        cents(gross * terms.stamp) if sell else ZERO,
        cents(gross * terms.transfer),
        cents(gross * terms.slippage),
    )


def _market_issue(item, day, mode, stage):
    if item is None:
        return "missing_" + stage
    if item.day != day:
        return stage + "_day_mismatch"
    if not item.verified:
        return "unverified_" + stage
    if mode == "prospective" and not (item.evidence and item.security_id):
        return "missing_" + stage + "_evidence"
    if item.action_clear is not True:
        return "unresolved_corporate_action"
    if item.suspended is None or item.is_st is None:
        return "unknown_status"
    if item.suspended:
        return "suspended"
    if item.reference is None:
        return "unknown_reference"
    if item.limit_up is None or item.limit_down is None:
        return "unknown_limit"
    return None


def _holding_issue(position, item):
    if position.quarantined:
        return "quarantined"
    if position.security_id != item.security_id:
        return "identity_changed"
    if position.mark != item.reference:
        return "reference_changed"
    return None


def _state_issue(state, account, day, held):
    problem = _market_issue(state, day, account.mode, "state")
    return problem or (_holding_issue(held, state) if held else None)


def _reserve(cash, limit, maximum, terms):
    """按最差限价和各项费用反求可预留的整手数量，不使用卖出回款。"""

    def required(lots):
        gross = limit * (lots * 100)
        return gross + _costs(terms, gross, False).total

    lo, hi = 0, maximum // 100
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if required(mid) <= cash:
            lo = mid
        else:
            hi = mid - 1
    return lo * 100, required(lo) if lo else ZERO


def _order(intent, held, state, terms, cash, slots, problem, buy_block):
    def refuse(reason):
        return Order(intent, 0, ZERO, reason)

    buy = intent.side == "buy"
    if problem:
        return refuse(problem)
    if not state.limit_down <= intent.limit_price <= state.limit_up:
        return refuse("limit_outside_band")
    if not buy:
        if not held or intent.shares > held.shares:
            return refuse("insufficient_holdings")
        if intent.shares % 100 and intent.shares != held.shares:
            return refuse("odd_lot_not_full_exit")
        available = held.shares if state.sellable_shares is None else min(state.sellable_shares, held.shares)
        quantity = min(intent.shares, available)
        if quantity < held.shares:
            quantity = quantity // 100 * 100
        return Order(intent, quantity, ZERO) if quantity else refuse("not_sellable")
    if buy_block:
        return refuse(buy_block)
    if not allowed(intent.code, MAIN):
        return refuse("outside_universe")
    if state.is_st:
        return refuse("st")
    if held and held.pending_exit:
        return refuse("pending_exit")
    if not held and slots == 0:
        return refuse("no_slot")
    if intent.shares % 100:
        return refuse("invalid_buy_lot")
    if state.max_buy_shares is None or state.max_buy_shares < 100:
        return refuse("missing_or_insufficient_prior_capacity")
    qty, reserve = _reserve(cash, intent.limit_price, min(state.max_buy_shares, intent.shares), terms)
    return Order(intent, qty, reserve) if qty else refuse("insufficient_cash")


def freeze(
    account: Account,
    day: date | str,
    sealed_at: datetime | str,
    intents: Iterable[Intent],
    states: Mapping[str, State | None],
    terms: Terms,
    *,
    registration: str | None = None,
) -> Plan:
    """输入须是前日已结算账户。迟到保留整批拒单，仍允许对旧仓按日估值。"""
    if not isinstance(account, Account) or not isinstance(terms, Terms) or not isinstance(states, Mapping):
        raise ValueError("invalid account, terms or states")
    if registration is not None and (not isinstance(registration, str) or not registration.strip()):
        raise ValueError("invalid registration")
    session, sealed = as_day(day), as_time(sealed_at)
    previous_close = datetime.combine(account.as_of, time(15), CHINA)
    if account.as_of >= session or sealed < previous_close:
        raise ValueError("invalid session order")
    reason = None
    cutoff = datetime.combine(session, time(9, 15), CHINA)
    if sealed >= cutoff:
        reason = "missed_cutoff"
    elif account.mode == "prospective" and not registration:
        reason = "missing_registration"
    elif account.mode == "prospective" and not terms.evidence:
        reason = "missing_fees_evidence"

    intents = tuple(intents)
    if not all(isinstance(i, Intent) for i in intents) or len({i.code for i in intents}) != len(intents):
        raise ValueError("at most one intent per code")
    held = {p.code: p for p in account.positions}
    codes = sorted(set(held) | {i.code for i in intents})
    frozen = {}
    issues = {}
    # 先裁时钟。迟到状态的身份、价格和停复牌字段连封存摘要也不能影响。
    for code in codes:
        state = states.get(code)
        if state is not None and not isinstance(state, State):
            raise ValueError("invalid state")
        if state and state.day != session:
            issues[code] = "state_day_mismatch"
            state = None
        elif state and (
            state.available_at is None
            or state.available_at >= cutoff
            or not previous_close <= state.available_at <= sealed
        ):
            issues[code] = "state_not_available"
            state = None
        else:
            issues[code] = _state_issue(state, account, session, held.get(code))
        frozen[code] = state
    ids = [v.security_id for v in frozen.values() if v and v.security_id]
    if len(set(ids)) != len(ids):
        raise ValueError("duplicate security identity")
    block = None
    if account.increase_blocked:
        block = "stale_position" if account.stale_value else "drawdown_limit"
    elif any(issues[c] not in (None, "suspended") for c in held):
        block = "unknown_portfolio_status"
    free = account.cash
    slots = None if account.max_positions is None else account.max_positions - len(held)
    orders = []
    for intent in intents:
        code = intent.code
        problem = reason or issues[code]
        if (not problem and intent.side == "sell" and account.mode == "prospective"
                and frozen[code].sellable_shares is None):
            problem = "missing_sellable_shares"
        order = _order(
            intent,
            held.get(code),
            frozen[code],
            terms,
            free,
            slots,
            problem,
            block,
        )
        free -= order.reserved
        if slots is not None and order.shares and intent.side == "buy" and code not in held:
            slots -= 1
        orders.append(order)
    plan = Plan(account, session, sealed, terms, tuple(orders), tuple(frozen.items()), registration, reason)
    return replace(plan, sha256=digest(plan))


def _match(plan, order, state, quote):
    problem = order.reason or _market_issue(quote, plan.day, plan.account.mode, "auction")
    if problem:
        return Fill(order, problem)
    intent = order.intent
    sell = intent.side == "sell"
    if quote.security_id != state.security_id:
        return Fill(order, "identity_changed")
    if quote.reference != state.reference:
        return Fill(order, "reference_changed")
    if (quote.limit_down, quote.limit_up) != (state.limit_down, state.limit_up):
        return Fill(order, "price_band_changed")
    if not sell and quote.is_st:
        return Fill(order, "st")
    if quote.volume_shares is None:
        return Fill(order, "missing_auction_volume")
    if not quote.volume_shares:
        return Fill(order, "no_auction_trade")
    price = quote.price
    if price is None or not quote.limit_down <= price <= quote.limit_up:
        return Fill(order, "invalid_auction_price")
    if (sell and price == quote.limit_down) or (not sell and price == quote.limit_up):
        return Fill(order, "limit_down" if sell else "limit_up")
    if (sell and price <= intent.limit_price) or (not sell and price >= intent.limit_price):
        return Fill(order, "limit_not_crossed")
    qty = min(order.shares, int(quote.volume_shares * plan.terms.participation))
    if qty < order.shares or not sell:
        qty = qty // 100 * 100
    if not qty:
        return Fill(order, "auction_capacity_below_lot")
    gross = price * qty
    costs = _costs(plan.terms, gross, sell)
    if abs(price - intent.limit_price) * qty < costs.slippage:
        return Fill(order, "slippage_exceeds_limit")
    if sell and gross < costs.total:
        return Fill(order, "fees_exceed_proceeds")
    if not sell and gross + costs.total > order.reserved:
        raise ValueError("fill exceeds reserved cash")
    return Fill(order, None, qty, price, gross, costs)


def _mark(plan, position, state, quote, new):
    # 旧仓一旦有身份或除权冲突，即使收盘价看起来正常，也不能自动恢复同股同权。
    issue = None
    if not new and state and state.verified:
        if state.action_clear is not True:
            issue = "unresolved_corporate_action"
        elif state.reference and state.security_id == position.security_id:
            issue = _holding_issue(position, state)
        elif state.security_id and state.security_id != position.security_id:
            issue = "identity_changed"
    issue = issue or _market_issue(quote, plan.day, plan.account.mode, "auction")
    if not issue and not new:
        issue = _holding_issue(position, quote)
    if not issue and (not quote.close or not quote.limit_down <= quote.close <= quote.limit_up):
        issue = "missing_or_invalid_close"
    if issue:
        if issue in ("unresolved_corporate_action", "identity_changed", "reference_changed"):
            position = replace(position, quarantined=True)
        return position, issue
    return replace(position, mark=quote.close, marked_on=plan.day), None


def settle(plan: Plan, auctions: Mapping[str, Auction | None]) -> Settlement:
    """只裁减已封存的订单。缺证时保留拒绝原因、最后可信标价和未完成的退出意向。"""
    if not isinstance(plan, Plan) or not isinstance(auctions, Mapping):
        raise ValueError("expected frozen plan and auction mapping")
    if plan.sha256 != digest(replace(plan, sha256="")):
        raise ValueError("frozen plan mismatch")
    states = dict(plan.states)
    quotes = {code: auctions.get(code) for code in states}
    if any(q is not None and not isinstance(q, Auction) for q in quotes.values()):
        raise ValueError("invalid auction")
    before = plan.account
    held = {p.code: p for p in before.positions}
    opening_inventory = set(held)
    fills = tuple(_match(plan, o, states[o.intent.code], quotes[o.intent.code]) for o in plan.orders)
    cash = before.cash + sum(f.cash_delta for f in fills)
    pnl = ZERO
    for fill in fills:
        intent = fill.order.intent
        code = intent.code
        old = held.get(code)
        if intent.side == "sell":
            if old is None or intent.shares > old.shares:
                continue
            qty = old.shares - fill.shares
            pending = max(old.pending_exit, intent.shares) - fill.shares
            pnl += fill.gross - old.mark * fill.shares
            if qty:
                held[code] = replace(old, shares=qty, pending_exit=pending)
            else:
                del held[code]
        elif fill.shares:
            if old:
                pnl += old.mark * fill.shares - fill.gross
                held[code] = replace(old, shares=old.shares + fill.shares)
            else:
                state = states[code]
                if state is None or fill.price is None:
                    raise ValueError("new position without a state or a price")
                held[code] = Position(code, fill.shares, fill.price, None, state.security_id)
        pnl -= fill.costs.total

    issues = []
    for code, pos in sorted(held.items()):
        held[code], issue = _mark(plan, pos, states[code], quotes[code], code not in opening_inventory)
        pnl += held[code].value - pos.value
        if issue:
            issues.append((code, issue))
    positions = tuple(held[c] for c in sorted(held))
    equity = cash + sum(p.value for p in positions)
    if equity != before.equity + pnl or cash < ZERO:
        raise ValueError("cash or equity reconciliation failed")
    peak = max(before.peak, equity)
    drawdown = max(before.max_drawdown, (peak - equity) / peak)
    chain = fingerprint(
        {
            "plan": plan.sha256,
            "auctions": {k: digest(v) if v else None for k, v in quotes.items()},
            "fills": [digest(f) for f in fills],
            "positions": [digest(p) for p in positions],
            "cash": str(money(cash)),
            "equity": str(money(equity)),
        }
    )
    result = replace(
        before,
        as_of=plan.day,
        positions=positions,
        cash=cash,
        peak=peak,
        max_drawdown=drawdown,
        chain=chain,
    )
    return Settlement(plan, result, fills, tuple(issues))
