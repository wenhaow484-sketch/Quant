"""Version-aware result links, comparison tables and model evaluation."""
from types import SimpleNamespace
import re

import duckdb
import pandas as pd
import streamlit as st

from quant_core.backtest_contract import BacktestContract
from quant_core.lab_store import LabStore,source_pins
from quant_core.published_experiments import PublicationReader
from quant_core.workbench_factors import finance_label
from ui.report_layout import pct,section
from ui.report_sources import QualityIndex,parquet


def goto(page,selection):
    if 'experiment' in st.query_params:
        del st.query_params['experiment']
    st.query_params.update({'page':page,'result':selection})
    st.session_state['lab_route']=(page,selection)
    st.rerun()


def publications(store,*,models=False):
    choices={}
    seen=set()
    for row in store.list():
        if row['state']!='complete' or row['spec']['mode'] not in ('train','replay'):
            continue
        results=store.result(row['id'])['results']
        for i,r in enumerate(results):
            m=r['prediction']
            if models and (row['spec']['mode']!='train' or not m.get('evaluation') or m['id'] in seen):
                continue
            seen.add(m['id'])
            name=store.model_name(m['id'],m['name'])
            spec=row['spec']
            v=r['spec'][spec['sweep']] if spec['sweep'] and spec['sweep'] in r['spec'] else r['spec']['fees'].get(spec['sweep'])
            suffix=f' · {v}' if v is not None else ''
            key=f"local/{row['id']}/{i}"
            choices[key]=f"{name if models else row['name']}{suffix} · {row['id'][:7]}"
    return choices


def resolve(store,selection):
    match=re.fullmatch(r'local/([a-f0-9]{32})/(\d{1,3})',selection)
    if match is None:
        raise ValueError('实验链接中的编号无效')
    runs=store.result(match[1])['results']
    index=int(match[2])
    if index>=len(runs) or 'account' not in runs[index]:
        raise ValueError('该实验没有所选模型账户')
    return runs[index]


class LabArchive:
    def __init__(self,settings,item):
        self.reader=PublicationReader(settings)
        self.data=item['account']
        c=self.data['model']
        self.cells={c:(self.data,'',self.data['outputs']['nav']['sha256'])}
        self.plan=SimpleNamespace(phases=self.data['phases'],backtest=BacktestContract.from_record(self.data['contract']))

    def output(self,name,cell):
        return self.reader.file(self.data['outputs'][name])

    def phases(self,cell):
        rows=parquet(self.output('phase_metrics',cell),order='ORDER BY phase')
        if rows.phase.tolist()!=self.plan.phases or not rows.model.eq(cell).all():
            raise ValueError('实验账户或调仓起点不匹配')
        return rows


def data_table(df):
    st.dataframe(df,hide_index=True,width='stretch')


def model_view(settings):
    store=LabStore(settings)
    options=publications(store,models=True)
    if not options:
        return
    section('我的模型','按实际预测期限查看已发布的训练结果')
    requested=st.session_state.get('lab_model_view')
    if requested and requested not in options:
        wanted=resolve(store,requested)['prediction']['id']
        for candidate in options:
            if resolve(store,candidate)['prediction']['id']==wanted:
                st.session_state.lab_model_view=candidate
                break
    k=st.selectbox('训练版本',list(options),format_func=options.get,key='lab_model_view')
    item=resolve(store,k)
    m=item['prediction']
    name=store.model_name(m['id'],m['name'])
    st.caption(f"{name} · {m['algorithm']} · 预测 {m['horizon']} 个交易日 · {finance_label(m['release'])}")
    reader=PublicationReader(settings)
    metrics=parquet(reader.file(m['evaluation']))
    summary=metrics.groupby('stage',sort=False).agg(RankIC=('rank_ic','mean'),有效日=('rank_ic','count'),有效配对=('pairs','sum'),
        **{f'第{i}组报价收益':(f'q{i}','mean') for i in range(1,6)}).reset_index()
    summary['stage']=summary.stage.map({'validation':'验证段','diagnostic':'历史评价段'})
    data_table(summary.rename(columns={'stage':'阶段'}))
    with st.expander('训练批次与覆盖'):
        data_table(pd.DataFrame([{k:v[k] for k in ('version','cutoff','valid_from','rows')} for v in m['versions']]).rename(
            columns=dict(version='批次',cutoff='训练截止',valid_from='首次预测开盘日',rows='训练样本')))
        show_coverage(m['coverage'])
    with st.expander('逐日预测分数'):
        month=st.selectbox('预测月份',list(m['parts']),key='lab_model_month')
        paths=[str(reader.file(ref)) for ref in m['parts'][month]]
        with duckdb.connect() as con:
            days=[t[0].date() for t in con.execute('SELECT DISTINCT trade_date FROM read_parquet(?) ORDER BY 1',[paths]).fetchall()]
            day=st.selectbox('信号日',days,key='lab_model_day')
            code=st.text_input('按股票代码查询',placeholder='例如 600519.SH，留空显示前 50 名',key='lab_score_code')
            frame=con.execute('''SELECT stock_code 股票,rank 排名,score 预测分数 FROM read_parquet(?)
                WHERE trade_date=? AND (?='' OR stock_code=?) ORDER BY rank LIMIT 50''',[paths,day,code.strip(),code.strip()]).df()
            data_table(frame)
    if st.button('查看此模型的回测',key='lab_model_account'):
        goto('历史回测',k)


def show_coverage(rows):
    f=pd.DataFrame(rows)
    if not f.empty:
        f['覆盖率']=f.apply(lambda r:pct(r.valid/r.candidates) if r.candidates else '—',axis=1)
        f['stage']=f.stage.map({'train':'训练','validation':'验证','diagnostic':'历史评价'})
        data_table(f.rename(columns=dict(stage='阶段',factor='因子',candidates='候选数',valid='有效数')))


def factor_coverage_preview(store,p):
    if not p['train']<p['validation']<p['evaluation']<=p['end']:
        st.caption('请先按顺序选择训练、验证与评价日期。')
        return
    q=QualityIndex(store.settings,version=p['release'])
    if q.issues:
        st.warning('所选版本的覆盖索引待核。')
        return
    factors=[f for f in p['factors'] if f in q.compatible]
    # 信号日在收盘后计数，所属阶段按下一市场交易日的开盘决策划分。
    rows=[]
    start=max(0,q.months.index(p['train'][:7])-1)
    for month in q.months[start:]:
        if month>p['end'][:7]:
            break
        block=q.reader.json(q.parts[month]['outputs']['daily'])
        dates=block['dates']
        if len(dates)!=len(block['totals']) or any(len(block['factors'][f])!=len(dates) for f in factors):
            raise ValueError('覆盖索引的证券日计数不匹配')
        rows.extend((day,block['totals'][i],[block['factors'][f][i]['ok'] for f in factors]) for i,day in enumerate(dates))
    stages=('train','validation','diagnostic')
    counts={(stage,f):[0,0] for stage in stages for f in factors}
    for signal,next_session in zip(rows,rows[1:]):
        _,total,valid=signal
        decision=next_session[0]
        if p['train']<=decision<=p['end']:
            stage=stages[0] if decision<p['validation'] else stages[1] if decision<p['evaluation'] else stages[2]
            for f,ok in zip(factors,valid):
                tally=counts[stage,f]
                tally[0]+=total
                tally[1]+=ok
    result=[dict(stage=stage,factor=f,candidates=n,valid=v) for (stage,f),(n,v) in counts.items()]
    extras=set(p['factors'])-set(factors)
    if extras:
        for row in store.list():
            prior=row['spec']
            if (row['state']!='complete' or prior['mode'] not in ('coverage','train') or
                    any(prior[k]!=p[k] for k in ('train','validation','evaluation','end','horizon'))):
                continue
            record=store.result(row['id'])
            if record['sources']!=source_pins():
                continue
            for item in record['results']:
                published=item.get('prediction',item)
                for r in published.get('coverage',[]):
                    if r['factor'] in extras:
                        result.append(r)
                extras-={r['factor'] for r in published.get('coverage',[])}
            if not extras:
                break
        if extras:
            st.caption('自定义窗口 '+ '、'.join(sorted(extras))+' 可通过「核对区间覆盖」计算后查看。')
    st.caption(finance_label(p['release'])+' · 各阶段按决策交易日统计')
    show_coverage(result)


def compare_date(reader,left,right):
    a,b=left['account'],right['account']
    phases=sorted(set(a['phases']) & set(b['phases']))
    if not phases:
        st.info('两组没有共同调仓起点。')
        return
    ph=st.selectbox('比较起点',phases,key='lab_compare_phase')
    files=[str(reader.file(x['outputs']['holdings'])) for x in (a,b)]
    start=max(a['start'],b['start'])
    end=min(a['end'],b['end'])
    if start>end:
        st.info('两组没有共同账户日期。')
        return
    days=parquet(reader.file(a['outputs']['nav']),'date',where='WHERE phase=? AND date BETWEEN ? AND ?',params=[ph,start,end])
    d=st.selectbox('对照交易日',days.date.dt.date.tolist(),key='lab_compare_day')
    with duckdb.connect() as con:
        bags=[set(con.execute('SELECT stock_code FROM read_parquet(?) WHERE phase=? AND date=?',[file,ph,d]).fetchnumpy()['stock_code']) for file in files]
        st.write('仅左组持仓　'+('、'.join(sorted(bags[0]-bags[1])) or '无'))
        st.write('仅右组持仓　'+('、'.join(sorted(bags[1]-bags[0])) or '无'))
        models=[r['prediction'] for r in (left,right)]
        if models[0]['id']==models[1]['id']:
            st.caption('两组使用同一份股票排名。')
            return
        paths=[[str(reader.file(ref)) for ref in m['parts'].get(d.strftime('%Y-%m'),[])] for m in models]
        if all(paths) and all(m.get('evaluation') for m in models):
            result=con.execute('''SELECT a.stock_code 股票,a.rank 左组排名,b.rank 右组排名
                FROM read_parquet(?) a JOIN read_parquet(?) b USING(security_id,trade_date)
                WHERE a.trade_date=? AND a.rank<>b.rank ORDER BY abs(a.rank-b.rank) DESC,a.stock_code LIMIT 50''',
                [*paths,d]).df()
            st.caption('当日信号排名变化最大的 50 只 · 当日收盘信号供下一交易日使用')
            data_table(result)


def compare(store,rows,keys):
    reader=PublicationReader(store.settings)
    records=[]
    phase_values={}
    for row in rows:
        acc=row['account']
        ph=parquet(reader.file(acc['outputs']['phase_metrics']))
        phase_values[f'第 {len(records)+1} 组']=ph.set_index('phase').total_return*100
        p=row['spec']
        records.append({'模型':store.model_name(row['prediction']['id'],row['prediction']['name']),
            '财务版本':finance_label(p['release']) if p['mode']=='train' else '沿用预测',
            '持仓上限':p['positions'],'初始资金':p['initial_cash'],'起点数':len(ph),
            '累计收益中位数':pct(ph.total_return.median()),'最低 / 最高':pct(ph.total_return.min())+' / '+pct(ph.total_return.max()),
            '回撤中位数':pct(ph.max_drawdown.median()),'换手中位数':f'{ph.turnover.median():.2f} 倍'})
    data_table(pd.DataFrame(records))
    choice=st.selectbox('打开结果',range(len(rows)),format_func=lambda i:f"{i+1} · {records[i]['模型']}",key='lab_result_choice')
    left,right=st.columns(2)
    if left.button('查看逐日账本',key='lab_to_account'):
        goto('历史回测',keys[choice])
    if rows[choice]['prediction'].get('evaluation') and right.button('查看模型评价',key='lab_to_model'):
        goto('模型研究',keys[choice])
    if len(rows)>1:
        right_idx=st.selectbox('与第一组比较',range(1,len(rows)),format_func=lambda i:f'第 {i+1} 组',key='lab_peer')
        with st.expander('配置差异、排名与持仓',expanded=True):
            diffs=[{'参数':k,'第一组':str(v),'对照组':str(rows[right_idx]['spec'][k])} for k,v in rows[0]['spec'].items() if rows[right_idx]['spec'][k]!=v]
            if diffs:
                data_table(pd.DataFrame(diffs))
            if rows[0]['prediction'].get('coverage') and rows[right_idx]['prediction'].get('coverage'):
                base=pd.DataFrame(rows[0]['prediction']['coverage'])
                other=pd.DataFrame(rows[right_idx]['prediction']['coverage'])
                paired=base.merge(other,on=['stage','factor'],suffixes=('_a','_b'),validate='one_to_one')
                paired['有效数变化']=paired.valid_b-paired.valid_a
                paired['stage']=paired.stage.map({'train':'训练','validation':'验证','diagnostic':'历史评价'})
                st.caption('所选因子在两个版本的覆盖')
                data_table(paired.rename(columns=dict(stage='阶段',factor='因子',candidates_a='第一组候选',
                    valid_a='第一组有效',candidates_b='对照组候选',valid_b='对照组有效')))
            compare_date(reader,rows[0],rows[right_idx])
    if any(len(values)>1 for values in phase_values.values()):
        with st.expander('各调仓起点的累计收益'):
            by_phase=pd.DataFrame(phase_values).sort_index().rename_axis('调仓起点').reset_index()
            st.line_chart(by_phase,x='调仓起点',y=list(phase_values),y_label='累计收益（%）')
            data_table(by_phase)
