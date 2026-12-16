"""Reviewed factor metadata, separate from training admission and investment evidence."""
from copy import deepcopy
from pathlib import Path

from .experiment_plan import BASE_FEATURES, EXTRA_FEATURES, FEATURE_DEFINITIONS, FEATURE_VERSION
from .infra.hashing import sha256
from .financial_factors import FACTORS as FINANCIAL_FACTORS, VERSION as FINANCIAL_VERSION

FACTOR_IDS = BASE_FEATURES + EXTRA_FEATURES
NAMES = dict(mom_5='5日动量', mom_10='10日动量', mom_20='20日动量',
             realized_vol_20='20日实现波动率', amount_ratio_5_20='5/20日相对成交额')
NAMES.update({k: v[0] for k, v in FINANCIAL_FACTORS.items()})
SCOPE = '沪深普通A股历史候选池，保留历史退市证券；不代表全市场完整或实盘准入'
AVAILABILITY = '信号日15:01 Asia/Shanghai为历史假设；实际历史接收时间未验证'


def factor_record(factor_id, *, financial_library=None):
    if financial_library is not None and factor_id.startswith('csmar.'):
        if factor_id not in financial_library.specs:
            raise ValueError('来源字段尚未列入冻结的财务特征集合')
        source=financial_library.catalog[factor_id]
        eligible=source['history_status']=='conditional_history'
        return dict(factor_id=factor_id,name=source['name'],version=financial_library.policy['version'],
                    definition=source['source_definitions'],dependencies=source['dependencies'],
                    availability=financial_library.policy['available'],scope=SCOPE,
                    data_status=source['history_status'],missing_policy=source['block_reason'] or '逐项保留缺失原因',
                    value_source=financial_library.release['id'],admission='按记录核验后作历史探索' if eligible else '仅查询供应商截面',
                    implementation=dict(module='src/quant_core/csmar_indicator_library.py',callable='IndicatorLibrary.features'))
    if factor_id in FINANCIAL_FACTORS:
        return dict(factor_id=factor_id, version=FINANCIAL_VERSION, name=NAMES[factor_id],
            definition=dict(formula=FINANCIAL_FACTORS[factor_id][1], unit='decimal_ratio'),
            availability='B级逐字段合并公告对账，日期型公告自上海次日零点起允许进入后续信号',
            scope=SCOPE, admission='仅独立财务版本的有界诊断；不加入旧模型特征白名单',
            missing_policy='缺前史、报表口径、修订冲突、非正分母、陈旧及未对账字段逐项阻断',
            implementation=dict(module='src/quant_core/financial_factors.py', callable='FinancialState.snapshot',
                                sha256=sha256(Path(__file__).with_name('financial_factors.py'))))
    if factor_id not in FACTOR_IDS:
        raise ValueError('未审核的因子不能计算或训练')
    base = factor_id in BASE_FEATURES
    window = int(factor_id.split('_')[1]) if base else 20 if factor_id == 'realized_vol_20' else 25
    module = 'research_dataset.py' if base else 'price_volume_features.py'
    definition = dict(formula=f'close_post[T]/close_post[T-{window}]-1', unit='decimal_return',
                      prices=window+1, market_days=window) if base else deepcopy(FEATURE_DEFINITIONS[factor_id])
    fields = ['close_post', 'security_id', 'trade_date', 'market_calendar']
    if not base:
        fields += ['is_suspended', 'trade_status_native']
    if factor_id == 'amount_ratio_5_20':
        fields = ['amount_cny', 'units_verified', 'is_suspended', 'trade_status_native',
                  'security_id', 'trade_date', 'market_calendar']
    return dict(factor_id=factor_id, version='frozen-momentum-v1' if base else FEATURE_VERSION,
        name=NAMES[factor_id], definition=definition, dependencies=fields,
        availability=AVAILABILITY, availability_status='historical_assumption_not_verified_PIT',
        missing_policy=('完整固定市场日窗口内价格须全部正且有限；不前填、不缩窗。旧Mart无逐因子缺失原因时保留未知。'
                        if base else '复用分区状态列：前史不足、非连续市场日、停牌、状态/单位未知或无效窗口；不填零。'),
        outlier_policy='保留有限原值，不按未来收益截尾；非有限值不能评价', scope=SCOPE,
        implementation=dict(module='src/quant_core/'+module, sha256=sha256(Path(__file__).with_name(module)),
                            callable='market_returns' if base else 'prepare_factor_table'),
        value_source='frozen Mart partition' if base else 'published feature audit -> monthly feature partition',
        data_status='已审核公式；实际数据以所选冻结来源逐项校验',
        research_evidence_status='尚未评价（由具名报告引用补充）',
        portfolio_use_status='仅已有冻结实验中的明确特征组合；未证明稳定组合改善',
        admission='登记不改变训练白名单或research_ready=false')
