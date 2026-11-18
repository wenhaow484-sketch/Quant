"""固定周期候选组合。普通价格用于订单，后复权价格用于经济价值。"""
from collections import Counter
from dataclasses import dataclass
import math

import numpy as np
import pandas as pd

from .backtest_contract import BacktestContract, Execution, SCENARIOS

INITIAL = 1_000_000.
HOLD = 20
CYCLE = HOLD + 1


@dataclass
class Position:
    code: str
    entry: int
    due: int
    shares: int
    basis: float
    adjusted_entry: float
    mark: float
    mark_index: int

    def economic_value(self, post):
        return self.basis * post / self.adjusted_entry


def positive(value):
    return pd.notna(value) and math.isfinite(value) and value > 0


def volume_diagnostic(bar, quantity, execution):
    volume = bar.volume_shares if bar else None
    valid = positive(volume)
    units_valid = quantity is not None and math.isfinite(quantity) and quantity >= 0
    reason = ('unverified_or_zero_day_volume' if not valid else
              'unverified_equivalent_units' if not units_valid else
              'daily_volume_sanity_veto' if quantity > execution.liquidity * volume else None)
    issue = ('missing_bar' if bar is None else 'missing' if pd.isna(volume) else
             'nonfinite' if not math.isfinite(volume) else 'nonpositive' if volume <= 0 else None)
    return dict(day_volume=volume, day_volume_issue=issue, bar_present=bar is not None,
        order_to_day_volume=quantity/volume if valid and units_valid else None,
        invalid_day_volume=not valid, exceeds_legacy_threshold=bool(valid and units_valid and quantity > execution.liquidity*volume),
        legacy_volume_reason=reason, legacy_threshold=execution.liquidity)


def blocked(bar, execution, *, sell, quantity=None, buy_cap=None, volume_policy='legacy_daily_veto'):
    if volume_policy not in ('legacy_daily_veto', 'posttrade_only'):
        raise ValueError('未支持的成交量规则')
    if bar is None:
        return 'missing_membership_or_bar'
    if pd.isna(bar.identity_warning) or bar.identity_warning:
        return 'identity_conflict'
    if pd.isna(bar.is_suspended):
        return 'unknown_suspension'
    if bar.is_suspended:
        return 'suspended'
    if bar.trade_status_native != '0':
        return 'unverified_trade_status'
    if not sell and (pd.isna(bar.is_st) or bar.is_st):
        return 'st_or_unknown_at_entry'
    if not positive(bar.open) or not positive(bar.open_post) or pd.isna(bar.open_post_verified) or not bar.open_post_verified:
        return 'missing_or_unverified_open'
    limit = bar.limit_down if sell else bar.limit_up
    if not positive(limit):
        return 'unknown_limit'
    # 滑点若会穿过当日限价，也不计作可执行报价。
    if sell and bar.open * (1 - max(execution.limit_buffer, execution.slippage)) <= limit + 1e-8:
        return 'at_or_near_down_limit'
    if not sell and bar.open * (1 + max(execution.limit_buffer, execution.slippage)) >= limit - 1e-8:
        return 'at_or_near_up_limit'
    if not sell and bar.open * (1 + execution.slippage) > buy_cap + 1e-8:
        return 'buy_cap'
    if volume_policy == 'legacy_daily_veto':
        return volume_diagnostic(bar, quantity, execution)['legacy_volume_reason']
    return None


def buy_quantity(budget, cap, code, execution):
    # 按上一收盘确定最高买价与数量，避免用开盘成交价倒推订单。
    if not positive(cap):
        return 0
    minimum, step = (200, 1) if code.startswith(('688', '689')) and code.endswith('.SH') else (100, 100)
    order_maximum = 100_000 if minimum == 200 else 1_000_000
    gross_cap = min(budget - execution.minimum, budget / (1 + execution.commission))
    quantity = min(order_maximum, math.floor(gross_cap / cap / step) * step)
    return quantity if quantity >= minimum else 0


def simulate(calendar, prior_day, bars, signals, strategy, phase, scenario, delisted, *, contract=None,
             diagnostics=None, intents=None, execution_on=None, schedule_calendar=None, exposures=None):
    contract = contract or BacktestContract(phase=phase, scenario=scenario, execution=SCENARIOS[scenario])
    if contract.phase != phase or contract.scenario != scenario:
        raise ValueError('调用参数与显式契约相位/情景冲突')
    execution = contract.execution
    calendar = pd.DatetimeIndex(calendar)
    schedule = calendar if schedule_calendar is None else pd.DatetimeIndex(schedule_calendar)
    if (not schedule.is_unique or not schedule.is_monotonic_increasing
            or not schedule[:len(calendar)].equals(calendar)):
        raise ValueError('估值日期必须是开仓日程日历的连续前缀')

    def due_date(offset):
        return schedule[offset] if offset < len(schedule) else pd.NaT

    cash = contract.initial_cash
    paid = 0.
    holdings = {}
    actions, nav, positions = [], [], []
    key = dict(strategy=strategy, phase=phase, scenario=scenario)
    for i, day in enumerate(calendar):
        if execution_on is not None:
            execution = execution_on(day)
        available_before_open = cash
        held_before_open = set(holdings)
        volume = fees = 0.
        today = bars.get(day, {})
        if exposures is not None:
            # 事后计算开盘股票权重。缺可信开盘报价时沿用上一估值，记录相应金额。
            stock_open = carried_mark = 0.
            for identity, position in holdings.items():
                bar = today.get(identity)
                if (bar and positive(bar.open_post) and pd.notna(bar.open_post_verified) and bar.open_post_verified
                        and pd.notna(bar.is_suspended) and not bar.is_suspended
                        and pd.notna(bar.identity_warning) and not bar.identity_warning and bar.trade_status_native == '0'
                        and (identity not in delisted or day < delisted[identity])):
                    stock_open += position.economic_value(bar.open_post)
                else:
                    stock_open += position.mark
                    carried_mark += position.mark
        for identity, holding in list(holdings.items()):
            if i < holding.due:
                continue
            bar = today.get(identity)
            if intents is not None:
                intents.append(dict(**key,date=day,signal_date=calendar[holding.entry-1] if holding.entry else prior_day,
                    due_date=due_date(holding.due),security_id=identity,stock_code=bar.stock_code if bar else holding.code,
                    side='sell',rank=None,buy_cap=None,order_units=None,exit_fraction=1.,
                    entry_units_reference=holding.shares,cash_at_order_time=available_before_open,
                    free_slots_at_order_time=contract.max_positions-len(held_before_open)))
            gross = holding.economic_value(bar.open_post) if bar and positive(bar.open_post) else None
            # 权益现金流与实际股数未知。此处折算为经济敞口对应的普通价格股数，仅作流动性压力代理。
            units = gross / bar.open if gross is not None and positive(bar.open) else None
            reason = ('confirmed_delisted_recovery_unknown' if identity in delisted and day >= delisted[identity]
                      else blocked(bar, execution, sell=True, quantity=units, volume_policy=contract.volume_policy))
            fee = slip = 0.
            if reason is None:
                fee = execution.fee(gross, True)
                slip = gross * execution.slippage
                cash += gross - fee - slip
                volume += gross
                fees += fee + slip
                del holdings[identity]
            actions.append(dict(date=day, signal_date=calendar[holding.entry - 1] if holding.entry else prior_day,
                due_date=due_date(holding.due),
                security_id=identity, stock_code=bar.stock_code if bar else holding.code,
                side='sell', status=reason or 'simulated', ordinary_open=bar.open if bar else None,
                post_open=bar.open_post if bar else None, units=units, gross=gross if reason is None else None,
                fee=fee, slippage=slip, cash_after=cash, rank=None, buy_cap=None,
                side_limit=bar.limit_down if bar else None, day_volume=bar.volume_shares if bar else None))

        complete_cycle = i + contract.hold_market_days < len(calendar)
        if i >= phase and (i - phase) % contract.rebalance_interval == 0 and (complete_cycle or contract.incomplete_cycle_policy == 'continuous'):
            signal_date = calendar[i - 1] if i else prior_day
            picks = signals.get(signal_date, [])
            budget = available_before_open / contract.max_positions
            free_slots = contract.max_positions - len(held_before_open)
            if (len(picks) > contract.max_positions or len({p[1] for p in picks}) != len(picks)
                    or [p[0] for p in picks] != list(range(1, len(picks)+1))):
                raise ValueError('信号必须是完整池已排序的前N名且身份不能重复')
            for rank, identity, code, prior_close in picks:
                bar = today.get(identity)
                cap = math.floor(prior_close * (contract.buy_cap_multiple * 100) + 1e-8) / 100 if positive(prior_close) else None
                shares = buy_quantity(budget, cap, code, execution)
                if intents is not None:
                    intents.append(dict(**key,date=day,signal_date=signal_date,
                        due_date=due_date(i+contract.hold_market_days),security_id=identity,stock_code=code,
                        side='buy',rank=rank,buy_cap=cap,order_units=shares,exit_fraction=None,
                        entry_units_reference=None,cash_at_order_time=available_before_open,
                        free_slots_at_order_time=free_slots))
                reason = ('already_held_at_order_time' if identity in held_before_open else
                          'slot_occupied' if rank > free_slots else
                          'missing_prior_close_or_lot_budget' if not shares else
                          blocked(bar, execution, sell=False, quantity=shares, buy_cap=cap, volume_policy=contract.volume_policy))
                gross = fee = slip = 0.
                if reason is None:
                    gross = shares * bar.open
                    fee = execution.fee(gross, False)
                    slip = gross * execution.slippage
                    cash -= gross + fee + slip
                    volume += gross
                    fees += fee + slip
                    holdings[identity] = Position(bar.stock_code, i, i + contract.hold_market_days, shares, gross, bar.open_post, gross, i)
                actions.append(dict(date=day, signal_date=signal_date,
                    due_date=due_date(i+contract.hold_market_days), security_id=identity, stock_code=bar.stock_code if bar else code,
                    side='buy', status=reason or 'simulated', ordinary_open=bar.open if bar else None,
                    post_open=bar.open_post if bar else None, units=shares, gross=gross if reason is None else None,
                    fee=fee, slippage=slip, cash_after=cash, rank=rank, buy_cap=cap,
                    side_limit=bar.limit_up if bar else None, day_volume=bar.volume_shares if bar else None))

        stale = overdue = locked = largest = 0.
        for identity, holding in holdings.items():
            bar = today.get(identity)
            if (bar and pd.notna(bar.is_suspended) and not bar.is_suspended and pd.notna(bar.identity_warning)
                    and not bar.identity_warning and bar.trade_status_native == '0' and positive(bar.close_post)
                    and (identity not in delisted or day < delisted[identity])):
                holding.mark = holding.economic_value(bar.close_post)
                holding.mark_index = i
                holding.code = bar.stock_code
            is_stale = holding.mark_index != i
            is_overdue = i >= holding.due
            stale += holding.mark if is_stale else 0.
            overdue += holding.mark if is_overdue else 0.
            locked += holding.mark if is_stale or is_overdue else 0.
            largest = max(largest, holding.mark)
            positions.append(dict(date=day, security_id=identity, stock_code=holding.code,
                entry_date=calendar[holding.entry], due_date=due_date(holding.due), mark_date=calendar[holding.mark_index],
                value=holding.mark, stale=is_stale, overdue=is_overdue, entry_units=holding.shares,
                entry_post=holding.adjusted_entry, entry_basis=holding.basis))
        equity = cash + sum(h.mark for h in holdings.values())
        paid += fees
        if exposures is not None:
            after_open = stock_open + available_before_open - cash - fees
            exposures.append(dict(phase=phase,date=day,open_stock_weight=after_open/(after_open+cash),
                                  carried_open_value=carried_mark))
        if cash < -1e-7 or len(holdings) > contract.max_positions or equity <= 0:
            raise ValueError('组合现金、持仓上限或净值违反约束')
        nav.append(dict(date=day, cash=cash, equity=equity, same_fills_before_cost=equity + paid,
            gross_traded=volume, costs=fees,
            positions=len(holdings), max_weight=largest / equity, stale_value=stale,
            overdue_value=overdue, locked_value=locked, stress_equity=equity - locked))
    # 全日量只写入独立诊断；posttrade_only的开盘账本完全不包含该事后字段。
    for action in actions:
        bar = bars.get(action['date'], {}).get(action['security_id'])
        diagnostic = volume_diagnostic(bar, action['units'], execution_on(action['date']) if execution_on else execution)
        reason = diagnostic['legacy_volume_reason']
        if diagnostics is not None:
            diagnostics.append({**key, **{k: action[k] for k in ('date', 'signal_date', 'due_date', 'security_id', 'stock_code', 'side', 'status', 'units')},
                **diagnostic, 'would_legacy_volume_reject': reason is not None,
                'volume_decisive_given_other_checks': reason is not None and action['status'] in ('simulated', reason),
                'amount_cny': getattr(bar, 'amount_cny', None) if bar else None,
                'trade_status_native': bar.trade_status_native if bar else None,
                'is_suspended': bar.is_suspended if bar else None,
                'is_st': bar.is_st if bar else None,
                'positive_open_with_nontrading_daily_state': bool(bar is not None and positive(bar.open)
                    and ((pd.notna(bar.is_suspended) and bar.is_suspended) or bar.trade_status_native != '0'))})
        if contract.volume_policy == 'posttrade_only':
            action.pop('day_volume')
    return tuple(pd.DataFrame(rows).assign(**key) for rows in (nav, actions, positions))


def portfolio_metrics(nav, actions, start_equity):
    values = np.r_[start_equity, nav.equity.to_numpy()]
    returns = values[1:] / values[:-1] - 1
    traded = actions.loc[actions.status.eq('simulated')]
    last = nav.iloc[-1]
    counts = Counter(f'{row.side}:{row.status}' for row in actions.itertuples(index=False))
    sells = traded.loc[traded.side.eq('sell')]
    blocked_sells = actions.loc[actions.side.eq('sell') & actions.status.ne('simulated')]
    vol = returns.std(ddof=1) if len(returns) > 1 else 0.
    return dict(total_return=values[-1]/start_equity-1, annualized_return=(values[-1]/start_equity)**(252/len(nav))-1,
        max_drawdown=float((values/np.maximum.accumulate(values)-1).min()),
        sharpe=float(np.sqrt(252)*returns.mean()/vol) if vol else None,
        turnover=float((nav.gross_traded.to_numpy()/values[:-1]).sum()/2),
        max_weight=float(nav.max_weight.max()), mean_invested_weight=float((1-nav.cash/nav.equity).mean()),
        costs=float(nav.costs.sum()), fees=float(traded.fee.sum()), slippage=float(traded.slippage.sum()),
        delayed_sales=int(sells.date.gt(sells.due_date).sum()),
        positions_with_blocked_sale=int(len(blocked_sells[['security_id', 'due_date']].drop_duplicates())),
        last_positions=int(last.positions), last_stale_value=float(last.stale_value), last_overdue_value=float(last.overdue_value),
        last_locked_value=float(last.locked_value), zero_locked_value_terminal_stress=float(last.stress_equity/start_equity-1),
        attempts=dict(counts))
