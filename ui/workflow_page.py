"""Research question -> factor evidence -> typed experiment/portfolio views."""
from datetime import date
import json
from types import SimpleNamespace

import duckdb
import pandas as pd
import plotly.express as px
import streamlit as st

from quant_core.factor_diagnostics import make_request, read_diagnostic, run_diagnostic
from quant_core.factor_registry import FACTOR_IDS, NAMES, factor_record
from quant_core.published_experiments import PublishedStudy, research_sources
from quant_core.research_workflow import WorkflowStore, import_payload
from ui.components import WORKFLOW_PAGES, context, detail, field, jump, summary, table, chart, save_context
from ui.presentation import percent, money

STATES = dict(queued='排队',running='运行中',complete='完成',failed='失败',blocked='阻断')


def task_choice(store):
    tasks = {item['research_id']:item for item in store.tasks()}
    key = field('workflow_task',st.selectbox,'当前研究任务','',options=['',*tasks],
                format_func=lambda value: tasks[value]['proposal']['question'][:70] if value else '新建 / 暂未关联任务')
    return tasks.get(key)


def study_choice(settings, *, required=True):
    sources = research_sources()
    key = field('workflow_source',st.selectbox,'冻结实验来源',next(iter(sources)),options=list(sources),
                format_func=lambda value:sources[value]['title'])
    if not required:
        return key, None
    with st.spinner('校验所选发布清单、输入与输出哈希…'):
        study = PublishedStudy(settings,sources[key]['comparison'])
    return key, study


def proposal_form(store, current):
    previous = current['proposal'] if current else {}
    with st.form('research_proposal_form'):
        question = st.text_input('研究问题',previous.get('question',''),max_chars=300)
        hypothesis = st.text_area('可检验假设',previous.get('hypothesis',''),max_chars=4000)
        mechanism = st.text_area('预期机制',previous.get('mechanism',''),max_chars=4000)
        horizon = st.number_input('预测周期（市场日）',1,252,previous.get('horizon',20))
        origin = st.selectbox('提案编写来源',['user','codex','structured_proposal'],
                             index=['user','codex','structured_proposal'].index(previous.get('origin','user')),
                             format_func={'user':'用户','codex':'Codex辅助整理','structured_proposal':'结构化提案'}.get)
        options = list(FACTOR_IDS)+[f['factor_id'] for f in store.factors()]
        options += [f for f in previous.get('factor_ids',[]) if f not in options]
        factors = st.multiselect('所需因子',options,default=previous.get('factor_ids',['realized_vol_20']),format_func=lambda key:NAMES.get(key,key))
        data = st.text_area('所需数据（每行一项）','\n'.join(previous.get('data_requirements',['已冻结后复权价格、市场日历、状态与20日收益标签'])))
        next_step = st.text_input('建议下一步',previous.get('next_step','检查因子数据，显式运行单因子诊断，再核对模型与组合证据'))
        links = st.multiselect('关联已有历史证据',list(research_sources()),
            default=list(dict.fromkeys(link['source_id'] for link in previous.get('evidence',[]))),
            format_func=lambda key:research_sources()[key]['title'])
        st.caption('关联已有实验将标为历史补录，不是预注册；本入口没有LLM服务调用。')
        with st.expander('资料与原文观点（可选）'):
            st.caption('公开时间未知填 null。原文支持的观点与额外推导分别填写；本地引用只保存文字，不自动读取文件。')
            raw_sources = st.text_area('资料条目 JSON',json.dumps(previous.get('sources',[]),ensure_ascii=False,indent=2),height=170)
            st.code('{"title":"资料标题","url":null,"content_ref":null,"published_at":null,"supported_claim":"原文支持的观点","extra_inference":"额外推导，待验证"}',language='json')
        save = st.form_submit_button('保存研究任务新版本')
    if save:
        proposal = dict(schema_version=1,question=question,hypothesis=hypothesis,mechanism=mechanism,horizon=horizon,
            origin=origin,sources=json.loads(raw_sources),data_requirements=data.splitlines(),factor_ids=factors,
            evaluations=['single_factor','model_increment','portfolio'],
            evidence=[dict(source_id=key,type=kind) for key in links for kind in ('model_increment','portfolio')],next_step=next_step)
        context()['workflow_task'] = store.save(proposal,current['research_id'] if current else None,
                                                current['version'] if current else None)
        st.rerun()


def tasks_page(settings, store):
    st.header(WORKFLOW_PAGES[0])
    summary('**从问题开始，逐层检查证据。** 资料或想法 → 因子和数据 → 单因子诊断 → 模型增量 → 成本后组合。',
            '这里只接收结构化提案；没有新增LLM付费调用。历史补录不会变成过去的预注册或真实前瞻。')
    current = task_choice(store)
    if current:
        st.text(current['proposal']['question'])
        jobs = store.jobs(current['research_id'])
        latest = next((j for j in jobs if j['request']['research_version']==current['version']),None)
        a,b,c = st.columns(3)
        a.metric('记录版本',str(current['version']))
        b.metric('本版本诊断状态',('已生成报告 · 打开核验' if latest['state']=='complete' else STATES[latest['state']]) if latest else '尚未评价')
        c.metric('记录类别','历史补录 / 关联已有证据' if current['classification']=='historical_backfill' else '研究提案（未预注册）')
        st.caption(f"实际创建 {current['created_at']} · 本版导入 {current['imported_at']}")
        st.text('假设：'+current['proposal']['hypothesis'])
        st.text('所需数据：'+'；'.join(current['proposal']['data_requirements']))
        st.text('所需因子：'+'、'.join(NAMES.get(f,f+'（待审核或数据不足）') for f in current['proposal']['factor_ids']))
        st.text('下一步：'+current['proposal']['next_step'])
        if latest and latest['reason']:
            st.warning(latest['reason'])
        if st.button('查看因子与诊断',type='primary'):
            source={'workflow_source':current['evidence'][0]['source_id']} if current['evidence'] else {}
            jump(WORKFLOW_PAGES[1],workflow_factor=current['proposal']['factor_ids'][0],**source)
        links={link['source_id']:link['reference'] for link in current['evidence']}
        if links:
            source=field('task_evidence',st.selectbox,'已关联的历史实验',next(iter(links)),options=list(links),
                         format_func=lambda key:research_sources().get(key,{}).get('title',key))
            if st.button('查看关联模型与组合证据'):
                jump(WORKFLOW_PAGES[2],workflow_source=source,workflow_expected_source=links[source])
        else:
            st.info('本研究尚未关联已有实验。可在下方编辑记录，明确选择历史证据。')
        st.download_button('导出结构化研究提案',json.dumps(store.export(current['research_id']),ensure_ascii=False,indent=2).encode('utf-8'),
                           file_name='research_proposal.json',mime='application/json')
        with detail('任务、资料及证据来源',technical=True):
            st.json({k:v for k,v in current.items() if k != 'payload'},expanded=False)
    with st.expander('编辑研究任务' if current else '新建研究任务',expanded=not current):
        proposal_form(store,current)
    with st.expander('导入结构化提案'):
        uploaded = st.file_uploader('提案 JSON（不超过100KB）',type=['json'])
        if st.button('导入并建立今天的记录',disabled=uploaded is None):
            raw = uploaded.getvalue()
            if len(raw)>100_000:
                raise ValueError('提案超过100KB')
            context()['workflow_task'] = store.save(import_payload(json.loads(raw.decode('utf-8-sig'))))
            st.rerun()


def diagnostic_report(settings, store, task):
    jobs = store.jobs(task['research_id'])
    if not jobs:
        st.info('尚未评价。下方按钮只运行单因子诊断，不训练模型或模拟组合。')
        return
    job_id = field('workflow_job',st.selectbox,'已保存诊断',jobs[0]['job_id'],options=[j['job_id'] for j in jobs],
        format_func=lambda value:next(('已生成报告' if j['state']=='complete' else STATES[j['state']])+' · '+j['created_at'][:19]+' UTC' for j in jobs if j['job_id']==value))
    job = next(j for j in jobs if j['job_id']==job_id)
    if job['state'] == 'complete':
        try:
            with st.spinner('核验诊断报告、统计文件与冻结输入…'):
                report,directory = read_diagnostic(store,job,settings=settings)
        except (ValueError,OSError,KeyError) as error:
            st.error('所选报告不可用：'+(str(error) if isinstance(error,ValueError) else '来源文件或必要字段缺失'))
            return
    st.write(f"**{STATES[job['state']]}** · {job['stage']}")
    if job['reason']:
        st.warning(job['reason']+'。修复后保存研究任务新版本再运行；旧失败记录保留。')
    if job['state'] != 'complete':
        return
    provenance = SimpleNamespace(provenance=dict(diagnostic=job['result']['sha256'],source=report['source']['sha256']))
    st.caption(f"这份报告绑定研究版本 {job['request']['research_version']}、{research_sources()[report['request']['source_id']]['title']}、"
               f"{'历史诊断' if report['request']['stage']=='diagnostic' else '验证'}段和信号日期 "
               f"{report['request']['start']} 至 {report['request']['end']}，独立于当前待运行参数。")
    st.caption(report['interpretation'])
    rows = pd.DataFrame([dict(factor_id=k,**v) for k,v in report['summary'].items()])
    table(provenance,rows,'factor_summary',export=True,formats={'mean_rank_ic':'%.4f'})
    factor = field('diagnostic_factor',st.selectbox,'报告中的因子',report['request']['factor_ids'][0],
                 options=report['request']['factor_ids'],format_func=NAMES.get)
    stats=report['summary'][factor]
    mean=stats['mean_rank_ic']
    st.write(f"**{NAMES[factor]}**：{stats['days']} 个候选日期中，{stats['valid_days']} 日可评价。"+
             (f"单因子平均 RankIC 为 **{mean:.4f}**；正值表示因子较高的证券倾向于有较高后续价格收益，负值相反。" if mean is not None else '有效样本不足，尚未评价。'))
    def read(name, *, selected=None, page=None):
        sql='SELECT * FROM read_parquet(?)';params=[str(directory/report['outputs'][name]['path'])]
        if selected is not None:
            sql+=' WHERE factor_id=?';params.append(selected)
        if page is not None:
            sql+=' LIMIT 100 OFFSET ?';params.append(100*(page-1))
        with duckdb.connect(config={'threads':2,'memory_limit':'128MB','temp_directory':'',
                                    'autoload_known_extensions':False,'autoinstall_known_extensions':False}) as con:
            return con.execute(sql,params).df()
    daily = read('daily',selected=factor)
    fig = px.line(daily,x='trade_date',y='rank_ic',labels={'trade_date':'信号日期','rank_ic':'单因子 RankIC'})
    chart(provenance,fig,'single_factor_ic')
    tiers = read('strata',selected=factor)
    shown = tiers.groupby('quantile',as_index=False).agg(quote_return=('quote_return','mean'),
                                                       selected=('selected','sum'),observed=('observed','sum'))
    st.caption(report['binning']+' 分层收益是逐日可观察价格收益的等权均值，不是组合累计收益。')
    table(provenance,shown,'factor_tiers',export=True)
    st.caption('按信号日所在年份查看稳定性；年度较短时同时核对有效日期数。')
    table(provenance,read('yearly',selected=factor),'factor_yearly',export=True,formats={'rank_ic_mean':'%.4f','rank_ic_sd':'%.4f'})
    with detail('覆盖、缺失原因、同值与因子间相关性'):
        for name in ('coverage','reasons','correlations','daily','strata'):
            total=report['outputs'][name]['rows']
            title={'coverage':'覆盖分母','reasons':'缺失与状态原因','correlations':'因子间相关性','daily':'每日RankIC','strata':'逐日分层'}[name]
            page=st.number_input(title+'明细页',min_value=1,max_value=max(1,(total+99)//100),value=1,key='diagnostic_page_'+name)
            st.caption(f'{title} · 共 {total:,} 行；每页100行')
            table(provenance,read(name,page=page),'diagnostic_'+name,export=True)
    with detail('单因子报告与实现来源',technical=True):
        st.json(report,expanded=False)
    if st.button('继续查看同源模型增量与组合'):
        jump(WORKFLOW_PAGES[2],workflow_source=report['request']['source_id'],workflow_expected_source=report['source'])


def factors_page(settings,store):
    st.header(WORKFLOW_PAGES[1])
    summary('**因子定义、单因子证据和组合使用分开查看。** 登记不扩大训练准入，未计算的指标保持“尚未评价”。',
            '当前只允许五个已审核因子和冻结20日标签；新公式只能登记为待审核。')
    task = task_choice(store)
    custom = {r['factor_id']:r for r in store.factors()}
    options = list(FACTOR_IDS)+list(custom)
    if task:
        options += [f for f in task['proposal']['factor_ids'] if f not in options]
    factor = field('workflow_factor',st.selectbox,'因子档案',FACTOR_IDS[0],options=options,format_func=lambda key:NAMES.get(key,key))
    if factor in FACTOR_IDS:
        record = factor_record(factor)
        st.subheader(record['name'])
        st.code(record['definition']['formula'],language=None)
        st.write('可用时点：'+record['availability'])
        st.write('缺失处理：'+record['missing_policy'])
        st.caption('数据状态：'+record['data_status']+'；组合状态：'+record['portfolio_use_status'])
        with detail('因子单位、依赖与实现版本',technical=True):
            st.json(record,expanded=False)
    else:
        st.warning('待审核 / 数据不足：该公式没有可执行实现，不能计算或进入训练。')
        if factor in custom:
            st.json(custom[factor],expanded=False)
    if task:
        diagnostic_report(settings,store,task)
        st.subheader('显式启动新的诊断')
        source_id, _ = study_choice(settings,required=False)
        stage=field('workflow_stage',st.selectbox,'评价分段','diagnostic',options=['diagnostic','validation'],
                    format_func={'diagnostic':'已接触历史诊断段','validation':'原验证/开发段'}.get)
        try:
            with st.spinner('核验所选冻结输入及可用日期…'):
                study=PublishedStudy(settings,research_sources()[source_id]['comparison'])
                available=study.table('daily_metrics',limit=6000)
            if factor in FACTOR_IDS:
                with detail('当前因子的值与历史实验证据引用',technical=True):
                    st.json(study.factor_sources(factor),expanded=False)
            available=available.loc[available.stage.eq(stage)]
            if available.empty:
                raise ValueError('该来源没有所选分段的候选日期')
            first,last=available.trade_date.min().date(),available.trade_date.max().date()
        except (OSError,ValueError,KeyError) as error:
            st.warning('未能确认该冻结来源或分段。可填写原意向日期并显式提交，保留阻断原因。')
            st.caption(str(error) if isinstance(error,ValueError) else '所需发布文件或来源字段缺失')
            first=last=None
        if first is not None:
            for key,default in (('workflow_start',first),('workflow_end',last)):
                if not isinstance(context().get(key),date) or not first <= context()[key] <= last:
                    context()[key]=default
            start = field('workflow_start',st.date_input,'诊断信号起日',first,min_value=first,max_value=last)
            end = field('workflow_end',st.date_input,'诊断信号止日',last,min_value=first,max_value=last)
        else:
            start=st.date_input('意向信号起日',value=None);end=st.date_input('意向信号止日',value=None)
        st.caption('运行对象为当前任务的全部所需因子。日期必须在冻结输入覆盖内；标签仍须在原阶段边界前成熟。')
        if st.button('启动单因子诊断',type='primary',disabled=start is None or end is None):
            request=make_request(source_id,task['proposal']['factor_ids'],start,end,stage)
            with st.status('校验并运行单因子诊断',expanded=True) as status:
                job=run_diagnostic(settings,store,task['research_id'],request,progress=st.write)
                status.update(label=STATES[job['state']]+' · '+job['stage'],state='complete' if job['state']=='complete' else 'error')
            context()['workflow_job']=job['job_id']
            st.rerun()
    else:
        st.info('先建立或选择研究任务，再显式运行诊断。因子档案始终可读。')
        if st.button('新建研究任务'):
            jump(WORKFLOW_PAGES[0])
    with st.expander('登记待审核的新因子（仅元数据）'):
        with st.form('propose_factor'):
            factor_id=st.text_input('新因子ID')
            name=st.text_input('中文名称')
            formula=st.text_area('公式说明（不会执行）')
            needs=st.text_area('数据需求与已知缺口')
            save=st.form_submit_button('登记待审核因子')
        if save:
            store.propose_factor(dict(factor_id=factor_id,name=name,formula=formula,data_requirements=needs))
            st.success('已登记，计算与训练保持阻断。')


def experiments_page(settings):
    st.header(WORKFLOW_PAGES[2])
    source_id, study = study_choice(settings)
    expected=context().get('workflow_expected_source')
    if expected and expected != study.reference:
        st.warning('导航携带的证据与当前选择不同；请明确解除关联后再查看另一来源。')
        if st.button('解除原证据关联，查看所选来源'):
            context().pop('workflow_expected_source',None); st.rerun()
        return
    summary('**这里展示已发布实验的模型与组合证据。** M0—M3是 XGBoost 的不同特征组合，不是四种算法。',
            '波动率在已有历史模型中提供排序增量，尚未证明稳定组合改善。此结论不是波动率自身的单因子RankIC；全部相位及负结果保留。')
    cell=field('workflow_cell',st.selectbox,'实验单元',next(iter(study.cells)),options=list(study.cells))
    info=study.cells[cell]
    st.write('算法：**'+info['algorithm']+'** · 特征：'+ '、'.join(NAMES[f] for f in info['feature_names']))
    st.caption('训练日程：'+{'fixed_static':'固定静态训练','static':'首次季度模型固定使用','expanding_quarterly':'固定季度扩展训练'}[info['schedule']])
    results=study.table('model_comparison',limit=1000)
    selected_model=results.loc[results.model.eq(cell)].iloc[0]
    a,b,c=st.columns(3)
    a.metric('模型日均 RankIC',f'{selected_model.rank_ic:.4f}')
    b.metric('Top4 可观察价格收益',percent(selected_model.top4_quote))
    c.metric('相位0模拟账户净收益',percent(selected_model.phase0_return))
    contract=study.plan.backtest
    st.caption(f'目标：未来{contract.label_horizon}个市场日的后复权开盘价格收益；组合采用原C契约、Top{contract.max_positions}、'
               f'{contract.rebalance_interval}日调仓及冻结成本。反向动量行是独立参照。')
    table(study,results,'workflow_models',export=True)
    st.subheader('模型增量（保持原配对口径）')
    st.caption('增量来自同源实验比较，不填入任何因子的单因子档案。组合差值是逐相位配对，不能替换成两组中位数之差。')
    table(study,study.prediction_deltas(),'workflow_prediction_deltas',export=True)
    st.caption('IC/RankIC差值为相关系数差；Top4收益差为可观察价格收益小数差。区块区间保留原发布值，不解释为独立样本检验。')
    with detail('配对预测增量与区块统计'):
        ref=study.report['outputs'].get('paired_uncertainty.json')
        if ref:
            st.json(study.reader.json(ref),expanded=False)
        if study.report.get('paired_summary'):
            table(study,pd.DataFrame(study.report['paired_summary']),'workflow_paired',export=True)
    st.subheader('成本后组合 · 全部相位')
    with detail('逐相位成本后组合增量'):
        table(study,study.table('portfolio_deltas',limit=1000),'workflow_deltas',export=True)
    phases=study.table('phase_metrics',limit=1000)
    selected=phases.loc[phases.model.eq(cell)]
    a,b,c=st.columns(3)
    a.metric('相位收益中位数',percent(selected.total_return.median()))
    b.metric('相位最大回撤中位数',percent(selected.max_drawdown.median()))
    c.metric('费用中位数（人民币）',money(selected.costs.median()))
    chart(study,px.box(phases,x='model',y='total_return',points='all',hover_data=['phase']), 'workflow_phases')
    table(study,phases,'workflow_phases',export=True)
    phase=field('workflow_phase',st.selectbox,'查看固定相位净值',0,options=list(study.plan.phases))
    nav=study.table('nav',cell=cell,phase=phase,limit=6000)
    if not nav.empty:
        chart(study,px.line(nav,x='date',y='equity',labels={'equity':'账户资产（人民币元）'}),'workflow_nav')
    with detail('订单、持仓、逐笔损益及未退出风险'):
        kind=st.selectbox('账本',['trade_attribution','orders','holdings','nav'])
        page=st.number_input('账本页码',min_value=1,value=1)
        table(study,study.table(kind,cell=cell,phase=phase,page=page-1,limit=100),'workflow_ledger',export=True)
        st.caption('每页100行。未退出估值不等于最终回收；缺失和失败记录不自动删除。')
    with detail('数据、标签、训练日程、契约与原始发布清单',technical=True):
        st.json(dict(provenance=study.provenance,reference=study.reference,registration=study.registration,
            algorithm=info['algorithm'],feature_names=info['feature_names'],configuration=study.report['configuration'],
            schedule=info['run'].get('schedule'),model_versions=info['run'].get('model_versions'),
            known_limits=study.report.get('known_limits'),run_reference=info['reference'],
            publication=study.report),expanded=False)
        if st.checkbox('查看所选单元的原始运行清单'):
            st.json(info['run'],expanded=False)


def workflow_page(settings,project,page,workspace):
    store=WorkflowStore(project,settings.data_root)
    st.caption('研究工作流 V0.1 · 本地私有记录 · research_ready=false · 页面查看不触发计算')
    pinned=context().get('workflow_view_reference')
    if pinned and research_sources().get(pinned['source_id'],{}).get('comparison') != pinned['reference']:
        st.error('保存视图的冻结版本已不可用。请明确解除此视图的绑定后重新选择。')
        if st.button('解除保存视图的版本绑定'):
            context().pop('workflow_view_reference',None);st.rerun()
        return
    if page==WORKFLOW_PAGES[0]:
        tasks_page(settings,store)
    elif page==WORKFLOW_PAGES[1]:
        factors_page(settings,store)
    else:
        experiments_page(settings)
    with st.sidebar.expander('保存当前研究路径'):
        with st.form('workflow_view'):
            name=st.text_input('视图名称')
            save=st.form_submit_button('保存当前视图')
        if save:
            saved=save_context();source=saved.get('workflow_source')
            if source in research_sources():
                saved['workflow_view_reference']=dict(source_id=source,reference=research_sources()[source]['comparison'])
            workspace.save('view',name,saved)
            st.success('已保存。可在研究记录页恢复。')
