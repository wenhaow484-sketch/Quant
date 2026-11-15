"""从冻结成交、持仓、净值逐笔归因，不重跑订单。"""
import numpy as np
import pandas as pd

from .top4_portfolio import INITIAL

PATH = ['strategy', 'phase']
LOT = PATH + ['security_id', 'due_date']
DAY = PATH + ['date']


def reconcile(nav, orders, holdings, delisted, *, initial_cash=INITIAL, tolerance=1e-6):
    traded = orders.loc[orders.status.eq('simulated')].copy()
    traded['cost'] = traded.fee + traded.slippage
    traded['cash_flow'] = np.where(traded.side.eq('buy'), -traded.gross, traded.gross) - traded.cost
    flow = traded.groupby(DAY).agg(flow=('cash_flow', 'sum'), costs_from_fills=('cost', 'sum'))
    marks = holdings.groupby(DAY).agg(marks=('value', 'sum'), positions_from_marks=('security_id', 'size'))
    if holdings.duplicated(DAY + ['security_id']).any():
        raise ValueError('同日持仓身份重复')
    daily = nav.set_index(DAY).join(flow).join(marks).sort_index()
    if not daily.index.is_unique:
        raise ValueError('逐日净值键重复')
    for col in ('flow', 'costs_from_fills', 'marks', 'positions_from_marks'):
        daily[col] = daily[col].fillna(0)
    errors = pd.DataFrame({
        'cash': daily.cash - initial_cash - daily.groupby(PATH).flow.cumsum(),
        'nav': daily.equity - daily.cash - daily.marks,
        'costs': daily.costs - daily.costs_from_fills,
        'positions': daily.positions - daily.positions_from_marks,
    })
    max_error = errors.abs().max().to_dict()
    if max_error['positions']!=0 or any(n > tolerance for n in max_error.values()):
        raise ValueError(f'逐日现金、持仓或净值不平 {max_error}')

    buys = traded.loc[traded.side.eq('buy')].set_index(LOT)
    sells = traded.loc[traded.side.eq('sell')].set_index(LOT)
    if not buys.index.is_unique or not sells.index.is_unique or not sells.index.isin(buys.index).all():
        raise ValueError('模拟卖出找不到原买入')
    lots = buys[['stock_code', 'signal_date', 'date', 'gross', 'cost', 'post_open', 'units']].rename(
        columns={'date':'entry_date', 'gross':'principal', 'cost':'buy_cost', 'post_open':'entry_post'})
    lots = lots.join(sells[['date','gross','cost','signal_date']].rename(
        columns={'date':'sale_date','gross':'sale_value','cost':'sell_cost','signal_date':'frozen_sale_signal_date'}))
    terminal = daily.reset_index().groupby(PATH).date.max().rename('terminal_day')
    lots = lots.join(terminal)
    marks_by_lot = holdings.set_index(PATH + ['security_id', 'entry_date', 'date'])
    key = pd.MultiIndex.from_frame(lots.reset_index()[PATH+['security_id','entry_date','terminal_day']])
    lots[['terminal_mark','last_mark_day']] = marks_by_lot.reindex(key)[['value','mark_date']].to_numpy()
    if not lots.sale_value.isna().equals(lots.terminal_mark.notna()):
        raise ValueError('未退出仓位与期末持仓不能一一对账')
    lots['terminal_mark'] = pd.to_numeric(lots.terminal_mark)
    lots['gross_pnl'] = lots.sale_value.fillna(lots.terminal_mark) - lots.principal
    lots['cost'] = lots.buy_cost + lots.sell_cost.fillna(0)
    lots['net_pnl'] = lots.gross_pnl - lots.cost
    lots['delisted_date'] = pd.to_datetime(lots.stock_code.map(delisted))
    post_delist_sale = lots.sale_date.notna() & lots.sale_date.ge(lots.delisted_date)
    if post_delist_sale.any():
        raise ValueError('有明确摘牌证据的证券仍记录模拟卖出')
    lots['outcome'] = np.select([lots.sale_date.gt(lots.index.get_level_values('due_date')), lots.sale_date.notna(),
        lots.delisted_date.notna() & lots.terminal_day.ge(lots.delisted_date)],
        ['delayed_sale', 'on_time_sale', 'delisted_recovery_unknown'], default='open_unresolved')

    blocked = orders.loc[orders.side.eq('sell') & orders.status.ne('simulated')].copy()
    blocked['official_status'] = blocked.status.mask(blocked.date.ge(pd.to_datetime(blocked.stock_code.map(delisted))),
                                                     'confirmed_delisted_recovery_unknown')
    first = blocked.sort_values('date').drop_duplicates(LOT).set_index(LOT)
    lots = lots.join(first[['status', 'post_open']].rename(
        columns={'status':'first_sell_block', 'post_open':'blocked_open_post'}))
    lots['sell_retries'] = blocked.groupby(LOT).size().reindex(lots.index, fill_value=0)
    sale_orders = orders.loc[orders.side.eq('sell')].join(lots[['signal_date']], on=LOT, rsuffix='_verified')
    sale_orders = sale_orders.join(daily.reset_index().groupby(PATH).date.agg(['min','max']), on=PATH)
    sale_orders = sale_orders.join(buys.date.rename('bought'), on=LOT)
    bad = sale_orders.signal_date.ne(sale_orders.signal_date_verified)
    legacy_error = (sale_orders.phase.eq(0) & sale_orders.bought.eq(sale_orders['min'])
                    & sale_orders.signal_date.eq(sale_orders['max']))
    if (sale_orders.signal_date_verified.isna().any()
            or (bad & ~legacy_error).any()):
        raise ValueError('卖出信号日存在未解释的来源差异')
    max_error['known_phase0_sale_signal_rows'] = int(bad.sum())
    # 只对有可见受阻开盘报价的退出估算差额。报价反事实不进入组合损益对账。
    first_limit = lots.first_sell_block.eq('at_or_near_down_limit') & lots.blocked_open_post.gt(0)
    lots['first_limit_quote_value'] = (lots.principal * lots.blocked_open_post / lots.entry_post).where(first_limit)
    lots['value_minus_blocked_quote'] = (lots.sale_value.fillna(lots.terminal_mark) - lots.first_limit_quote_value)
    contribution = lots.groupby(PATH).net_pnl.sum()
    equity = daily.groupby(PATH).equity.last()
    max_error['lifetime'] = float((equity - initial_cash - contribution).abs().max())
    if max_error['lifetime'] > tolerance:
        raise ValueError('逐笔累计损益与期末净值不平')
    return lots.reset_index(), daily.reset_index(), blocked, max_error


def path_summaries(lots):
    records = []
    for (name, phase), part in lots.groupby(PATH):
        losses = part.loc[part.net_pnl.lt(0)].nsmallest(5, 'net_pnl')
        sum_losses = -part.net_pnl.clip(upper=0).sum()
        record = {'strategy':name, 'phase':int(phase), 'trades':len(part),
                  'gain_before_cost':float(part.gross_pnl.clip(lower=0).sum()),
                  'loss_before_cost':float(part.gross_pnl.clip(upper=0).sum()),
                  'gross_pnl':float(part.gross_pnl.sum()), 'cost':float(part.cost.sum()),
                  'net_pnl':float(part.net_pnl.sum()), 'worst_five_net_loss':float(losses.net_pnl.sum()),
                  'worst_five_share_of_losses':float(-losses.net_pnl.sum()/sum_losses) if sum_losses else None,
                  'last_unknown_marks':float(part.terminal_mark.sum())}
        record['by_outcome'] = {key: {'count':len(group), 'gross':float(group.gross_pnl.sum())}
                                for key, group in part.groupby('outcome')}
        records.append(record)
    return records
