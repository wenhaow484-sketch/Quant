"""历史一次性战役与补采修复模块封存索引（只读冻结区）。

为保证既有冻结清单（含 sha256(__file__)）与历史复现 100% 兼容，历史战役模块保留原物理路径，
但在此显式登记为冻结遗产；CI `tests/test_repo_guardrails.py` 禁止新活动模块直接依赖这些前缀。
"""

from __future__ import annotations

from pathlib import Path

LEGACY_CAMPAIGN_PREFIXES: tuple[str, ...] = (
    "annual_recovery_",
    "auction_enterprise_",
    "auction_exact_",
    "auction_free_",
    "auction_gap_",
    "auction_history_",
    "auction_named_",
    "auction_preview",
    "auction_reconciled",
    "auction_screen_",
    "bulk_",
    "csmar_",
    "early_",
    "financial_balance_",
    "financial_cutoff_",
    "financial_expansion_",
    "financial_exploration_",
    "financial_filing_",
    "financial_page_",
    "financial_repair_",
    "ml_complete_",
    "ml_coverage_",
    "ml_disclosure_",
    "ml_parent_",
    "ml_profit_",
    "profit_pilot_",
    "style_cap_",
    "style_coverage_",
    "target_recovery_",
)


def is_legacy_campaign_module(module_name: str) -> bool:
    stem = module_name.rsplit(".", 1)[-1]
    return any(stem.startswith(prefix) for prefix in LEGACY_CAMPAIGN_PREFIXES)


def list_legacy_modules() -> list[str]:
    pkg_dir = Path(__file__).resolve().parent.parent
    return sorted(
        path.stem
        for path in pkg_dir.glob("*.py")
        if path.stem != "__init__" and is_legacy_campaign_module(path.stem)
    )
