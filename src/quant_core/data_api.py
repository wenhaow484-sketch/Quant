"""研究、工作台和命令行的公开读接口。分区与版本选择在 datasets 包内。"""

from .config import Settings, load_settings
from .infra.database import READ_DUCKDB_CONFIG as READ_DUCKDB_CONFIG
from .infra.parquet import read_pinned_parquet as read_pinned_parquet
from .datasets.daily import (
    read_closing_day as read_closing_day,
    read_closing_range as read_closing_range,
    read_closing_month as read_closing_month,
    read_daily as read_daily,
    read_research_panel as read_research_panel,
)
from .datasets.lhb import read_lhb as read_lhb
from .datasets.snapshots import (
    freeze_snapshot as freeze_snapshot,
    load_snapshot as load_snapshot,
    save_snapshot as save_snapshot,
)
from .datasets.validation import verify_snapshot as verify_snapshot
from .datasets.indices import (
    ths_index_status as ths_index_status,
    read_ths_index_directory as read_ths_index_directory,
    read_ths_index_ranking as read_ths_index_ranking,
    read_ths_index_members as read_ths_index_members,
    ths_index_member_coverage as ths_index_member_coverage,
    ths_index_continuity as ths_index_continuity,
    ths_index_quote_coverage as ths_index_quote_coverage,
    ths_index_interval_status as ths_index_interval_status,
)
from .datasets.minute import (
    iter_minute_batches as iter_minute_batches,
    read_minute as read_minute,
)
from .datasets.auction import (
    read_auction as read_auction,
    read_pinned_auction_capacity as read_pinned_auction_capacity,
)
from .datasets.financial import (
    read_financial as read_financial,
    FINANCIAL_LATEST_VERSION as FINANCIAL_LATEST_VERSION,
    SUPPORTED_FINANCIAL_VERSIONS as SUPPORTED_FINANCIAL_VERSIONS,
)
from .datasets.inventory import (
    dataset_inventory as dataset_inventory,
)


def after_close_report(settings: Settings | None = None) -> dict:
    """最近一次盘后巡检的只读快照。"""
    from .after_close_audit import latest

    return latest(settings or load_settings())
