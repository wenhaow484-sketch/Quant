"""Create, monitor and reuse a local research experiment."""
from copy import deepcopy
from datetime import date
from uuid import uuid4

import pandas as pd
import streamlit as st

from quant_core.lab_spec import ARCHIVES,ALGORITHMS,FINANCE,FEES,INTEGER,defaults,variants,rates
from quant_core.lab_store import LabStore,digest,interrupted
from quant_core.workbench_factors import finance_label,factors_for_version
from quant_core.ml_finance_panel import FEATURE_NAMES
from ui.lab_results import publications,compare,show_coverage,data_table,factor_coverage_preview
from ui.report_layout import heading,section

LABEL={'positions':'最多持仓数','initial_cash':'初始资金','hold':'持仓天数','interval':'调仓间隔',
       'release':'财务数据版本','horizon':'预测期限','algorithm':'算法','rounds':'训练轮数','depth':'树深',
       'learning_rate':'学习率','leaves':'叶子数','alpha':'正则强度','commission':'佣金（万分之）',
       'minimum':'最低佣金（元）','stamp':'卖出印花税（万分之）','slippage':'单边滑点（基点）'}
STATE={'draft':'草稿','queued':'等待执行','running':'运行中','failed':'失败','complete':'已完成'}
LABEL.update(name='实验名称',model_name='模型名称',mode='任务类型',source='预测档案',factors='因子',
    schedule='模型更新',train='训练开始',validation='验证开始',evaluation='历史评价开始',end='历史评价结束',
    start='回测开始',stop='回测结束',phase='调仓起点',fees='基础费率',segments='分段费率',sweep='对照参数',values='对照取值')


def seed(spec,parent=None):
    for k in list(st.session_state):
        if k.startswith('le_'):
            del st.session_state[k]
    template=deepcopy(spec)
    if template['mode'] in ('prepare','coverage'):
        template['mode']='train'
    st.session_state.lab_template=template
    st.session_state.lab_parent=parent
    st.session_state.lab_nonce=uuid4().hex


def input_date(label,key,value):
    return st.date_input(label,date.fromisoformat(value),min_value=date(2021,1,1),
        max_value=date(2026,10,31),key='le_'+key).isoformat()


def model_form(p,store):
    p['model_name']=st.text_input('模型名称',p['model_name'],max_chars=100,key='le_model_name')
    a,b=st.columns(2)
    p['release']=a.selectbox('财务数据版本',FINANCE,index=FINANCE.index(p['release']),format_func=finance_label,key='le_release')
    p['algorithm']=b.selectbox('算法',ALGORITHMS,index=ALGORITHMS.index(p['algorithm']),key='le_algo')
    st.caption('量价版本 · 已冻结的 70 个月日线、历史股票池及五项量价因子')
    catalog={f.key:f for f in factors_for_version(p['release'])}
    old_windows=[f[4:] for f in p['factors'] if f not in catalog]
    p['factors']=st.multiselect('输入因子',list(catalog),default=[f for f in p['factors'] if f in catalog],
        format_func=lambda k:catalog[k].name,key='le_factors')
    a,b=st.columns(2)
    p['horizon']=a.number_input('预测未来多少个交易日',1,1389,p['horizon'],key='le_horizon')
    windows=b.text_input('额外动量窗口（回看交易日）',','.join(old_windows),placeholder='例如 40 或 40,60',key='le_mom')
    for w in windows.replace('，',',').split(','):
        if w.strip():
            if not w.strip().isdigit():
                raise ValueError('动量窗口请填写正整数，以逗号分隔')
            f='mom_'+str(int(w))
            if f not in p['factors']:
                p['factors'].append(f)
    st.caption('5、10、20 日收益标签已发布。其他期限和新增动量可先生成核验，训练时也可自动复用。')
    a,b=st.columns(2)
    p['train']=input_date_in(a,'训练开始','train',p)
    p['validation']=input_date_in(b,'验证开始','validation',p)
    p['evaluation']=input_date_in(a,'历史评价开始','evaluation',p)
    p['end']=input_date_in(b,'历史评价结束','end',p)
    if not any(f in FEATURE_NAMES for f in p['factors']):
        st.caption('当前模型只使用量价输入，财务补缺不改变这些因子。')
    details=st.expander('因子定义与区间覆盖',key='le_coverage_preview',on_change='rerun')
    if details.open:
        with details:
            for f in p['factors']:
                it=catalog.get(f)
                st.write(f'{it.name} · {it.formula} · {it.version}' if it else f'{f[4:]} 日动量 · 今日后复权收盘价 ÷ 窗口起点收盘价 − 1')
            factor_coverage_preview(store,p)
    p['schedule']=st.selectbox('模型更新',['static','quarterly'],index=int(p['schedule']=='quarterly'),
        format_func=lambda k:'一次训练' if k=='static' else '按季度扩展重训',key='le_schedule')
    with st.expander('算法参数'):
        if p['algorithm']=='Ridge':
            p['alpha']=st.number_input('正则强度',0.000001,1e8,float(p['alpha']),format='%.6f',key='le_alpha')
        else:
            a,b=st.columns(2)
            p['depth']=a.number_input('最大树深',1,16,p['depth'],key='le_depth')
            p['rounds']=b.number_input('训练轮数',1,2000,p['rounds'],key='le_rounds')
            p['learning_rate']=a.number_input('学习率',.0001,1.,float(p['learning_rate']),format='%.4f',key='le_rate')
            if p['algorithm']=='LightGBM':
                p['leaves']=b.number_input('最大叶子数',2,1024,p['leaves'],key='le_leaves')


def input_date_in(col,label,key,p):
    with col:
        return input_date(label,key,p[key])


def describe(key,value):
    if key=='release':
        return finance_label(value)
    if key=='phase' and value==-1:
        return '全部起点'
    if key=='fees':
        return f"佣金万分之 {value['commission']*10000:g}，最低 {value['minimum']:g} 元，卖出印花税万分之 {value['stamp']*10000:g}，滑点 {value['slippage']*10000:g} 基点"
    if key=='segments':
        return '、'.join(r['date'] for r in value) or '固定费率'
    if isinstance(value,list):
        return '、'.join(map(str,value)) or '无'
    return str(value)


def account_form(p):
    section('回测设置')
    a,b=st.columns(2)
    p['initial_cash']=a.number_input('初始资金（元）',0.01,1e12,float(p['initial_cash']),step=10000.,key='le_cash')
    p['positions']=b.number_input('最多持仓数',1,1000,p['positions'],key='le_positions')
    p['hold']=a.number_input('持仓交易日数',1,1389,p['hold'],key='le_hold')
    p['interval']=b.number_input('调仓间隔（交易日）',1,1389,p['interval'],key='le_interval')
    p['start']=input_date_in(a,'回测开始','start',p)
    p['stop']=input_date_in(b,'回测结束','stop',p)
    phase_options=list(range(-1,p['interval']))
    p['phase']=st.selectbox('调仓起点',phase_options,index=phase_options.index(p['phase']) if p['phase'] in phase_options else 0,
        format_func=lambda v:'全部起点' if v==-1 else f'起点 {v}',key='le_phase')
    st.caption('到期卖出，按开盘前可用现金和空位买入。未能卖出的持仓继续占用名额。')
    section('交易费用')
    a,b=st.columns(2)
    for idx,k in enumerate(FEES):
        scale=1 if k=='minimum' else 10000
        p['fees'][k]=[a,b][idx%2].number_input(LABEL[k],0.,(1e6 if k=='minimum' else 9999.),
            float(round(p['fees'][k]*scale,8)),step=.1,format='%.4f',key='le_'+k)/scale
    with st.expander('分段费率与成交示例'):
        count=st.number_input('费用变更次数',0,100,len(p['segments']),key='le_fee_count')
        segments=[]
        for i in range(count):
            old=p['segments'][i] if i<len(p['segments']) else p['fees']|{'date':p['start']}
            with st.container(border=True):
                effective=input_date(f'第 {i+1} 段生效交易日',f'segment_{i}',old['date'])
                a,b=st.columns(2)
                row=dict(date=effective)
                for j,k in enumerate(FEES):
                    scale=1 if k=='minimum' else 10000
                    row[k]=[a,b][j%2].number_input(f'第 {i+1} 段'+LABEL[k],min_value=0.,value=float(round(old[k]*scale,8)),
                        format='%.4f',key=f'le_seg{i}_{k}')/scale
                segments.append(row)
        p['segments']=segments
        gross=st.number_input('示例成交额（元）',1.,1e12,10000.,key='le_example')
        for label,fees in [('基础费率',p['fees']),*[(r['date'],{k:r[k] for k in FEES}) for r in segments]]:
            f=rates(fees)
            st.caption(f'{label} · 买入费用和滑点 {f.fee(gross,False)+gross*f.slippage:,.2f} 元 · 卖出 {f.fee(gross,True)+gross*f.slippage:,.2f} 元')


def sweep_form(p):
    options=['','positions','initial_cash','hold','interval',*FEES]
    if p['mode']=='train':
        options+=['release','horizon','algorithm']
        options+=['alpha'] if p['algorithm']=='Ridge' else ['depth','rounds','learning_rate']
        if p['algorithm']=='LightGBM':
            options.append('leaves')
    var=st.selectbox('对照参数',options,index=options.index(p['sweep']) if p['sweep'] in options else 0,
        format_func=lambda k:LABEL[k] if k else '单次实验',key='le_sweep')
    if not var:
        p.update(sweep='',values=[])
        return
    saved=p['values'] if p['sweep']==var else []
    if var in ('release','algorithm'):
        options=FINANCE if var=='release' else ALGORITHMS
        values=st.multiselect('对照取值',options,default=saved or list(options)[:2],format_func=finance_label if var=='release' else str,key='le_values_'+var)
    else:
        scale=10000 if var in ('commission','stamp','slippage') else 1
        start=','.join(str(v*scale) for v in saved) if saved else ('4,10,20' if var=='positions' else '')
        raw=st.text_input('对照取值（逗号分隔）',start,key='le_values_'+var)
        values=[(int(v.strip()) if var in INTEGER else float(v.strip())/scale) for v in raw.replace('，',',').split(',') if v.strip()]
    p.update(sweep=var,values=values)


def submit(store,p,action):
    value=deepcopy(p)
    if action in ('prepare','coverage'):
        value.update(mode=action,sweep='',values=[])
    variants(value)
    token=digest([st.session_state.lab_nonce,action,value])[:32]
    key,new=store.register(value,token,draft=action=='draft',parent=st.session_state.get('lab_parent'))
    if new and action!='draft':
        store.launch(key)
    st.session_state.lab_selected=key
    st.session_state['lab_pending_tab']='history'
    st.rerun()


def edit(store):
    if 'lab_template' not in st.session_state:
        seed(defaults())
    template=st.session_state.lab_template
    p=deepcopy(template)
    if st.button('新建空白实验'):
        seed(defaults())
        st.rerun()
    p['mode']=st.radio('任务类型',['replay','train'],index=int(p['mode']=='train'),
        format_func=lambda k:'训练模型并回测' if k=='train' else '用已有预测跑回测',horizontal=True,key='le_mode')
    left,right=st.columns([2.1,1.],gap='large')
    with left:
        section('模型与数据')
        p['name']=st.text_input('实验名称',p['name'],max_chars=100,key='le_name')
        if p['mode']=='train':
            model_form(p,store)
        else:
            labels={s:s for s in ARCHIVES}|publications(store,models=True)
            p['source']=st.selectbox('预测档案',list(labels),index=list(labels).index(p['source']) if p['source'] in labels else 0,format_func=labels.get,key='le_archive')
        account_form(p)
        section('对照设计')
        sweep_form(p)
    with right:
        with st.container(border=True,key='lab_summary'):
            section('本次配置')
            st.write(p['name'] or '未命名实验')
            if p['mode']=='train':
                st.caption(f"{p['algorithm']} · {len(p['factors'])} 个因子 · 预测 {p['horizon']} 日")
            else:
                st.caption('复用预测 · '+labels[p['source']])
            st.write(f"{p['initial_cash']:,.2f} 元　/　最多 {p['positions']} 只")
            st.caption(f"持有 {p['hold']} 日，每 {p['interval']} 日选股 · "+('全部起点' if p['phase']<0 else f"起点 {p['phase']}"))
            st.caption(f"{p['start']} 至 {p['stop']} · "+('分段费率' if p['segments'] else '固定费率'))
            st.caption(describe('fees',p['fees']))
            if p['sweep']:
                st.write(f"对照 {LABEL[p['sweep']]} · {len(p['values'])} 组")
            if st.session_state.get('lab_parent'):
                original=store.get(st.session_state.lab_parent)
                before=original['spec']|{'name':original['name'],'model_name':original['model_name']}
                diffs=[f"{LABEL.get(k,k)}　{describe(k,before[k])} → {describe(k,p[k])}" for k in p if p[k]!=before[k]]
                if diffs:
                    with st.expander('相对复制来源的改动',expanded=True):
                        for detail in diffs:
                            st.caption(detail)
            if st.button('训练并回测' if p['mode']=='train' else '运行回测',type='primary',width='stretch'):
                submit(store,p,'run')
            if st.button('保存草稿',width='stretch'):
                submit(store,p,'draft')
            if p['mode']=='train':
                if st.button('核对区间覆盖',width='stretch'):
                    submit(store,p,'coverage')
                if st.button('生成并核验窗口',width='stretch'):
                    submit(store,p,'prepare')


@st.fragment(run_every='4s')
def progress_view(store,key):
    row=store.get(key)
    if row['state'] not in ('running','queued'):
        st.rerun()
    st.caption(row['progress'])


def history(store):
    rows=store.list()
    if not rows:
        st.info('首个实验保存或提交后会出现在这里。')
        return
    by={r['id']:r for r in rows}
    chosen=st.session_state.pop('lab_selected',None)
    from_url=st.query_params.get('experiment')
    if chosen is None and 'lab_history_key' not in st.session_state and from_url in by:
        chosen=from_url
    if chosen in by:
        st.session_state.lab_history_key=chosen
    choices=list(by)
    previous=st.session_state.get('lab_history_key',from_url)
    key=st.selectbox('实验记录',choices,index=choices.index(previous) if previous in by else 0,
        key='lab_history_key',format_func=lambda i:f"{by[i]['name']} · {i[:7]}")
    if key!=from_url or st.query_params.get('page')!='研究实验':
        st.query_params.update({'page':'研究实验','experiment':key})
    row=by[key]
    spec=row['spec']
    section(row['name'],STATE[row['state']])
    if row['state'] in ('running','queued'):
        progress_view(store,key)
    else:
        st.caption(row['progress'])
    a,b=st.columns(2)
    if a.button('复制实验'):
        seed(spec|{'name':row['name'][:95]+' · 副本','model_name':store.model_name_for_copy(row)},key)
        st.session_state['lab_pending_tab']='edit'
        st.rerun()
    if b.button('刷新进度'):
        st.rerun()
    lost=interrupted(row)
    if lost:
        st.warning('原工作进程已退出，可以重试。')
    if (row['state']=='failed' or lost) and st.button('重新提交'):
        if lost:
            store.set_state(key,'failed','原进程中断')
        new,_=store.register(spec,uuid4().hex,parent=key)
        store.launch(new)
        st.session_state.lab_selected=new
        st.rerun()
    if row['state']=='draft' and st.button('运行此草稿',type='primary'):
        new,created=store.register(spec,digest(['draft',key,spec])[:32],parent=key)
        if created:
            store.launch(new)
        st.session_state.lab_selected=new
        st.rerun()
    with st.expander('重命名'):
        alias=st.text_input('实验显示名称',row['name'],max_chars=100,key='rename_'+key)
        if st.button('更新实验名称'):
            store.rename(key,alias)
            st.session_state.lab_selected=key
            st.rerun()
    if row['state']!='complete':
        return
    record=store.result(key)
    result=record['results']
    if spec['mode']=='coverage':
        tables=[]
        for r in result:
            tables.extend(dict(**s,版本=finance_label(r['release'])) for s in r['coverage'])
        show_coverage(tables)
    elif spec['mode']=='prepare':
        data_table(pd.DataFrame([{'月份':r['month'],'证券日':r['rows'],**r['effective']} for r in result]))
        reasons=[{'月份':r['month'],'窗口':window,'状态':reason,'证券日数':count}
            for r in result for window,counts in r.get('statuses',{}).items() for reason,count in counts.items()]
        if reasons:
            with st.expander('窗口可用情况与缺失原因'):
                data_table(pd.DataFrame(reasons))
    else:
        keys=[f'local/{key}/{i}' for i in range(len(result))]
        if spec['mode']=='train':
            with st.expander('模型命名'):
                models={m['id']:m for r in result for m in [r['prediction']]}
                mid=st.selectbox('模型版本',list(models),format_func=lambda m:store.model_name(m,models[m]['name'])+' · '+m[:7])
                alias=st.text_input('模型显示名称',store.model_name(mid,models[mid]['name']),max_chars=100,key='model_alias_'+mid)
                if st.button('更新模型名称'):
                    store.rename_model(mid,alias)
                    st.rerun()
        if len(result)==1:
            peers={r['id']:r['name']+' · '+r['id'][:7] for r in rows if r['id']!=key and r['spec']['mode'] in ('replay','train') and r['state']=='complete'}
            peer=st.selectbox('加入另一份已完成实验',[None,*peers],format_func=lambda q:peers.get(q,'仅看本次实验'))
            if peer:
                other=store.result(peer)['results']
                j=st.selectbox('另一份实验的组合',range(len(other)),format_func=lambda i:f'第 {i+1} 组')
                result=result+[other[j]]
                keys.append(f'local/{peer}/{j}')
        compare(store,result,keys)


def lab_page(settings):
    heading('研究实验','选择模型和交易规则，运行并比较自己的历史实验。')
    store=LabStore(settings)
    if 'lab_pending_tab' in st.session_state:
        st.session_state.lab_view=st.session_state.pop('lab_pending_tab')
    elif 'lab_view' not in st.session_state and st.query_params.get('experiment'):
        st.session_state.lab_view='history'
    tab=st.radio('研究实验视图',['edit','history'],horizontal=True,key='lab_view',label_visibility='collapsed',
        format_func=lambda s:'创建实验' if s=='edit' else '实验记录')
    if tab=='edit' and 'experiment' in st.query_params:
        del st.query_params['experiment']
    try:
        if tab=='edit':
            edit(store)
        else:
            history(store)
    except (ValueError,FileNotFoundError) as exc:
        st.error(str(exc))
