"""Create, monitor and reuse a local research experiment."""
from collections import Counter
from copy import deepcopy
from datetime import date
from functools import partial
from uuid import uuid4

import pandas as pd
import streamlit as st
import sqlite3
from ui.navigation import LAB_VIEWS, sync, workspace_tabs

from quant_core.lab_spec import ARCHIVES,ALGORITHMS,FINANCE,FEES,INTEGER,defaults,variants,rates,resolved
from quant_core.cross_section import FEATURE_METHODS, TARGET_METHODS
from quant_core.lab_store import LabStore,digest,interrupted
from quant_core.lab_prediction_range import opening_dates,validate_interval
from quant_core.workbench_factors import finance_label,factors_for_version
from quant_core.ml_finance_panel import FEATURE_NAMES
from ui.lab_results import compare,show_coverage,data_table,factor_coverage_preview,goto
from ui.report_layout import esc,heading,section
from ui.record_names import rename_button
from quant_core.workbench.reports import SOURCE_ERRORS, source_issue
from ui.study_catalog import CATEGORIES,FROZEN,cached_catalog,dated_labels,local_date,study_issues,study_meta
from ui.view_state import activate_page,disclosure,named_widget_key,remember,saved,select,text_field,user_change
from ui.lab_methods import (method_controls, task_details, diagnostic_view, FEATURE_LABELS, TARGET_LABELS,
                            STAMP_LABELS, BENCHMARK_LABELS)

LABEL={'positions':'最多持仓数','initial_cash':'初始资金','hold':'持仓天数','interval':'调仓间隔',
       'release':'财务数据版本','horizon':'预测期限','algorithm':'算法','rounds':'训练轮数','depth':'树深',
       'learning_rate':'学习率','leaves':'叶子数','alpha':'正则强度','commission':'佣金（万分之）',
       'minimum':'最低佣金（元）','stamp':'卖出印花税（万分之）','slippage':'单边滑点（基点）'}
STATE={'draft':'草稿','queued':'等待执行','running':'运行中','failed':'失败','complete':'已完成',
       'cancelling':'正在取消','cancelled':'已取消'}
LABEL.update(feature_transform='截面处理',target_transform='训练标签',missing_flags='缺失标志',
             incomplete_cycle_policy='期末开仓口径',candidate_policy='评分候选口径',
             stamp_policy='印花税规则',benchmark='基准',mad_scale='MAD 倍数',
             diagnostic_horizons='诊断期限',diagnostic_groups='因子分组数')
LABEL.update(name='运行名称',model_name='模型名称',mode='任务类型',source='预测档案',factors='因子',
    schedule='模型更新',train='训练开始',validation='验证开始',evaluation='历史评价开始',end='历史评价结束',
    start='回测开始',stop='回测结束',phase='调仓起点',fees='基础费率',segments='分段费率',sweep='对照参数',values='对照取值')


def clear_editor():
    for k in list(st.session_state):
        if k.startswith('le_'):
            del st.session_state[k]
def seed(store,study,spec,parent=None):
    clear_editor()
    template=resolved(spec)
    if template['mode'] in ('prepare','coverage','diagnose'):
        template['mode']='train'
    remember(store,'editor/'+study,template=template,parent=parent,nonce=uuid4().hex,fields={})
    st.session_state['_editing_study']=study


def restore_editor(store,study):
    view=saved(store,'editor/'+study)
    if 'template' not in view:
        seed(store,study,defaults())
    if st.session_state.get('_editing_study')!=study:
        clear_editor()
        st.session_state['_editing_study']=study
    scope='editor-inputs/'+study+'/'+view['nonce']
    st.session_state['_editor_context']=store,scope
    for key,value in (view.get('fields',{})|saved(store,scope)).items():
        if key.startswith('le_') and key not in st.session_state:
            if key in ('le_train','le_validation','le_evaluation','le_end','le_start','le_stop') or key.startswith('le_segment_'):
                value=date.fromisoformat(value)
            st.session_state[key]=value
    return view


def stash_editor(store,study):
    view=saved(store,'editor/'+study)
    if not view.get('nonce'):
        return
    scope='editor-inputs/'+study+'/'+view['nonce']
    fields={}
    for key in st.session_state:
        if key.startswith('le_') and key!='le_coverage_preview':
            value=st.session_state[key]
            fields[key]=value.isoformat() if isinstance(value,date) else value
    remember(store,scope,**fields)


def editor_input(key,options=None):
    store,scope=st.session_state['_editor_context']
    if options is not None and key in st.session_state and st.session_state[key] not in options:
        del st.session_state[key]
    def changed():
        value=st.session_state[key]
        user_change(store,scope,**{key:value.isoformat() if isinstance(value,date) else value})
    return dict(key=key,on_change=changed)


def input_date(label,key,value):
    return st.date_input(label,date.fromisoformat(value),min_value=date(2021,1,1),
        max_value=date(2026,10,31),**editor_input('le_'+key)).isoformat()


def editor_record(label, field, names, default):
    store,scope = st.session_state['_editor_context']
    key = named_widget_key(scope, field, names.values())
    current = st.session_state.get(field, default)
    choices = list(names)
    if current not in names:
        current = default if default in names else choices[0]
    def changed():
        st.session_state[field] = st.session_state[key]
        user_change(store, scope, **{field:st.session_state[key]})
    value = st.selectbox(label,choices,index=choices.index(current),
                         format_func=names.get,key=key,on_change=changed)
    st.session_state[field] = value
    return value


def model_form(p,store):
    p['model_name']=st.text_input('模型名称',p['model_name'],max_chars=100,**editor_input('le_model_name'))
    a,b=st.columns(2)
    p['release']=a.selectbox('财务数据版本',FINANCE,index=FINANCE.index(p['release']),format_func=finance_label,**editor_input('le_release'))
    p['algorithm']=b.selectbox('算法',ALGORITHMS,index=ALGORITHMS.index(p['algorithm']),**editor_input('le_algo'))
    st.caption('训练使用已冻结的 70 个月日线与历史股票池。登记公式按同月行情和证券身份关联。')
    catalog={f.key:f for f in factors_for_version(p['release'])}
    from quant_core.lab_market_formulas import catalog as formula_catalog
    formulas = formula_catalog()['factors']
    from quant_core.factor_mining import release
    from quant_core.mining_catalog import versions
    for pin in reversed(versions(store.settings)):
        _,mining=release(store.settings,pin)
        formulas |= {k:mining['factors'][k]|{'definition_sha256':pin['sha256']} for k in mining['admitted']}
    names = {k:f.name for k,f in catalog.items()} | {k:f['name'] for k,f in formulas.items()}
    old_windows=[f[4:] for f in p['factors'] if f not in names and f.startswith('mom_')]
    p['factors']=list(st.multiselect('输入因子',list(names),default=[f for f in p['factors'] if f in names],
        format_func=names.get,**editor_input('le_factors')))
    a,b=st.columns(2)
    p['horizon']=a.number_input('预测未来多少个交易日',1,1389,p['horizon'],**editor_input('le_horizon'))
    windows=b.text_input('额外动量窗口（回看交易日）',','.join(old_windows),placeholder='例如 40 或 40,60',**editor_input('le_mom'))
    for w in windows.replace('，',',').split(','):
        if w.strip():
            if not w.strip().isdigit():
                raise ValueError('动量窗口请填写正整数，以逗号分隔')
            f='mom_'+str(int(w))
            if f not in p['factors']:
                p['factors'].append(f)
    st.caption('5、10、20 日收益标签已发布。其他期限和新增动量可先生成核验，训练时也可自动复用。')
    policies={'selected_factors':'所选因子至少一项可用','frozen_momentum':'冻结共同样本 · 三动量历史完整',
              'complete_factors':'所选因子全部可用'}
    fixed=p['algorithm'] in ('SingleFactor','EqualRank')
    if fixed:
        p.update(candidate_policy='complete_factors',feature_transform='raw',target_transform='raw',missing_flags=False,
                 schedule='static')
        st.caption('固定评分规则使用全部所选因子均有效的股票；单因子规则按列表第一项排序，等权规则按同日分位数均值排序。')
    else:
        p['candidate_policy']=st.selectbox('评分候选口径',policies,index=list(policies).index(p['candidate_policy']),
            format_func=policies.get,**editor_input('le_candidate_policy'))
        method_controls(p,editor_input)
    a,b=st.columns(2)
    p['train']=input_date_in(a,'训练开始','train',p)
    p['validation']=input_date_in(b,'验证开始','validation',p)
    p['evaluation']=input_date_in(a,'历史评价开始','evaluation',p)
    p['end']=input_date_in(b,'历史评价结束','end',p)
    if not any(f in FEATURE_NAMES for f in p['factors']):
        st.caption('当前模型只使用量价输入，财务补缺不改变这些因子。')
    editor_store,scope=st.session_state['_editor_context']
    details=disclosure(editor_store,scope,'coverage_open','因子定义与区间覆盖')
    if details.open:
        with details:
            for f in p['factors']:
                if f in formulas:
                    st.write(f"{names[f]} · {formulas[f]['expression']} · {formulas[f]['definition_sha256'][:12]}")
                    continue
                it=catalog.get(f)
                st.write(f'{it.name} · {it.formula} · {it.version}' if it else f'{f[4:]} 日动量 · 今日后复权收盘价 ÷ 窗口起点收盘价 − 1')
            factor_coverage_preview(store,p)
    if not fixed:
        p['schedule']=st.selectbox('模型更新',['static','quarterly'],index=int(p['schedule']=='quarterly'),
            format_func=lambda k:'一次训练' if k=='static' else '按季度扩展重训',**editor_input('le_schedule'))
    with disclosure(editor_store,scope,'algorithm_open','算法参数'):
        if fixed:
            st.caption('此规则无需拟合参数。')
        elif p['algorithm']=='IdentityHash':
            st.caption('同池对照按固定盐、信号日与证券身份的 SHA-256 顺序选股。')
        elif p['algorithm']=='Ridge':
            p['alpha']=st.number_input('正则强度',0.000001,1e8,float(p['alpha']),format='%.6f',**editor_input('le_alpha'))
        else:
            a,b=st.columns(2)
            p['depth']=a.number_input('最大树深',1,16,p['depth'],**editor_input('le_depth'))
            p['rounds']=b.number_input('训练轮数',1,2000,p['rounds'],**editor_input('le_rounds'))
            p['learning_rate']=a.number_input('学习率',.0001,1.,float(p['learning_rate']),format='%.4f',**editor_input('le_rate'))
            if p['algorithm']=='LightGBM':
                p['leaves']=b.number_input('最大叶子数',2,1024,p['leaves'],**editor_input('le_leaves'))


def input_date_in(col,label,key,p):
    with col:
        return input_date(label,key,p[key])


def describe(key,value):
    labels={'feature_transform':FEATURE_LABELS,'target_transform':TARGET_LABELS,
            'stamp_policy':STAMP_LABELS,'benchmark':BENCHMARK_LABELS}
    if key in labels:
        return labels[key][value]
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


def fees_from_editor(config, fields):
    """Retain account terms when their widgets are hidden in training mode."""
    def rates_for(base, prefix):
        result = dict(base)
        for key in FEES:
            if prefix+key in fields:
                result[key] = fields[prefix+key] / (1 if key=='minimum' else 10000)
        return result

    fees = rates_for(config['fees'], 'le_')
    segments = []
    for i in range(fields.get('le_fee_count', len(config['segments']))):
        base = config['segments'][i] if i < len(config['segments']) else fees
        effective = fields.get(f'le_segment_{i}', base.get('date', config['start']))
        row = rates_for(base, f'le_seg{i}_')
        row['date'] = effective.isoformat() if isinstance(effective, date) else effective
        segments.append(row)
    return dict(fees=fees, segments=segments, stamp_policy=fields.get('le_stamp_policy', config['stamp_policy']))


def account_form(p):
    store,scope=st.session_state['_editor_context']
    a,b=st.columns(2)
    p['initial_cash']=a.number_input('初始资金（元）',0.01,1e12,float(p['initial_cash']),step=10000.,**editor_input('le_cash'))
    p['positions']=b.number_input('最多持仓数',1,1000,p['positions'],help='用单变量对照比较 30、50 或 100 只。旧账户保留已登记的设置。',**editor_input('le_positions'))
    p['start']=input_date_in(a,'回测开始','start',p)
    p['stop']=input_date_in(b,'回测结束','stop',p)
    p['hold']=a.number_input('持仓交易日数',1,1389,p['hold'],**editor_input('le_hold'))
    p['interval']=b.number_input('调仓间隔（交易日）',1,1389,p['interval'],**editor_input('le_interval'))
    with disclosure(store,scope,'rules_open','期末开仓、调仓起点与基准'):
        policies=['do_not_start','continuous']
        p['incomplete_cycle_policy']=st.selectbox('期末开仓口径',policies,index=policies.index(p['incomplete_cycle_policy']),
            format_func=lambda v:'完整持有周期' if v=='do_not_start' else '连续账户 · 按日盯市',**editor_input('le_cycle_policy'))
        phase_options=list(range(-1,p['interval']))
        p['phase']=st.selectbox('调仓起点',phase_options,index=phase_options.index(p['phase']) if p['phase'] in phase_options else 0,
            format_func=lambda v:'全部起点' if v==-1 else f'起点 {v}',**editor_input('le_phase',phase_options))
        st.caption('到期卖出，按开盘前可用现金和空位买入。未能卖出的持仓继续占用名额。')
        p['benchmark']=st.selectbox('回测评价基准',list(BENCHMARK_LABELS),index=list(BENCHMARK_LABELS).index(p['benchmark']),
            format_func=BENCHMARK_LABELS.get,**editor_input('le_benchmark'))
    if p['mode'] == 'train':
        p.update(fees_from_editor(p, st.session_state))
        return
    # Keep fee inputs mounted even when closed so copied runs retain every override.
    with disclosure(store,scope,'costs_editor','交易费用与滑点'):
        _cost_editor(p,store,scope)


def _cost_editor(p,store,scope):
    p['stamp_policy']=st.selectbox('印花税规则',list(STAMP_LABELS),index=list(STAMP_LABELS).index(p['stamp_policy']),
        format_func=STAMP_LABELS.get,**editor_input('le_stamp_policy'))
    if p['stamp_policy']=='dated_cn_v1':
        st.caption('实际卖出日在 2023-08-28 前按 0.1%，此后按 0.05%；自动日期规则优先于下方固定或分段印花税输入。')
    a,b=st.columns(2)
    for idx,k in enumerate(FEES):
        scale=1 if k=='minimum' else 10000
        p['fees'][k]=[a,b][idx%2].number_input(LABEL[k],0.,(1e6 if k=='minimum' else 9999.),
            float(round(p['fees'][k]*scale,8)),step=.1,format='%.4f',
            disabled=k=='stamp' and p['stamp_policy']=='dated_cn_v1',**editor_input('le_'+k))/scale
    with disclosure(store,scope,'fees_open','分段费率与成交示例'):
        count=st.number_input('费用变更次数',0,100,len(p['segments']),**editor_input('le_fee_count'))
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
                        format='%.4f',disabled=k=='stamp' and p['stamp_policy']=='dated_cn_v1',**editor_input(f'le_seg{i}_{k}'))/scale
                segments.append(row)
        p['segments']=segments
        gross=st.number_input('示例成交额（元）',1.,1e12,10000.,**editor_input('le_example'))
        examples=[('基础费率',p['fees']),*[(r['date'],{k:r[k] for k in FEES}) for r in segments]]
        if p['stamp_policy']=='dated_cn_v1':
            examples=[('2023-08-28 前（基础佣金/滑点）',p['fees']|{'stamp':.001}),
                      ('2023-08-28 起（基础佣金/滑点）',p['fees']|{'stamp':.0005})]
        for label,fees in examples:
            f=rates(fees)
            st.caption(f'{label} · 买入费用和滑点 {f.fee(gross,False)+gross*f.slippage:,.2f} 元 · 卖出 {f.fee(gross,True)+gross*f.slippage:,.2f} 元')


def sweep_form(p):
    options=['','positions','initial_cash','hold','interval']
    saved_fee_sweep = None
    widget = 'le_sweep'
    if p['mode']=='train':
        widget = 'le_train_sweep'
        if p['sweep'] in (*FEES, 'stamp_policy'):
            saved_fee_sweep = p['sweep']
            options.append(saved_fee_sweep)
        options+=['release','horizon','algorithm','feature_transform','target_transform','missing_flags']
        if p['algorithm']=='Ridge':
            options+=['alpha']
        elif p['algorithm']!='IdentityHash':
            options+=['depth','rounds','learning_rate']
        if p['algorithm']=='LightGBM':
            options.append('leaves')
    else:
        options+=['stamp_policy', *[key for key in FEES if key!='stamp' or p['stamp_policy']=='custom']]
    selected = p['sweep']
    if p['mode']=='train' and not selected and widget not in st.session_state:
        selected = st.session_state.get('le_sweep', '')
    var=st.selectbox('对照参数',options,index=options.index(selected) if selected in options else 0,
        format_func=lambda k:'沿用已保存的账户对照' if k==saved_fee_sweep else LABEL[k] if k else '单次运行',
        **editor_input(widget,options))
    if saved_fee_sweep and var == saved_fee_sweep:
        return
    if not var:
        p.update(sweep='',values=[])
        return
    saved=p['values'] if p['sweep']==var else []
    if var in ('release','algorithm','feature_transform','target_transform','missing_flags','stamp_policy'):
        options={'release':FINANCE,'algorithm':ALGORITHMS,'feature_transform':FEATURE_METHODS,
                 'target_transform':TARGET_METHODS,'missing_flags':(False,True),'stamp_policy':tuple(STAMP_LABELS)}[var]
        values=st.multiselect('对照取值',options,default=saved or list(options)[:2],format_func=finance_label if var=='release' else str,**editor_input('le_values_'+var))
    else:
        scale=10000 if var in ('commission','stamp','slippage') else 1
        start=','.join(str(v*scale) for v in saved) if saved else ('30,50,100' if var=='positions' else '')
        raw=st.text_input('对照取值（逗号分隔）',start,**editor_input('le_values_'+var))
        values=[(int(v.strip()) if var in INTEGER else float(v.strip())/scale) for v in raw.replace('，',',').split(',') if v.strip()]
    p.update(sweep=var,values=values)


def submit(store,study,p,action):
    value=deepcopy(p)
    if action in ('prepare','coverage','diagnose'):
        value.update(mode=action,sweep='',values=[])
    variants(value)
    if action=='run' and value['mode']=='replay':
        validate_interval(*opening_dates(store,value['source']),value['start'],value['stop'])
    editor=saved(store,'editor/'+study)
    token=digest([study,editor['nonce'],action,value])[:32]
    key,new=store.register(value,token,draft=action=='draft',parent=editor.get('parent'),study=study)
    if new and action!='draft':
        store.launch(key)
    st.session_state.lab_selected=key
    st.session_state['lab_pending_tab']='history'
    st.rerun()


def prediction_picker(catalog,study,p):
    own=catalog.model_entries(study)
    trained={k:m for k,m in catalog.models.items() if m['source'] and m['owner'] in catalog.studies}
    others={m['owner'] for m in trained.values() if m['owner']!=study}
    groups={}
    if own:
        groups['study']='本实验已使用'
    if others:
        groups['other']='引用其他实验'
    groups['frozen']='冻结模型'
    reference=catalog.accounts.get(p['source'])
    initial=('study' if reference and reference['model'] in own else 'other' if reference else 'frozen')
    group=st.radio('预测来源',list(groups),index=list(groups).index(initial) if initial in groups else 0,
        format_func=groups.get,horizontal=True,**editor_input('le_source_group',groups))
    if group=='other':
        names=dated_labels((k,s['name'],s['created']) for k,s in catalog.studies.items() if k in others)
        owner=trained.get(reference['model'],{}).get('owner') if reference else None
        other=editor_record('来源实验','le_source_study',names,owner)
        own={k:v for k,v in catalog.model_entries(other).items() if k in trained and trained[k]['owner']==other}
    if group=='frozen':
        labels={k:k+' · XGBoost · 20 日' for k in ARCHIVES}
    else:
        labels={catalog.models[k]['source']:v for k,v in own.items() if catalog.models[k]['source']}
    if not labels:
        raise ValueError('此来源暂时没有可复用的完整预测。')
    source=p['source']
    if reference and source not in labels:
        source=catalog.models[reference['model']]['source']
    p['source']=editor_record('预测档案','le_archive',labels,source)
    _,available=opening_dates(catalog.store,p['source'])
    if available:
        st.caption(f'可回测的开盘交易日　{available[0]} — {available[-1]}')


def edit(store,catalog,study):
    view=restore_editor(store,study)
    st.session_state['_editor_visible']=study
    p=resolved(view['template'])
    parent=view.get('parent')
    p['mode']=st.radio('任务类型',['replay','train'],index=int(p['mode']=='train'),
        format_func=lambda k:'训练模型并回测' if k=='train' else '用已有预测跑回测',horizontal=True,**editor_input('le_mode'))
    left,right=st.columns([2.1,1.],gap='large')
    with left:
        p['name']=st.text_input('运行名称',p['name'],max_chars=100,**editor_input('le_name'))
        if p['mode']=='train':
            model_form(p,store)
        else:
            prediction_picker(catalog,study,p)
        account_form(p)
        sweep_form(p)
    with right:
        with st.container(border=True,key='lab_summary'):
            st.caption(f"{p['start']} 至 {p['stop']}")
            if p['mode']=='train':
                st.caption(f"{p['algorithm']} · {len(p['factors'])} 个因子 · 预测 {p['horizon']} 日")
            phase='全部起点' if p['phase']<0 else f"起点 {p['phase']}"
            policy="完整持有" if p['incomplete_cycle_policy']=='do_not_start' else "连续盯市"
            st.caption(f"{BENCHMARK_LABELS[p['benchmark']]} · {phase} · {policy}")
            if p['mode']=='replay':
                charge='按历史计税' if p['stamp_policy']=='dated_cn_v1' else '自定义印花税'
                st.caption(f"{charge} · 分段 {len(p['segments'])} 次" if p['segments'] else charge)
            if p['sweep']:
                comparison = ('已保存的账户对照' if p['mode']=='train' and p['sweep'] in (*FEES,'stamp_policy')
                              else '对照 '+LABEL[p['sweep']])
                st.write(f"{comparison} · {len(p['values'])} 组")
            if parent:
                original=store.get(parent)
                before=original['spec']|{'name':original['name'],'model_name':original['model_name']}
                hidden = {'fees','segments','stamp_policy'} if p['mode']=='train' else set()
                diffs=[f"{LABEL.get(k,k)}　{describe(k,before[k])} → {describe(k,p[k])}"
                       for k in p if k not in hidden and k in before and p[k]!=before[k]]
                if diffs:
                    with st.expander('相对复制来源的改动',expanded=True):
                        for detail in diffs:
                            st.caption(detail)
            if st.button('训练并回测' if p['mode']=='train' else '运行回测',type='primary',width='stretch'):
                submit(store,study,p,'run')
            if st.button('保存草稿',width='stretch'):
                submit(store,study,p,'draft')
            if p['mode']=='train':
                with st.expander('数据检查'):
                    if st.button('核对区间覆盖',width='stretch'):
                        submit(store,study,p,'coverage')
                    if st.button('生成并核验窗口',width='stretch'):
                        submit(store,study,p,'prepare')
                    if st.button('运行因子诊断',width='stretch'):
                        submit(store,study,p,'diagnose')
            st.caption('自动暂存')


@st.fragment(run_every='4s')
def progress_view(store,key):
    row=store.get(key)
    if row['state'] not in ('running','queued','cancelling'):
        st.rerun()
    st.caption(row['progress'])
    task_details(store,row)


def history(store,catalog,study):
    rows=[r for r in catalog.runs.values() if r['study_id']==study]
    if not rows:
        st.info('这个实验还没有运行记录。可在「配置运行」设置模型和回测参数。')
        return
    by={r['id']:r for r in rows}
    labels=dated_labels((r['id'],r['name']+' · '+STATE[r['state']],r['created']) for r in rows)
    scope='lab/'+study
    linked=st.session_state.pop('lab_selected',None)
    key=linked or st.query_params.get('experiment') or saved(store,scope).get('run')
    if key not in by:
        key=next(iter(by))
    remember(store,scope,run=key)
    with st.expander('选择运行记录'):
        query=st.text_input('查找本实验的运行',key='find_run_'+study).strip().casefold()
        records=[r for r in rows if query in labels[r['id']].casefold()]
        for r in page_rows(records,'runs_'+study,query):
            if st.button(labels[r['id']],key='run_record_'+r['id'],width='stretch'):
                open_study(store,study,'history',r['id'])
    if st.query_params.get('experiment')!=key:
        sync('实验与回测',study=study,tab='history',experiment=key)
    row=by[key]
    spec=row['spec']
    title_col, edit_col = st.columns([3,1], vertical_alignment='center')
    with title_col:
        section(row['name'],STATE[row['state']])
    rename_button(edit_col, '运行', key, row['name'], partial(store.rename, key))
    if row['state'] in ('running','queued','cancelling'):
        progress_view(store,key)
    else:
        st.caption(row['progress'])
        task_details(store,row)
    a,b=st.columns(2)
    if a.button('复制运行配置'):
        seed(store,study,spec|{'name':row['name'][:95]+' · 副本','model_name':store.model_name_for_copy(row)},key)
        st.session_state['lab_pending_tab']='edit'
        st.rerun()
    if b.button('刷新进度'):
        st.rerun()
    lost=interrupted(row)
    if lost:
        st.warning('原工作进程已退出，可以重试。')
    if (row['state'] in ('failed','cancelled') or lost) and st.button('重新提交'):
        if lost:
            store.set_state(key,'failed','原进程中断')
        new,_=store.register(spec,uuid4().hex,parent=key,study=study)
        store.launch(new)
        st.session_state.lab_selected=new
        st.rerun()
    if row['state']=='draft' and st.button('运行此草稿',type='primary'):
        if spec['mode']=='replay':
            validate_interval(*opening_dates(store,spec['source']),spec['start'],spec['stop'])
        new,created=store.register(spec,digest(['draft',key,spec])[:32],parent=key,study=study)
        if created:
            store.launch(new)
        st.session_state.lab_selected=new
        st.rerun()
    with st.expander('运行编号与归属'):
        st.caption('运行编号 '+key+' · 创建 '+local_date(row['created'],True))
        targets=dated_labels((k,s['name'],s['created']) for k,s in catalog.studies.items() if k!=study)
        if targets:
            target=st.selectbox('移入实验',list(targets),index=None,placeholder='选择目标实验',format_func=targets.get,key='move_'+key)
            if st.button('移动此运行',disabled=not target):
                store.move_run(key,target)
                open_study(store,target,'history',run=key)
    if row['state']!='complete':
        return
    record=store.result(key)
    if 'elapsed_seconds' in record:
        st.caption(f"本次运行耗时 {record['elapsed_seconds']:.1f} 秒")
    result=record['results']
    if spec['mode']=='diagnose':
        diagnostic_view(store.settings,result[0],key)
    elif spec['mode']=='coverage':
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
        if len(result)==1:
            peers=dated_labels((r['id'],r['name'],r['created']) for r in rows if r['id']!=key and r['spec']['mode'] in ('replay','train') and r['state']=='complete')
            peer=select(store,'run/'+key,'peer','加入另一份运行',['',*peers],labeler=lambda q:peers.get(q,'仅看本次运行'),mutable_labels=True)
            if peer:
                other=store.result(peer)['results']
                j=select(store,'run/'+key+'/'+peer,'case','对照运行的组合',range(len(other)),
                         labeler=lambda i:catalog.group_label(f'local/{peer}/{i}', i),mutable_labels=True)
                result=result+[other[j]]
                keys.append(f'local/{peer}/{j}')
        compare(catalog,result,keys)


def open_study(store,study,tab=None,run=None,*,opened_link=False):
    st.session_state.pop('lab_detail',None)
    if not opened_link:
        activate_page(store)
    remember(store,'lab',active=study)
    if study is None:
        # A direct link may have bypassed the directory while another subview was saved.
        st.session_state['_lab_mode'] = LAB_VIEWS['directory']
    if tab:
        st.session_state.lab_pending_tab=tab
    if run:
        st.session_state.lab_selected=run
    sync('实验与回测',study=study,experiment=run,tab=tab,view=None if study else 'directory')
    st.rerun()


def return_to_directory(catalog,study):
    category = 'example' if study in FROZEN else catalog.studies[study]['category']
    st.session_state['lab_directory_category'] = category
    open_study(catalog.store,None)


def page_rows(rows,scope,query=''):
    limit=12
    if len(rows)<=limit:
        return rows
    pages=(len(rows)+limit-1)//limit
    page=st.number_input('页码',min_value=1,max_value=pages,value=1,step=1,key=scope+'_'+digest(query)[:10])
    return rows[(page-1)*limit:page*limit]


def directory(store,catalog=None):
    with st.container(key="lab_toolbar", horizontal=True, vertical_alignment="center"):
        route = workspace_tabs(store, "实验与回测")
        unavailable_store = bool(st.session_state.get("_preference_unavailable"))
        with st.popover("新建实验", disabled=unavailable_store):
            with st.form("new_study", clear_on_submit=True):
                name = st.text_input("实验名称", max_chars=100, placeholder="例如短周期动量研究")
                if st.form_submit_button("创建并打开", type="primary"):
                    open_study(store, store.new_study(name), "overview")
    if unavailable_store:
        st.warning("个人设置暂时不可用。仍可只读查看发布对比。")
    if route=="published":
        from ui.formal_studies import formal_page
        formal_page(store.settings)
        return
    if route == 'trends':
        from ui.stock_trend_view import stock_trend_view
        stock_trend_view(store.settings)
        return
    if route == 'capacity':
        from ui.capacity_view import capacity_study_view
        capacity_study_view(store.settings)
        return
    if unavailable_store:
        from ui.formal_studies import formal_page
        formal_page(store.settings)
        return
    if catalog is None:
        try:
            catalog=cached_catalog(store)
        except sqlite3.Error:
            st.warning("个人实验目录不可用。可切换到“发布对比”查看已验收记录。")
            return
    with st.container(key="study_filters", horizontal=True, vertical_alignment="center"):
        category = select(store, "directory", "category", "实验目录", CATEGORIES, labeler=CATEGORIES.get,
                          kind="radio", label_visibility="collapsed", width="content",
                          force=st.session_state.pop("lab_directory_category", None))
        filters = st.container(key="study_search", horizontal=True, vertical_alignment="center")
    items=[s for s in catalog.studies.values() if s['category']==category]
    groups=list(FROZEN) if category=='example' else []
    events={s['id']:catalog.event_dates(s['id']) for s in items}
    unavailable={}
    for group in groups:
        try:
            events[group]=catalog.event_dates(group)
        except SOURCE_ERRORS as exc:
            unavailable[group]=source_issue(exc)
    dates=sorted({d for values in events.values() for d in values},reverse=True)
    with filters:
        scope = "directory/" + category
        query = text_field(store, scope, "query", "查找实验", placeholder="查找实验",
                           label_visibility="collapsed").strip().casefold()
        with st.popover("筛选", icon=":material/tune:"):
            chosen = select(store, scope, "event_date", "实验活动日期", ["全部日期", *dates])
            details = st.toggle("显示创建日、版本与账户数", key="study_details")
            st.caption("按创建、训练或账户发布日筛选。")
    if chosen != "全部日期":
        st.caption(f"活动日期 · {chosen}")
    studies=[s for s in items if query in s['name'].casefold() and (chosen=='全部日期' or chosen in events[s['id']])]
    repeated = {name for name, n in Counter(s["name"] for s in studies).items() if n > 1}
    dated=dated_labels((s['id'],s['name'],s['created']) for s in studies)
    if not studies and category=='mine':
        st.caption('没有匹配的实验。' if query else '这里还没有实验。')
    for s in page_rows(studies,'directory_'+category,chosen+query):
        study=s['id']
        with st.container(key="study_row_" + study):
            show_info = details or s["name"] in repeated
            title, meta = st.columns([1.5, 1], vertical_alignment="center") if show_info else (st, None)
            if title.button(s["name"], key="open_" + study, width="stretch", type="tertiary",
                            icon=":material/chevron_right:", icon_position="right"):
                open_study(store, study, "overview")
            if meta:
                n, m = catalog.counts(study)
                created = dated[study].removeprefix(s["name"] + " · ")
                meta.html(f'<div class="study-meta"><time>{esc(created)}</time><span>{n} 个版本 · {m} 个账户</span></div>')
    if category=='example':
        section('冻结研究档案')
        for group,name in FROZEN.items():
            if query not in name.casefold():
                continue
            if group in unavailable:
                st.warning(name+' · 归档来源待核 · '+unavailable[group])
            elif ((chosen=='全部日期' or chosen in events[group])
                  and st.button(name+' · 归档登记 '+local_date(catalog.frozen_date(group)),key='archive_'+group)):
                open_study(store,group)
        topics = disclosure(store,'directory/example','topics','历史研究专题')
        if topics.open:
            with topics:
                from ui.market_factor_research import research_page
                from ui.report_models import archived_research
                research_page(store.settings)
                archived_research(store.settings)


def overview(store,catalog,study):
    models=catalog.model_entries(study)
    if not models:
        st.caption('训练或引用预测后，可在此查看版本和账户。')
    else:
        detail=st.toggle('显示算法、期限和日期', key='model_dates_'+study)
        repeated=Counter(catalog.models[mid]['name'] for mid in models)
        keys=list(models)
        if len(keys)>6:
            query=st.text_input('查找训练版本',key='find_model_'+study).strip().casefold()
            keys=page_rows([k for k in keys if query in models[k].casefold()],'versions_'+study,query)
        for mid in keys:
            model=catalog.models[mid]
            accounts=catalog.account_labels(study,mid)
            title = models[mid] if detail or repeated[model['name']]>1 else model['name']
            with st.container(key='model_row_'+digest(mid)[:12]):
                if st.button(f"{title} · {len(accounts)} 个回测账户", key='eval_'+mid, width='stretch',
                             icon=":material/chevron_right:", icon_position="right", disabled=not accounts):
                    goto('模型研究',next(iter(accounts)))
    train,replay=st.columns(2)
    if train.button('新增训练配置',width='stretch'):
        seed(store,study,defaults()|{'mode':'train','name':'新训练'})
        open_study(store,study,'edit')
    if replay.button('新增回测配置',width='stretch'):
        source=next((catalog.models[k]['source'] for k in catalog.by_study[study] if catalog.models[k]['source']), 'M0')
        seed(store,study,defaults()|{'source':source})
        open_study(store,study,'edit')


def lab_page(settings):
    store=LabStore(settings)
    if not st.session_state.get('lab_detail') and not st.session_state.get('_open_result'):
        if (st.session_state.pop('_clear_lab_active',False)
                or st.query_params.get('view') in LAB_VIEWS
                or not (st.query_params.get('study') or saved(store,'lab').get('active'))):
            directory(store)
            return
    try:
        catalog=cached_catalog(store)
    except sqlite3.Error:
        st.warning('个人实验目录不可用，以下展示数据仓库中的正式发布。')
        from ui.formal_studies import formal_page
        formal_page(settings)
        return
    detail=st.session_state.get('lab_detail')
    if detail:
        view,link=detail
        if not link:
            # A saved five-tab navigation may contain only the page, without a URL selection.
            scope='models' if view=='模型研究' else 'backtest'
            group=saved(store,scope).get('group','mine')
            owner=saved(store,scope+'/'+group).get('study')
            mid=saved(store,scope+'/'+str(owner)).get('model')
            accounts=list(catalog.account_labels(owner,mid)) if mid in catalog.by_study.get(owner,{}) else []
            previous=saved(store,scope+'/'+str(owner)+'/'+str(mid)).get('account')
            link=(previous if previous in accounts else (accounts[0] if accounts else None))
            if owner in FROZEN and mid:
                link=f'frozen/{owner}/{mid}'
        if link:
            context=catalog.target(link)
            owner,mid=context['study'],context['model']
            title=FROZEN.get(owner) or catalog.studies[owner]['name']
            version=mid if owner in FROZEN else catalog.models[mid]['name']
            with st.container(key='lab_breadcrumb',horizontal=True,gap='small',vertical_alignment='center'):
                if st.button('实验目录',key='crumb_root'):
                    return_to_directory(catalog,owner)
                divider='<span class="crumb-sep" aria-hidden="true">›</span>'
                st.html(divider,width='content')
                if st.button(title,key='crumb_study'):
                    open_study(store,owner,'overview')
                if view=='历史回测':
                    st.html(divider,width='content')
                    if st.button(version,key='crumb_version'):
                        goto('模型研究',context.get('anchor',link),accounts_panel=True)
            if view=='模型研究':
                from ui.lab_results import model_view
                heading(version,'')
                model_view(settings,context=context,catalog=catalog)
            else:
                from ui.report_backtest import backtest_page
                backtest_page(settings,context=context,catalog=catalog)
            return
        st.session_state.pop('lab_detail',None)
    target=st.session_state.pop('_open_result',None)
    if target:
        if target not in catalog.runs:
            st.warning('链接中的运行未找到。')
        else:
            open_study(store,catalog.runs[target]['study_id'],'history',run=target,opened_link=True)
    study = st.query_params.get('study') or saved(store,'lab').get('active')
    try:
        from ui import rank_exit_history, rank_factor_study
        if study==rank_factor_study.STUDY:
            if st.button('返回实验目录'):
                st.session_state['lab_directory_category']='mine'
                open_study(store,None)
            rank_factor_study.report(settings)
            return
        if study==rank_exit_history.STUDY:
            if catalog.rank_accounts and st.button('返回版本的关联账户'):
                anchor = rank_exit_history.index()['related_fixed_account']['account']
                goto('模型研究',anchor,accounts_panel=True)
            if st.button('返回实验目录',key='rank_exit_back'):
                st.session_state['lab_directory_category']='mine'
                open_study(store,None)
            rank_exit_history.report(settings)
            return
        if study in FROZEN:
            from quant_core.workbench.reports import Archive
            heading(FROZEN[study],'冻结研究档案')
            if st.button('返回实验目录'):
                return_to_directory(catalog,study)
            archive=Archive(settings,study)
            for cell in archive.cells:
                if st.button(cell+' · XGBoost · 20 日',key='frozen_'+cell,width='stretch'):
                    goto('模型研究',f'frozen/{study}/{cell}')
            return
        if study not in catalog.studies:
            directory(store,catalog)
            return
        name,edit_col,back=st.columns([3,1,1],vertical_alignment='center')
        with name:
            heading(catalog.studies[study]['name'],'')
        rename_button(edit_col, '实验', study, catalog.studies[study]['name'], partial(store.rename_study, study))
        if back.button('返回实验目录',width='stretch'):
            return_to_directory(catalog,study)
        labels={'overview':'实验概览','edit':'配置运行','history':'运行记录'}
        tab=select(store,'lab/'+study,'tab','实验视图',labels,labeler=labels.get,kind='radio',
                   force=st.session_state.pop('lab_pending_tab',None),label_visibility='collapsed')
        if tab == 'overview':
            study_meta(catalog,study)
        else:
            study_issues(catalog,study)
        if tab!='history' or not st.query_params.get('experiment'):
            sync('实验与回测',study=study,tab=tab)
        if tab=='edit':
            try:
                with st.container(key='lab_editor'):
                    edit(store,catalog,study)
            finally:
                stash_editor(store,study)
        elif tab=='history':
            history(store,catalog,study)
        else:
            overview(store,catalog,study)
    except (ValueError,FileNotFoundError) as exc:
        st.error(str(exc))
