"""本地研究实验的参数与单变量对照，两类任务共用一份校验。"""
from bisect import bisect_right
from copy import deepcopy
from dataclasses import replace
from datetime import date
import math
import re

from .backtest_contract import Execution, comparison_contracts
from .cross_section import FEATURE_METHODS, TARGET_METHODS
from .workbench_factors import active_factors
from .lab_market_formulas import TRAINING_FORMULAS

FINANCE = ('v9','target_recovery_v1')
FIXED_ALGORITHMS = ('IdentityHash','SingleFactor','EqualRank')
ALGORITHMS = ('XGBoost','LightGBM','Ridge',*FIXED_ALGORITHMS)
ARCHIVES = ('M0','M1','M2','M3','M0_static','M1_static','M0_expanding_quarterly','M1_expanding_quarterly')
KNOWN = {f.key for f in active_factors()} | set(TRAINING_FORMULAS)
FEES = ('commission','minimum','stamp','slippage')
BOUNDS = {'initial_cash': (0.01,1e12), 'positions': (1,1000), 'hold': (1,1389),
          'interval': (1,1389), 'horizon': (1,1389), 'depth': (1,16), 'rounds': (1,2000),
          'leaves': (2,1024), 'learning_rate': (0.0001,1.), 'alpha': (0.000001,1e8)}
INTEGER = {'positions','hold','interval','horizon','depth','rounds','leaves'}
SWEEPS = ('positions','initial_cash','hold','interval','release','horizon','algorithm','depth','rounds','learning_rate','leaves','alpha',
          'feature_transform','target_transform','missing_flags','stamp_policy',*FEES)
# 万三是已登记研究的对照费率，新账户按个人账户费率建档。
BASE_FEE = dict(commission=.0003,minimum=5.,stamp=.0005,slippage=.001)
DEFAULT_ACCOUNT_FEES = BASE_FEE | {'commission': .0001}
STAMP_POLICIES = ('dated_cn_v1', 'custom')
BENCHMARKS = ('000852.SH', '000905.SH', '000300.SH', 'none')
# 缺少这些键的旧配置继续使用原计算口径，不借默认值升级历史实验。
LEGACY_OPTIONS = dict(feature_transform='raw',target_transform='raw',mad_scale=5.0,missing_flags=False,
    stamp_policy='custom',benchmark='none',diagnostic_horizons=[1,5,10,20],diagnostic_groups=5,
    incomplete_cycle_policy='do_not_start',candidate_policy='frozen_momentum')


def resolved(spec):
    return deepcopy(LEGACY_OPTIONS) | deepcopy(spec)


def defaults(*, fees=None):
    return dict(mode='replay',name='新回测',model_name='我的选股模型',source='M0',release=FINANCE[-1],
        factors=['mom_5','mom_10','mom_20'],algorithm='XGBoost',schedule='static',horizon=20,
        depth=3,rounds=120,leaves=8,learning_rate=.05,alpha=1.,train='2021-01-04',
        validation='2024-01-01',evaluation='2025-01-01',end='2026-10-30',
        start='2025-01-02',stop='2026-10-30',initial_cash=1000000.,positions=50,
        hold=20,interval=21,phase=-1,fees=(DEFAULT_ACCOUNT_FEES if fees is None else fees).copy(),segments=[],sweep='',values=[],
        **(deepcopy(LEGACY_OPTIONS) | dict(feature_transform='mad_rank',target_transform='rank',
                                        stamp_policy='dated_cn_v1',benchmark='000852.SH',candidate_policy='selected_factors')))


def title(value):
    if not isinstance(value,str) or not 1 <= len(value.strip()) <= 100 or any(ord(c)<32 for c in value):
        raise ValueError('名称须为 1 至 100 字')
    return value.strip()


def day(value):
    if not isinstance(value,str) or date.fromisoformat(value).isoformat()!=value:
        raise ValueError('日期须为 YYYY-MM-DD')
    return value


def number(value,lo,hi,integer=False):
    return type(value) in ((int,) if integer else (int,float)) and math.isfinite(value) and lo<=value<=hi


def rates(row):
    if not isinstance(row,dict) or set(row)!=set(FEES):
        raise ValueError('费用字段不完整')
    return Execution(**row)


def verify(p):
    required=set(defaults())-set(LEGACY_OPTIONS)
    if not required<=set(p)<=set(defaults()) or p['mode'] not in ('replay','train','prepare','coverage','diagnose'):
        raise ValueError('实验配置不完整或模式无效')
    p=resolved(p)
    title(p['name'])
    title(p['model_name'])
    if p['source'] not in ARCHIVES and not re.fullmatch(r'local/[0-9a-f]{32}/[0-9]+',p['source']):
        raise ValueError('请选择已登记的预测')
    if p['release'] not in FINANCE or p['algorithm'] not in ALGORITHMS or p['schedule'] not in ('static','quarterly'):
        raise ValueError('数据、算法或日程无效')
    fs=p['factors']
    if not isinstance(fs,list) or not 1<=len(fs)<=32 or len(fs)!=len(set(fs)):
        raise ValueError('请选择不重复的因子')
    for f in fs:
        if f not in KNOWN and not re.fullmatch(r'mine_[a-z][a-z0-9_]{0,54}',f) and not (re.fullmatch(r'mom_[1-9][0-9]{0,3}',f) and int(f[4:])<=1389):
            raise ValueError('未登记的因子或动量窗口')
    for key,(lo,hi) in BOUNDS.items():
        if not number(p[key],lo,hi,key in INTEGER):
            raise ValueError(f'{key} 超出可用范围 {lo}–{hi}')
    if not number(p['phase'],-1,p['interval']-1,True):
        raise ValueError('起始相位须小于调仓间隔')
    for k in ('train','validation','evaluation','end','start','stop'):
        day(p[k])
    if not p['train']<p['validation']<p['evaluation']<=p['end'] or p['start']>p['stop']:
        raise ValueError('训练、验证、评价或回测日期顺序无效')
    if p['mode']=='train' and not p['evaluation']<=p['start']<=p['stop']<=p['end']:
        raise ValueError('回测须位于历史评价区间内')
    rates(p['fees'])
    if p['feature_transform'] not in FEATURE_METHODS or p['target_transform'] not in TARGET_METHODS:
        raise ValueError('截面或标签处理方法无效')
    if not number(p['mad_scale'],1.,10.) or type(p['missing_flags']) is not bool:
        raise ValueError('MAD 倍数或缺失标志设置无效')
    if p['stamp_policy'] not in STAMP_POLICIES or p['benchmark'] not in BENCHMARKS:
        raise ValueError('印花税规则或基准无效')
    if p['incomplete_cycle_policy'] not in ('do_not_start','continuous'):
        raise ValueError('未知期末开仓口径')
    if p['candidate_policy'] not in ('selected_factors','frozen_momentum','complete_factors'):
        raise ValueError('未知评分候选口径')
    if p['algorithm'] in ('SingleFactor','EqualRank') and (p['candidate_policy']!='complete_factors'
            or p['feature_transform']!='raw' or p['missing_flags'] or p['schedule']!='static'):
        raise ValueError('固定因子评分使用完整候选、原始因子和静态规则')
    if p['stamp_policy']=='dated_cn_v1' and (p['start']<'2008-09-19' or p['stop']>'2026-10-30'):
        raise ValueError('日期印花税 v1 仅覆盖已核实的 2008-09-19 至 2026-10-30 历史区间')
    horizons=p['diagnostic_horizons']
    if (not isinstance(horizons,list) or not 1<=len(horizons)<=5 or
            any(not number(h,1,1389,True) for h in horizons) or len(set(horizons))!=len(horizons)):
        raise ValueError('诊断期限须为 1 至 5 个不同的正整数')
    if type(p['diagnostic_groups']) is not int or p['diagnostic_groups'] not in (5,10):
        raise ValueError('诊断分组须为 5 或 10 组')
    if type(p['segments']) is not list or len(p['segments'])>100:
        raise ValueError('分段费用无效')
    dates=[]
    for r in p['segments']:
        dates.append(day(r['date']))
        rates({k:v for k,v in r.items() if k!='date'})
    if dates!=sorted(set(dates)) or any(not p['start']<=d<=p['stop'] for d in dates):
        raise ValueError('费率生效日须在回测期内、递增且唯一')
    return p


def variants(spec):
    verify(spec)
    spec=resolved(spec)
    k,values=spec['sweep'],spec['values']
    if not k and values==[]:
        return [deepcopy(spec)]
    if k not in SWEEPS or not isinstance(values,list) or not 2<=len(values)<=12 or len(set(values))!=len(values):
        raise ValueError('单变量对照需要 2 至 12 个不同的值')
    if k in ('release','horizon','algorithm','depth','rounds','learning_rate','leaves','alpha',
             'feature_transform','target_transform','missing_flags') and spec['mode']!='train':
        raise ValueError('修改模型设置需要训练模式')
    if k in FEES and spec['segments']:
        raise ValueError('比较单项费率请使用整段固定费用')
    if spec['algorithm'] in FIXED_ALGORITHMS and k in ('rounds','depth','leaves','learning_rate','alpha'):
        raise ValueError('同池哈希对照没有可拟合参数')
    if k=='stamp' and spec['stamp_policy']!='custom':
        raise ValueError('比较固定印花税请先选择自定义费率')
    if (k=='leaves' and spec['algorithm']!='LightGBM' or k=='alpha' and spec['algorithm']!='Ridge'
            or k in ('depth','rounds','learning_rate') and spec['algorithm']=='Ridge'):
        raise ValueError('选定算法不使用该参数')
    result=[]
    for value in values:
        p=deepcopy(spec)
        (p['fees'] if k in FEES else p)[k]=value
        p.update(sweep='',values=[])
        result.append(verify(p))
    return result


def contract(p,horizon):
    return replace(comparison_contracts()['C'],initial_cash=p['initial_cash'],max_positions=p['positions'],
        hold_market_days=p['hold'],rebalance_interval=p['interval'],label_horizon=horizon,
        execution=rates(p['fees']),incomplete_cycle_policy=p.get('incomplete_cycle_policy','do_not_start'))


def fee_calendar(p,calendar):
    dates=[row['date'] for row in p['segments']]
    if not set(dates)<=set(calendar.strftime('%Y-%m-%d')):
        raise ValueError('费率生效日须为实际交易日')
    timeline=[rates(p['fees']),*[rates({k:s[k] for k in FEES}) for s in p['segments']]]
    policy=p.get('stamp_policy','custom')
    def effective(at):
        day=at.date().isoformat()
        rate=timeline[bisect_right(dates,day)]
        if policy=='custom':
            return rate
        checked_through = '2026-11-27' if policy=='dated_cn_20261127' else '2026-10-30'
        if not '2008-09-19'<=day<=checked_through:
            raise ValueError('成交日超出已核实的日期印花税 v1 区间')
        # 按实际卖出成交日，含延迟卖出；不使用信号日或计划到期日。
        return replace(rate,stamp=.001 if day<'2023-08-28' else .0005)
    return effective
