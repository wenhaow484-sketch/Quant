"""早期历史三表底稿和市值验收。页面始终读取已发布的独立版本。"""
import json

import pandas as pd
import streamlit as st
from ui.stock_notes import stock_frame

from quant_core.config import PROJECT_ROOT
from quant_core.early_financial_live import current
from quant_core.workbench_api import readonly_connection


def show_early_financial_inputs(reader,key='early_financial_inputs'):
    with st.expander('早期财务输入覆盖',on_change='rerun',key=key+'_open') as box:
        if not box.open:
            return
        pin=PROJECT_ROOT/'config/early_financial_release_v2.json'
        if not pin.is_file():
            st.caption('等待首个早期财务发布。')
            return
        ref=json.loads(pin.read_bytes())
        view=st.selectbox('早期财务版本',['最新已校验','冻结验收'],key=key+'_finance_version')
        if view=='最新已校验':
            report,failures,_=current(reader,ref)
        else:
            report,failures=reader.json(ref),{}
        if failures:
            st.dataframe(pd.DataFrame([{'月份':m,'财务未完成原因':reader.json(f)['reason'],
                                       '尝试时间':reader.json(f)['at']} for m,f in sorted(failures.items())]),
                         hide_index=True,width='stretch')
        history=reader.json(report['history'])
        if (report['kind']!='early_financial_coverage_release_v2' or report['research_ready'] is not False
                or history['plan_fingerprint']!=report['history_plan_fingerprint']):
            raise ValueError('早期财务发布与行情版本不符')
        rows=[{'年份':f'{y}—{int(y)+2}','应有月份':v['expected'],'已核验':len(v['completed']),
               '等待财务核验':len(v['waiting_finance']),'等待行情 Core':len(v['waiting_core'])}
              for y,v in report['stages'].items()]
        st.dataframe(pd.DataFrame(rows),hide_index=True,width='stretch')
        if not report['months']:
            return
        month=st.selectbox('财务底稿月份',sorted(report['months'],reverse=True),key=key+'_month')
        selected=report['months'][month]
        item=reader.json(selected['manifest'])
        if (item['period']!=month or item['summary']!=selected['summary']
                or history['months'][month]['core_reference']['manifest']!=item['dependencies']['core']):
            raise ValueError('财务明细与选择月份不同版')
        totals=item['summary']
        st.write(f"{totals['identity_days']:,} 个历史证券日 · 正市值 {totals['positive_cap']:,} · "
                 f"同报告期三表字段齐全 {totals['three_statements']:,} · 资产勾稽超差 {totals['balance_failed']:,}")
        st.caption('以当月历史身份日为分母。财报公告次日可用，报告期距当日最多 250 天。金额和市值为供应商事后回补，覆盖数只用于数据验收。')
        with readonly_connection() as con:
            daily=con.read_parquet(str(reader.file(item['outputs']['daily']))).order('trade_date').df()
            out=daily[['trade_date','identity_days','positive_cap','recent_report','three_statements','balance_failed',
                       'identity_unverified','same_day_conflict']].copy()
            out.columns=['交易日','历史证券日','正市值','近期已披露','三表字段齐全','资产勾稽超差','未核实身份','同日版本冲突']
            st.dataframe(out,hide_index=True,width='stretch')
            dates=daily.trade_date.dt.strftime('%Y-%m-%d').tolist()
            day=st.selectbox('核对财务缺口日期',dates,index=len(dates)-1,key=key+'_day_'+month)
            result=con.execute("""
              SELECT stock_code AS 证券代码, security_id AS 证券身份, market_cap AS 同日市值,
                     report_period AS 报告期, announced_on AS 供应商公告日, last_retrieved_at AS 实际接收,
                     total_assets-total_equity-total_liabilities AS 资产勾稽差额
              FROM read_parquet(?) WHERE trade_date=CAST(? AS DATE) AND
                  (identity_unverified OR market_cap IS NULL OR NOT isfinite(market_cap) OR market_cap<=0 OR
                   report_period IS NULL OR same_day_conflict OR net_profit IS NULL OR parent_profit IS NULL OR
                   total_assets IS NULL OR operating_cashflow IS NULL OR parent_equity IS NULL OR
                   abs(total_assets-total_equity-total_liabilities)>.031)
              ORDER BY security_id LIMIT 100
            """,[str(reader.file(item['outputs']['identity_days'])),day]).df()
        if result.empty:
            st.caption('所选日期未发现上述覆盖或勾稽缺口。')
        else:
            st.caption('按证券身份列出当天最多 100 条缺口。')
            st.dataframe(stock_frame(result),hide_index=True,width='stretch')
