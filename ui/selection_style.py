"""Read-only quarter, signal-characteristic and holding exposure views."""
import json

import pandas as pd
import streamlit as st

from quant_core.config import PROJECT_ROOT
from ui.report_sources import parquet


DIMENSIONS = {'size':'已核准 A 股市值','mom_5':'5 日动量','mom_10':'10 日动量','mom_20':'20 日动量',
              'bp':'BP','ep':'归母 EP','sector':'申万一级行业'}
PARTS = {'common':'共同持股差','xgb_only':'XGBoost 独有','hash_only':'哈希独有的反向贡献','cost':'费用及滑点差'}


def show_style(reader,historical,key):
    panel = st.expander('行业、市值与入选因子归因', key='style-open-'+key, on_change='rerun')
    if not panel.open:
        return
    report = reader.json(json.loads((PROJECT_ROOT/'config/selection_style_release_v1.json').read_bytes()))
    if report['historical'] != historical:
        raise ValueError('风格归因与当前历史账户版本不一致')
    with panel:
        q = st.selectbox('风格归因季度',list(report['quarters']),index=list(report['quarters']).index('2026Q2'),
                         key='style-q-'+key)
        dim = st.selectbox('归因维度',list(DIMENSIONS),format_func=DIMENSIONS.get,key='style-d-'+key)
        phase = st.selectbox('风格归因起点',['全部',*range(report['phases'])],key='style-p-'+key)
        refs = report['quarters'][q]
        if phase=='全部':
            table = parquet(reader.file(refs['summary']),where='WHERE dimension=?',params=[dim])
        else:
            table = parquet(reader.file(refs['daily']),select='bucket,component,sum(amount) AS basis_points',
                            where='WHERE dimension=? AND phase=? GROUP BY bucket,component',params=[dim,phase])
            table['basis_points'] *= 10000 / refs['days']
        matrix = table.pivot_table(index='bucket',columns='component',values='basis_points',aggfunc='sum',fill_value=0.)
        matrix = matrix.reindex(columns=list(PARTS),fill_value=0.)
        matrix['净贡献'] = matrix.sum(axis=1)
        st.dataframe(matrix.rename(columns=PARTS,index={'0':'未知'}).rename_axis('分组').sort_values(
            '净贡献',ascending=False).round(3),width='stretch')
        st.caption('日均基点按估值日和起点配对。股票按实际建仓信号归组；五分位从 1（低）到 5（高）。'
                   '每个维度单独对回整个账户，两种维度的贡献不能相加。历史行业是事后分类，缺少当时可得时钟。')
        name = st.selectbox('持仓暴露账户',list(report['exposure']),key='style-account-'+key)
        stats = report['exposure'][name]
        period = pd.Period(q,freq='Q')
        bounds = [period.start_time.date(),period.end_time.date()]
        phase_filter = '' if phase=='全部' else ' AND phase=?'
        params = bounds if phase=='全部' else [*bounds,phase]
        positions = parquet(reader.file(stats['stats']),select='date,avg(market_value/equity) invested,'
                            'avg(positions) positions,avg(top5) top5,avg(stock_hhi) hhi,median(median_cap_cny) cap',
                            where='WHERE date BETWEEN ? AND ?'+phase_filter+' GROUP BY date ORDER BY date',params=params)
        if not positions.empty:
            st.caption(f"{q} · {DIMENSIONS[dim]} · {name} · 起点 {phase} · {len(positions)} 个估值日"
                       f" · 期末股票仓位 {positions.invested.iloc[-1]:.2%}")
        st.dataframe(positions.rename(columns={'date':'估值日','invested':'股票仓位','positions':'持股数','top5':'前五占股票市值',
                                               'hhi':'持股 HHI','cap':'持仓已知市值中位数（元）'}),hide_index=True,width='stretch')
        weights = parquet(reader.file(stats['weights']),select='bucket,sum(equity_weight) AS weight',
                          where='WHERE dimension=? AND date BETWEEN ? AND ?'+phase_filter+' GROUP BY bucket',
                          params=[dim,*params])
        denom = refs['phase_days'] if phase=='全部' else refs['days']
        weights['季度日均权益权重'] = weights.weight / denom
        st.dataframe(weights[['bucket','季度日均权益权重']].rename(columns={'bucket':'分组'}).replace({'分组':{'0':'未知'}}),
                     hide_index=True,width='stretch')
        ctrl = reader.json(report['inputs']['size_control'])['comparison'][0]
        interval = '，'.join(f'{w} 日 [{lo*1e4:.2f}, {hi*1e4:.2f}]' for w,(lo,hi) in ctrl['intervals'].items())
        st.write(f"市值中性化对原 XGBoost 的全期日均成本后差为 {ctrl['mean_daily_net_difference']*1e4:+.2f} 个基点。"
                 f"{q} 为 {ctrl['quarters'][q]*1e4:+.2f} 个基点。分块区间为 {interval} 个基点。")
