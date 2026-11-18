"""开盘前冻结指令，收盘后仅按已冻结指令做全额报价模拟。"""
from copy import deepcopy
from math import floor
from types import SimpleNamespace

from .top4_portfolio import blocked, buy_quantity, positive


def empty_accounts(methods, phases, contract):
    return {f'{method}/{phase}': dict(cash=contract.initial_cash, equity=contract.initial_cash, lots={})
            for method in methods for phase in phases}


def exit_orders(accounts, session_index):
    return [dict(account=name, side='sell', security_id=identity, stock_code=lot['code'],
                 entry_units=lot['units'], due=lot['due'])
            for name, account in accounts.items() for identity, lot in account['lots'].items()
            if session_index >= lot['due']]


def entry_orders(accounts, ranked, prior_closes, session_index, contract):
    orders = []
    phase = session_index % contract.rebalance_interval
    for method, picks in ranked.items():
        account_name = f'{method}/{phase}'
        account = accounts[account_name]
        if (len(picks) > contract.max_positions or len({r[1] for r in picks}) != len(picks)
                or [r[0] for r in picks] != list(range(1, len(picks) + 1))):
            raise ValueError('invalid_shadow_ranking')
        slots = contract.max_positions - len(account['lots'])
        for rank, identity, code in picks:
            close = prior_closes.get(code)
            cap = floor(close * contract.buy_cap_multiple * 100 + 1e-8) / 100 if positive(close) else None
            units = buy_quantity(account['cash'] / contract.max_positions, cap, code, contract.execution)
            reason = ('already_held_at_order_time' if identity in account['lots'] else
                      'slot_occupied' if rank > slots else
                      'missing_prior_close_or_lot_budget' if not units else None)
            orders.append(dict(account=account_name, side='buy', security_id=identity, stock_code=code,
                               due=session_index + contract.hold_market_days, rank=rank, buy_cap=cap,
                               units=units, preopen_rejection=reason))
    return orders


def settle_accounts(previous, orders, bars, session_index, contract):
    accounts = deepcopy(previous)
    fills = []
    seen = set()
    execution = contract.execution
    for order in orders:
        name, identity, code = (order[k] for k in ('account', 'security_id', 'stock_code'))
        account = accounts[name]
        sell = order['side'] == 'sell'
        if (name, identity, order['side']) in seen or order['side'] not in ('sell', 'buy'):
            raise ValueError('invalid_or_duplicate_shadow_order')
        seen.add((name, identity, order['side']))
        lot = account['lots'].get(identity)
        if sell and (not lot or lot['code'] != code or lot['due'] > session_index):
            raise ValueError('shadow_exit_without_due_position')
        bar = SimpleNamespace(**bars[code]) if code in bars else None
        reason = order.get('preopen_rejection')
        if reason is None:
            reason = blocked(bar, execution, sell=sell, buy_cap=order.get('buy_cap'), volume_policy=contract.volume_policy)
        if reason is None and bar.security_id != identity:
            reason = 'identity_conflict'
        gross = fee = slip = 0.
        if reason is None:
            if sell:
                gross = lot['basis'] * bar.open_post / lot['entry_post']
                del account['lots'][identity]
            else:
                if lot:
                    raise ValueError('duplicate_shadow_position')
                gross = order['units'] * bar.open
                account['lots'][identity] = dict(code=code, units=order['units'], entry=session_index,
                    due=order['due'], basis=gross, entry_post=bar.open_post, mark=gross, mark_index=session_index)
            fee = execution.fee(gross, sell)
            slip = gross * execution.slippage
            delta = (gross if sell else -gross) - fee - slip
            account['cash'] += delta
        fills.append(dict(**order, status=reason or 'simulated', ordinary_open=bar.open if bar else None,
                          post_open=bar.open_post if bar else None, gross=gross, fee=fee, slippage=slip,
                          transfer_if_separate=gross*.00001))
    by_account = {name:[] for name in accounts}
    for fill in fills:
        by_account[fill['account']].append(fill)
    for name, account in accounts.items():
        stale = overdue = 0.
        for identity, lot in account['lots'].items():
            bar = bars.get(lot['code'])
            if (bar and bar['security_id'] == identity and bar['is_suspended'] is False
                    and not bar['identity_warning'] and bar['trade_status_native'] == '0'
                    and bar['open_post_verified'] and positive(bar['close_post'])):
                lot['mark'] = lot['basis'] * bar['close_post'] / lot['entry_post']
                lot['mark_index'] = session_index
            if lot['mark_index'] != session_index:
                stale += lot['mark']
            if lot['due'] <= session_index:
                overdue += lot['mark']
        equity = account['cash'] + sum(lot['mark'] for lot in account['lots'].values())
        trades = by_account[name]
        bought = sum(f['gross'] for f in trades if f['side']=='buy')
        sold = sum(f['gross'] for f in trades if f['side']=='sell')
        costs = sum(f['fee']+f['slippage'] for f in trades)
        cash_error = account['cash'] - (previous[name]['cash']-bought+sold-costs)
        stock_pnl = sum(l['mark'] for l in account['lots'].values())-sum(l['mark'] for l in previous[name]['lots'].values())+sold-bought
        equity_error = equity - (previous[name]['equity']+stock_pnl-costs)
        if (abs(cash_error)>1e-7 or abs(equity_error)>1e-7
                or account['cash'] < -1e-7 or equity <= 0 or len(account['lots']) > contract.max_positions):
            raise ValueError('shadow_account_reconciliation_failed')
        account.update(equity=equity, net_return=equity / previous[name]['equity'] - 1,
                       costs=costs, stale_value=stale, overdue_value=overdue, stock_pnl=stock_pnl,
                       cash_reconciliation_error=cash_error, equity_reconciliation_error=equity_error,
                       transfer_if_separate=sum(f['transfer_if_separate'] for f in trades))
    return accounts, fills
