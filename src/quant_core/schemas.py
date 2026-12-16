"""核心正式数据集的机器可读 Schema 注册表（Single Source of Truth）。

代码契约测试以此注册表校验物理表/视图定义与文档字段一致，减少纯散文字典漂移导致的大模型误读。
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass

from .field_dictionary import MEANINGS

AUCTION_VERIFICATION_STATUSES: tuple[str, ...] = (
    "verified",
    "screen_unverified",
    "unavailable",
)
AUCTION_BASE_STATUSES: tuple[str, ...] = (
    "traded",
    "no_trade",
    "missing_security",
    "missing_value",
    "invalid_pair",
    "identity_unverified",
    "daily_turnover_conflict",
    "daily_price_conflict",
    "price_unverified",
    "screen_only_unconfirmed",
    "screen_provisional",
    "suspended_missing_auction",
)
LHB_SIDES: tuple[str, ...] = ("buy", "sell", "cum")
LHB_MATCH_STATUSES: tuple[str, ...] = (
    "matched",
    "ambiguous",
    "no_matching_event",
    "unresolved_identity_or_key",
)
LHB_COVERAGE_STATES: tuple[str, ...] = (
    "received",
    "empty_unverified",
    "seat_fields_unavailable",
    "contains_placeholders",
    "confirmed_empty",
)


@dataclass(frozen=True)
class ColumnSpec:
    name: str
    duckdb_type: str
    nullable: bool = True
    description: str = ""
    allowed_values: tuple[str, ...] = ()


@dataclass(frozen=True)
class TableSchema:
    name: str
    domain: str
    primary_key: tuple[str, ...]
    pit_clock: str
    columns: tuple[ColumnSpec, ...]
    description: str = ""

    @property
    def column_map(self) -> dict[str, ColumnSpec]:
        return {col.name: col for col in self.columns}

    @property
    def duckdb_types(self) -> dict[str, str]:
        return {col.name: col.duckdb_type for col in self.columns}


def _cols(
    mapping: Mapping[str, str],
    *,
    non_null: Iterable[str] = (),
    enums: Mapping[str, tuple[str, ...]] | None = None,
) -> tuple[ColumnSpec, ...]:
    required = set(non_null)
    enum_map = enums or {}
    return tuple(
        ColumnSpec(
            name=name,
            duckdb_type=dtype,
            nullable=name not in required,
            description=MEANINGS[name],
            allowed_values=enum_map.get(name, ()),
        )
        for name, dtype in mapping.items()
    )


_AUCTION_CORE = {
    "trade_date": "DATE",
    "security_id": "VARCHAR",
    "stock_code": "VARCHAR",
    "auction_price": "DECIMAL(18,4)",
    "auction_volume_shares": "BIGINT",
    "auction_amount_cny": "DECIMAL(24,2)",
    "price_basis": "VARCHAR",
    "status": "VARCHAR",
    "source": "VARCHAR",
    "received_at": "TIMESTAMPTZ",
    "provider_available_at": "TIMESTAMPTZ",
    "raw_sha256": "VARCHAR",
    "version": "VARCHAR",
}

_AUCTION_VIEW_EXTRA = {
    "amount_basis": "VARCHAR",
    "source_channel": "VARCHAR",
    "confirmation_sha256": "VARCHAR",
    "screen_volume_as_reported": "VARCHAR",
    "screen_amount_as_reported": "VARCHAR",
    "screen_raw_sha256": "VARCHAR",
    "named_review_outcome": "VARCHAR",
    "named_review_raw_sha256": "VARCHAR",
    "free_review_outcome": "VARCHAR",
    "free_review_raw_sha256": "VARCHAR",
    "free_review_channel": "VARCHAR",
    "free_reported_volume_shares": "BIGINT",
    "verification_status": "VARCHAR",
    "screen_publication_sha256": "VARCHAR",
    "screen_prior_status": "VARCHAR",
    "screen_amount_differs": "BOOLEAN",
}

_LHB_COMMON = {
    "trade_date": "DATE",
    "security_id": "VARCHAR",
    "stock_code": "VARCHAR",
    "type": "VARCHAR",
    "reason": "VARCHAR",
    "event_id": "VARCHAR",
    "quality": "VARCHAR",
    "source_row": "INTEGER",
    "raw_receipt_sha256": "VARCHAR",
    "received_at": "TIMESTAMPTZ",
    "available_at": "TIMESTAMPTZ",
}

_LHB_EVENTS = _LHB_COMMON | {
    "start_date": "DATE",
    "end_date": "DATE",
    "amount": "DOUBLE",
    "volume": "DOUBLE",
    "amplitude": "DOUBLE",
    "change_rate": "DOUBLE",
    "deviation": "DOUBLE",
    "turnover": "DOUBLE",
}

_LHB_SEATS = _LHB_COMMON | {
    "side": "VARCHAR",
    "rank": "INTEGER",
    "agency": "VARCHAR",
    "b_value": "DOUBLE",
    "s_value": "DOUBLE",
    "event_match": "VARCHAR",
    "row_kind": "VARCHAR",
}

_LHB_COVERAGE = {
    "trade_date": "DATE",
    "method": "VARCHAR",
    "state": "VARCHAR",
    "raw_rows": "INTEGER",
    "target_rows": "INTEGER",
    "outside_scope": "INTEGER",
    "missing_identity": "INTEGER",
    "flagged_rows": "INTEGER",
    "unmatched_rows": "INTEGER",
    "ambiguous_rows": "INTEGER",
    "placeholder_rows": "INTEGER",
    "raw_receipt_sha256": "VARCHAR",
    "wire_bytes": "BIGINT",
    "primary_rows": "INTEGER",
    "supplement_rows": "INTEGER",
    "supplement_conflicts": "INTEGER",
    "rechecked": "BOOLEAN",
}

_MINUTE_BARS = {
    "trade_date": "DATE",
    "bar_time": "TIMESTAMP",
    "security_id": "VARCHAR",
    "stock_code": "VARCHAR",
    "adjustment": "VARCHAR",
    "frequency": "VARCHAR",
    "volume_native": "DOUBLE",
    "amount_native": "DOUBLE",
    "open": "DOUBLE",
    "high": "DOUBLE",
    "low": "DOUBLE",
    "close": "DOUBLE",
    "volume_shares": "DOUBLE",
    "amount_cny": "DOUBLE",
    "num_trades": "BIGINT",
    "version": "VARCHAR",
}

_CLOSING_DAILY = {
    "trade_date": "TIMESTAMP",
    "stock_code": "VARCHAR",
    "open": "DOUBLE",
    "high": "DOUBLE",
    "low": "DOUBLE",
    "close": "DOUBLE",
    "pre_close": "DOUBLE",
    "open_post": "DOUBLE",
    "close_post": "DOUBLE",
    "limit_up": "DOUBLE",
    "limit_down": "DOUBLE",
    "volume_shares": "DOUBLE",
    "amount_cny": "DOUBLE",
    "trade_status_native": "VARCHAR",
    "is_st": "BOOLEAN",
    "is_suspended": "BOOLEAN",
    "identity_warning": "BOOLEAN",
    "units_verified": "BOOLEAN",
    "market_cap_cny": "DOUBLE",
    "ep": "DOUBLE",
    "bp": "DOUBLE",
    **dict.fromkeys(
        (
            "finance_status",
            "st_evidence_id",
            "suspension_evidence_id",
            "market_group",
            "ep_state",
            "finance_check_reason",
            "market_cap_reason",
            "cap_batch",
            "post_batch",
            "trade_evidence_id",
            "policy_version",
            "plain_received_at",
            "plain_batch",
            "post_received_at",
            "bp_state",
        ),
        "VARCHAR",
    ),
    **dict.fromkeys(
        (
            "quantity_anomaly",
            "suspended_market_response",
            "market_completeness_verified",
            "finance_checked",
            "report_adjustment_observed",
            "in_suspended_list",
            "keep_existing_position",
            "trade_market_response",
            "entry_candidate",
            "in_trade_list",
            "membership_overlap",
            "listed_candidate",
        ),
        "BOOLEAN",
    ),
    **dict.fromkeys(
        (
            "cap_received_at",
            "trade_observed_at",
            "finance_checked_at",
            "suspension_observed_at",
            "st_observed_at",
            "filings_received_at",
            "disclosures_received_at",
        ),
        "TIMESTAMPTZ",
    ),
    **dict.fromkeys(
        ("disclosure_date", "ep_annual_csmar_date", "report_version_date", "report_period"), "TIMESTAMP"
    ),
    **dict.fromkeys(
        ("ordinary_book_cny", "parent_profit_ttm_cny", "volume_native", "amount_native"), "DOUBLE"
    ),
}

_DAILY_INPUT = {
    **{
        k: _CLOSING_DAILY[k]
        for k in (
            "stock_code",
            "trade_date",
            "identity_warning",
            "entry_candidate",
            "is_st",
            "is_suspended",
            "trade_status_native",
            "units_verified",
            "open",
            "high",
            "low",
            "close",
            "volume_shares",
            "amount_cny",
            "close_post",
            "open_post",
        )
    },
    "security_id": "VARCHAR",
    "feature_available_at": "TIMESTAMPTZ",
    "feature_time_verified": "BOOLEAN",
    "source_dataset": "VARCHAR",
}
_MINUTE_COVERAGE = {
    "trade_date": "DATE",
    **dict.fromkeys(("security_id", "stock_code", "adjustment", "frequency", "status", "version"), "VARCHAR"),
    **dict.fromkeys(
        (
            "is_suspended",
            "identity_warning",
            "units_verified",
            "direct_ok",
            "request_failed",
            "invalid_schema",
            "batch_ok",
            "session_ok",
            "value_ok",
            "source_unordered",
            "integral_volume",
            "shares_verified",
            "cny_verified",
        ),
        "BOOLEAN",
    ),
    **dict.fromkeys(
        (
            "day_shares",
            "day_cny",
            "frozen_open_post",
            "frozen_close_post",
            "ref_open",
            "ref_high",
            "ref_low",
            "ref_close",
            "m_open",
            "m_high",
            "m_low",
            "m_close",
            "sum_vol",
            "sum_amt",
            "sum_trades",
            "price_error",
            "open_to_frozen_post",
            "close_to_frozen_post",
            "volume_error",
            "amount_error",
        ),
        "DOUBLE",
    ),
    "n": "BIGINT",
    "n_times": "BIGINT",
    "first_time": "TIMESTAMP",
    "last_time": "TIMESTAMP",
}


SCHEMAS: dict[str, TableSchema] = {
    "daily": TableSchema(
        "daily",
        "closing_update",
        ("trade_date", "stock_code"),
        "只读基础日线。需独立检查 feature_time_verified",
        _cols(_DAILY_INPUT, non_null=("stock_code", "trade_date", "source_dataset")),
        "统一历史与增量日线，不含未来标签。",
    ),
    "research_daily": TableSchema(
        "research_daily",
        "closing_update",
        ("trade_date", "stock_code"),
        "先在全市场横截面计算流动性，再按证券筛选",
        _cols(
            _DAILY_INPUT
            | {"listed_sessions": "INTEGER", "avg_amount_20d_cny": "DOUBLE", "eligible": "BOOLEAN"},
            non_null=("stock_code", "trade_date", "source_dataset", "eligible"),
        ),
        "研究股票池保留全部证券，eligible 单独标识准入。",
    ),
    "minute_coverage": TableSchema(
        "minute_coverage",
        "minute_bars",
        ("trade_date", "stock_code", "adjustment"),
        "按原始分钟批次和冻结日线核对",
        _cols(_MINUTE_COVERAGE, non_null=("stock_code", "trade_date", "adjustment", "status", "version")),
        "分钟交易时段、价格、单位与回执核对。",
    ),
    "closing_monthly_v1": TableSchema(
        "closing_monthly_v1",
        "closing_update",
        ("trade_date", "stock_code"),
        "按披露和更正时间取值，未来收益只在退出交易日收盘后生成",
        _cols(
            {
                **_CLOSING_DAILY,
                "security_id": "VARCHAR",
                "entry_date": "TIMESTAMP",
                "finance_checked": "BOOLEAN",
                **{f"exit_date_{h}d": "TIMESTAMP" for h in (5, 10, 20)},
                **{f"return_{h}d": "DOUBLE" for h in (5, 10, 20)},
            },
            non_null=("trade_date", "stock_code", "security_id"),
        ),
        "盘后日线、估值、财报依据及 T+1 开盘起算的收益研究标签。",
    ),
    "ths_index_directory": TableSchema(
        "ths_index_directory",
        "ths_indices",
        ("trade_date", "index_code", "group"),
        "trade_date 是目录所查日期，scope 记录目录或截图的证据范围",
        _cols(
            {
                **dict.fromkeys(
                    (
                        "trade_date",
                        "index_code",
                        "name",
                        "group",
                        "block_code",
                        "start_date",
                        "end_date",
                        "scope",
                    ),
                    "VARCHAR",
                ),
                "priority": "INTEGER",
            }
        ),
        "同花顺目录快照，可保留同一指数的多个标签。",
    ),
    "ths_index_quotes": TableSchema(
        "ths_index_quotes",
        "ths_indices",
        ("trade_date", "index_code"),
        "交易日收盘后，另存原始取件时间",
        _cols(
            {
                "trade_date": "VARCHAR",
                "index_code": "VARCHAR",
                **dict.fromkeys(("pre_close", "open", "high", "low", "close", "volume", "amount"), "DOUBLE"),
                "all_fields": "BOOLEAN",
            }
        ),
        "iFinD 指数原始日行情，涨幅为读取时计算的百分点。",
    ),
    "ths_index_members": TableSchema(
        "ths_index_members",
        "ths_indices",
        ("trade_date", "index_code", "membership_kind", "stock_code"),
        "observed_at 为真实取件时间，evidence_kind 区分收盘快照和历史回查",
        _cols(
            {
                **dict.fromkeys(
                    (
                        "trade_date",
                        "index_code",
                        "membership_kind",
                        "stock_code",
                        "stock_name",
                        "observed_at",
                        "evidence_kind",
                        "receipt_id",
                    ),
                    "VARCHAR",
                ),
                "domestic_a": "BOOLEAN",
            }
        ),
        "指数和板块成分独立发布，保留供方名单与沪深普通 A 股标记。",
    ),
    "ths_index_breadth": TableSchema(
        "ths_index_breadth",
        "ths_indices",
        ("trade_date", "index_code"),
        "按交易日取官方指标，取件时间另存",
        _cols(
            {
                **dict.fromkeys(
                    ("trade_date", "index_code", "status", "scope", "observed_at", "receipt_id"), "VARCHAR"
                ),
                **dict.fromkeys(("up_count", "down_count", "limit_up_count"), "INTEGER"),
            }
        ),
        "供方指数统计范围内的上涨、下跌、涨停家数。",
    ),
    "ths_index_quote_amounts": TableSchema(
        "ths_index_quote_amounts",
        "ths_indices",
        ("trade_date", "index_code"),
        "每个日期留存补查时间与官方日期序列回执",
        _cols(
            {
                "trade_date": "VARCHAR",
                "index_code": "VARCHAR",
                "amount": "DOUBLE",
                "status": "VARCHAR",
                "receipt_id": "VARCHAR",
                "observed_at": "VARCHAR",
            }
        ),
        "原历史行情缺成交额时的独立官方取值。",
    ),
    "opening_auction_base": TableSchema(
        name="opening_auction_base",
        domain="opening_auction",
        primary_key=("trade_date", "stock_code"),
        pit_clock="trade_date 09:25 竞价结束；历史回补仅作研究对照，received_at 不等于历史可得时间",
        columns=_cols(
            _AUCTION_CORE,
            non_null=("trade_date", "security_id", "stock_code", "status", "source", "version"),
            enums={"status": AUCTION_BASE_STATUSES},
        ),
        description="经独立行情源核验的基础开盘集合竞价表（auction_base_daily 底层物理列）。",
    ),
    "opening_auction_daily": TableSchema(
        name="opening_auction_daily",
        domain="opening_auction",
        primary_key=("trade_date", "stock_code"),
        pit_clock="正式查询视图；必须过滤 verification_status='verified' 才能排除智能选股待核暂采值",
        columns=_cols(
            _AUCTION_CORE | _AUCTION_VIEW_EXTRA,
            non_null=(
                "trade_date",
                "security_id",
                "stock_code",
                "status",
                "source",
                "version",
                "verification_status",
            ),
            enums={"status": AUCTION_BASE_STATUSES, "verification_status": AUCTION_VERIFICATION_STATUSES},
        ),
        description="正式开盘集合竞价视图（含 verification_status 区分核准值与智能选股暂采值）。",
    ),
    "lhb_events": TableSchema(
        name="lhb_events",
        domain="lhb",
        primary_key=("trade_date", "raw_receipt_sha256", "source_row"),
        pit_clock="盘后交易所公布；available_at 有逐日证据前不直接用于盘中/同日回测",
        columns=_cols(_LHB_EVENTS, non_null=("trade_date", "stock_code", "raw_receipt_sha256", "source_row")),
        description="沪深 A 股龙虎榜上榜事件表。",
    ),
    "lhb_seats": TableSchema(
        name="lhb_seats",
        domain="lhb",
        primary_key=("trade_date", "raw_receipt_sha256", "source_row"),
        pit_clock="盘后交易所公布；同名营业部保留各名次，含空席位占位标记 row_kind",
        columns=_cols(
            _LHB_SEATS,
            non_null=("trade_date", "stock_code", "raw_receipt_sha256", "source_row", "row_kind"),
            enums={
                "side": LHB_SIDES,
                "event_match": LHB_MATCH_STATUSES,
                "row_kind": ("ranked_seat", "cumulative", "source_placeholder", "unclassified"),
            },
        ),
        description="沪深 A 股龙虎榜营业部买卖席位明细表。",
    ),
    "lhb_coverage": TableSchema(
        name="lhb_coverage",
        domain="lhb",
        primary_key=("trade_date", "method"),
        pit_clock="按采集/复核实况登记",
        columns=_cols(
            _LHB_COVERAGE,
            non_null=("trade_date", "method", "state"),
            enums={"state": LHB_COVERAGE_STATES},
        ),
        description="龙虎榜逐交易日、逐接口接收与核验覆盖表。",
    ),
    "minute_bars": TableSchema(
        name="minute_bars",
        domain="minute_bars",
        primary_key=("trade_date", "security_id", "bar_time", "adjustment"),
        pit_clock="北京时间 1 分钟 K 线；普通与后复权分表保存",
        columns=_cols(
            _MINUTE_BARS, non_null=("trade_date", "bar_time", "security_id", "stock_code", "version")
        ),
        description="沪深普通 A 股 1 分钟行情表核心字段。",
    ),
    "financial_pit": TableSchema(
        "financial_pit",
        "finance",
        ("trade_date", "security_id"),
        "信号日可用的历史财务特征，price_volume_valid 是量价子样本标记",
        _cols(
            {
                "security_id": "VARCHAR",
                "stock_code": "VARCHAR",
                "trade_date": "TIMESTAMP",
                "price_volume_valid": "BOOLEAN",
                "loss_flag": "BOOLEAN",
                **dict.fromkeys(
                    (
                        "vendor_log_market_cap",
                        "ordinary_book_to_vendor_market_cap",
                        "parent_earnings_yield_ttm",
                        "parent_roe_ttm",
                        "revenue_yoy",
                        "liabilities_to_assets",
                        "operating_cashflow_to_abs_profit_ytd",
                        "consolidated_roa_ttm",
                    ),
                    "DOUBLE",
                ),
            },
            non_null=("trade_date", "stock_code", "security_id", "price_volume_valid"),
        ),
        "V9 加补缺链得到的模型面板，V10 为同口径查询副本。",
    ),
    "closing_daily": TableSchema(
        name="closing_daily",
        domain="closing_update",
        primary_key=("trade_date", "stock_code"),
        pit_clock="盘后收盘后发布，可用于下一交易日开盘前决策",
        columns=_cols(_CLOSING_DAILY, non_null=("trade_date", "stock_code")),
        description="盘后增量发布的日线行情、状态与估值表核心字段。",
    ),
}


def validate_columns(
    table_name: str, actual_columns: Iterable[str], *, allow_extra: bool = True
) -> list[str]:
    """核验实际列集合是否满足注册表契约，返回缺失列名列表。"""
    if table_name not in SCHEMAS:
        raise KeyError(f"未在 schemas.py 中登记的表名: {table_name}")
    expected = set(SCHEMAS[table_name].column_map)
    actual = set(actual_columns)
    missing = sorted(expected - actual)
    if not allow_extra:
        extra = sorted(actual - expected)
        if extra:
            raise ValueError(f"{table_name} 出现未登记列: {extra}")
    return missing


def render_markdown_summary() -> str:
    """生成机器一致的 Markdown 摘要表，便于同步对照数据字典。"""
    lines = ["| 逻辑表 | 域 | 主键 | 字段数 | 时点口径 |", "| --- | --- | --- | --- | --- |"]
    for table in SCHEMAS.values():
        pk = ", ".join(table.primary_key)
        lines.append(
            f"| `{table.name}` | `{table.domain}` | `{pk}` | {len(table.columns)} | {table.pit_clock} |"
        )
    return "\n".join(lines)
