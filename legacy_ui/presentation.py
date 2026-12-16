"""Display-only vocabulary and units. Never changes research values or row identity."""
import re

import pandas as pd

from legacy_ui.backtest import STRATEGIES

MODES = {"simple": "简洁研究模式", "professional": "专业分析模式"}
LABELS = {
    "trade_date": "交易日期", "date": "日期", "period": "月份", "month": "月份",
    "decision_year": "决策年份", "stock_code": "证券代码", "security_id": "稳定身份",
    "security": "证券", "strategy": "策略", "phase": "调仓相位", "scenario": "成交情景",
    "stage": "数据段", "xgb": "模型预测分数", "xgb_rank": "当日预测排名",
    "rank": "入选排名", "top4": "进入前4名", "pool": "当日排名池数量",
    "label_open_post_20": "未来20日可观察价格收益", "label_open_post_10": "未来10日可观察价格收益",
    "label_open_post_5": "未来5日可观察价格收益", "label_open_post_status_20": "收益标签状态",
    "ic": "IC（收益相关性）", "rank_ic": "RankIC（排名相关性）",
    "q1_return": "第1组价格收益（最高分）", "q2_return": "第2组价格收益",
    "q3_return": "第3组价格收益", "q4_return": "第4组价格收益", "q5_return": "第5组价格收益（最低分）",
    "mom_5": "5日动量", "mom_10": "10日动量", "mom_20": "20日动量",
    "open": "普通开盘价（元）", "high": "普通最高价（元）", "low": "普通最低价（元）",
    "close": "普通收盘价（元）", "close_post": "后复权收盘价（元）",
    "volume_shares": "成交量（股）", "amount_cny": "成交额（人民币元）", "amount": "成交额（人民币元）",
    "realized_vol": "20日年化波动率", "amount_ratio": "相对成交额",
    "is_st": "ST状态", "is_suspended": "停牌状态", "observed": "可观察记录数",
    "tier": "排名组", "selected": "入选证券日", "codes": "证券代码数", "n": "记录数",
    "mean_quote": "逐条平均价格收益", "daily_mean_quote": "逐日平均价格收益",
    "worst_quote": "最差单条价格收益", "mean_below_q05": "最差5%平均价格收益",
    "quote": "当日入选平均价格收益", "median_vol": "年化波动率中位数",
    "median_amount_cny": "成交额中位数（人民币元）", "median_amount_ratio": "相对成交额中位数",
    "vol_valid": "波动率有效记录数", "amount_ratio_valid": "相对成交额有效记录数",
    "missing_before_edge": "区间边界以外缺失数", "right_edge": "观察窗右边界缺失数",
    "entry_suspended": "计划入场日停牌数", "exit_suspended": "计划退出日停牌数",
    "known_delisted_by_exit": "退出前已知摘牌数", "board": "板块", "selections": "入选次数",
    "max_code_count": "单股最多入选次数", "denominator": "入选证券日分母",
    "most_selected": "高频入选证券", "candidates": "候选证券日", "amount_valid": "相对成交额有效数",
    "invalid_amount_today": "当日成交额缺失数", "amount_nonfinite": "相对成交额非有限值数",
    "vol_nonfinite": "波动率非有限值数", "extreme_amount": "相对成交额绝对值超2的记录数",
    "extreme_vol": "年化波动率超200%的记录数",
    "nav": "组合净值（初始为1）", "equity": "账户资产（人民币元）", "cash": "现金（人民币元）",
    "total_return": "模拟账户总收益", "cumulative_return": "模拟账户累计收益",
    "drawdown": "回撤", "max_drawdown": "最大回撤", "positions": "持仓数",
    "costs": "交易费用（人民币元）", "cumulative_cost": "累计费用（人民币元）",
    "locked_value": "锁仓账面价值（人民币元）", "last_locked_value": "期末锁仓估值（人民币元）",
    "positions_with_blocked_sale": "曾卖出受阻的持仓数", "confirmed_delisting_lots": "已确认摘牌持仓数",
    "worst_five_share_of_losses": "最大5笔亏损占全部亏损比重",
    "net_pnl": "净损益（人民币元）", "gross_pnl": "毛损益（人民币元）",
    "outcome": "退出结果", "entry_date": "实际买入日", "due_date": "计划退出日",
    "sale_date": "实际卖出日", "signal_date": "信号日期", "held_calendar_days": "持仓天数（自然日）",
    "cost": "总费用（人民币元）", "buy_cost": "买入费用（人民币元）", "sell_cost": "卖出费用（人民币元）",
    "units": "数量（股）", "principal": "买入本金（人民币元）", "entry_post": "买入后复权价（元）",
    "sale_value": "卖出价值（人民币元）", "terminal_day": "冻结期末日", "terminal_mark": "期末持仓估值（人民币元）",
    "last_mark_day": "最后可信估值日", "delisted_date": "摘牌日", "first_sell_block": "首次卖出受阻原因",
    "blocked_open_post": "受阻后复权开盘价（元）", "sell_retries": "卖出重试次数",
    "first_limit_quote_value": "首次受阻报价估值（人民币元）",
    "value_minus_blocked_quote": "最终估值与受阻报价差（人民币元）",
    "recovered_value": "已卖出回收额（人民币元）", "frozen_sale_signal_date": "原订单记载卖出信号日",
    "side": "买卖方向", "status": "订单状态", "official_status": "经证据核对的失败原因",
    "ordinary_open": "普通开盘价（元）", "post_open": "后复权开盘覆盖率",
    "gross": "成交金额（人民币元）", "fee": "手续费（人民币元）", "slippage": "滑点金额（人民币元）",
    "cash_after": "成交后现金（人民币元）", "buy_cap": "买入上限（人民币元）",
    "side_limit": "涨跌停价（元）", "day_volume": "当日成交量（股）",
    "value": "持仓估值（人民币元）", "contribution": "当日损益贡献（人民币元）",
    "event": "证券事件", "known_at": "已核实公告日期", "source": "证据链接", "source_2": "补充证据",
    "version": "证据版本", "historical_availability": "历史可得性", "source_version": "来源版本",
    "review_status": "核查状态", "plain": "普通行情覆盖率", "post_close": "后复权收盘覆盖率",
    "st": "ST状态覆盖率", "suspended": "停牌状态覆盖率", "features": "特征有效率",
    "label": "20日标签有效率", "identity": "证券身份警报数", "lifecycle": "生命周期异常数",
    "previous_date": "上个估值日", "name": "名称", "updated": "最近保存时间",
    "amount_mom5": "相对成交额与5日动量相关性", "amount_mom10": "相对成交额与10日动量相关性",
    "amount_mom20": "相对成交额与20日动量相关性", "vol_mom5": "波动率与5日动量相关性",
    "vol_mom10": "波动率与10日动量相关性", "vol_mom20": "波动率与20日动量相关性",
}
HELP = {
    "ic": "逐日比较预测分数与未来价格收益的线性相关性，范围为−1至1。正值表示同向关系，不代表账户盈利。",
    "rank_ic": "逐日比较预测排名与未来价格收益排名，范围为−1至1。越接近1，排序越一致；单日或平均正值不能证明可交易盈利。",
    "top_n": "TopN 表示每天按预测分数选前 N 名；Q1 为排名最高的约五分之一。报价诊断可以查看多个组，已保存组合回测仅支持实际运行过的参数。",
    "drawdown": "相对此前账户最高资产的跌幅。使用冻结完整路径的高水位，缩短展示日期不会重置回撤。",
    "realized_vol": "过去20个市场日后复权收盘收益的样本标准差×√252；窗口须有20个有效收益。是历史波动大小，不是未来风险保证。",
    "label": "收益标签为未来价格观察值；缺少后续月份、停牌或价格资料不足时保持缺失，不按零收益处理。",
    "candidate_days": "一只候选证券在一个交易日的一条记录。分母由本版本候选池确定，不能据此证明全市场完整性。",
    "xgb": "模型对未来20日后复权开盘价格收益的预测分数，用于横截面排序。它不是保证收益，也不是账户净值。",
    "label_open_post_20": "T+1至T+21开盘后复权价格之比减1。只表示可观察价格变化，未扣费用，也不保证能买入或卖出。",
    "phase": "在21个市场日的调仓周期中选择不同起始位置（0—20）。默认相位0，全部相位用于检查起点敏感性。",
    "mean_quote": "所有可观察入选证券日的收益平均，每条记录等权。",
    "daily_mean_quote": "先对每天可观察入选证券求平均，再对日期等权平均；不是可复利的模拟组合收益。",
    "mean_below_q05": "完整测试期内，收益不高于5%分位点的可观察记录的平均收益。",
    "median_vol": "所有有效入选记录的20日年化波动率中位数。",
    "amount_ratio": "ln（近5个市场日平均成交额÷此前20个市场日平均成交额），沿用原候选因子定义；停牌或单位未通过核验的日不补齐。",
}
VALUES = {
    "strategy": STRATEGIES,
    "stage": {"test": "样本外测试", "validation": "验证集"},
    "scenario": {"base": "基础成本", "gross": "零费用对照", "higher_cost": "较高成本", "strict_fill": "严格成交限制"},
    "outcome": {"on_time_sale": "按期卖出", "delayed_sale": "延迟卖出",
                "delisted_recovery_unknown": "摘牌锁仓 · 回收未知", "open_unresolved": "尚未退出"},
    "side": {"buy": "买入", "sell": "卖出"},
    "board": {"STAR": "科创板", "ChiNext": "创业板", "SH_main": "沪市主板", "SZ_main": "深市主板"},
}
STATUS = {
    "observed": "可观察", "valid": "有效", "simulated": "已模拟成交", "unknown": "未知",
    "calendar_right_boundary": "未来交易日不足", "missing_selected_month_context": "缺少后续月份数据",
    "entry_suspended": "计划入场日停牌", "planned_exit_suspended": "计划退出日停牌",
    "suspended": "停牌", "at_or_near_down_limit": "触及或接近跌停", "at_or_near_up_limit": "触及或接近涨停",
    "confirmed_delisted_recovery_unknown": "确认摘牌 · 回收未知", "missing_quote": "缺少报价",
    "delisted": "终止上市", "delisting": "终止上市", "listed": "上市", "listing": "上市",
    "missing_entry_price": "缺少入场价格", "missing_exit_price": "缺少退出价格",
    "ok_post_open_price_return": "价格收益可观察", "delisted_by_planned_exit": "计划退出前已摘牌",
    "historical_identity_conflict": "历史证券身份冲突", "unknown_window_status": "观察窗状态未知",
    "historical_membership_gap": "历史候选池记录有缺口", "missing_or_invalid_open_post": "后复权开盘价缺失或无效",
    "unverified_open_post": "后复权开盘价尚未核验", "unverified_open_post_bridge": "跨月后复权衔接尚未核验",
    "missing_membership_or_bar": "缺少候选记录或行情", "identity_conflict": "证券身份冲突",
    "unknown_suspension": "停牌状态未知", "unverified_trade_status": "交易状态未核验",
    "st_or_unknown_at_entry": "入场时为ST或状态未知", "missing_or_unverified_open": "开盘价缺失或未核验",
    "unknown_limit": "涨跌停价未知", "buy_cap": "超过买入价格上限",
    "slot_occupied": "开盘前剩余名额不足", "missing_prior_close_or_lot_budget": "缺少前收盘价或整手预算不足",
    "unverified_or_zero_day_volume": "日成交量未核验或为零", "already_held_at_order_time": "下单时已持有",
    "unverified_equivalent_units": "等价股数尚未核验", "daily_volume_sanity_veto": "超过日成交量约束",
}
for _column in ("status", "official_status", "first_sell_block", "label_open_post_status_20", "event"):
    VALUES[_column] = STATUS

PERCENT = set("xgb total_return cumulative_return drawdown max_drawdown mean_quote daily_mean_quote worst_quote mean_below_q05 quote median_vol realized_vol mom_5 mom_10 mom_20 label_open_post_5 label_open_post_10 label_open_post_20 plain post_open post_close st suspended features label worst_five_share_of_losses".split())
PERCENT.update(f"q{n}_return" for n in range(1, 6))
PERCENT.update(('quote_return','top4_quote','phase0_return','max_tie_share','positive_rate'))
LABELS.update(dict(factor_id='因子',realized_vol_20='20日实现波动率',amount_ratio_5_20='5/20日相对成交额',
    mean_rank_ic='单因子平均RankIC',rank_ic_mean='单因子平均RankIC',rank_ic_sd='日RankIC标准差',
    valid_days='有效评价日数',days='日期数',pairs='有效配对证券日',flagged_days='存在诊断提示的日数',
    factor_valid='因子非缺失数',factor_missing='因子缺失数',labels_observed='标签可观察数',
    distinct_values='不同因子值数',max_tie_share='最大同值占比',strata_present='非空层数',quantile='分层（1为最高）',
    quote_return='可观察价格收益',positive_rate='RankIC为正的日期比例',year='年份',
    mart_stage_rows='所选阶段Mart证券日',base_candidates='基础可预测候选数',entry_excluded='入场条件不满足数',
    base_features_missing='基础动量缺失数',in_base_pool='属于基础候选池',kind='诊断类别',rows='记录数',
    left='因子一',right='因子二',spearman='因子秩相关系数',model='实验单元 / 参照',comparison='配对比较',
    metric='评价指标',mean_delta='平均增量（原单位）',block21_low='21日区块下界',block21_high='21日区块上界',
    block42_low='42日区块下界',block42_high='42日区块上界',top4_quote='Top4可观察价格收益',
    phase0_return='相位0账户收益',positive_phases='收益为正的相位数'))
_FACTOR_NAMES = {key:LABELS[key] for key in ('mom_5','mom_10','mom_20','realized_vol_20','amount_ratio_5_20')}
VALUES.update(factor_id=_FACTOR_NAMES,left=_FACTOR_NAMES,right=_FACTOR_NAMES,
              metric={'ic':'IC','rank_ic':'RankIC','top4_return':'Top4可观察价格收益'},
              kind={'factor':'因子缺失','label':'标签缺失'})
MONEY = {name for name, label in LABELS.items() if "（人民币元）" in label or "价（元）" in label}
QUANTILES = {"return_quantiles": ("价格收益", (1, 5, 50, 95)),
             "score_quantiles": ("预测分数", (5, 50, 95)),
             "amount_quantiles": ("相对成交额", (0, 1, 50, 99, 100)),
             "vol_quantiles": ("年化波动率", (0, 1, 50, 99, 100))}
CORE_COLUMNS = {
    "lots": ["stock_code", "net_pnl", "outcome", "entry_date", "sale_date", "cost", "held_calendar_days"],
    "stock_lots": ["stock_code", "net_pnl", "outcome", "entry_date", "due_date", "sale_date", "cost"],
    "day_orders": ["stock_code", "side", "status", "units", "ordinary_open", "fee", "slippage"],
    "day_holdings": ["stock_code", "units", "value", "due_date"],
    "stock_prices": ["trade_date", "open", "high", "low", "close", "volume_shares", "amount_cny"],
    "stock_ranks": ["trade_date", "xgb", "xgb_rank", "top4", "label_open_post_20", "label_open_post_status_20"],
    "scatter_rows": ["stock_code", "trade_date", "xgb", "xgb_rank", "label_open_post_20", "amount_cny", "realized_vol", "label_open_post_status_20"],
    "phase_results": ["strategy", "phase", "total_return", "max_drawdown", "costs", "last_locked_value"],
    "topn_comparison": ["tier", "selected", "observed", "daily_mean_quote", "mean_below_q05", "median_vol", "median_amount_cny"],
    "workflow_models": ["model","rank_ic","ic","top4_quote","phase0_return","total_return_median","max_drawdown_median","positive_phases"],
    "workflow_phases": ["model","phase","total_return","max_drawdown","costs","locked_value"],
    "workflow_ledger": ["stock_code","date","entry_date","sale_date","net_pnl","outcome","status","cost","value","equity","cash","side","units"],
}


def label(key):
    if key in LABELS:
        return LABELS[key]
    for suffix, text in (("_min", " · 最小"), ("_median", " · 中位数"), ("_max", " · 最大")):
        if key.endswith(suffix):
            return label(key[:-len(suffix)]) + text
    for prefix, strategy in STRATEGIES.items():
        if key.startswith(prefix + "_"):
            return strategy + " · " + label(key[len(prefix) + 1:])
    return key


def value_label(column, value):
    return VALUES.get(column, {}).get(value, value) if isinstance(value, str) else value


def percent(value):
    return "未知" if pd.isna(value) else f"{value:.2%}"


def money(value):
    if pd.isna(value):
        return "未知"
    if abs(value) >= 1e8:
        return f"{value / 1e8:,.2f} 亿元"
    if abs(value) >= 1e4:
        return f"{value / 1e4:,.2f} 万元"
    return f"{value:,.2f} 元"


def table_values(data):
    """Local copy for labels/array readability; numeric values and row order stay unchanged."""
    out = data.copy(deep=True)
    for column in out:
        if pd.api.types.is_datetime64_any_dtype(out[column]):
            out[column] = out[column].dt.strftime("%Y-%m-%d").fillna("未知")
        elif column == "known_at":
            out[column] = out[column].fillna("未知")
        elif column in VALUES:
            out[column] = out[column].map(lambda item: value_label(column, item))
        elif column in QUANTILES:
            title, points = QUANTILES[column]
            def show(items):
                if not hasattr(items, "__len__"):
                    return "未知"
                if len(items) != len(points):
                    return "分位数数量与口径不符"
                fmt = percent if column in ("return_quantiles", "score_quantiles", "vol_quantiles") else lambda v: f"{v:.4f}"
                return " / ".join(f"P{p} {fmt(v)}" for p, v in zip(points, items))
            out[column] = out[column].map(show)
        elif column == "most_selected":
            out[column] = out[column].map(lambda items: "、".join(items) if hasattr(items, "__len__") else "未知")
    return out


def export_csv(data, provenance):
    out = data.copy()
    for name, digest in provenance.items():
        out[f"version_{name}"] = digest
    return out.to_csv(index=False).encode("utf-8-sig")


def is_percent(column):
    return column in PERCENT or any(column == f"{metric}_{part}" for metric in PERCENT for part in ("min", "median", "max"))


def translate_hover(text):
    # Replace authored field labels only, never Plotly placeholders/customdata or values.
    return re.sub(r"(?<![\w{])([a-z][a-z0-9_]*)=", lambda match: label(match[1]) + "=", text)
