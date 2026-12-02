"""研究与回测区（统一可交易股票池、防过拟合统计、竞价容量组合、回测契约与模型基线）。"""

from .. import (
    backtest_contract,
    capacity_portfolio,
    formula_service,
    lab_training,
    rank_exit,
    research_stats,
    strategy_registry,
    top4_portfolio,
    universe_rules,
)

__all__ = [
    "backtest_contract",
    "capacity_portfolio",
    "formula_service",
    "lab_training",
    "rank_exit",
    "research_stats",
    "strategy_registry",
    "top4_portfolio",
    "universe_rules",
]
