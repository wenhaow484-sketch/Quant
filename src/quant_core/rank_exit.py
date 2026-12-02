"""Daily single-factor account. All order sizes and slots are fixed at the prior close."""
from dataclasses import dataclass
import math

import numpy as np
import pandas as pd

from .top4_portfolio import blocked, buy_quantity, positive, volume_diagnostic


@dataclass
class Holding:
    entry_date: object
    entry_post: float
    basis: float
    chain: str
    code: str
    mark: float
    mark_day: object


class RankAccount:
    def __init__(self, keep, size=4, capital=1_000_000., *, no_entry_months=()):
        self.keep = keep
        self.size = size
        self.initial = self.cash = capital
        self.no_entry_months = frozenset(no_entry_months)
        self.holdings = {}
        self.nav = []
        self.orders = []
        self.positions = []

    def step(self, day, signal_day, prior, picks, bars, retired, execution):
        before = self.cash
        held = set(self.holdings)
        slots = self.size - len(held)
        buy = [] if day.month in self.no_entry_months else [sid for sid in picks if sid not in held][:slots]
        budget = before / slots if slots else 0.
        sells = []
        for sid in sorted(held):
            signal = prior.get(sid)
            if signal is None or pd.isna(signal.rank) or signal.rank > self.keep:
                sells.append(sid)
        turnover = costs = 0.
        for side, identities in [('sell', sells), ('buy', buy)]:
            for sid in identities:
                bar, signal = bars.get(sid), prior.get(sid)
                rank = None if signal is None or pd.isna(signal.rank) else int(signal.rank)
                selling = side == 'sell'
                holding = self.holdings.get(sid)
                code = holding.code if signal is None else signal.stock_code
                cap = units = None
                gross = fee = slip = 0.
                if selling:
                    reason = blocked(bar, execution, sell=True, volume_policy='posttrade_only')
                    if sid in retired and day >= retired[sid]:
                        reason = 'confirmed_delisted_recovery_unknown'
                    elif bar is not None and bar.post_chain != holding.chain:
                        reason = 'unverified_adjustment_boundary'
                    if not reason:
                        gross = holding.basis * bar.open_post / holding.entry_post
                        units = gross / bar.open
                else:
                    cap = math.floor(signal.close * 103 + 1e-8) / 100 if positive(signal.close) else None
                    units = buy_quantity(budget, cap, code, execution)
                    reason = ('missing_prior_close_or_lot_budget' if not units else
                              blocked(bar, execution, sell=False, buy_cap=cap, volume_policy='posttrade_only'))
                    if sid in retired and day >= retired[sid]:
                        reason = 'confirmed_delisted_recovery_unknown'
                    if not reason:
                        gross = units * bar.open
                if not reason:
                    fee = execution.fee(gross, selling)
                    slip = gross * execution.slippage
                    self.cash += (gross if selling else -gross) - fee - slip
                    if selling:
                        del self.holdings[sid]
                    else:
                        self.holdings[sid] = Holding(day, bar.open_post, gross, bar.post_chain,
                                                     bar.stock_code, gross, day)
                    turnover += gross
                    costs += fee + slip
                diag = volume_diagnostic(bar, units, execution)
                self.orders.append(dict(date=day, signal_date=signal_day, security_id=sid, stock_code=code,
                    side=side, rank=rank, status=reason or 'simulated', gross=gross, fee=fee, slippage=slip,
                    units=units, buy_cap=cap, cash_after=self.cash, prior_cash=before, prior_slots=slots,
                    open=bar.open if bar else None, day_volume_share=diag['order_to_day_volume']))
        stale = 0.
        for sid, holding in self.holdings.items():
            bar = bars.get(sid)
            if (bar is not None and bar.post_chain == holding.chain and positive(bar.close_post)
                    and pd.notna(bar.is_suspended) and not bar.is_suspended and pd.notna(bar.identity_warning)
                    and not bar.identity_warning and bar.trade_status_native == '0'
                    and (sid not in retired or day < retired[sid])):
                holding.mark = holding.basis * bar.close_post / holding.entry_post
                holding.mark_day = day
            if holding.mark_day < day:
                stale += holding.mark
            self.positions.append(dict(date=day, security_id=sid, stock_code=holding.code, value=holding.mark,
                entry_date=holding.entry_date, mark_date=holding.mark_day))
        equity = self.cash + sum(h.mark for h in self.holdings.values())
        if self.cash < -.000001 or len(self.holdings) > self.size or not positive(equity):
            raise ValueError('现金、权益或持仓上限不符')
        self.nav.append(dict(date=day, cash=self.cash, equity=equity, stress_equity=equity - stale,
                             positions=len(self.holdings), gross_traded=turnover, costs=costs, stale_value=stale))


def reentries(orders, dates, window=5):
    """Each filled sale is paired only to the next filled buy of the same stable identity."""
    lookup = {day: i for i, day in enumerate(dates)}
    sales, rows = {}, []
    for row in orders.loc[orders.status.eq('simulated')].itertuples():
        if row.side == 'sell':
            event = dict(security_id=row.security_id, stock_code=row.stock_code, sold=row.date, rank=row.rank,
                         bought_again=pd.NaT, sessions=None, sale_cost=row.fee+row.slippage, buy_cost=None,
                         full_window=lookup[row.date]+window < len(dates))
            sales[row.security_id] = event
            rows.append(event)
        elif row.security_id in sales:
            event = sales.pop(row.security_id)
            event.update(bought_again=row.date, sessions=lookup[row.date]-lookup[event['sold']],
                         buy_cost=row.fee+row.slippage)
    frame = pd.DataFrame(rows, columns=['security_id','stock_code','sold','rank','bought_again','sessions',
                                        'sale_cost','buy_cost','full_window'])
    frame['quick'] = frame.sessions.le(window)
    frame['pair_cost'] = (frame.sale_cost + frame.buy_cost).where(frame.quick)
    return frame


def account_stats(nav, orders, initial):
    values = np.r_[initial, nav.equity.to_numpy()]
    fills = orders.loc[orders.status.eq('simulated')]
    end_equity = float(values[-1])
    stale_at_end = float(nav.stale_value.iloc[-1]) if 'stale_value' in nav.columns and len(nav) else 0.0
    end_stress_equity = (
        float(nav.stress_equity.iloc[-1])
        if 'stress_equity' in nav.columns and len(nav)
        else end_equity - stale_at_end
    )
    return dict(days=len(nav), net_return=values[-1]/initial-1,
                drawdown=float((values/np.maximum.accumulate(values)-1).min()),
                costs=float(nav.costs.sum()), sells=int(fills.side.eq('sell').sum()),
                failed=int(orders.status.ne('simulated').sum()), end_equity=end_equity,
                end_stress_equity=end_stress_equity,
                stale_share_at_end=stale_at_end / end_equity if end_equity > 0 else 0.0,
                mean_cash_weight=float((nav.cash/nav.equity).mean()))


def reconcile(nav, orders, positions, initial, size):
    """Independently rebuild cash, position counts and total value from the saved ledgers."""
    fills = orders.loc[orders.status.eq('simulated')].copy()
    fills['delta'] = fills.gross.where(fills.side.eq('sell'), -fills.gross) - fills.fee - fills.slippage
    days = pd.Index(nav.date)
    rebuilt = initial + fills.groupby('date').delta.sum().reindex(days, fill_value=0.).cumsum()
    marks = positions.groupby('date').value.sum().reindex(days, fill_value=0.)
    np.testing.assert_allclose(nav.cash, rebuilt, rtol=0, atol=.005)
    np.testing.assert_allclose(nav.equity, rebuilt+marks, rtol=0, atol=.005)
    before_count = nav.positions.shift(fill_value=0)
    buys = orders.loc[orders.side.eq('buy')].groupby('date').size().reindex(days, fill_value=0)
    if ((buys.to_numpy() > size-before_count).any() or positions.duplicated(['security_id','date']).any()
            or not orders.signal_date.lt(orders.date).all()):
        raise ValueError('订单时钟、持仓身份或可用名额不一致')
    spend = -fills.loc[fills.side.eq('buy')].groupby('date').delta.sum().reindex(days, fill_value=0)
    if (spend.to_numpy() > nav.cash.shift(fill_value=initial)+.005).any():
        raise ValueError('开盘买单使用了当日卖出款')
