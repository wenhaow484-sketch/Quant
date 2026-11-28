"""Read-only drilldown from quarter and security to the frozen source orders."""
import json

import pandas as pd
import streamlit as st
from ui.stock_notes import stock_frame,stock_text

from quant_core.config import PROJECT_ROOT
from ui.presentation import value_label
from ui.report_sources import parquet


LABELS = {'stock_code':'交易代码','security_id':'证券身份','common':'共同持股差','xgb_only':'XGBoost 独有',
          'hash_only':'哈希独有的反向贡献','cost':'费用及滑点差','net':'成本后收益差'}


def show_securities(reader, historical, key):
    pin = json.loads((PROJECT_ROOT/'config/security_attribution_release_v1.json').read_bytes())
    report = reader.json(pin)
    if report['historical'] != historical or report['arms'] != ['XGBoost','IdentityHash']:
        raise ValueError('逐股归因与当前历史对照不同版')
    with st.expander('逐股盈亏与原始订单'):
        quarters = report['quarters']
        table = pd.DataFrame({q:v['basis_points'] for q,v in quarters.items()}).T
        st.dataframe(table[list(LABELS)[2:]].rename(columns=LABELS).round(3).rename_axis('季度'),
                     width='stretch')
        st.caption('单位为同日、同起点配对后的日均基点。有开盘成交时，前收盘至开盘、开盘至收盘分别匹配双方持股。')
        q = st.selectbox('逐股归因季度',list(quarters),index=list(quarters).index('2026Q2'),key='sq-'+key)
        v = quarters[q]
        phase = st.selectbox('逐股归因起点',['全部']+list(range(v['phase_days']//v['days'])),key='sp-'+key)
        if phase=='全部':
            stocks = parquet(reader.file(v['stocks']))
        else:
            cols = ','.join(f'sum({a})*10000/{int(v["days"])} AS {a}' for a in ('common','xgb_only','hash_only','cost','net'))
            stocks = parquet(reader.file(v['details']),select='security_id,last(stock_code ORDER BY date) stock_code,'+cols,
                             where='WHERE phase=? GROUP BY security_id',params=[phase])
        stocks = stocks.assign(magnitude=stocks.net.abs()).sort_values(
            ['magnitude','security_id'],ascending=[False,True]).reset_index(drop=True)
        if stocks.empty:
            st.info('该季度起点没有股票敞口。')
            return
        shown = stocks.head(30)
        grid_key=f'stocks-{key}-{q}-{phase}'
        symbol_key=f'sid-{key}-{q}-{phase}'
        scope='全部起点' if phase=='全部' else f'起点 {phase}'
        st.caption(f'{q} · {scope} · 共 {len(stocks):,} 只证券，表中按贡献绝对值展示前 30 只。')
        def select_from_table():
            indexes=st.session_state[grid_key]['selection']['rows']
            if indexes:
                st.session_state[symbol_key]=shown.security_id.iloc[indexes[0]]
        st.dataframe(stock_frame(shown[list(LABELS)].rename(columns=LABELS).round(4)),key=grid_key,selection_mode='single-row',
                     on_select=select_from_table,hide_index=True,width='stretch')
        symbol = st.selectbox('核对证券身份',stocks.security_id.tolist(),key=symbol_key,format_func=stock_text)
        filters = 'WHERE security_id=?'
        params = [symbol]
        if phase!='全部':
            filters += ' AND phase=?'
            params.append(phase)
        details = parquet(reader.file(v['details']),where=filters,params=params,order='ORDER BY date,phase')
        st.caption(f'{q} · {stock_text(symbol)} · {len(details)} 条逐日起点持股记录 · 下表市值与成交净流入为元')
        st.dataframe(details[['date','phase','prior_x','value_x','flow_x','gross_cny_x','prior_h','value_h','flow_h','gross_cny_h']].rename(
            columns=dict(date='估值日',phase='起点',prior_x='模型昨收市值',value_x='模型收盘市值',flow_x='模型卖减买',
                         gross_cny_x='模型持股盈亏',prior_h='哈希昨收市值',value_h='哈希收盘市值',flow_h='哈希卖减买',
                         gross_cny_h='哈希持股盈亏')),hide_index=True,width='stretch')
        orders=[]
        for name,ref in report['order_refs'].items():
            orders.append(parquet(reader.file(ref),where=filters,params=params).assign(method=name))
        actions = pd.concat(orders,ignore_index=True).sort_values(['date','phase','method','side'])
        actions['原因'] = actions.status.map(lambda code:value_label('status',code))
        st.write(f'{stock_text(symbol)} 原始订单 · 全窗口共 {len(actions)} 笔')
        st.dataframe(actions[['method','date','phase','side','原因','units','ordinary_open','buy_cap','gross','fee','slippage']].rename(
            columns=dict(method='方法',date='订单日',phase='起点',side='方向',units='数量',ordinary_open='普通开盘报价',
                         buy_cap='最高买价',gross='模拟成交金额',fee='费用',slippage='滑点')),hide_index=True,width='stretch')
        rejects = parquet(reader.file(v['blocked']),where=('' if phase=='全部' else 'WHERE phase=?'),
                         params=[] if phase=='全部' else [phase])
        summary = rejects.groupby('method').agg(未成交单=('status','size'),买入报价可评价=('quoted_buy_pnl','count'),
                      买入报价盈亏元=('quoted_buy_pnl',lambda a:a.sum(min_count=1)),
                      延迟退出可评价=('delayed_exit_vs_quote','count'),
                      延迟退出报价差元=('delayed_exit_vs_quote',lambda a:a.sum(min_count=1)))
        st.dataframe(summary.rename_axis('方法'),width='stretch')
        st.caption('报价情景按拒买单的计划股数或受阻卖单的到期报价计算，跨起点金额合计。未知报价留空。逐日净收益只计实际模拟成交。')
        one = rejects.loc[rejects.security_id.eq(symbol)]
        if len(one):
            st.dataframe(one[['method','date','phase','side','status','units','realized','quote_return',
                             'quoted_buy_pnl','delayed_exit_vs_quote']].rename(columns={'status':'原始拒单原因','realized':'报价实现日',
                             'quoted_buy_pnl':'拒买报价盈亏','delayed_exit_vs_quote':'延迟退出报价差'}),hide_index=True,width='stretch')
