"""带经济口径护栏的行情公式预览与发布服务入口。

不修改已冻结自哈希的 `market_formula.py` 与 `market_formula_store.py` 字节，
在所有新增预览、编译与发布调用前强制执行 `validate_economic_formula()`，
阻断复权价 × 未复权股数混算与未复权价跨日窗口计算，同时 100% 保留历史已发布公式指纹兼容。
"""

from __future__ import annotations

from typing import Any

import pandas as pd

from .config import Settings
from .market_formula import Formula
from .market_formula_store import preview_formula as _raw_preview_formula
from .market_formula_store import publish_formula as _raw_publish_formula
from .research_stats import validate_economic_formula


def validated_compile_formula(expression: str) -> Formula:
    """编译并强制校验量价公式的经济与除权单位一致性。"""
    return validate_economic_formula(expression)


def validated_preview_formula(
    settings: Settings,
    market_ref: dict[str, Any],
    expression: str,
    month: str,
) -> pd.DataFrame:
    """前置拦截违反经济口径的表达式后再预览单月计算结果。"""
    validate_economic_formula(expression)
    return _raw_preview_formula(settings, market_ref, expression, month)


def validated_publish_formula(
    settings: Settings,
    market_ref: dict[str, Any],
    name: str,
    expression: str,
) -> dict[str, Any]:
    """前置拦截违反经济口径的表达式后再登记并发布全期公式任务。"""
    validate_economic_formula(expression)
    return _raw_publish_formula(settings, market_ref, name, expression)
