"""工作台活跃因子目录。展示范围与模型训练白名单独立。"""

from dataclasses import dataclass, replace

from .ml_finance_panel import FEATURE_NAMES
from .factor_registry import factor_record


@dataclass(frozen=True)
class Factor:
    key: str
    name: str
    group: str
    formula: str
    unit: str
    source: str
    column: str
    version: str
    fields: str
    boundary: str
    reason_column: str = ''


RECOVERY_VERSION = 'target_recovery_v1'


def finance_label(version):
    return 'V9 定向补缺版' if version == RECOVERY_VERSION else version.upper()


def factors_for_version(version, factors=None):
    items = active_factors() if factors is None else factors
    def financial(f):
        boundary = f.boundary
        if f.key == 'bp' and version == RECOVERY_VERSION:
            boundary = '扣除计入归母权益的优先股、永续债等非普通权益；保留真实零与负权益。'
        return replace(f, version=finance_label(version), boundary=boundary)
    return tuple(financial(f) if f.source == 'finance' else f for f in items)


def active_factors():
    def financial(key, name, group, formula, unit, fields, boundary):
        return Factor(
            key, name, group, formula, unit, 'finance', FEATURE_NAMES[key], 'V7', fields, boundary
        )

    value = '规模与估值'
    profit = '盈利与质量'
    growth = '成长与杠杆'
    financials = (
        financial(
            'size',
            '规模 Size',
            value,
            'ln(供应商当日市值 ÷ 1 元)',
            '对数',
            'PandaData 当日市值',
            '市值须为正；多类别股份沿用供应商口径。',
        ),
        financial(
            'bp',
            '账面市值比 BP',
            value,
            '归母普通股账面权益 ÷ 当日市值',
            '比率',
            '普通股权益、供应商日市值',
            '保留真实零与负权益，其他权益工具单独核对。',
        ),
        financial(
            'ep',
            '归母盈利收益率 EP',
            value,
            '归母净利润 TTM ÷ 当日市值',
            '比率',
            '归母近 12 个月利润、供应商日市值',
            '亏损保留负值，较早报告期另列。',
        ),
        financial(
            'parent_roe_ttm',
            '归母 ROE',
            profit,
            '归母净利润 TTM ÷ 两期末平均归母权益',
            '比率',
            '本期末及上年同期期末归母权益',
            '两个权益端点均须为正，利润可负。',
        ),
        financial(
            'roa_ttm',
            '合并 ROA',
            profit,
            '合并净利润 TTM ÷ 两期末平均总资产',
            '比率',
            '合并利润、本期末和上年同期末总资产',
            '使用对应期末的正资产，保留真实亏损。',
        ),
        financial(
            'cash_profit',
            '经营现金流／利润',
            profit,
            '同期累计经营现金流 ÷ 同期累计合并净利润绝对值',
            '比率',
            '年初至报告期末合并现金流和净利润',
            '利润为零时无定义，亏损状态独立保留。',
        ),
        financial(
            'revenue_yoy',
            '营收同比',
            growth,
            '（本期累计收入 − 上年同期累计收入）÷ 上年同期累计收入绝对值',
            '比率',
            '两期同口径营业收入',
            '零基数留空，金融行业列报收入另有定义。',
        ),
        financial(
            'leverage',
            '资产负债率',
            growth,
            '期末总负债 ÷ 期末总资产',
            '比率',
            '同一期末合并负债、合并资产',
            '总资产须为正，超过 100% 的真实比值保留。',
        ),
    )
    prices = []
    for key, formula, unit in (
        ('mom_5', '今日后复权收盘价 ÷ 5 个市场日前收盘价 − 1', '收益率'),
        ('mom_10', '今日后复权收盘价 ÷ 10 个市场日前收盘价 − 1', '收益率'),
        ('mom_20', '今日后复权收盘价 ÷ 20 个市场日前收盘价 − 1', '收益率'),
        ('realized_vol_20', '近 20 个日收益率的样本标准差 × √252', '年化波动率'),
        ('amount_ratio_5_20', 'ln(近 5 日平均成交额 ÷ 此前不重叠 20 日平均成交额)', '对数'),
    ):
        rec = factor_record(key)
        momentum = key.startswith('mom_')
        prices.append(
            Factor(
                key,
                rec['name'],
                '量价',
                formula,
                unit,
                'momentum' if momentum else 'market',
                key,
                rec['version'],
                '后复权收盘价、交易日历' if key != 'amount_ratio_5_20' else '人民币成交额、交易日历',
                rec['missing_policy'],
                '' if momentum else key + '_status',
            )
        )
    return financials + tuple(prices)


REASONS = {
    'dated_parent_equity_missing': '缺当时可用的归母权益金额',
    'ordinary_equity_scope_or_version': '普通股权益的归属或版本尚未厘清',
    'zero_or_invalid_direct_market_cap': '供应商日市值为零或无有效正值',
    'report_not_yet_public_in_csmar': '信号日尚未到已匹配财报的公布日',
    'no_matching_publication_in_csmar': '本地没有匹配的实际披露记录',
    'identity_or_main_report_link_unresolved': '证券身份与主报告尚未对齐',
    'report_clock_or_identity': '主报告的身份或披露日期尚未确认',
    'no_public_report_inside_250_in_csmar': '250 天窗口内没有已披露主报告',
    'parent_ttm_incomplete': '缺少计算近 12 个月归母利润所需的金额或版本',
    'consolidated_ttm_incomplete': '缺少计算近 12 个月合并利润所需的金额或版本',
    'comparison_version_conflict': '同一期比较数有尚未对齐的更正版本',
    'nonpositive_equity': '至少一个期末的归母权益不为正',
    'equity_endpoint_missing': '缺本期末或上年同期末的归母权益',
    'asset_endpoint_missing': '缺本期末或上年同期末的总资产',
    'nonpositive_assets': '至少一个期末的总资产不为正',
    'prior_revenue_missing': '上年同期收入缺少当时可用的金额',
    'current_revenue_missing': '缺少当期已披露的累计收入',
    'financial_revenue_comparability': '金融报表收入与普通营业收入口径不同',
    'zero_revenue_base': '上年同期收入为零',
    'invalid_balance_domain': '资产或负债不满足公式条件',
    'dated_assets_missing': '缺当时可用的期末总资产',
    'dated_liabilities_missing': '缺当时可用的期末总负债',
    'dated_consolidated_profit_missing': '缺同期累计合并净利润',
    'dated_ocf_missing': '缺同期累计经营现金流',
    'zero_profit': '同期合并净利润为零',
    'scope_or_version_not_resolved': '报表口径或金额版本尚待核实',
    'insufficient_history': '历史交易日不足以形成完整窗口',
    'nonconsecutive_market_days': '窗口内交易日不连续',
    'suspended_window': '窗口内出现停牌',
    'unknown_or_nontrading_state': '窗口内有未知或不可交易状态',
    'unverified_amount_units': '成交额单位未核实',
    'invalid_amount_window': '窗口内缺有效成交额',
    'invalid_price_or_return_window': '窗口内缺有效价格或收益',
    'nonfinite_calculation': '计算结果没有有限值',
    'unrecorded': '该版本未记录原因',
}
