"""已物理归档的旧报告工具与仍位于原路径的历史实现索引。

历史前缀仅供检索。有些数据构建工具仍被调度，部分历史校验还读取实现本身的哈希。
归档包仅接受独立历史 CLI 调用，日常服务和工作台不得反向依赖。
"""

from __future__ import annotations

from pathlib import Path

ARCHIVE_COMMANDS = {
    "annual_recovery_report": "annual_recovery",
    "bulk_capacity_report": "bulk_download",
    "ml_complete_report": "ml_complete",
    "ml_coverage_release": "ml_coverage",
    "ml_parent_results": "ml_parent",
    "profit_pilot_verify": "profit_pilot",
    "style_coverage_verify": "style_coverage",
}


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
        for folder in (pkg_dir, pkg_dir / "legacy_campaigns")
        for path in folder.glob("*.py")
        if path.stem != "__init__" and is_legacy_campaign_module(path.stem)
    )
