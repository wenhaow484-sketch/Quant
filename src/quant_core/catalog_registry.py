"""域级数据库总注册表（Master Registry）与跨盘可移植相对路径内存视图构建器。

解决两类核心存储痛点：
1. 历史上 `state/` 散落了 400+ 个按月/按桥接独立的 `.duckdb` 文件，本模块按域汇总为一站式只读总账；
2. 部分历史持久化 DuckDB 视图在 DDL 中嵌入了绝对盘符路径（迁盘即失效），本模块直接从目录表中的相对清单路径
   （或按当前 `settings.warehouse` 重新解析后的路径）在内存 DuckDB 会话中挂载可移植只读视图。
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import duckdb

from .config import Settings, load_settings, within_root
from .data_api import dataset_inventory
from .infra.database import memory_database, catalog_connection
from .infra.publication import PublicationReader

DOMAIN_DBS: dict[str, str] = {
    "api_control": "api_control.duckdb",
    "closing_quotes": "closing_quotes_v1.duckdb",
    "minute_bars": "stock_minute_v1.duckdb",
    "opening_auction": "stock_opening_auction_v1.duckdb",
    "lhb": "stock_lhb_v1.duckdb",
    "ths_indices": "ths_indices_v1.duckdb",
    "forward_receipts": "forward_receipts_v1.duckdb",
}


def _relative_warehouse_path(warehouse: Path, raw_path: str) -> Path:
    """将历史目录中可能混存的绝对路径或相对路径统一还原至当前 settings.warehouse 下。"""
    candidate = Path(raw_path)
    if not candidate.is_absolute():
        return within_root(warehouse, candidate)
    parts = candidate.parts
    for marker in ("raw", "core", "mart", "models", "reports", "state"):
        if marker in parts:
            idx = parts.index(marker)
            return within_root(warehouse, Path(*parts[idx:]))
    raise ValueError("旧路径缺少可识别的仓库子目录")


def audit_state_duckdbs(settings: Settings | None = None) -> dict[str, Any]:
    """只读盘点 `warehouse_v1/state/` 下的域级库与历史散落月度/桥接库。"""
    resolved = load_settings() if settings is None else settings
    if not resolved.state.is_dir():
        return {"total_files": 0, "total_bytes": 0, "active_domains": {}, "legacy_groups": {}}

    active_names = set(DOMAIN_DBS.values())
    active_domains: dict[str, dict[str, Any]] = {}
    legacy_groups: dict[str, dict[str, Any]] = {}
    total_files = 0
    total_bytes = 0

    for db_file in sorted(resolved.state.rglob("*.duckdb")):
        rel = db_file.relative_to(resolved.state).as_posix()
        size = db_file.stat().st_size
        total_files += 1
        total_bytes += size
        if rel in active_names:
            domain = next(k for k, v in DOMAIN_DBS.items() if v == rel)
            active_domains[domain] = {"relative_path": f"state/{rel}", "size_bytes": size}
            continue
        if rel.startswith("market_"):
            group = "legacy_monthly_market"
        elif rel.startswith("cross_month_"):
            group = "legacy_cross_month_mart"
        elif rel.startswith("early_window_bridges/"):
            group = "legacy_early_window_bridges"
        elif rel.startswith("history_"):
            group = "legacy_history_schedulers"
        else:
            group = "legacy_other_campaigns"
        bucket = legacy_groups.setdefault(group, {"count": 0, "size_bytes": 0})
        bucket["count"] += 1
        bucket["size_bytes"] += size

    return {
        "total_files": total_files,
        "total_bytes": total_bytes,
        "active_domains": active_domains,
        "legacy_groups": legacy_groups,
    }


def build_master_registry(settings: Settings | None = None) -> dict[str, Any]:
    """汇总全部活跃域的数据集覆盖、物理库体量与历史封存分布（纯只读）。"""
    resolved = load_settings() if settings is None else settings
    return {
        "kind": "warehouse_master_registry_v1",
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "warehouse_name": resolved.warehouse.name,
        "datasets": dataset_inventory(resolved),
        "state_duckdb_audit": audit_state_duckdbs(resolved),
    }


@contextmanager
def open_portable_views(
    settings: Settings | None = None,
    *,
    domain: str,
) -> Iterator[duckdb.DuckDBPyConnection]:
    """在内存 DuckDB 中按相对路径动态挂载指定域的只读视图，完全不受数据盘盘符迁移影响。

    支持 domain: 'minute_bars' | 'opening_auction' | 'lhb'
    """
    resolved = load_settings() if settings is None else settings
    if domain not in ("minute_bars", "opening_auction", "lhb"):
        raise ValueError(f"不支持的可移植视图域: {domain}")
    db_file = resolved.state / DOMAIN_DBS[domain]
    if not db_file.is_file():
        raise FileNotFoundError(f"目录库不存在: {db_file.name}")

    if domain == "lhb":
        from .lhb_catalog import portable_catalog

        with portable_catalog(resolved) as lookup:
            yield lookup
        return

    reader = PublicationReader(resolved)
    tables: dict[str, list[str]] = {}
    if domain == "minute_bars":
        from .datasets.minute import partition_manifest
        from .minute_catalog import partitions

        for part in reversed(partitions(resolved, "0001-01-01", "9999-12-31")):
            doc = partition_manifest(reader, part)
            for key in ("plain", "post", "coverage"):
                tables.setdefault("minute_" + key, []).append(str(reader.file(doc["files"][key])))
    elif domain == "opening_auction":
        tables["auction_base_daily"] = _auction_paths(resolved, reader, db_file)
    with memory_database() as mem:
        for name, paths in tables.items():
            if paths:
                mem.read_parquet(paths, hive_partitioning=False, union_by_name=True).create_view(name)
        yield mem


def _auction_paths(settings, reader, db_file) -> list[str]:
    with catalog_connection(db_file) as src:
        columns = {row[1] for row in src.execute("pragma table_info('auction_partitions')").fetchall()}
        if columns.isdisjoint({"manifest_path", "manifest_sha256"}):
            # Only pre-manifest catalogs use stored paths. Never silently downgrade on a bad hash.
            rows = src.execute("select data_path from auction_partitions order by trade_date").fetchall()
            paths = [_relative_warehouse_path(settings.warehouse, row[0]) for row in rows]
            if any(not p.is_relative_to(settings.core) or p.suffix != ".parquet" for p in paths):
                raise ValueError("旧竞价目录仅能解析 Core 分区")
            return [str(p) for p in paths]
        rows = src.execute("""select trade_date::varchar,version,manifest_path,manifest_sha256
                              from auction_partitions order by trade_date""").fetchall()
    result = []
    for day, version, path, digest in rows:
        doc = reader.json({"path": path, "sha256": digest})
        if doc["trade_date"] != day or doc["version"] != version:
            raise ValueError("竞价目录版本不符")
        result.append(str(reader.file(doc["data"])))
    return result
