"""核心正式数据集的机器可读 Schema 注册表（Single Source of Truth）。

代码契约测试以此注册表校验物理表/视图定义与文档字段一致，减少纯散文字典漂移导致的大模型误读。
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass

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


def _cols(mapping: Mapping[str, str], *, non_null: Iterable[str] = (), enums: Mapping[str, tuple[str, ...]] | None = None) -> tuple[ColumnSpec, ...]:
    required = set(non_null)
    enum_map = enums or {}
    return tuple(
        ColumnSpec(
            name=name,
            duckdb_type=dtype,
            nullable=name not in required,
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
    "trade_date": "DATE",
    "security_id": "VARCHAR",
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
}


SCHEMAS: dict[str, TableSchema] = {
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
            non_null=("trade_date", "security_id", "stock_code", "status", "source", "version", "verification_status"),
            enums={"status": AUCTION_BASE_STATUSES, "verification_status": AUCTION_VERIFICATION_STATUSES},
        ),
        description="正式开盘集合竞价视图（含 verification_status 区分核准值与智能选股暂采值）。",
    ),
    "lhb_events": TableSchema(
        name="lhb_events",
        domain="lhb",
        primary_key=("trade_date", "stock_code", "event_id", "source_row"),
        pit_clock="盘后交易所公布；available_at 有逐日证据前不直接用于盘中/同日回测",
        columns=_cols(_LHB_EVENTS, non_null=("trade_date", "stock_code", "event_id", "source_row")),
        description="沪深 A 股龙虎榜上榜事件表。",
    ),
    "lhb_seats": TableSchema(
        name="lhb_seats",
        domain="lhb",
        primary_key=("trade_date", "stock_code", "event_id", "side", "rank", "source_row"),
        pit_clock="盘后交易所公布；同名营业部保留各名次，含空席位占位标记 row_kind",
        columns=_cols(
            _LHB_SEATS,
            non_null=("trade_date", "stock_code", "source_row"),
            enums={"side": LHB_SIDES, "event_match": LHB_MATCH_STATUSES},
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
        columns=_cols(_MINUTE_BARS, non_null=("trade_date", "bar_time", "security_id", "stock_code", "version")),
        description="沪深普通 A 股 1 分钟行情表核心字段。",
    ),
    "closing_daily": TableSchema(
        name="closing_daily",
        domain="closing_update",
        primary_key=("trade_date", "stock_code"),
        pit_clock="盘后收盘后发布，可用于下一交易日开盘前决策",
        columns=_cols(_CLOSING_DAILY, non_null=("trade_date", "security_id", "stock_code")),
        description="盘后增量发布的日线行情、状态与估值表核心字段。",
    ),
}


def validate_columns(table_name: str, actual_columns: Iterable[str], *, allow_extra: bool = True) -> list[str]:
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
        lines.append(f"| `{table.name}` | `{table.domain}` | `{pk}` | {len(table.columns)} | {table.pit_clock} |")
    return "\n".join(lines)
