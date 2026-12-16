"""Describe the actual originating fit, even when another study reuses its predictions."""
import pandas as pd
import streamlit as st

from quant_core.lab_spec import FIXED_ALGORITHMS, resolved
from quant_core.workbench_factors import factors_for_version
from ui.lab_methods import FEATURE_LABELS, TARGET_LABELS
from ui.report_layout import esc, facts


def interval(start,stop):
    """Lab split dates are half-open on planned entry time."""
    return f"{str(start)[:10]} 至 {(pd.Timestamp(stop)-pd.Timedelta(days=1)).date()}"


def show_factors(names):
    st.markdown('**评分因子**')
    if names:
        st.html('<ul class="factor-names">'+''.join(f'<li>{esc(name)}</li>' for name in names)+'</ul>')
    else:
        st.caption('身份与信号日哈希')


def show_training(catalog,summary_host,*,model=None,archive=None,cell=None,details=True):
    if archive:
        run,_,version=archive.cells[cell]
        plan=archive.plan
        feature_model=next(f for f in plan.models if cell==f.name or cell.startswith(f.name+'_'))
        features=list(feature_model.feature_names)
        if not details:
            summary_host.caption(f'冻结模型 · XGBoost · {plan.label["horizon"]} 个交易日')
            return
        d=plan.dates
        with summary_host:
            facts([('评分方法','XGBoost'), ('预测期限',f'{plan.label["horizon"]} 个交易日'),
                   ('训练标签','原始开盘收益'), ('评分因子数',len(features))])
        show_factors(features)
        st.caption('冻结运行版本　'+version[:12])
        st.write('模型参数　'+str(plan.training['rounds'])+' 轮，树深 '+str(plan.training['parameters']['max_depth'])
                 +'，学习率 '+str(plan.training['parameters']['eta']))
        st.write('训练开始　'+d['train_start']+'　·　首次拟合截止　'+d['validation_start'])
        stages=plan.output.get('prediction_stages',[])
        if 'validation' in stages:
            st.write('验证区间　'+interval(d['validation_start'],d['diagnostic_start']))
        else:
            st.caption('该冻结档案只发布历史评价段预测。')
        st.write('历史评价　'+interval(d['diagnostic_start'],d['diagnostic_end']))
        batches=[]
        policy=cell.removeprefix(feature_model.name+'_')
        for row in run.get('model_versions',[]):
            if row['feature_model']==feature_model.name:
                for win in row['prediction_windows']:
                    if win['policy']==policy:
                        batches.append({'拟合版本':row['model_version'],'拟合截止':row['fit_cutoff'],
                            '训练样本':row['supervised_rows'],'预测开始':win['valid_from'],'预测结束（不含）':win['valid_to']})
        if batches:
            st.dataframe(batches,hide_index=True,width='stretch')
        elif run.get('sample_counts',{}).get('train'):
            st.write(f"成熟训练样本　{run['sample_counts']['train']['supervised']:,}")
        return
    prediction=model['prediction']
    score_factors=prediction.get('score_factors',prediction['factors'] if prediction['algorithm']!='IdentityHash' else [])
    algo=prediction['algorithm']
    fixed=algo in FIXED_ALGORITHMS
    prep=prediction.get('preprocessing',{})
    method={'SingleFactor':'单因子排序','EqualRank':'因子排名等权','IdentityHash':'同池哈希排序'}.get(algo,algo)
    label='固定规则，无需训练' if fixed else TARGET_LABELS[prep.get('target_transform','raw')]
    if details:
        with summary_host:
            facts([('评分方法',method), ('因子检验期限' if algo=='SingleFactor' else '预测期限',f'{prediction["horizon"]} 个交易日'),
                   ('训练标签',label), ('评分因子数',len(score_factors))])
    else:
        expected = f'{prediction["horizon"]} 日 · {method}'
        if model['name'] != expected or algo == 'SingleFactor':
            period = '因子检验期限' if algo == 'SingleFactor' else '预测期限'
            summary_host.caption(f'{method} · {period} {prediction["horizon"]} 个交易日')
    owner=catalog.accounts.get(model.get('source'))
    if not owner:
        st.warning('原训练登记缺档，训练区间与参数待核。')
        return
    if not details:
        return
    spec=resolved(owner['item']['spec'])
    spans=[] if fixed else [('训练区间',interval(spec['train'],spec['validation']))]
    spans.extend([('验证区间',interval(spec['validation'],spec['evaluation'])),
                  ('历史评价',f"{spec['evaluation']} 至 {spec['end']}")])
    facts(spans)
    frozen=catalog.store.get(owner['run'])['pins']
    catalogued=factors_for_version(prediction['release'])
    names={f.key:f.name for f in catalogued}
    versions={f.key:str(f.version) for f in catalogued}
    for key,item in frozen.get('market_formulas',{}).get('factors',{}).items():
        names[key]=item['name']
        versions[key]=item['definition_sha256'][:12]
    if 'factor_mining' in frozen:
        from quant_core.factor_mining import release
        pin=frozen['factor_mining']['release']
        _,rec=release(catalog.store.settings,pin)
        for key in frozen['factor_mining']['factors']:
            names[key]=rec['factors'][key]['name']
            versions[key]=pin['sha256'][:12]
    show_factors([names.get(k,k) for k in score_factors])
    with st.expander('因子版本与候选池'):
        if score_factors!=prediction['factors']:
            st.caption('共同候选池要求的因子　'+'、'.join(names.get(k,k) for k in prediction['factors']))
        st.dataframe([{'因子':names.get(k,k),'版本':versions.get(k,'依训练登记'),'用于评分':'是' if k in score_factors else '否'}
                      for k in prediction['factors']],width='stretch',hide_index=True)
    target=prep.get('target_transform','raw')
    description={
        'raw':'原始收益保留涨跌幅，例如上涨 5% 记为 0.05。',
        'demean':'训练标签为原始收益减去同一信号日已成熟样本的平均收益。',
        'rank':'训练标签按同一信号日的成熟收益排序，数值在 0 和 1 之间。越接近 1，收益排名越靠前。',
    }
    st.caption('从信号后下一交易日的开盘报价起算。'+('' if fixed else description[target]))
    if fixed:
        st.write('训练　规则没有拟合步骤。评价使用原始开盘收益。')
    else:
        st.write(('季度扩展训练' if prediction['schedule']=='quarterly' else '一次训练')+'　·　因子处理　'
                 +FEATURE_LABELS[prep.get('feature_transform','raw')])
        if algo in ('XGBoost','LightGBM'):
            st.write(f"模型参数　{spec['rounds']} 轮，树深 {spec['depth']}，学习率 {spec['learning_rate']:g}"+
                     (f"，最大叶数 {spec['leaves']}" if algo=='LightGBM' else ''))
            if prediction.get('fit_parameters'):
                with st.expander('全部拟合参数'):
                    st.json(prediction['fit_parameters'])
        elif algo=='Ridge':
            st.write(f"正则强度　{spec['alpha']:g}")
    if prediction.get('versions'):
        fits=pd.DataFrame(prediction['versions'])
        fits['valid_to']=fits.valid_from.shift(-1).fillna(str((pd.Timestamp(spec['end'])+pd.Timedelta(days=1)).date()))
        st.dataframe(fits[['version','cutoff','rows','valid_from','valid_to']].rename(columns={
            'version':'拟合版本','cutoff':'标签成熟截止（不含）','rows':'训练样本','valid_from':'预测开始','valid_to':'预测结束（不含）'}),
            hide_index=True,width='stretch')
    st.caption('预测版本 '+prediction['id']+'　·　行情输入 '+frozen['price']['price_volume_v1']['comparison']['sha256'][:12])
