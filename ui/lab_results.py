"""Version-aware result links, comparison tables and model evaluation."""
from types import SimpleNamespace
from functools import partial

import pandas as pd
import streamlit as st
from quant_core.workbench import accounts as account_data

from quant_core.backtest_contract import BacktestContract
from quant_core.lab_store import LabStore,source_pins
from quant_core.lab_spec import resolved
from quant_core.infra.publication import PublicationReader
from quant_core.workbench_factors import finance_label
from ui.report_layout import pct
from ui.record_names import rename_button
from quant_core.workbench.reports import cached_quality_index, parquet
from ui.study_catalog import FROZEN, cached_catalog, frozen_group, local_date, study_issues, study_meta, study_picker
from ui.view_state import disclosure, remember, saved, select, text_field
from ui.lab_methods import benchmark_view
from ui.components import research_evidence
from quant_core.workbench.studies import capacity_label
from ui.stock_notes import stock_frame


def goto(page,selection,*,accounts_panel=False):
    params = {'page':'实验与回测','view':'model' if page=='模型研究' else 'account','result':selection}
    if accounts_panel:
        params['panel']='accounts'
    st.query_params.from_dict(params)
    st.session_state['lab_route']=(page,selection)
    st.rerun()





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
        rows=account_data.metrics(self.output('phase_metrics',cell))
        if rows.phase.tolist()!=self.plan.phases or not rows.model.eq(cell).all():
            raise ValueError('实验账户或调仓起点不匹配')
        return rows


def data_table(df):
    st.dataframe(stock_frame(df),hide_index=True,width='stretch')


def performance_table(frame):
    formats={key:'{:.4f}' for key in ('IC','RankIC','平均 IC','平均 RankIC') if key in frame}
    formats.update({key:'{:.2%}' for key in frame if key.endswith('组报价收益')})
    method = '逐日比较股票分数与后续报价收益，再按阶段取平均。'
    columns = {
        field: st.column_config.NumberColumn('日均 ' + field.removeprefix('平均 '), help=method)
        for field in frame if field in ('IC', 'RankIC', '平均 IC', '平均 RankIC')
    }
    st.dataframe(frame.style.format(formats, na_rep=''), column_config=columns,
                 hide_index=True, width='stretch')


def model_view(settings,*,context=None,catalog=None):
    from quant_core.workbench.reports import Archive

    store = LabStore(settings)
    catalog = catalog or cached_catalog(store)
    target = context or catalog.target(st.session_state.pop('_open_result', None))
    second = st
    if context:
        study = target['study']
    else:
        with st.container(key='model_filters'):
            groups = st.container()
            first,second = st.columns(2)
        study = study_picker(catalog, 'models', target, host=first, group_host=groups)
    if not study:
        return
    scope = 'models/' + study
    archive = Archive(settings, study) if study in FROZEN else None
    choices = ({cell: cell + ' · XGBoost · 20 日' for cell in archive.cells}
               if archive else catalog.model_entries(study))
    if not choices:
        study_meta(catalog, study)
        st.info('此实验还没有可查看的训练版本。')
        return
    mid = target['model'] if context else select(store,scope,'model','训练版本',choices,labeler=choices.get,
                                                 force=target.get('model'),host=second,mutable_labels=True)
    study_issues(catalog, study)
    model = None
    cell = None
    if archive:
        cell = mid
        account_link = f'frozen/{study}/{mid}'
    else:
        model = catalog.models[mid]
        m = model['prediction']
        links = list(catalog.account_labels(study,mid))
        previous = saved(store,scope+'/'+mid).get('account') or saved(store,'backtest/' + study + '/' + mid).get('account')
        account_link = target.get('anchor') or target.get('link') or (previous if previous in links else links[0])
        if target.get('link'):
            remember(store,scope+'/'+mid,account=account_link)
        if m.get('frozen_cell'):
            cell = m['frozen_cell']
            archive = Archive(settings, frozen_group(cell))
        if model['owner'] != study and model['owner'] in catalog.studies:
            st.caption('模型来源 · ' + catalog.studies[model['owner']]['name'])
    if st.query_params.get('result') and st.query_params.get('result') != account_link:
        st.query_params.from_dict({'page':'实验与回测','view':'model','result':account_link})
    from ui.training_details import show_training
    scope += '/' + mid
    summary_host = st.container()
    if model and model['prediction'].get('algorithm')=='SingleFactor':
        from ui.factor_explanation import show_model_explanation
        show_model_explanation(catalog,model)
    with st.container(key='training_views'):
        nav, manage = st.columns([4,1], vertical_alignment='center')
    panels = ['预测表现','关联账户','版本配置']
    if catalog.rank_links(study,mid):
        panels.insert(1,'盘后选股')
    panel = select(store, scope, 'panel', '训练版本视图', panels,
                   kind='radio', label_visibility='collapsed', host=nav,
                   force='关联账户' if st.session_state.pop('open_accounts_panel',False) else None)
    if st.query_params.get('panel')=='accounts' and panel!='关联账户':
        del st.query_params['panel']
    if model and not archive:
        rename_button(manage, '训练版本', mid, model['name'], partial(store.rename_model, mid))
    rank_version = bool(model and model['prediction'].get('kind')=='rank_exit_scoring_v1')
    if rank_version:
        from ui.rank_factor_study import show_config, show_evaluation, show_scores
        with summary_host:
            st.caption('单因子排序 · 因子检验期限 20 个交易日 · 收盘评分至 '+m['closing_scores']['through'])
        if panel=='版本配置':
            show_config(m)
            return
        if panel=='预测表现':
            show_evaluation(m)
            return
        if panel=='盘后选股':
            show_scores(PublicationReader(settings),m)
            return
    else:
        show_training(catalog, summary_host, model=model, archive=archive, cell=cell, details=panel=='版本配置')
    if panel == '盘后选股':
        from ui.closing_selection import closing_picks
        closing_picks(settings)
        return
    if panel == '版本配置':
        if archive:
            st.caption('冻结模型 · 归档登记 ' + local_date(archive.registered_at))
        else:
            st.caption(finance_label(m['release'])+' · '+model['clock']+' '+local_date(model['created'],True))
            coverage = disclosure(store,scope,'coverage_open','评分样本覆盖')
            if coverage.open:
                with coverage:
                    show_coverage(m['coverage'])
        return
    if panel == '关联账户':
        if study in FROZEN:
            contract = archive.plan.backtest
            labels = {account_link:f'持仓 {contract.max_positions} 只 · {contract.initial_cash/10000:g} 万元 · 基础成本'}
        else:
            labels = catalog.account_labels(study,mid)
        keys=list(labels)
        linked = catalog.rank_links(study,mid)
        st.caption(f'关联回测账户 · {len(keys)} 个')
        if linked and not rank_version:
            st.write('各账户共用每日收盘的低成交金额评分。固定持有账户使用 20 项因子齐全的股票池。'
                     '每日排名退出账户在各自可交易范围内，对有低成交金额分数的股票排名。')
        if len(keys)>8:
            from ui.research_lab import page_rows
            query=st.text_input('查找此版本的回测账户',key='find_account_'+mid).strip().casefold()
            keys=page_rows([k for k in keys if query in labels[k].casefold()],'accounts_'+mid,query)
        if not keys:
            st.info('没有匹配的回测账户。')
        for link in keys:
            if st.button(labels[link],key='model_account_'+link,width='stretch'):
                goto('历史回测',link)
            if linked:
                if link in linked:
                    period = linked[link]['period']
                else:
                    spec = catalog.accounts[link]['item']['spec']
                    period = f"{spec['start']} 至 {spec['stop']} · 每 {spec['interval']} 个交易日重选"
                st.caption(period)
        return
    if archive:
        stages = ['diagnostic', 'validation'] if frozen_group(cell) == 'price_volume_v1' else ['diagnostic']
        stage = select(store, scope, 'stage', '冻结模型评价阶段', stages,
                       labeler=lambda s: '验证段' if s == 'validation' else '历史评价段')
        df = archive.model_results(stage)
        if not df.empty:
            performance_table(df.loc[df.model.eq(cell), ['ic','rank_ic','pairs','valid','q1','q2','q3','q4','q5']].rename(
                columns=dict(ic='平均 IC',rank_ic='平均 RankIC',pairs='有效配对',valid='有效日',**{f'q{i}':f'第{i}组报价收益' for i in range(1,6)})))
        else:
            st.info('所选阶段没有已发布的评价记录。')
        scores = disclosure(store, scope, 'scores_open', '逐日预测分数')
        if scores.open:
            with scores:
                run, prefix, digest = archive.cells[cell]
                parts = {}
                for name, ref in run['outputs'].items():
                    if name.startswith(prefix+'predictions_') and name.endswith('.parquet'):
                        parts.setdefault(name[-15:-8], []).append(ref)
                feature_model = next(f for f in archive.plan.models if cell == f.name or cell.startswith(f.name+'_'))
                frozen = dict(id=digest, factors=list(feature_model.feature_names), horizon=20, parts=parts)
                account = (catalog.accounts[account_link]['item']['account'] if account_link in catalog.accounts
                           else {'outputs': {'orders': run['outputs'][prefix+'orders.parquet']}})
                daily_scores(store, scope, archive.reader, frozen, account,
                             (archive.plan.inputs, run['feature_audit']), frozen_contract=archive.plan.backtest.record())
        return
    reader=PublicationReader(settings)
    metrics=parquet(reader.file(m['evaluation']))
    summary=metrics.groupby('stage',sort=False).agg(**({'IC':('ic','mean')} if 'ic' in metrics else {}),RankIC=('rank_ic','mean'),有效日=('rank_ic','count'),有效配对=('pairs','sum'),
        **{f'第{i}组报价收益':(f'q{i}','mean') for i in range(1,6)}).reset_index()
    summary['stage']=summary.stage.map({'validation':'验证段','diagnostic':'历史评价段'})
    performance_table(summary.rename(columns={'stage':'阶段'}))
    scores=disclosure(store,scope,'scores_open','逐日预测分数')
    if scores.open:
        with scores:
            from quant_core.security_day import local_sources
            from quant_core.workbench.reports import SOURCE_ERRORS, source_issue
            source = catalog.accounts.get(model['source'])
            sources, windows, formulas, mining = None, None, None, None
            if source is not None:
                try:
                    record = store.result(source['run'])
                    sources = local_sources(reader, record)
                    windows = record.get('window_index')
                    formulas = record['sources'].get('market_formulas')
                    mining = record['sources'].get('factor_mining')
                except SOURCE_ERRORS as exc:
                    st.warning('个股输入来源待核 · ' + source_issue(exc))
            else:
                st.warning('原训练登记缺档，个股输入来源待核。')
            daily_scores(store, scope, reader, m, catalog.accounts[account_link]['item']['account'],
                         sources, windows=windows, formulas=formulas,mining=mining)


def daily_scores(store,scope,reader,model,account,sources,*,windows=None,frozen_contract=None,formulas=None,mining=None):
    from ui.security_day import frozen_daily_ranks, score_days, score_table
    month=select(store,scope,'month','预测月份',model['parts'])
    files=tuple((str(reader.file(ref)),ref['sha256']) for ref in model['parts'][month])
    days=score_days(files)
    if not days:
        st.info('此月未发布预测分数。')
        return
    day=select(store,scope+'/'+month,'day','信号日',days)
    code=text_field(store,scope,'stock','按股票代码查询',placeholder='例如 600519.SH，留空显示前 50 名').strip().upper()
    if code:
        from ui.components import stock_code
        try:
            code = stock_code(code)
        except ValueError as exc:
            st.info(str(exc))
            return
    replayed_rank = None
    if frozen_contract:
        table = frozen_daily_ranks(files, day, frozen_contract)
        table = table.loc[table.stock_code.eq(code)] if code else table.head(50)
        if code and not table.empty:
            replayed_rank = int(table.iloc[0]['rank'])
        st.caption('此档案按完整当日分数和原回测契约复算排名。')
    else:
        table = score_table(files, day, code)
    data_table(table.rename(columns=dict(stock_code='股票',rank='排名',score='预测分数')))
    if code and sources is not None:
        from ui.security_day import render_security_day
        render_security_day(reader, model, account, day, code, *sources, windows=windows,
                            replayed_rank=replayed_rank, formulas=formulas,mining=mining)
    elif not code and sources is not None:
        st.caption('输入完整证券代码可展开证券日透视，核对原始因子、财报披露及所选账户的订单。')


def show_coverage(rows):
    f=pd.DataFrame(rows)
    if not f.empty:
        f['覆盖率']=f.apply(lambda r:pct(r.valid/r.candidates) if r.candidates else '—',axis=1)
        f['stage']=f.stage.map({'train':'训练','validation':'验证','diagnostic':'历史评价'})
        data_table(f.rename(columns=dict(stage='阶段',factor='因子',candidates='最终评分数',valid='评分池有效数',
                                         entry_candidates='当日可入池累计数',entry_factor_valid='入池中因子可用数')))


def factor_coverage_preview(store,p):
    if not p['train']<p['validation']<p['evaluation']<=p['end']:
        st.caption('请先按顺序选择训练、验证与评价日期。')
        return
    if p.get('candidate_policy') in ('selected_factors','complete_factors'):
        for row in store.list():
            prior=resolved(row['spec'])
            if (row['state']=='complete' and prior['mode'] in ('train','coverage') and all(prior[k]==p[k]
                    for k in ('factors','candidate_policy','release','train','validation','evaluation','end','horizon'))):
                record=store.result(row['id'])
                if record['sources']==store.input_pins(prior):
                    for item in record['results']:
                        published=item.get('prediction',item)
                        if published.get('release')==p['release'] and 'coverage' in published:
                            show_coverage(published['coverage'])
                            return
        st.caption('用「核对区间覆盖」生成所选因子在本配置下的可入池数、可用数与最终评分数。')
        return
    q=cached_quality_index(store.settings,version=p['release'])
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
            if record['sources']!=source_pins(prior['factors']) or prior.get('candidate_policy','frozen_momentum')!='frozen_momentum':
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


def compare_date(reader,left,right,store,scope):
    a,b=left['account'],right['account']
    phases=sorted(set(a['phases']) & set(b['phases']))
    if not phases:
        st.info('两组没有共同调仓起点。')
        return
    ph=select(store,scope,'phase','比较起点',phases)
    files=[str(reader.file(x['outputs']['holdings'])) for x in (a,b)]
    days=account_data.common_days(reader,(a,b),ph)
    if days.empty:
        st.info('两组没有共同账户日期。')
        return
    d=select(store,scope+'/'+str(ph),'day','对照交易日',sorted(days.date.dt.strftime('%Y-%m-%d')))
    bags=account_data.holdings(files,ph,d)
    st.write('仅左组持仓　'+('、'.join(sorted(bags[0]-bags[1])) or '无'))
    st.write('仅右组持仓　'+('、'.join(sorted(bags[1]-bags[0])) or '无'))
    models=[r['prediction'] for r in (left,right)]
    if models[0]['id']==models[1]['id']:
        st.caption('两组使用同一份股票排名。')
        return
    paths=[[str(reader.file(ref)) for ref in m['parts'].get(d[:7],[])] for m in models]
    if all(paths) and all(m.get('evaluation') for m in models):
        result=account_data.rank_changes(paths,d)
        st.caption('当日信号排名变化最大的 50 只 · 当日收盘信号供下一交易日使用')
        data_table(result)


def compare(catalog,rows,keys):
    store=catalog.store
    scope='compare/'+'/'.join(keys)
    reader=PublicationReader(store.settings)
    records=[]
    phase_values={}
    groups = [catalog.group_label(key, i) for i,key in enumerate(keys)]
    for group,row in zip(groups,rows):
        acc=row['account']
        ph=parquet(reader.file(acc['outputs']['phase_metrics']))
        phase_values[group]=ph.set_index('phase').total_return*100
        p=row['spec']
        records.append({'回测账户':group,'模型':catalog.models[row['prediction']['id']]['name'],
            '财务版本':finance_label(p['release']) if p['mode']=='train' else '沿用预测',
            '持仓上限':p['positions'],'初始资金':p['initial_cash'],'起点数':len(ph),
            '回测开始':acc['start'],'回测结束':acc['end'],
            '累计收益中位数':pct(ph.total_return.median()),'最低 / 最高':pct(ph.total_return.min())+' / '+pct(ph.total_return.max()),
            '回撤中位数':pct(ph.max_drawdown.median()),'换手中位数':f'{ph.turnover.median():.2f} 倍'})
        if acc.get('benchmark'):
            excess=account_data.benchmark_totals(reader.file(acc['benchmark']['metrics']))
            records[-1].update(基准=acc['benchmark']['code'],相对净值收益中位数=pct(excess.relative_return.median()),
                               跟踪误差中位数=pct(excess.tracking_error.median()),信息比率中位数=excess.information_ratio.median())
    spans=sorted({f"{r['account']['start']} 至 {r['account']['end']}" for r in rows})
    research_evidence(version=" · ".join(r["account"]["outputs"]["nav"]["sha256"][:10] for r in rows),
        sample=spans[0] if len(spans)==1 else "区间不同，按下表分开查看",
        capacity=" / ".join(sorted({capacity_label(r["account"]["contract"]) for r in rows})),
        benchmark=" / ".join(sorted({(r["account"].get("benchmark") or {}).get("code","未设置") for r in rows})),
        mode="历史账户")
    data_table(pd.DataFrame(records))
    choice=select(store,scope,'case','打开结果',range(len(rows)),
                  labeler=lambda i:f"{records[i]['模型']} · 持仓 {records[i]['持仓上限']} 只 · {groups[i]}", mutable_labels=True)
    left,right=st.columns(2)
    if left.button('查看逐日账本',key='lab_to_account'):
        goto('历史回测',keys[choice])
    if rows[choice]['prediction'].get('evaluation') and right.button('查看模型评价',key='lab_to_model'):
        goto('模型研究',keys[choice])
    benchmark_view(reader,rows[choice]['account'],keys[choice],store)
    if len(rows)>1:
        right_idx=select(store,scope,'against','与第一组比较',range(1,len(rows)),labeler=groups.__getitem__,mutable_labels=True)
        with disclosure(store,scope,'diff_open','配置差异、排名与持仓',True):
            left_spec,right_spec=resolved(rows[0]['spec']),resolved(rows[right_idx]['spec'])
            diffs=[{'参数':k,'第一组':str(v),'对照组':str(right_spec[k])} for k,v in left_spec.items() if right_spec[k]!=v]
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
            compare_date(reader,rows[0],rows[right_idx],store,scope+'/'+str(right_idx))
        dates={(row['account']['start'],row['account']['end']) for row in rows}
        common_phases=sorted(set.intersection(*(set(row['account']['phases']) for row in rows)))
        if len(dates)==1 and common_phases:
            phase=select(store,scope,'curve_phase','净值比较起点',common_phases)
            curves={}
            for group,row in zip(groups,rows):
                nav=account_data.phase_rows(reader.file(row['account']['outputs']['nav']),phase,ordered=True)
                curves[group]=nav.set_index('date').equity/row['spec']['initial_cash']
            st.line_chart(pd.DataFrame(curves))
            st.caption('同日期、同调仓起点，净值均以各账户期初资金为 1。')
    if any(len(values)>1 for values in phase_values.values()):
        with disclosure(store,scope,'phases_open','各调仓起点的累计收益'):
            by_phase=pd.DataFrame(phase_values).sort_index().rename_axis('调仓起点').reset_index()
            st.line_chart(by_phase,x='调仓起点',y=list(phase_values),y_label='累计收益（%）')
            data_table(by_phase)
